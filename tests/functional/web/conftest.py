"""Simplified test fixtures for Playwright-based web UI integration tests."""

import asyncio
import contextlib
import os
import socket
import subprocess
import tempfile
import time
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, cast
from zoneinfo import ZoneInfo

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from filelock import FileLock
from httpx import ASGITransport, AsyncClient
from playwright.async_api import Page, async_playwright
from sqlalchemy.ext.asyncio import AsyncEngine

from family_assistant.assistant import Assistant
from family_assistant.config_models import AppConfig, ToolsConfig
from family_assistant.context_providers import (
    KnownUsersContextProvider,
    NotesContextProvider,
)
from family_assistant.delegation_security import DelegationSecurityLevel
from family_assistant.llm import LLMInterface
from family_assistant.processing import ProcessingService, ProcessingServiceConfig
from family_assistant.services.attachment_registry import (
    AttachmentRegistry,
)
from family_assistant.storage import init_db
from family_assistant.storage.base import create_engine_with_sqlite_optimizations
from family_assistant.storage.database import Database
from family_assistant.storage.repositories.notes import NoteReadPolicy
from family_assistant.tools.catalog import (
    LOCAL_TOOL_REGISTRATIONS as local_tool_registrations,
)
from family_assistant.tools.infrastructure import (
    CompositeToolsProvider,
    LocalToolsProvider,
    PolicyEnforcingToolsProvider,
    ToolsProvider,
)
from family_assistant.tools.policy import (
    PolicyEngine,
    ToolPolicyConfig,
    ToolPolicyDecision,
)
from family_assistant.web.app_creator import create_app
from family_assistant.web.auth import AuthService
from family_assistant.web.conversation_stream_hub import ConversationStreamHub
from family_assistant.web.jwt_tokens import JWTTokenService
from family_assistant.web.mcp_adapter import MCPAdapter
from family_assistant.web.routers.errors_api import (
    ERROR_INTAKE_ADDRESS_ADMISSION_RATE_LIMIT,
    ErrorIntakeRateLimiter,
)
from family_assistant.web.web_chat_interface import WebChatInterface
from tests.conftest import check_db_engine_invariants
from tests.mocks.mock_llm import LLMOutput as MockLLMOutput
from tests.mocks.mock_llm import RuleBasedMockLLMClient

if TYPE_CHECKING:
    from family_assistant.tools.types import CalendarConfig


class WebTestFixture(NamedTuple):
    """Container for web test dependencies."""

    assistant: Assistant
    page: Page
    base_url: str


async def _server_is_ready(
    client: httpx.AsyncClient,
    url: str,
    health_url: str,
    elapsed: float,
) -> bool:
    response = await client.get(health_url, timeout=5)
    print(f"[{elapsed:.1f}s] Health check response: {response.status_code}")

    if response.status_code == 200:
        print(f"[{elapsed:.1f}s] ✓ Health check passed for {health_url}")
        root_response = await client.get(url, timeout=5)
        print(f"[{elapsed:.1f}s] Root endpoint response: {root_response.status_code}")
        return True

    print(
        f"[{elapsed:.1f}s] Health check returned {response.status_code}: {response.text[:200]}"
    )
    return False


async def wait_for_server(url: str, timeout: int = 60) -> None:
    """Wait for a server to become available by polling health endpoint."""
    start_time = time.time()
    health_url = f"{url}/health"  # Changed from /api/health to /health
    last_error = None

    print(f"Waiting for server at {url} (health check: {health_url})")

    async with httpx.AsyncClient() as client:
        while time.time() - start_time < timeout:
            elapsed = time.time() - start_time
            try:
                if await _server_is_ready(client, url, health_url, elapsed):
                    return
            except httpx.ConnectError as e:
                # Can't connect yet
                if str(e) != str(last_error):
                    print(f"[{elapsed:.1f}s] Cannot connect to {health_url}: {e}")
                    last_error = str(e)
            except httpx.ReadTimeout:
                print(f"[{elapsed:.1f}s] Read timeout from {health_url}")
            except Exception as e:
                print(f"[{elapsed:.1f}s] Unexpected error: {type(e).__name__}: {e}")

            # ast-grep-ignore: no-asyncio-sleep-in-tests - Polling interval while waiting for server readiness
            await asyncio.sleep(0.2)
    raise TimeoutError(
        f"Server at {url} did not become available within {timeout} seconds"
    )


# Port allocation now handled by worker-specific ranges - no global tracking needed


def find_free_port_with_socket() -> tuple[int, socket.socket]:
    """Find a free port and return both port and socket to prevent race conditions.

    Returns:
        tuple[int, socket.socket]: Port number and bound socket. Caller must close the socket.
    """
    # Simple approach: let the OS choose a free port and keep the socket bound
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", 0))  # Let OS choose a free port
    port = s.getsockname()[1]
    return port, s


def find_free_port() -> int:
    """Find a free port (legacy function for backward compatibility).

    Warning: This has a race condition. Use find_free_port_with_socket() instead.
    """
    port, sock = find_free_port_with_socket()
    sock.close()
    return port


@pytest.fixture(scope="function")
def vite_and_api_ports() -> tuple[int, int]:
    """Get random free ports for both Vite and API servers."""
    # For the simplified approach, we only need the API port
    api_port = find_free_port()
    return 0, api_port  # Vite port is 0 since we're not using it


@pytest.fixture(scope="function")
def api_socket_and_port() -> Generator[tuple[int, socket.socket]]:
    """Get a bound socket and port for the API server to prevent race conditions."""
    port, sock = find_free_port_with_socket()
    try:
        yield port, sock
    finally:
        sock.close()


@pytest.fixture(scope="session", autouse=True)
def build_frontend_assets() -> None:
    """Build frontend assets before running web tests.

    Under pytest-xdist every worker runs this session-scoped fixture in its own
    session, so without coordination multiple workers invoke ``npm run build``
    into the same ``dist/`` directory concurrently. vite-plugin-pwa's
    injectManifest step is not concurrency-safe on a shared output directory and
    fails with "Unable to find a place to inject the manifest". We serialize the
    build across workers with a cross-process file lock; the timestamp check then
    short-circuits for every worker after the first produces a fresh build.
    """
    frontend_dir = Path(__file__).parent.parent.parent.parent / "frontend"
    dist_dir = frontend_dir.parent / "src" / "family_assistant" / "static" / "dist"

    def log_dist_state(prefix: str) -> None:
        """Helper to log dist directory state."""
        print(f"\n=== {prefix}: Dist Directory State ===")
        print(f"Path: {dist_dir}")
        print(f"Exists: {dist_dir.exists()}")
        if dist_dir.exists():
            files = list(dist_dir.iterdir())
            print(f"File count: {len(files)}")
            # Check critical files
            router_html = dist_dir / "router.html"
            manifest = dist_dir / ".vite" / "manifest.json"
            print(f"router.html: {'EXISTS' if router_html.exists() else 'MISSING'}")
            print(f"manifest.json: {'EXISTS' if manifest.exists() else 'MISSING'}")
            if not router_html.exists() or not manifest.exists():
                # List what IS there if critical files are missing
                print("Available files:")
                for f in sorted(files)[:10]:
                    print(f"  - {f.name}")

    # Log initial state
    log_dist_state("FIXTURE START")

    # Skip building in CI - assets are pre-built and copied in the CI workflow
    if os.getenv("CI") == "true":
        print("\n=== Skipping frontend build in CI (using pre-built assets) ===")
        log_dist_state("CI CHECK")
        return

    print("\n=== Building frontend assets ===")
    print(f"Frontend directory: {frontend_dir}")

    # Serialize the build across pytest-xdist workers. The lock lives in the
    # static/ directory (the stable parent of dist/, which the build itself may
    # recreate). Once the first worker builds, the timestamp check inside the
    # lock makes every subsequent worker skip the build.
    lock_path = dist_dir.parent / ".frontend-build.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(lock_path)):
        # Check if npm is available
        try:
            result = subprocess.run(
                ["npm", "--version"], capture_output=True, text=True, check=True
            )
            print(f"npm version: {result.stdout.strip()}")
        except subprocess.CalledProcessError, FileNotFoundError:
            pytest.fail("npm is not available - required for building frontend assets")

        # npm writes its hidden lockfile once an install completes, so a tree left
        # by an interrupted install does not pass for a working one. Installing is
        # not done here: it takes minutes, longer than the per-test timeout that
        # this fixture runs under, and a killed install is what leaves the tree
        # half-built for the next worker.
        if not (frontend_dir / "node_modules" / ".package-lock.json").exists():
            pytest.fail(
                "Frontend dependencies are missing or incomplete. Run "
                "`npm ci --prefix frontend` (or `poe test`, which does it first), "
                "then rerun the tests."
            )

        # Check if we need to rebuild (comprehensive timestamp check)
        need_rebuild = True
        if dist_dir.exists() and any(dist_dir.iterdir()):
            # Check if source files are newer than build
            # Include all relevant file types that could affect the build
            src_files = (
                list(frontend_dir.glob("src/**/*.js"))
                + list(frontend_dir.glob("src/**/*.jsx"))
                + list(frontend_dir.glob("src/**/*.ts"))
                + list(frontend_dir.glob("src/**/*.tsx"))
                + list(frontend_dir.glob("src/**/*.css"))
                + list(frontend_dir.glob("*.json"))  # package.json, tsconfig.json
                + list(frontend_dir.glob("*.config.js"))  # vite.config.js, etc.
                + list(frontend_dir.glob("*.html"))  # HTML entry points
            )
            # Also check the vite_pages.py file since route changes affect the build
            vite_pages_file = (
                Path(__file__).parent.parent.parent.parent
                / "src"
                / "family_assistant"
                / "web"
                / "routers"
                / "vite_pages.py"
            )
            if vite_pages_file.exists():
                src_files.append(vite_pages_file)

            if src_files:
                newest_src = max(f.stat().st_mtime for f in src_files if f.exists())
                oldest_dist = min(f.stat().st_mtime for f in dist_dir.iterdir())
                if oldest_dist > newest_src:
                    print("Frontend assets are up to date, skipping build")
                    need_rebuild = False
                else:
                    print("Source files have been modified, rebuilding assets")
                    print(f"  Newest source: {newest_src}")
                    print(f"  Oldest dist: {oldest_dist}")

        if need_rebuild:
            print("Building frontend assets...")
            # Don't capture output to avoid hanging on large output
            result = subprocess.run(
                ["npm", "run", "build"],
                cwd=str(frontend_dir),
                check=True,
            )

            if result.returncode != 0:
                pytest.fail("Failed to build frontend assets")

            print("✓ Frontend assets built successfully")

        # Verify dist directory exists
        if not dist_dir.exists() or not any(dist_dir.iterdir()):
            pytest.fail(f"No built assets found in {dist_dir}")


# ==================================================================================
# Session-Scoped Fixtures for Read-Only Tests (Performance Optimization)
# ==================================================================================
# These fixtures enable sharing a single Assistant instance across multiple tests
# to reduce setup time from ~9s per test to ~0.01s per test.
# Only use for read-only tests that don't modify persistent state.
# ==================================================================================


async def _create_web_assistant(
    db_engine: AsyncEngine,
    api_socket_and_port: tuple[int, socket.socket],
    mock_llm_client: RuleBasedMockLLMClient,
    scope_label: str = "",
    *,
    conversation_threads_enabled: bool = False,
) -> AsyncGenerator[Assistant]:
    """Helper function to create a web-only Assistant instance.

    Args:
        db_engine: Database engine to use
        api_socket_and_port: Tuple of (port, socket) for the API server
        mock_llm_client: Mock LLM client instance
        scope_label: Label for logging (e.g., "SESSION" or "")
        conversation_threads_enabled: Whether the chat has Home and threads
    """
    api_port, api_socket = api_socket_and_port
    log_prefix = f"{scope_label} " if scope_label else ""
    print(f"\n=== Starting {log_prefix}API server on port {api_port} ===")

    # Create minimal test configuration
    # Generate unique storage paths to avoid conflicts during parallel test execution
    test_id = uuid.uuid4().hex[:8]
    scope_prefix = f"_{scope_label.lower()}" if scope_label else ""
    storage_suffix = f"{scope_prefix}_{test_id}"
    # ast-grep-ignore: no-dict-any - test config has mixed-type fields, no external schema exists
    test_config: dict[str, Any] = {
        "telegram_enabled": False,
        "telegram_token": None,
        "allowed_user_ids": [],
        "developer_chat_id": None,
        "model": "mock-model-for-testing",
        "embedding_model": "mock-deterministic-embedder",
        "embedding_dimensions": 10,
        "database_url": str(db_engine.url),
        "server_url": f"http://localhost:{api_port}",
        "server_port": api_port,
        "document_storage_path": f"/tmp/test_docs{storage_suffix}",
        "chat_attachment_storage_path": f"/tmp/test_attachments{storage_suffix}",
        "dev_mode": False,
        "oidc": {
            "client_id": "",
            "client_secret": "",
            "discovery_url": "",
        },
        "default_service_profile_id": "default_assistant",
        "service_profiles": [
            {
                "id": "default_assistant",
                "user_selectable": True,
                "description": "Test profile for web UI",
                "processing_config": {
                    "prompts": {"system_prompt": "You are a helpful test assistant."},
                    "calendar_config": cast("CalendarConfig", {}),
                    "timezone": "UTC",
                    "history_compact_at_tokens": 100_000,
                    "history_max_age_hours": 1,
                    "llm_model": "mock-model-for-testing",
                    "delegation_security_level": "none",
                },
                "tools_config": {
                    "confirmation_timeout_seconds": 10.0,
                    "mcp_initialization_timeout_seconds": 5,
                },
                "tools_policy": {
                    "default_decision": "deny",
                    "rules": [
                        {
                            "match": {
                                "names": [
                                    "add_or_update_note",
                                    "search_documents",
                                    "list_notes",
                                    "delete_calendar_event",
                                    "attach_to_response",
                                ]
                            },
                            "decision": "allow",
                            "priority": 10,
                        },
                        {
                            "match": {
                                "names": [
                                    "add_or_update_note",
                                    "delete_calendar_event",
                                ]
                            },
                            "decision": "confirm",
                            "priority": 20,
                        },
                    ],
                },
                "chat_id_to_name_map": {},
                "slash_commands": [],
            },
            {
                "id": "test_browser",
                "user_selectable": True,
                "description": "Test browser profile for web UI",
                "processing_config": {
                    "prompts": {"system_prompt": "You are a test browser assistant."},
                    "calendar_config": cast("CalendarConfig", {}),
                    "timezone": "UTC",
                    "history_compact_at_tokens": 100_000,
                    "history_max_age_hours": 1,
                    "llm_model": "mock-browser-model-for-testing",
                    "delegation_security_level": "none",
                },
                "tools_config": {
                    "confirmation_timeout_seconds": 10.0,
                    "mcp_initialization_timeout_seconds": 5,
                },
                "tools_policy": {
                    "default_decision": "deny",
                    "rules": [
                        {
                            "match": {"names": ["search_documents"]},
                            "decision": "allow",
                            "priority": 10,
                        }
                    ],
                },
                "chat_id_to_name_map": {},
                "slash_commands": ["/browse"],
            },
            {
                "id": "test_research",
                "user_selectable": True,
                "description": "Test research profile for web UI",
                "processing_config": {
                    "prompts": {"system_prompt": "You are a test research assistant."},
                    "calendar_config": cast("CalendarConfig", {}),
                    "timezone": "UTC",
                    "history_compact_at_tokens": 100_000,
                    "history_max_age_hours": 1,
                    "llm_model": "mock-research-model-for-testing",
                    "delegation_security_level": "none",
                    # Receives household context, so Home turns may be
                    # continued or moved into its threads; test_browser
                    # receives none and stays the incompatible destination.
                    "include_aggregated_context": True,
                },
                "tools_config": {
                    "confirmation_timeout_seconds": 10.0,
                    "mcp_initialization_timeout_seconds": 5,
                },
                "tools_policy": {
                    "default_decision": "deny",
                    "rules": [],
                },
                "chat_id_to_name_map": {},
                "slash_commands": ["/research"],
            },
        ],
        "mcp_config": {"mcpServers": {}},
        "indexing_pipeline_config": {"processors": []},
        "event_system": {"enabled": False},
        "conversation_threads": {"enabled": conversation_threads_enabled},
    }

    # Create Assistant instance
    assistant = Assistant(
        config=AppConfig.model_validate(test_config),
        llm_client_overrides={
            "default_assistant": mock_llm_client,
            "test_browser": mock_llm_client,
            "test_research": mock_llm_client,
        },
        database_engine=db_engine,
        server_socket=api_socket,
    )

    # Set up dependencies
    print(f"Setting up {log_prefix}dependencies...")
    await assistant.setup_dependencies()
    print(f"{log_prefix}dependencies set up")

    # Configure debug mode on the assistant's FastAPI instance (after setup)
    if assistant.fastapi_app:
        assistant.fastapi_app.debug = True  # FastAPI's built-in debug mode
        assistant.fastapi_app.state.debug_mode = (
            True  # Custom attribute used by chat_api.py
        )

    # Set SERVER_URL env var
    os.environ["SERVER_URL"] = f"http://localhost:{api_port}"

    # Start services
    print(f"Starting {log_prefix}API services on port {api_port}...")
    start_task = asyncio.create_task(assistant.start_services())

    # Wait for server to be ready (wait_for_server polls the health endpoint)
    print(f"Waiting for {log_prefix}server...")

    try:
        await wait_for_server(f"http://localhost:{api_port}", timeout=120)
        print(f"\n=== {log_prefix}API server ready on port {api_port} ===")
    except Exception as e:
        print(f"\n=== Failed to start {log_prefix}API server: {e} ===")
        start_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await start_task
        raise

    yield assistant

    # Cleanup
    shutdown_label = f"{log_prefix}TEST_END" if scope_label else "TEST"
    print(f"\n=== Shutting down {log_prefix}API server ===")
    assistant.initiate_shutdown(shutdown_label)

    # Wait for start_task to complete first (it will stop the web server)
    try:
        await asyncio.wait_for(start_task, timeout=10.0)
        print(f"{log_prefix}start_task completed successfully")
    except TimeoutError:
        print(f"Timeout waiting for {log_prefix}start_task, cancelling...")
        start_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await start_task

    # Now clean up any remaining background tasks (task worker, event processor, etc.)
    # This must be done AFTER start_task completes to avoid cancelling it
    print(f"Calling stop_services for final {log_prefix}cleanup...")
    await assistant.stop_services()


@pytest_asyncio.fixture(scope="session")
async def session_db_engine() -> AsyncGenerator[AsyncEngine]:
    """
    Creates a session-scoped SQLite database engine for read-only tests.

    Purpose:
        Performance optimization for web UI tests. Sharing a database across
        tests reduces setup time significantly.

    Implementation:
        - Uses a file-based SQLite database (`*_playwright_session_*.db`).
        - Supports `pytest-xdist` by creating one database file per worker.
        - Initialized with the full schema during setup.

    Constraint:
        Only suitable for read-only tests as state persists across tests in the
        same session.
    """
    # Get worker ID from environment (for pytest-xdist)
    worker_id = os.environ.get("PYTEST_XDIST_WORKER", "master")

    # Use file-based database for pytest-xdist compatibility
    # Each worker gets its own database file
    with tempfile.NamedTemporaryFile(
        suffix=f"_playwright_session_{worker_id}.db", delete=False
    ) as db_file:
        db_path = db_file.name

    engine = create_engine_with_sqlite_optimizations(
        f"sqlite+aiosqlite:///{db_path}", instrument=True
    )

    # Initialize schema
    await init_db(engine)

    yield engine

    await check_db_engine_invariants(engine, "session_db_engine")
    await engine.dispose()

    # Clean up database file
    with contextlib.suppress(OSError):
        os.unlink(db_path)


@pytest.fixture(scope="session")
def session_api_socket_and_port() -> Generator[tuple[int, socket.socket]]:
    """Create a session-scoped socket and port for the API server."""
    api_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    api_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    api_socket.bind(("", 0))  # Bind to any available port
    api_socket.listen(1)
    api_port = api_socket.getsockname()[1]

    print(f"\n=== Session API socket bound to port {api_port} ===")

    yield (api_port, api_socket)

    api_socket.close()


@pytest.fixture(scope="session")
def session_mock_llm_client() -> RuleBasedMockLLMClient:
    """Create a session-scoped mock LLM client for read-only tests."""
    return RuleBasedMockLLMClient(
        rules=[],
        default_response=MockLLMOutput(
            content="Test response from session-scoped mock LLM"
        ),
    )


@pytest_asyncio.fixture(scope="session")
async def web_readonly_assistant(
    session_db_engine: AsyncEngine,
    session_api_socket_and_port: tuple[int, socket.socket],
    build_frontend_assets: None,  # Ensure assets are built
    session_mock_llm_client: RuleBasedMockLLMClient,
) -> AsyncGenerator[Assistant]:
    """Session-scoped Assistant for read-only tests.

    This fixture creates a single Assistant instance shared across all read-only tests.
    The shared instance includes a shared database, which means:
    - Tests can view data created by previous tests
    - Tests MUST NOT assume empty database state
    - Tests MUST filter results by unique IDs (e.g., UUIDs)
    - Tests MUST NOT make strict count assertions (use >= not ==)

    Use this fixture for tests that only:
    - Navigate pages
    - View UI elements
    - Check element visibility/styling
    - Perform read-only operations

    For tests that create/modify data, use web_test_fixture (function-scoped) instead.
    """
    async for assistant in _create_web_assistant(
        session_db_engine,
        session_api_socket_and_port,
        session_mock_llm_client,
        scope_label="SESSION",
    ):
        yield assistant


@pytest.fixture(scope="function")
def mock_llm_client() -> RuleBasedMockLLMClient:
    """Create a mock LLM client that tests can configure."""
    return RuleBasedMockLLMClient(
        rules=[],
        default_response=MockLLMOutput(content="Test response from mock LLM"),
    )


@pytest.fixture(scope="function")
def web_conversation_threads_enabled() -> bool:
    """Whether ``web_only_assistant`` (and so ``web_test_fixture``) has Home and threads.

    Off by default; a test module that exercises threads overrides this fixture
    to return True.
    """
    return False


@pytest_asyncio.fixture(scope="function")
async def web_only_assistant(
    db_engine: AsyncEngine,
    api_socket_and_port: tuple[int, socket.socket],
    build_frontend_assets: None,  # Ensure assets are built
    mock_llm_client: RuleBasedMockLLMClient,
    web_conversation_threads_enabled: bool,
) -> AsyncGenerator[Assistant]:
    """Start Assistant in web-only mode for testing."""
    async for assistant in _create_web_assistant(
        db_engine,
        api_socket_and_port,
        mock_llm_client,
        conversation_threads_enabled=web_conversation_threads_enabled,
    ):
        yield assistant


@pytest.fixture
def take_screenshot(
    request: pytest.FixtureRequest,
) -> Callable[[Page, str, str], Awaitable[None]]:
    """Fixture that provides a function to take screenshots.

    Captures screenshots in both desktop and mobile viewports for documentation.
    The viewport is restored to its original size after taking the screenshot.

    Usage:
        async def test_something(page, take_screenshot):
            await page.goto("/page")
            await take_screenshot(page, "my-screenshot", "desktop")
            # Or for both viewports:
            for viewport in ["desktop", "mobile"]:
                await take_screenshot(page, "my-screenshot", viewport)
    """

    async def _take(page: Page, name: str, viewport: str = "desktop") -> None:
        if not request.config.getoption("--take-screenshots", default=False):
            return

        # Store original viewport size to restore later
        original_viewport = page.viewport_size

        # Set viewport size
        if viewport == "mobile":
            await page.set_viewport_size({"width": 393, "height": 852})  # iPhone 15 Pro
        else:  # desktop
            await page.set_viewport_size({"width": 1920, "height": 1080})

        # Use pytest's rootpath instead of brittle relative path calculation
        screenshots_dir = request.config.rootpath / "screenshots" / viewport
        screenshots_dir.mkdir(parents=True, exist_ok=True)

        # Ensure filename is safe and has .png extension
        safe_name = "".join([c if c.isalnum() or c in "-_" else "_" for c in name])
        if not safe_name.endswith(".png"):
            safe_name += ".png"

        filepath = screenshots_dir / safe_name
        await page.screenshot(path=str(filepath), full_page=True)
        # Use print to ensure it shows up in pytest output with -s
        print(f"\n[Screenshot] Saved {viewport} screenshot to {filepath}")

        # Restore original viewport size
        if original_viewport:
            await page.set_viewport_size(original_viewport)

    return _take


@pytest_asyncio.fixture(scope="function")
async def web_test_fixture(
    page: Page,
    web_only_assistant: Assistant,
    api_socket_and_port: tuple[int, socket.socket],
    build_frontend_assets: None,  # Ensure frontend is built before tests
) -> AsyncGenerator[WebTestFixture]:
    """Combined fixture providing all web test dependencies."""

    # Set up console message logging for debugging
    def log_console(msg: Any) -> None:  # noqa: ANN401  # playwright console message
        with open("/tmp/browser_console.log", "a", encoding="utf-8") as f:
            f.write(f"{msg.type}: {msg.text}\n")
        # Also log location for errors
        if msg.type == "error":
            with open("/tmp/browser_console.log", "a", encoding="utf-8") as f:
                f.write(f"  Location: {msg.location}\n")

    page.on("console", log_console)

    # Set up request/response logging for debugging
    # Always log API requests to help debug
    def log_request(req: Any) -> None:  # noqa: ANN401  # playwright request object
        print(f"[Request] {req.method} {req.url}")

    def log_response(res: Any) -> None:  # noqa: ANN401  # playwright response object
        print(f"[Response] {res.status} {res.url}")

    page.on("request", log_request)
    page.on("response", log_response)

    api_port, _ = api_socket_and_port
    base_url = f"http://localhost:{api_port}"

    # Navigate to base URL for test readiness
    await page.goto(base_url)

    # Wait for React to finish mounting - this is the key indicator the app is ready
    # Note: We cannot wait for "networkidle" because SSE keeps connections open
    await page.wait_for_selector('[data-app-ready="true"]', timeout=10000)
    print("React router mounted and ready")

    fixture = WebTestFixture(
        assistant=web_only_assistant,
        page=page,
        base_url=base_url,  # Direct to API server (serves built assets)
    )

    yield fixture

    # Teardown: Close the page to terminate any active SSE streams
    print("Closing page to terminate streaming connections...")
    try:
        await page.close()
    except Exception as e:
        print(f"Warning: Error closing page: {e}")

    # Brief delay to ensure all connections are fully closed and cleanup completes
    print("Waiting for connection cleanup...")
    # ast-grep-ignore: no-asyncio-sleep-in-tests - Small teardown delay to let SSE cleanup finish
    await asyncio.sleep(0.1)


@pytest_asyncio.fixture(scope="function")
async def web_test_fixture_readonly(
    page: Page,
    web_readonly_assistant: Assistant,
    session_api_socket_and_port: tuple[int, socket.socket],
    build_frontend_assets: None,  # Ensure frontend is built before tests
) -> AsyncGenerator[WebTestFixture]:
    """Combined fixture providing web test dependencies with session-scoped Assistant.

    This fixture uses a session-scoped Assistant instance for better performance.
    Use for read-only tests that don't modify persistent state.

    For tests that create/modify data, use web_test_fixture instead.
    """

    # Set up console message logging for debugging
    def log_console(msg: Any) -> None:  # noqa: ANN401  # playwright console message
        with open("/tmp/browser_console.log", "a", encoding="utf-8") as f:
            f.write(f"{msg.type}: {msg.text}\n")
        # Also log location for errors
        if msg.type == "error":
            with open("/tmp/browser_console.log", "a", encoding="utf-8") as f:
                f.write(f"  Location: {msg.location}\n")

    page.on("console", log_console)

    # Set up request/response logging for debugging
    def log_request(req: Any) -> None:  # noqa: ANN401  # playwright request object
        print(f"[Request] {req.method} {req.url}")

    def log_response(res: Any) -> None:  # noqa: ANN401  # playwright response object
        print(f"[Response] {res.status} {res.url}")

    page.on("request", log_request)
    page.on("response", log_response)

    api_port, _ = session_api_socket_and_port
    base_url = f"http://localhost:{api_port}"

    # Navigate to base URL for test readiness
    await page.goto(base_url)

    # Wait for React to finish mounting - this is the key indicator the app is ready
    # Note: We cannot wait for "networkidle" because SSE keeps connections open
    await page.wait_for_selector('[data-app-ready="true"]', timeout=10000)
    print("React router mounted and ready")

    fixture = WebTestFixture(
        assistant=web_readonly_assistant,
        page=page,
        base_url=base_url,
    )

    yield fixture

    # Teardown: Close the page to terminate any active SSE streams
    print("Closing page to terminate streaming connections...")
    try:
        await page.close()
    except Exception as e:
        print(f"Warning: Error closing page: {e}")

    # Brief delay to ensure all connections are fully closed
    print("Waiting for connection cleanup...")
    # ast-grep-ignore: no-asyncio-sleep-in-tests - Small teardown delay to let SSE cleanup finish
    await asyncio.sleep(0.1)


@pytest_asyncio.fixture(scope="function")
async def authenticated_page(web_test_fixture: WebTestFixture) -> Page:
    """Page with simulated authentication if needed.

    Currently returns the same page since auth is disabled in tests.
    This fixture provides a consistent interface for future auth testing.
    """
    # In the future, this could:
    # - Set auth cookies/tokens
    # - Navigate through login flow
    # - Set up mock auth state
    return web_test_fixture.page


class TestDataFactory:
    """Factory for creating test data consistently."""

    def __init__(self, db_context: Database) -> None:
        self.db_context = db_context
        self._note_counter = 0
        self._document_counter = 0

    async def create_note(
        self,
        content: str | None = None,
        tags: list[str] | None = None,
        # ast-grep-ignore: no-dict-any - mock note metadata has dynamic user-defined fields
        metadata: dict[str, Any] | None = None,
        # ast-grep-ignore: no-dict-any - note return value has mixed-type fields
    ) -> dict[str, Any]:
        """Create a test note."""
        self._note_counter += 1
        if content is None:
            content = f"Test note {self._note_counter}"

        # Implementation would use the db_context to create note
        # This is a placeholder for the pattern
        return {
            "id": f"test_note_{self._note_counter}",
            "content": content,
            "tags": tags or [],
            "metadata": metadata or {},
        }

    async def create_document(
        self,
        title: str | None = None,
        content: str | None = None,
        file_type: str = "text/plain",
        # ast-grep-ignore: no-dict-any - document return value has mixed-type fields
    ) -> dict[str, Any]:
        """Create a test document."""
        self._document_counter += 1
        if title is None:
            title = f"Test Document {self._document_counter}"

        return {
            "id": f"test_doc_{self._document_counter}",
            "title": title,
            "content": content or f"Content for {title}",
            "file_type": file_type,
        }


@pytest.fixture
def test_data_factory(db_engine: AsyncEngine) -> TestDataFactory:
    """Factory for creating test data."""
    # In real implementation, would create a Database
    # For now, return a factory that creates mock data
    return TestDataFactory(None)  # type: ignore[arg-type]


class ConsoleErrorCollector:
    """Collector for browser console errors during tests."""

    def __init__(self, page: Page) -> None:
        self.page = page
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self._setup_listeners()

    def _setup_listeners(self) -> None:
        """Set up console message listeners."""

        def handle_console_message(msg: Any) -> None:  # noqa: ANN401  # playwright console message
            # The optional session→JWT bridge endpoint does not exist on
            # deployments without JWT auth configured; the frontend handles
            # the 404 gracefully and the browser's resource-load log line for
            # it is not a page defect.
            location_url = str(msg.location.get("url", ""))
            if (
                "/api/auth/browser-token" in (location_url + msg.text)
                and "404" in msg.text
            ):
                return
            if msg.type == "error":
                self.errors.append(
                    f"{msg.location.get('url', 'unknown')}:{msg.location.get('lineNumber', '?')} - {msg.text}"
                )
            elif msg.type == "warning":
                self.warnings.append(msg.text)

        self.page.on("console", handle_console_message)

    def assert_no_errors(self) -> None:
        """Assert that no console errors were collected."""
        assert len(self.errors) == 0, (
            f"Found {len(self.errors)} console errors:\n" + "\n".join(self.errors)
        )

    def assert_no_warnings(self) -> None:
        """Assert that no console warnings were collected."""
        assert len(self.warnings) == 0, (
            f"Found {len(self.warnings)} console warnings:\n" + "\n".join(self.warnings)
        )

    def clear(self) -> None:
        """Clear collected errors and warnings."""
        self.errors.clear()
        self.warnings.clear()


@pytest.fixture
def console_error_checker(web_test_fixture: WebTestFixture) -> ConsoleErrorCollector:
    """Fixture that collects and checks console errors."""
    return ConsoleErrorCollector(web_test_fixture.page)


@pytest_asyncio.fixture
async def web_test_with_console_check(
    web_test_fixture: WebTestFixture,
    console_error_checker: ConsoleErrorCollector,
) -> AsyncGenerator[WebTestFixture]:
    """Web test fixture with automatic console error checking after page cleanup.

    This fixture ensures proper sequencing:
    1. Test runs with web_test_fixture
    2. Page is closed (SSE connections terminated cleanly)
    3. Console errors are checked

    Use this for tests that should fail on any console errors.
    """
    yield web_test_fixture

    # Teardown runs after test completes
    # Close page to cleanly terminate SSE connections before checking console errors
    print("Closing page to terminate SSE connections...")
    try:
        await web_test_fixture.page.close()
    except Exception as e:
        print(f"Warning: Error closing page during console check teardown: {e}")

    # Now check for console errors - SSE connections are cleanly closed
    console_error_checker.assert_no_errors()


@pytest_asyncio.fixture
async def web_test_readonly_with_console_check(
    web_test_fixture_readonly: WebTestFixture,
) -> AsyncGenerator[WebTestFixture]:
    """Readonly web test fixture with automatic console error checking after page cleanup.

    This fixture ensures proper sequencing:
    1. Test runs with web_test_fixture_readonly
    2. Page is closed (SSE connections terminated cleanly)
    3. Console errors are checked

    Use this for read-only tests that should fail on any console errors.
    """
    error_checker = ConsoleErrorCollector(web_test_fixture_readonly.page)

    yield web_test_fixture_readonly

    # Teardown runs after test completes
    # Close page to cleanly terminate SSE connections before checking console errors
    print("Closing page to terminate SSE connections...")
    try:
        await web_test_fixture_readonly.page.close()
    except Exception as e:
        print(f"Warning: Error closing page during console check teardown: {e}")

    # Now check for console errors - SSE connections are cleanly closed
    error_checker.assert_no_errors()


@pytest.fixture(scope="session")
def connect_options() -> dict[str, str] | None:
    """Configure Playwright browser connection options.

    Supports connecting to remote browser instances via the PLAYWRIGHT_WS_ENDPOINT
    environment variable. This is useful for containerized environments or CI/CD
    systems where browsers run in separate containers.

    Example:
        export PLAYWRIGHT_WS_ENDPOINT="ws://localhost:1234"
        pytest tests/functional/web/
    """
    ws_endpoint = os.getenv("PLAYWRIGHT_WS_ENDPOINT")
    if ws_endpoint:
        return {
            "ws_endpoint": ws_endpoint,
        }
    return None


# Override the playwright browser fixture to add timeout on close
@pytest_asyncio.fixture(scope="session")
async def browser(
    launch_browser: Any,  # noqa: ANN401  # From playwright's fixtures
) -> AsyncGenerator[Any]:  # playwright browser object
    """Override playwright's browser fixture to add timeout on close.

    This prevents the test suite from hanging when browser.close() gets stuck
    waiting for protocol callbacks during session teardown.

    This is a workaround for an issue with pytest-asyncio session-scoped event loops
    and playwright browser fixtures. See:
    - https://github.com/microsoft/playwright-pytest/issues/167
    - https://github.com/pytest-dev/pytest-asyncio/issues/730
    """
    # Launch the browser using playwright's launch function
    browser = await launch_browser()
    yield browser

    # Close with timeout to prevent hanging
    try:
        await asyncio.wait_for(browser.close(), timeout=10.0)
        print("\n=== Browser closed successfully ===")
    except TimeoutError:
        print("\n=== WARNING: Browser close timed out after 10s, forcing cleanup ===")
    # If timeout occurs, we let pytest-playwright handle any remaining cleanup


# Override the playwright fixture to add timeout on stop
@pytest_asyncio.fixture(scope="session")
async def playwright() -> AsyncGenerator[Any]:
    """Override playwright's main fixture to add timeout on stop.

    This prevents the test suite from hanging when playwright.stop() gets stuck
    during session teardown.

    This is part of the workaround for pytest-asyncio session-scoped event loops.
    """

    # Start playwright using the context manager
    pw_context_manager = async_playwright()
    pw = await pw_context_manager.start()

    yield pw

    # Stop with timeout to prevent hanging
    try:
        await asyncio.wait_for(
            pw_context_manager.__aexit__(None, None, None), timeout=10.0
        )
        print("\n=== Playwright stopped successfully ===")
    except TimeoutError:
        print("\n=== WARNING: Playwright stop timed out after 10s, forcing cleanup ===")


# --- Shared API Test Fixtures ---


@pytest_asyncio.fixture(scope="function")
async def api_db_context(
    db_engine: AsyncEngine,
) -> AsyncGenerator[Database]:
    """
    Provides a high-level `Database` instance for API-level tests.

    Purpose:
        Simplifies database interaction in API tests by providing an already
        entered context, allowing direct access to repository methods (fetch_all,
        execute_with_retry, etc.).

    Scope:
        Function-scoped. Depends on the standard `db_engine` fixture.
    """
    ctx = Database(engine=db_engine)
    yield ctx


@pytest.fixture(scope="function")
def api_mock_processing_service_config() -> ProcessingServiceConfig:
    """Provides a mock ProcessingServiceConfig for API tests."""
    return ProcessingServiceConfig(
        prompts={
            "system_prompt": "You are a test assistant. Server URL: {server_url}."
        },
        timezone=ZoneInfo("UTC"),
        history_compact_at_tokens=100_000,
        history_max_age_hours=24,
        tools_config=ToolsConfig(),
        delegation_security_level=DelegationSecurityLevel.CONFIRM,
        id="chat_api_test_profile",
    )


@pytest.fixture(scope="function")
def api_mock_llm_client() -> RuleBasedMockLLMClient:
    """Provides a RuleBasedMockLLMClient for API tests."""
    return RuleBasedMockLLMClient(rules=[])  # Rules will be set per-test


@pytest_asyncio.fixture(scope="function")
async def api_test_tools_provider(
    api_mock_processing_service_config: ProcessingServiceConfig,
) -> ToolsProvider:
    """
    Provides a policy-enforced ToolsProvider stack for testing.
    configured for testing.
    """
    local_provider = LocalToolsProvider(
        registrations=local_tool_registrations,
        embedding_generator=None,  # Not needed for add_note
    )

    composite_provider = CompositeToolsProvider(providers=[local_provider])
    await composite_provider.get_tool_definitions()  # Initialize

    policy_provider = PolicyEnforcingToolsProvider(
        wrapped_provider=composite_provider,
        policy_engine=PolicyEngine.from_policy_config(
            ToolPolicyConfig(default_decision=ToolPolicyDecision.ALLOW)
        ),
        confirmation_timeout=api_mock_processing_service_config.tools_config.confirmation_timeout_seconds,
    )
    await policy_provider.get_tool_definitions()
    return policy_provider


@pytest.fixture(scope="function")
def api_test_processing_service(
    api_mock_llm_client: RuleBasedMockLLMClient,
    api_test_tools_provider: ToolsProvider,
    api_mock_processing_service_config: ProcessingServiceConfig,
    db_engine: AsyncEngine,
    attachment_registry_fixture: AttachmentRegistry,
) -> ProcessingService:
    """Creates a ProcessingService instance with mock/test components."""

    def get_entered_db_context_for_provider() -> Database:
        """
        Returns an awaitable that resolves to an entered Database.
        This matches the expected type for NotesContextProvider's get_db_context_func.
        """
        new_ctx = Database(engine=db_engine)
        return new_ctx

    # Create mock context providers
    notes_provider = NotesContextProvider(
        get_db_context_func=get_entered_db_context_for_provider,
        prompts=api_mock_processing_service_config.prompts,
        # ast-grep-ignore: no-unrestricted-note-read-policy - web API fixture stands in for the default assistant, which is unconfined
        read_policy=NoteReadPolicy.UNRESTRICTED,
    )
    known_users_provider = KnownUsersContextProvider(
        chat_id_to_name_map={}, prompts=api_mock_processing_service_config.prompts
    )
    context_providers = [notes_provider, known_users_provider]

    return ProcessingService(
        llm_client=api_mock_llm_client,
        tools_provider=api_test_tools_provider,
        service_config=api_mock_processing_service_config,
        context_providers=context_providers,
        server_url="http://testserver",
        app_config=AppConfig(),  # Minimal app_config for this test
        attachment_registry=attachment_registry_fixture,
        credential_resolvers=None,
        api_backend=None,
    )


@pytest.fixture(scope="function")
def attachment_registry_fixture(db_engine: AsyncEngine) -> AttachmentRegistry:
    """Create a real AttachmentRegistry for functional tests."""
    attachment_temp_dir = tempfile.mkdtemp()
    return AttachmentRegistry(
        storage_path=attachment_temp_dir, db_engine=db_engine, config=None
    )


@pytest_asyncio.fixture(scope="function")
async def actual_app() -> AsyncGenerator[FastAPI]:
    """The production app's routes and middleware, with no services behind it.

    `Assistant` builds its app from the same factory. Tests that need the
    running services (task worker, real server socket) use `web_only_assistant`.
    """
    app = create_app()
    mcp_adapter: MCPAdapter = app.state.mcp_adapter
    serving = asyncio.Event()
    stop = asyncio.Event()

    async def serve_mcp_endpoint() -> None:
        # The app's lifespan does this in production. The MCP routes are bound
        # to this adapter and answer 503 until its session manager runs, and
        # the context has to be entered and left by one task.
        async with mcp_adapter.run():
            serving.set()
            await stop.wait()

    server = asyncio.create_task(serve_mcp_endpoint())
    waiter = asyncio.create_task(serving.wait())
    await asyncio.wait({server, waiter}, return_when=asyncio.FIRST_COMPLETED)
    if server.done():
        waiter.cancel()
        server.result()

    yield app

    stop.set()
    await server


@pytest_asyncio.fixture(scope="function")
async def app_fixture(
    db_engine: AsyncEngine,
    attachment_registry_fixture: AttachmentRegistry,
    api_test_processing_service: ProcessingService,
    api_test_tools_provider: ToolsProvider,
    api_mock_llm_client: LLMInterface,
    actual_app: FastAPI,
) -> FastAPI:
    """
    Creates a FastAPI application instance for testing, with dependency-injected
    AttachmentRegistry.
    """
    # Make a copy of the actual app to avoid modifying it globally
    app = FastAPI(
        title=actual_app.title,
        docs_url=actual_app.docs_url,
        redoc_url=actual_app.redoc_url,
        middleware=actual_app.user_middleware,  # Use actual middleware
    )
    app.include_router(actual_app.router)  # Include actual routers

    # Override dependencies in app.state
    app.state.processing_service = api_test_processing_service
    app.state.tools_provider = (
        api_test_tools_provider  # For /api/tools/execute if needed
    )
    app.state.database_engine = db_engine  # For get_db dependency
    app.state.jwt_token_service = JWTTokenService.from_environment()
    app.state.auth_service = AuthService(db_engine, app.state.jwt_token_service)
    app.state.error_intake_rate_limiter = ErrorIntakeRateLimiter()
    app.state.error_intake_address_admission_limiter = ErrorIntakeRateLimiter(
        ERROR_INTAKE_ADDRESS_ADMISSION_RATE_LIMIT
    )
    app.state.config = AppConfig(
        database_url=str(db_engine.url),
    )
    app.state.llm_client = api_mock_llm_client  # For other parts that might use it
    app.state.debug_mode = False  # Explicitly set for tests

    # Use the dependency-injected attachment registry
    app.state.attachment_registry = attachment_registry_fixture

    # Wire a real ConversationStreamHub exactly as production does (see
    # app_creator.create_app / lifespan): the hub holds in-flight turn state and
    # producer task references, and WebChatInterface publishes a `message` event
    # to it after a save so open follow-streams reload. Without this the
    # interface→hub publish path goes untested.
    app.state.conversation_stream_hub = ConversationStreamHub()

    # Initialize WebChatInterface for web API tests
    app.state.web_chat_interface = WebChatInterface(
        db_engine,
        stream_hub=app.state.conversation_stream_hub,
    )

    return app


@pytest_asyncio.fixture(scope="function")
async def api_test_client(app_fixture: FastAPI) -> AsyncGenerator[AsyncClient]:
    """Provides an HTTPX AsyncClient for the test FastAPI app."""
    transport = ASGITransport(app=app_fixture)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client


async def run_chat_turn_stream(
    client: AsyncClient,
    payload: dict,
) -> httpx.Response:
    """Run a chat turn through the resumable-streaming API and return the SSE
    response.

    Bridges the old single-call ``POST /v1/chat/send_message_stream`` test
    pattern onto the new two-step flow:

    1. ``POST /v1/chat/turns`` (kicks off the turn; client supplies turn_id)
    2. ``GET /v1/chat/conversations/{id}/stream?from_seq=0`` (collects events)

    The returned object is the GET stream's ``httpx.Response`` so callers can
    keep inspecting ``.status_code``, ``.content``/``.text`` and parse the SSE
    body exactly as before. The stream uses ``follow=false`` so it terminates
    once the turn completes. If the POST itself errors (e.g. attachment
    validation), that error response is returned instead.
    """
    body = dict(payload)
    body.setdefault("turn_id", str(uuid.uuid4()))
    post = await client.post("/api/v1/chat/turns", json=body)
    if post.status_code != 200:
        return post
    conversation_id = post.json()["conversation_id"]
    return await client.get(
        f"/api/v1/chat/conversations/{conversation_id}/stream",
        params={"from_seq": 0},
    )
