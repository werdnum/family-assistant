import asyncio
import contextlib
import hashlib
import json
import logging
import os
import pathlib
import shutil
import socket
import subprocess
import sys  # Import sys module
import tempfile
import time
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from contextlib import nullcontext
from typing import TYPE_CHECKING, Any, Protocol
from zoneinfo import ZoneInfo

from caldav.davclient import DAVClient

from family_assistant.caldav_sync import sync_result

if TYPE_CHECKING:
    from fastapi import FastAPI

import pytest
import pytest_asyncio  # Import the correct decorator
import vcr
from caldav.collection import Calendar
from google.genai import _replay_api_client as replay_api_client  # noqa: PLC2701 - the SDK exposes no hook for replay matching

# Try to import pgserver, but it's optional if TEST_DATABASE_URL is provided
try:
    import pgserver  # pyright: ignore[reportMissingImports]
except ImportError:
    try:
        import pixeltable_pgserver as pgserver  # type: ignore[no-redef]
    except ImportError:
        pgserver = None  # type: ignore[assignment]
from caldav.lib import error as caldav_error  # Import the error module
from passlib.hash import bcrypt
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

import family_assistant.storage.tasks as tasks_module

# Import for task_worker_manager fixture
from family_assistant.config_models import AppConfig
from family_assistant.embeddings import MockEmbeddingGenerator
from family_assistant.interfaces import ChatInterface
from family_assistant.processing import ProcessingService  # Import ProcessingService
from family_assistant.processing.message_time import strip_sent_at_label
from family_assistant.services.attachment_registry import AttachmentRegistry
from family_assistant.services.delegation_delivery import DELEGATION_DELIVERY_TASK_TYPE

# Import the metadata and the original engine object from your storage base
from family_assistant.storage import init_db  # Import init_db
from family_assistant.storage.base import create_engine_with_sqlite_optimizations
from family_assistant.storage.database import Database, dispose_engine
from family_assistant.storage.instrumentation import get_instrumentation

# Explicitly import the module defining the tasks table to ensure metadata registration
# Import vector storage init and context
from family_assistant.storage.vector import init_vector_db  # Corrected import path
from family_assistant.task_worker import (
    SCHEDULE_AUTOMATION_ADVANCE_TASK_TYPE,
    TaskWorker,
)
from family_assistant.utils.clock import MockClock
from family_assistant.web.app_creator import app as fastapi_app
from tests.helpers import find_free_port, wait_for_condition
from tests.integration.llm.vcr_helpers import llm_request_matcher
from tests.mocks.telegram_test_server import TelegramTestServer

# Configure logging for tests (optional, but can be helpful)
logging.basicConfig(level=logging.INFO)

# Disable SQLAlchemy error handler for tests to avoid connection issues
# when the database is disposed
os.environ["FAMILY_ASSISTANT_DISABLE_DB_ERROR_LOGGING"] = "1"

# Shipped configuration launches console scripts such as `mcp-server-time` by
# name. An activated venv puts them on PATH; `.venv/bin/pytest` run directly
# does not, so do what activation would.
_interpreter_bin = str(pathlib.Path(sys.executable).parent)
if _interpreter_bin not in os.environ.get("PATH", "").split(os.pathsep):
    os.environ["PATH"] = os.pathsep.join(
        filter(None, [_interpreter_bin, os.environ.get("PATH")])
    )

logger = logging.getLogger(__name__)


@pytest.fixture(scope="function")
def app(db_engine: AsyncEngine) -> Generator[Any]:
    """Provide the FastAPI app instance for testing."""
    fastapi_app.state.database_engine = db_engine
    yield fastapi_app


@pytest.fixture
def attachment_registry_fixture(
    app: "FastAPI", db_engine: AsyncEngine
) -> AttachmentRegistry:
    """Provide attachment registry for tests that need it."""
    if (
        not hasattr(app.state, "attachment_registry")
        or app.state.attachment_registry is None
    ):
        storage_path = tempfile.mkdtemp()
        registry = AttachmentRegistry(
            storage_path=storage_path,
            db_engine=db_engine,
            config=None,
        )
        app.state.attachment_registry = registry
    return app.state.attachment_registry


def pytest_addoption(parser: pytest.Parser) -> None:
    """Add custom command line options for pytest."""
    parser.addoption(
        "--adaptive-nodeids-file",
        help="Write selected nodeids and browser markers for the adaptive runner",
    )
    parser.addoption(
        "--postgres",
        action="store_true",
        default=False,
        help="Run tests with PostgreSQL instead of SQLite (deprecated, use --db)",
    )
    parser.addoption(
        "--db",
        action="store",
        default="all",
        choices=("sqlite", "postgres", "all"),
        help="Database backend to test against: sqlite, postgres, or all (default)",
    )
    parser.addoption(
        "--take-screenshots",
        action="store_true",
        default=False,
        help="Capture screenshots during Playwright tests for documentation",
    )


# Fixtures that hand a test a database. `db_engine` and `alembic_engine` are
# parametrized by --db; the rest are bound to one backend. A test using none of
# them runs identically whatever --db says, so CI runs it once in a job of its
# own rather than once per backend. A new fixture that provides a database
# belongs here: until it is listed, its tests are left out of the backend jobs.
DATABASE_FIXTURES = frozenset({
    "db_engine",
    "alembic_engine",
    "pg_vector_db_engine",
    "postgres_container",
    "postgres_schema_template",
    "session_db_engine",
})


def _selected_db_backends(config: pytest.Config) -> list[str]:
    """The backends chosen by --db, honouring the deprecated --postgres flag."""
    db_option = config.getoption("--db")
    if config.getoption("--postgres") and db_option == "all":
        db_option = "postgres"
    return [
        backend for backend in ("sqlite", "postgres") if db_option in {backend, "all"}
    ]


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    """
    Dynamically parameterizes fixtures based on the --db option.

    This hook is called by pytest for each test function. It checks if the test
    is requesting the `db_engine` fixture. If so, it parameterizes it with the
    database backends selected via the `--db` command-line flag.
    """
    # Skip database parameterization for tests marked with no_db
    if metafunc.definition.get_closest_marker("no_db"):
        return

    # Check if db_engine is needed - either directly or through autouse fixture
    # Since db_engine (autouse) depends on db_engine, we need to parameterize
    # db_engine for ALL tests now
    if "db_engine" in metafunc.fixturenames:
        db_backends = _selected_db_backends(metafunc.config)

        # Check if the test is requesting pg_vector_db_engine
        # These tests should only run with postgres
        if "pg_vector_db_engine" in metafunc.fixturenames:
            # Only add postgres parameter for these tests
            if "postgres" in db_backends:
                metafunc.parametrize("db_engine", ["postgres"], indirect=True)
            else:
                # Skip this test if postgres is not in the selected backends
                metafunc.parametrize("db_engine", [], indirect=True)
        elif metafunc.definition.get_closest_marker("postgres"):
            # Postgres-only tests
            if "postgres" in db_backends:
                metafunc.parametrize("db_engine", ["postgres"], indirect=True)
            else:
                # Skip this test if postgres is not in the selected backends
                metafunc.parametrize("db_engine", [], indirect=True)
        else:
            # Regular tests get all selected backends
            metafunc.parametrize("db_engine", db_backends, indirect=True)

    # `alembic_engine` is an empty database for migration tests, one per
    # selected backend. The PostgreSQL parameter carries the `postgres` marker so
    # `-m 'not postgres'` deselects it.
    if "alembic_engine" in metafunc.fixturenames:
        metafunc.parametrize(
            "alembic_engine",
            [
                pytest.param(
                    backend,
                    marks=[pytest.mark.postgres] if backend == "postgres" else [],
                    id=backend,
                )
                for backend in _selected_db_backends(metafunc.config)
            ],
            indirect=True,
        )


def pytest_collection_finish(session: pytest.Session) -> None:
    """Export the final selection without parsing pytest terminal output."""
    output_file = session.config.getoption("--adaptive-nodeids-file")
    if output_file:
        pathlib.Path(output_file).write_text(
            json.dumps({
                "nodeids": [item.nodeid for item in session.items],
                "playwright_nodeids": [
                    item.nodeid
                    for item in session.items
                    if item.get_closest_marker("playwright") is not None
                ],
            }),
            encoding="utf-8",
        )


# tryfirst: the marker has to be on the items before pytest applies `-m`.
@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    """
    Modify test items after collection.

    0. Mark tests that use no database as `db_independent`.
    1. Leave SQLite-only tests out of a PostgreSQL-only run.
    2. Mark Playwright tests as flaky on every backend.
    3. Mark a small set of backend tests with load-induced timing flakes for rerun.
    """
    for item in items:
        if DATABASE_FIXTURES.isdisjoint(getattr(item, "fixturenames", ())):
            if item.get_closest_marker("postgres"):
                raise pytest.UsageError(
                    f"{item.nodeid} is marked postgres but uses none of "
                    "DATABASE_FIXTURES in tests/conftest.py; list the fixture "
                    "that gives it a database there."
                )
            item.add_marker(pytest.mark.db_independent)

    # 1. `session_db_engine` is SQLite whatever --db says, so a PostgreSQL-only
    #    run would repeat those tests against the backend the SQLite run covers.
    if _selected_db_backends(config) == ["postgres"]:
        sqlite_only = [
            item
            for item in items
            if "session_db_engine" in getattr(item, "fixturenames", ())
        ]
        if sqlite_only:
            config.hook.pytest_deselected(items=sqlite_only)
            items[:] = [item for item in items if item not in sqlite_only]

    for item in items:
        # 2. Playwright UI tests are prone to load-induced `Locator.wait_for`
        #    timeouts under the parallel CI shards. This was previously limited to
        #    SQLite, but the same timeouts hit the postgres-chromium shard (which
        #    gets no reruns), failing unrelated PRs outright. Rerun on every
        #    backend. See issue #886.
        if item.get_closest_marker("playwright"):
            item.add_marker(pytest.mark.flaky(reruns=3))

        # 3. Backend tests with known load-induced timing flakes (xdist timeouts,
        #    async-delegation wakeups). Rerun rather than fail the whole build.
        if item.nodeid in {
            "tests/functional/telegram/test_telegram_slash_commands.py::test_slash_command_routes_to_specific_profile[sqlite]",
            "tests/functional/telegram/test_telegram_multimodal_to_llm.py::TestTelegramVideoToLLM::test_video_with_caption_both_passed[postgres]",
            "tests/functional/automations/test_subconversation_isolation.py::test_nested_async_delegation_completion_wakes_source_subconversation[sqlite]",
            "tests/functional/automations/test_subconversation_isolation.py::test_nested_async_delegation_completion_wakes_source_subconversation[postgres]",
        }:
            item.add_marker(pytest.mark.flaky(reruns=3))


@pytest.hookimpl(optionalhook=True)
def pytest_json_modifyreport(json_report: dict[str, object]) -> None:
    """Keep captured output in the JSON report only for tests that did not pass.

    Captured logs and stdout of passing tests are ~99% of a full run's report
    (~370MB for ~7,800 tests), and every reader of the report looks only at the
    summary and at failures.
    """
    tests = json_report.get("tests")
    if not isinstance(tests, list):
        return
    for test in tests:
        if not isinstance(test, dict) or test.get("outcome") not in {
            "passed",
            "skipped",
        }:
            continue
        for phase in ("setup", "call", "teardown"):
            stage = test.get(phase)
            if isinstance(stage, dict):
                for captured in ("log", "stdout", "stderr"):
                    stage.pop(captured, None)


@pytest.fixture(autouse=True)
def reset_task_event() -> Generator[None]:
    """Reset the global task event for each test to ensure isolation."""

    # Reset before test
    tasks_module._task_event = None

    yield

    # Reset after test
    if tasks_module._task_event is not None:
        # Clear any pending notifications
        with contextlib.suppress(Exception):
            tasks_module._task_event.clear()
    tasks_module._task_event = None


# This fixture has been removed - tests should use db_engine directly


# Under commit-as-you-go no transaction is parked open, so that one is a hard
# invariant. See docs/design/db-commit-as-you-go.md.
DB_ENGINE_INVARIANTS_ENFORCED = True

# The connection-leak count is reported but not enforced. Web API tests run a
# live server whose background tasks can still hold a connection past the
# test's own teardown, and the remaining cases have not been traced to a
# specific holder -- an intermittently failing gate is worse than a logged
# count. Tracked as follow-up; the duration check above already catches a
# connection held open inside a transaction, which is the hazard that matters.
DB_ENGINE_LEAK_CHECK_ENFORCED = False

# How long to let in-flight background work finish before calling it a leak.
_DB_INVARIANT_DRAIN_SECONDS = 5.0


async def check_db_engine_invariants(engine: AsyncEngine, test_name: str) -> None:
    """Report (or fail on) transaction-duration and connection-leak violations.

    Background work (a running server, a stream hub, a task worker) can still
    be finishing a short operation when the test itself is done, so give it a
    moment to drain first: "leaked" means still held after everything settles,
    not still held at this instant.
    """
    instrumentation = get_instrumentation(engine)
    assert instrumentation is not None, (
        f"{test_name} used an engine built without instrument=True, so the "
        "transaction-duration and connection-leak checks did not run"
    )
    # There is no event to wait on -- the work belongs to whatever background
    # task is still running -- so poll until the counters settle or time out.
    with contextlib.suppress(TimeoutError):
        await wait_for_condition(
            lambda: not instrumentation.violations(),
            timeout=_DB_INVARIANT_DRAIN_SECONDS,
            interval=0.05,
            description="in-flight database work to drain",
        )

    violations = instrumentation.violations()
    if not violations:
        return

    leaks = [problem for problem in violations if "checked out" in problem]
    enforced = [problem for problem in violations if problem not in leaks]
    if leaks and not DB_ENGINE_LEAK_CHECK_ENFORCED:
        logger.warning("Connection-leak count in %s: %s", test_name, "; ".join(leaks))

    if not enforced:
        return
    report = f"Database engine invariant violations in {test_name}:\n" + "\n".join(
        enforced
    )
    if DB_ENGINE_INVARIANTS_ENFORCED:
        raise AssertionError(report)
    logger.warning(report)


@pytest.fixture(scope="session")
def sqlite_schema_template(
    tmp_path_factory: pytest.TempPathFactory,
) -> Callable[[], Awaitable[pathlib.Path]]:
    """Build one closed SQLite schema per worker, without sharing test state."""
    template_dir = tmp_path_factory.mktemp("sqlite_schema")
    template_path = template_dir / "schema.sqlite"

    async def get_template() -> pathlib.Path:
        if not template_path.exists():
            building_path = template_dir / "building.sqlite"
            engine = create_engine_with_sqlite_optimizations(
                f"sqlite+aiosqlite:///{building_path}", instrument=True
            )
            try:
                await init_db(engine)
            finally:
                # Closing every connection checkpoints the WAL before the copy.
                await engine.dispose()
            building_path.replace(template_path)
        return template_path

    return get_template


@pytest_asyncio.fixture(scope="function")
async def db_engine(
    request: pytest.FixtureRequest,
    sqlite_schema_template: Callable[[], Awaitable[pathlib.Path]],
) -> AsyncGenerator[AsyncEngine]:
    """
    Provides a parameterized database engine (SQLite or PostgreSQL).

    Purpose:
        The primary fixture for database-dependent tests. It handles schema initialization,
        test isolation, and cleanup for both SQLite and PostgreSQL backends.

    Parameterization:
        The backend ('sqlite' or 'postgres') is injected via `pytest_generate_tests`
        based on the --db (or --postgres) command-line flags.

    Isolation & Cleanup:
        - SQLite: Uses a temporary on-disk file (`fa_test_*.sqlite`) for each test.
          The file is deleted after the test completes.
        - PostgreSQL: Creates a unique, randomly-named database for each test.
          The database is dropped after the test completes.

    Note:
        This fixture is NOT 'autouse'. Tests must explicitly include it in their
        arguments to use it.
    """
    db_backend = request.param

    engine = None
    unique_db_name = None
    admin_url = None
    tmp_name: str | None = None

    if db_backend == "sqlite":
        # Use a temporary on-disk SQLite database to avoid connection scope issues
        with tempfile.NamedTemporaryFile(
            prefix="fa_test_", suffix=".sqlite", delete=False
        ) as tmp_file:
            tmp_name = tmp_file.name
        shutil.copyfile(await sqlite_schema_template(), tmp_name)
        engine = create_engine_with_sqlite_optimizations(
            f"sqlite+aiosqlite:///{tmp_name}", instrument=True
        )
        logger.info(f"\n--- SQLite Test DB Setup ({request.node.name}) ---")
        logger.info(f"Created SQLite test engine: {engine.url}")

    elif db_backend == "postgres":
        # Lazily request the session-scoped container fixture
        postgres_container = request.getfixturevalue("postgres_container")

        # Create a unique database name for this test
        test_name_safe = "".join(
            c if c.isalnum() or c == "_" else "_" for c in request.node.name
        )

        # Handle parameterized test names (remove [postgres] suffix)
        test_name_safe = test_name_safe.removesuffix("_postgres")

        # PostgreSQL has a 63 character limit for identifiers
        max_test_name_length = 49

        if len(test_name_safe) > max_test_name_length:
            name_hash = hashlib.md5(test_name_safe.encode()).hexdigest()[:4]
            test_name_safe = f"{test_name_safe[:45]}{name_hash}"

        unique_db_name = f"test_{test_name_safe}_{uuid.uuid4().hex[:8]}".lower()

        admin_url = _postgres_admin_url(postgres_container)
        template_name = await request.getfixturevalue("postgres_schema_template")()

        logger.info(f"\n--- PostgreSQL Test DB Setup ({request.node.name}) ---")
        await _create_postgres_database(
            admin_url, unique_db_name, template=template_name
        )
        engine = create_engine_with_sqlite_optimizations(
            _postgres_database_url(admin_url, unique_db_name), instrument=True
        )
        logger.info(f"Created PostgreSQL test engine for database: {unique_db_name}")

    if not engine:
        raise ValueError(f"Unsupported database backend: {db_backend}")

    # No global engine to patch anymore - engine is passed via dependency injection
    logger.info(f"Using {db_backend} test engine.")

    try:
        yield engine

    finally:
        # Cleanup: dispose the engine
        logger.info(f"--- Test DB Teardown ({request.node.name}) ---")

        # Checked before dispose(), which returns every connection to the pool
        # and would mask a leak.
        await check_db_engine_invariants(engine, request.node.name)

        await dispose_engine(engine)

        logger.info("Test engine disposed.")
        if db_backend == "sqlite" and tmp_name:
            os.unlink(tmp_name)
            logger.info("Removed temporary SQLite database file.")

        if db_backend == "postgres" and unique_db_name and admin_url:
            await _drop_postgres_database(admin_url, unique_db_name)
            logger.info(f"Dropped test database: {unique_db_name}")


# --- PostgreSQL Test Fixtures (using pgserver) ---


# Protocol for container-like objects
class ContainerProtocol(Protocol):
    def get_connection_url(
        self, host: str | None = None, driver: str | None = None
    ) -> str: ...
    def get_container_host_ip(self) -> str: ...


class PgServerContainer:
    """Wrapper for pgserver that implements ContainerProtocol."""

    def __init__(self, pg_server: Any) -> None:  # noqa: ANN401
        self.pg_server = pg_server
        self.db_name = "postgres"
        self.user = "postgres"
        self.password = ""

    def get_connection_url(
        self, host: str | None = None, driver: str | None = None
    ) -> str:
        # Get the URI from pgserver
        uri = self.pg_server.get_uri()

        # pgserver returns URLs like: postgresql://postgres:@/postgres?host=/tmp/pytest_pgserver_xxx
        # asyncpg needs the host parameter passed directly, not as a query param
        # Parse the URL to extract the socket directory
        if "?host=" in uri:
            # Extract the Unix socket path from the query parameter
            base_uri, query = uri.split("?", 1)
            socket_path = query.replace("host=", "")
            # Construct asyncpg-compatible URL with host as the socket directory
            # asyncpg uses the format: postgresql://user@?host=/socket/path
            return f"postgresql://{self.user}@/{self.db_name}?host={socket_path}"

        # If no socket path, return as-is (shouldn't happen with pgserver)
        return uri

    def get_container_host_ip(self) -> str:
        return "127.0.0.1"


@pytest.fixture(scope="session")
def postgres_container() -> Generator[ContainerProtocol]:
    """
    Manages a PostgreSQL server for the entire test session.

    Purpose:
        Provides a shared PostgreSQL instance used by individual tests to create
        their own isolated databases. This avoids the overhead of starting a
        server for every test.

    Implementation:
        - Uses `pgserver` (an embedded PostgreSQL) by default.
        - If `TEST_DATABASE_URL` is set, it connects to that external instance instead.
        - Includes the `pgvector` extension for vector search capabilities.

    Scope:
        Session-scoped. The server starts once and is shared across all tests
        in the current run.
    """
    # Check for external PostgreSQL first
    test_database_url = os.getenv("TEST_DATABASE_URL")
    if test_database_url:
        logger.info(
            f"Using external PostgreSQL from TEST_DATABASE_URL: {test_database_url}"
        )

        # Create a mock container that returns the external URL
        class MockContainer:
            def get_connection_url(
                self, host: str | None = None, driver: str | None = None
            ) -> str:
                # Convert asyncpg URL to standard postgresql URL if needed
                return test_database_url.replace(
                    "postgresql+asyncpg://", "postgresql://"
                )

            def get_container_host_ip(self) -> str:
                return "external"

        yield MockContainer()
        logger.info("External PostgreSQL usage completed.")
        return

    # Use pgserver - it's always available as a pip dependency
    if pgserver is None:
        raise RuntimeError(
            "pgserver is not installed and TEST_DATABASE_URL is not set. "
            "Set TEST_DATABASE_URL to use an external PostgreSQL, or install pgserver."
        )

    logger.info("Starting PostgreSQL using pgserver...")
    temp_dir = tempfile.mkdtemp(prefix="pytest_pgserver_")
    pg = None

    try:
        # Start pgserver with cleanup_mode='stop' so we can clean up properly
        pg = pgserver.get_server(temp_dir, cleanup_mode="stop")  # type: ignore[attr-defined]
        logger.info(f"PostgreSQL server started with pgserver at {pg.get_uri()}")

        # Wrap in our protocol-compatible container
        container = PgServerContainer(pg)
        yield container

    finally:
        # Clean up the server
        if pg is not None:
            logger.info("Stopping pgserver PostgreSQL...")
            try:
                pg.cleanup()
                logger.info("pgserver PostgreSQL stopped and cleaned up")
            except Exception as e:
                logger.warning(f"Error during pgserver cleanup: {e}")

        # Clean up temp directory
        shutil.rmtree(temp_dir, ignore_errors=True)


def _postgres_admin_url(postgres_container: ContainerProtocol) -> str:
    return postgres_container.get_connection_url().replace(
        "postgresql://", "postgresql+asyncpg://", 1
    )


def _postgres_database_url(admin_url: str, database_name: str) -> str:
    """The admin URL pointed at another database on the same server."""
    # Query parameters carry the Unix socket directory for pgserver.
    base_url, separator, query = admin_url.partition("?")
    return f"{base_url.rsplit('/', 1)[0]}/{database_name}{separator}{query}"


async def _run_postgres_admin_statement(admin_url: str, statement: str) -> None:
    # ast-grep-ignore: no-raw-create-async-engine - AUTOCOMMIT admin engine for CREATE/DROP DATABASE, never runs application queries
    admin_engine = create_async_engine(
        admin_url, echo=False, isolation_level="AUTOCOMMIT"
    )
    try:
        # ast-grep-ignore: no-raw-transaction-management - test fixture setup, outside the application transaction model
        async with admin_engine.begin() as conn:
            await conn.execute(text(statement))
    finally:
        await admin_engine.dispose()


async def _create_postgres_database(
    admin_url: str, database_name: str, *, template: str | None = None
) -> None:
    template_clause = f' TEMPLATE "{template}"' if template else ""
    await _run_postgres_admin_statement(
        admin_url, f'CREATE DATABASE "{database_name}"{template_clause}'
    )


async def _drop_postgres_database(admin_url: str, database_name: str) -> None:
    # FORCE terminates remaining backends and drops as one statement
    # (PostgreSQL 13+). Terminating first and dropping after leaves a window in
    # which a new connection fails the drop with ObjectInUseError.
    await _run_postgres_admin_statement(
        admin_url, f'DROP DATABASE IF EXISTS "{database_name}" WITH (FORCE)'
    )


@pytest.fixture(scope="session")
def postgres_schema_template(
    postgres_container: ContainerProtocol,
) -> Generator[Callable[[], Awaitable[str]]]:
    """Build one initialized PostgreSQL database per worker for tests to clone.

    Each test still gets a database of its own, with real commits and
    independent connections; `CREATE DATABASE ... TEMPLATE` only replaces
    creating the schema from scratch every time. The name is unique to this
    pytest process because parallel shards can share one server.
    """
    admin_url = _postgres_admin_url(postgres_container)
    template_name = f"fa_template_{uuid.uuid4().hex[:12]}"
    built = False

    async def get_template() -> str:
        nonlocal built
        if not built:
            await _create_postgres_database(admin_url, template_name)
            engine = create_engine_with_sqlite_optimizations(
                _postgres_database_url(admin_url, template_name), instrument=True
            )
            initialized = False
            try:
                await init_vector_db(Database(engine=engine))
                await init_db(engine)
                initialized = True
            finally:
                # PostgreSQL refuses to clone a database that has connections.
                await dispose_engine(engine)
                if not initialized:
                    try:
                        await _drop_postgres_database(admin_url, template_name)
                    except Exception:
                        logger.warning(
                            "Failed to drop incomplete template database %s after setup error",
                            template_name,
                            exc_info=True,
                        )
            built = True
        return template_name

    yield get_template

    if built:
        asyncio.run(_drop_postgres_database(admin_url, template_name))


def _sqlite_alembic_engine() -> Generator[Engine]:
    """Yield a sync SQLite engine over an empty temporary database file."""
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
        db_path = tmp.name

    engine = create_engine(f"sqlite:///{db_path}")
    try:
        yield engine
    finally:
        engine.dispose()
        if os.path.exists(db_path):
            os.unlink(db_path)


def _postgres_alembic_engine(
    postgres_container: ContainerProtocol,
) -> Generator[Engine]:
    """Yield a sync PostgreSQL engine over a freshly created empty database.

    pytest-alembic drives migrations through ``alembic/env.py``, which runs the
    injected engine synchronously, so this hands it a sync (psycopg) engine
    rather than the app's asyncpg engine. A unique empty database is created for
    isolation and dropped on teardown.
    """
    admin_url = postgres_container.get_connection_url().replace(
        "postgresql://", "postgresql+psycopg://", 1
    )
    unique_db_name = f"test_alembic_{uuid.uuid4().hex[:12]}"

    admin_engine = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        with admin_engine.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{unique_db_name}"'))
    finally:
        admin_engine.dispose()

    # Preserve any Unix-socket query parameters (?host=/tmp/...) from pgserver.
    if "?" in admin_url:
        base_url, query_params = admin_url.rsplit("?", 1)
        db_part = base_url.rsplit("/", 1)[0]
        test_db_url = f"{db_part}/{unique_db_name}?{query_params}"
    else:
        test_db_url = admin_url.rsplit("/", 1)[0] + f"/{unique_db_name}"

    engine = create_engine(test_db_url)
    try:
        yield engine
    finally:
        engine.dispose()
        admin_engine = create_engine(admin_url, isolation_level="AUTOCOMMIT")
        try:
            with admin_engine.connect() as conn:
                conn.execute(
                    text(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                        "WHERE datname = :dbname AND pid <> pg_backend_pid()"
                    ),
                    {"dbname": unique_db_name},
                )
                conn.execute(text(f'DROP DATABASE IF EXISTS "{unique_db_name}"'))
        finally:
            admin_engine.dispose()


@pytest.fixture
def alembic_engine(request: pytest.FixtureRequest) -> Generator[Engine]:
    """Provide an empty database engine for migration tests, per backend.

    pytest-alembic uses it, and so can any test that drives ``alembic upgrade``
    itself. The backend ("sqlite" or "postgres") is injected by ``pytest_generate_tests``
    based on the ``--db``/``--postgres`` selection. PostgreSQL reuses the
    session-scoped ``postgres_container`` fixture (pgserver or
    ``TEST_DATABASE_URL``).
    """
    if request.param == "sqlite":
        yield from _sqlite_alembic_engine()
    else:
        postgres_container = request.getfixturevalue("postgres_container")
        yield from _postgres_alembic_engine(postgres_container)


@pytest_asyncio.fixture(
    scope="function"
)  # Use function scope for engine to ensure isolation
async def pg_vector_db_engine(
    postgres_container: ContainerProtocol,
    postgres_schema_template: Callable[[], Awaitable[str]],
    request: pytest.FixtureRequest,
) -> AsyncGenerator[AsyncEngine]:
    """
    Provides a PostgreSQL engine specifically for tests requiring vector support.

    Purpose:
        Ensures a PostgreSQL backend with `pgvector` initialized, regardless of
        whether the test suite is running against SQLite by default. Use this
        for tests that explicitly depend on vector search functionality.

    Isolation & Cleanup:
        Like `db_engine` in PostgreSQL mode, it creates a unique database for
        each test and drops it during teardown.

    Requirements:
        Depends on the session-scoped `postgres_container` fixture.
    """
    # Create a unique database name for this test
    test_name_safe = "".join(
        c if c.isalnum() or c == "_" else "_" for c in request.node.name
    )

    # PostgreSQL has a 63 character limit for identifiers
    # We need: "test_pgvec_" (11) + "_" (1) + uuid (8) = 20 chars overhead
    # This leaves 43 chars for the test name
    max_test_name_length = 43

    if len(test_name_safe) > max_test_name_length:
        # For long names, truncate and add a short hash for uniqueness

        name_hash = hashlib.md5(test_name_safe.encode()).hexdigest()[:4]
        # Keep first 39 chars + 4 char hash = 43 chars total
        test_name_safe = f"{test_name_safe[:39]}{name_hash}"

    unique_db_name = f"test_pgvec_{test_name_safe}_{uuid.uuid4().hex[:8]}".lower()

    admin_url = _postgres_admin_url(postgres_container)
    await _create_postgres_database(
        admin_url, unique_db_name, template=await postgres_schema_template()
    )
    engine = create_engine_with_sqlite_optimizations(
        _postgres_database_url(admin_url, unique_db_name), instrument=True
    )

    try:
        yield engine
    finally:
        logger.info(f"--- PostgreSQL Test DB Teardown ({unique_db_name}) ---")
        await check_db_engine_invariants(engine, request.node.name)
        await dispose_engine(engine)
        await _drop_postgres_database(admin_url, unique_db_name)
        logger.info(f"Dropped test database: {unique_db_name}")


# Note: We don't provide a Database fixture directly.
# Tests should create their own context using the pg_vector_db_engine fixture:
#
# async def test_something(pg_vector_db_engine):
#     async with Database(engine=pg_vector_db_engine) as db:
#         # Use db.fetch_all, db.execute_with_retry, etc.
#         ...


async def cleanup_task_worker(
    worker_task: asyncio.Task,
    shutdown_event: asyncio.Event,
    new_task_event: asyncio.Event | None = None,
    test_name: str = "",
    timeout: float = 5.0,
) -> None:
    """
    Properly clean up a TaskWorker task. Ensures the task is fully stopped
    even with a session-scoped event loop.

    Args:
        worker_task: The asyncio task running the worker
        shutdown_event: The shutdown event to signal
        new_task_event: Optional new task event to signal (to wake worker)
        test_name: Optional test name for logging
        timeout: Maximum time to wait for graceful shutdown
    """
    label = f"TaskWorker-{test_name}" if test_name else "TaskWorker"

    # Signal shutdown
    shutdown_event.set()
    if new_task_event:
        new_task_event.set()  # Wake up worker if waiting

    # Wait for graceful shutdown with timeout
    try:
        await asyncio.wait_for(worker_task, timeout=timeout)
        logger.info(f"{label} stopped gracefully")
    except TimeoutError:
        logger.warning(f"Timeout stopping {label}. Cancelling.")
        worker_task.cancel()
        try:
            await worker_task
        except asyncio.CancelledError:
            logger.info(f"{label} cancellation confirmed")
    except Exception as e:
        logger.exception(f"Error stopping {label}: {e}")
        worker_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await worker_task


@pytest.fixture(scope="function")
def mock_clock() -> MockClock:
    """Provides a mock clock for controlling time in tests."""
    return MockClock()


@pytest_asyncio.fixture(scope="function")
async def task_worker_manager(
    request: pytest.FixtureRequest, db_engine: AsyncEngine, mock_clock: MockClock
) -> AsyncGenerator[Callable[..., tuple[TaskWorker, asyncio.Event, asyncio.Event]]]:
    """
    Manages the lifecycle of a TaskWorker instance via a factory.

    Yields a factory function that creates and starts a TaskWorker.
    The factory is responsible for creating the worker with the correct
    dependencies, and the fixture ensures it is properly shut down.
    """
    worker_task_handle = None
    shutdown_event = asyncio.Event()
    new_task_event_for_worker = asyncio.Event()

    def worker_factory(
        processing_service: ProcessingService,
        chat_interface: ChatInterface,
        **kwargs: Any,  # noqa: ANN401
    ) -> tuple[TaskWorker, asyncio.Event, asyncio.Event]:
        nonlocal worker_task_handle
        timezone = kwargs.pop("timezone", ZoneInfo("UTC"))
        # Register the delegation handlers by default so a worker behaves like
        # production; otherwise a test that enqueues a delegated run would
        # silently strand it as "queued". Opt out with
        # register_delegation_handler=False.
        register_delegation_handler = kwargs.pop("register_delegation_handler", True)
        worker = TaskWorker(
            processing_service=processing_service,
            chat_interface=chat_interface,
            calendar_config={},
            timezone=timezone,
            embedding_generator=MockEmbeddingGenerator(),
            shutdown_event_instance=shutdown_event,
            engine=db_engine,
            clock=mock_clock,  # Use the mock_clock fixture
            **kwargs,
        )
        if register_delegation_handler:
            worker.register_task_handler(
                "delegated_profile_run",
                worker.handle_delegated_profile_run,
            )
            worker.register_task_handler(
                "delegation_run_cleanup",
                worker.handle_delegation_run_cleanup,
            )
            worker.register_task_handler(
                DELEGATION_DELIVERY_TASK_TYPE,
                worker.handle_delegation_delivery,
            )
        worker.register_task_handler(
            SCHEDULE_AUTOMATION_ADVANCE_TASK_TYPE,
            worker.handle_schedule_automation_advance,
        )
        worker_task_handle = asyncio.create_task(worker.run(new_task_event_for_worker))
        logger.info("Started background TaskWorker (factory).")
        return worker, new_task_event_for_worker, shutdown_event

    try:
        yield worker_factory
    finally:
        if worker_task_handle:
            await cleanup_task_worker(
                worker_task_handle,
                shutdown_event,
                new_task_event_for_worker,
                test_name=request.node.name,
            )


# --- Radicale CalDAV Server Fixture ---

RADICALE_TEST_USER = "testuser"
RADICALE_TEST_PASS = "testpass"
# RADICALE_TEST_CALENDAR_NAME is no longer needed here as calendars are per-function


@pytest.fixture(scope="session")
def radicale_server_session() -> Generator[tuple[str, str, str]]:
    """
    Manages a Radicale CalDAV server instance for the entire test session.
    Sets up the server process and user, but does not create a specific calendar.

    Yields:
        tuple: (base_url, username, password)
    """
    temp_dir = tempfile.mkdtemp(prefix="radicale_test_")
    collections_dir = pathlib.Path(temp_dir) / "collections"
    collections_dir.mkdir(parents=True, exist_ok=True)
    config_file_path = pathlib.Path(temp_dir) / "radicale_config"
    htpasswd_file_path = pathlib.Path(temp_dir) / "users"

    port = find_free_port()
    base_url = f"http://127.0.0.1:{port}"

    # Create htpasswd file
    # Exercise real authentication without production password-hardening cost.
    hashed_password = bcrypt.hash(RADICALE_TEST_PASS, rounds=4)
    with open(htpasswd_file_path, "w", encoding="utf-8") as f:
        f.write(f"{RADICALE_TEST_USER}:{hashed_password}\n")

    # Create Radicale config file
    radicale_config_content = f"""
[server]
hosts = 127.0.0.1:{port}
ssl = false

[auth]
type = htpasswd
htpasswd_filename = {htpasswd_file_path}
htpasswd_encryption = bcrypt

[storage]
filesystem_folder = {collections_dir}

[logging]
level = debug
request_header_on_debug = True
request_content_on_debug = True
backtrace_on_debug = True
    """
    with open(config_file_path, "w", encoding="utf-8") as f:
        f.write(radicale_config_content)

    process = None
    try:
        logger.info(
            f"Starting Radicale server on port {port} with storage at {collections_dir}"
        )
        process = subprocess.Popen(
            [sys.executable, "-m", "radicale", "--config", str(config_file_path)],
        )

        # Wait for Radicale to start
        max_wait_time = 30  # seconds
        start_time = time.time()
        server_ready = False
        while time.time() - start_time < max_wait_time:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1):
                    logger.info(f"Radicale server is up on port {port}.")
                    server_ready = True
                    break
            except TimeoutError, ConnectionRefusedError:
                # ast-grep-ignore: no-time-sleep-in-tests - Retry delay for Radicale startup
                time.sleep(0.5)
                if process.poll() is not None:  # Check if process terminated
                    process.communicate()  # Ensure process is reaped
                    logger.error(
                        "Radicale process terminated prematurely. Check test output for Radicale logs."
                    )
                    pytest.fail("Radicale server failed to start.")

        if not server_ready:
            process.communicate()  # Ensure process is reaped
            logger.error(
                f"Radicale server did not start within {max_wait_time}s. Check test output for Radicale logs."
            )
            pytest.fail(
                f"Radicale server did not start on port {port} within {max_wait_time} seconds."
            )

        # Session fixture no longer creates a default calendar.
        # It only ensures the server is running and the user exists.
        try:
            # Verify user principal exists by making a client connection
            client = DAVClient(
                url=base_url,
                username=RADICALE_TEST_USER,
                password=RADICALE_TEST_PASS,
                timeout=30,
            )
            # This call will create the user's collection if it doesn't exist
            client.get_principal()
            logger.info(
                f"Radicale server session ready. User '{RADICALE_TEST_USER}' principal checked/created."
            )
        except Exception as e_prin:
            logger.exception(
                f"Failed to verify/create user principal for '{RADICALE_TEST_USER}' in Radicale: {e_prin}"
            )
            pytest.fail(f"Radicale user principal setup failed: {e_prin}")

        yield base_url, RADICALE_TEST_USER, RADICALE_TEST_PASS

    finally:
        if process:
            logger.info("Stopping Radicale server...")
            process.terminate()
            try:
                process.wait(timeout=10)
                logger.info("Radicale server stopped.")
            except subprocess.TimeoutExpired:
                logger.warning("Radicale server did not stop in time, killing.")
                process.kill()
                process.wait()
                logger.info("Radicale server killed.")
            # Ensure the process is reaped. Output would have gone to test output.
            process.communicate()

        shutil.rmtree(temp_dir)
        logger.info(f"Cleaned up Radicale temp directory: {temp_dir}")


async def _validate_new_calendar(calendar: Calendar, calendar_name: str) -> str:
    assert calendar.url is not None, "Created calendar has no URL."
    calendar_url = str(calendar.url)
    logger.info(
        f"Successfully created unique calendar '{calendar_name}' with URL: {calendar_url}"
    )

    events = sync_result(await asyncio.to_thread(calendar.get_events))
    assert len(events) == 0, (
        f"Newly created calendar '{calendar_name}' should have 0 events, found {len(events)}."
    )
    logger.info(
        f"Verified newly created calendar '{calendar_name}' exists and has 0 events."
    )
    return calendar_url


@pytest_asyncio.fixture(scope="function")
async def radicale_server(
    radicale_server_session: tuple[str, str, str],  # Now yields 3 items
    db_engine: AsyncEngine,  # Use the unified test engine
    request: pytest.FixtureRequest,  # To get test name for unique calendar
) -> AsyncGenerator[tuple[str, str, str, str]]:
    """
    Provides Radicale server details for a single test function.
    Creates a new, unique calendar for each test.
    Yields: (base_url, username, password, unique_calendar_url)
    """
    base_url, username, password = radicale_server_session
    # Generate a unique calendar name for this test function
    # Sanitize test name to be a valid URL component
    test_name_sanitized = "".join(c if c.isalnum() else "_" for c in request.node.name)
    unique_calendar_name = f"testcal_{test_name_sanitized}_{uuid.uuid4().hex[:8]}"
    # For Radicale, cal_id is often the last path component of the calendar URL.
    # It's safer to let make_calendar determine the final URL structure.
    # We'll use unique_calendar_name as the display name and also suggest it for the ID.
    unique_calendar_resource_id = unique_calendar_name.lower()

    client = DAVClient(url=base_url, username=username, password=password, timeout=30)
    principal = await asyncio.to_thread(client.get_principal)
    new_calendar_obj = None  # To store the created calendar object for cleanup

    try:
        logger.info(
            f"Creating unique Radicale calendar with name '{unique_calendar_name}' and id '{unique_calendar_resource_id}' for test {request.node.name}"
        )
        # Use principal.make_calendar()
        # This is a synchronous call, so wrap it with to_thread
        new_calendar_obj = sync_result(
            await asyncio.to_thread(
                principal.make_calendar,
                name=unique_calendar_name,
                cal_id=unique_calendar_resource_id,
            )
        )

        assert new_calendar_obj is not None, (
            "make_calendar did not return a calendar object."
        )
        unique_calendar_url = await _validate_new_calendar(
            new_calendar_obj, unique_calendar_name
        )

        yield base_url, username, password, unique_calendar_url

    except Exception as e_create:
        logger.exception(
            f"Failed during setup of unique Radicale calendar '{unique_calendar_name}': {e_create}"
        )
        pytest.fail(
            f"Radicale unique calendar creation failed for test {request.node.name}: {e_create}"
        )
    finally:
        # Attempt to delete the uniquely created calendar using the object if available
        if new_calendar_obj:
            try:
                logger.info(
                    f"Cleaning up: Deleting unique Radicale calendar '{unique_calendar_name}' using its object."
                )
                await asyncio.to_thread(new_calendar_obj.delete)
                logger.info(
                    f"Successfully deleted unique calendar '{unique_calendar_name}'."
                )
            except caldav_error.NotFoundError:
                logger.info(
                    f"Unique calendar '{unique_calendar_name}' (URL: {getattr(new_calendar_obj, 'url', 'N/A')}) was not found during cleanup (already deleted)."
                )
            except Exception as e_delete:
                logger.exception(
                    f"Error deleting unique Radicale calendar '{unique_calendar_name}' (URL: {getattr(new_calendar_obj, 'url', 'N/A')}): {e_delete}"
                )
                # Don't fail the test run for cleanup errors, but log them.
        else:
            # Fallback if new_calendar_obj was not created (e.g., error before assignment)
            # This part might be less reliable if the URL wasn't successfully determined.
            # However, the primary cleanup relies on new_calendar_obj.
            logger.warning(
                f"Calendar object for '{unique_calendar_name}' was not available for direct deletion. Cleanup might be incomplete if creation failed early."
            )


# --- VCR.py Configuration for LLM Integration Tests ---


def _strip_sent_at_labels_in_place(value: object) -> None:
    """Remove send-time stamps from every text field of a request body."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "text" and isinstance(item, str):
                value[key] = strip_sent_at_label(item)
            else:
                _strip_sent_at_labels_in_place(item)
    elif isinstance(value, list):
        for item in value:
            _strip_sent_at_labels_in_place(item)


@pytest.fixture(autouse=True, scope="session")
def gemini_replay_ignores_send_time_stamps() -> Generator[None]:
    """Compare Gemini SDK replays without the per-message send-time stamp.

    History formatting stamps each user message with when it was sent. Paths
    that write rows with the wall-clock time make that stamp differ on every
    run, so it cannot be part of what an exact-match replay compares -- like a
    cache breakpoint, it does not change which response a recording answers.
    The SDK redacts both the live and the recorded body before comparing, which
    is where this hooks in.
    """
    original = replay_api_client._redact_request_body

    def redact(body: dict[str, object]) -> None:
        original(body)
        _strip_sent_at_labels_in_place(body)

    replay_api_client._redact_request_body = redact
    yield
    replay_api_client._redact_request_body = original


# --- Unified LLM Record/Replay Configuration ---
@pytest.fixture(scope="session")
def llm_record_mode() -> str:
    """
    Unified record/replay mode for all LLM providers.

    Controlled by LLM_RECORD_MODE environment variable.

    Modes:
        - replay (default): Only use existing recordings (safe for CI)
        - auto: Record if missing, else replay (convenient for dev)
        - record: Force re-record everything (requires API keys)

    Returns:
        One of: "replay", "auto", "record"

    Raises:
        ValueError: If LLM_RECORD_MODE is set to an invalid value
    """
    mode = os.getenv("LLM_RECORD_MODE", "replay")
    if mode not in {"replay", "auto", "record"}:
        raise ValueError(
            f"Invalid LLM_RECORD_MODE: {mode}. Must be one of: replay, auto, record"
        )
    return mode


@pytest.fixture(scope="module")
# ast-grep-ignore: no-dict-any - VCR config uses external library format with dynamic fields
def vcr_config(llm_record_mode: str) -> dict[str, Any]:
    """
    Configure VCR for recording and replaying HTTP interactions.

    Uses unified llm_record_mode to determine VCR's record_mode.
    """
    if "llm_body" not in vcr.default_vcr.matchers:
        vcr.default_vcr.register_matcher("llm_body", llm_request_matcher)

    # Map unified mode to VCR's mode semantics
    mode_mapping = {
        "replay": "none",  # Only replay existing cassettes
        "auto": "once",  # Record if cassette missing, else replay
        "record": "all",  # Force re-record all cassettes
    }

    return {
        # Filter sensitive headers
        "filter_headers": [
            "authorization",
            "x-api-key",
            "api-key",
            "x-goog-api-key",
            "openai-api-key",
        ],
        # Filter sensitive query parameters
        "filter_query_parameters": ["api_key", "key"],
        # Use unified mode mapped to VCR semantics
        "record_mode": mode_mapping[llm_record_mode],
        # Match requests on these attributes
        "match_on": ["method", "scheme", "host", "port", "path", "query", "llm_body"],
        # Store cassettes in organized directory structure
        "cassette_library_dir": "tests/cassettes/llm",
        # Enforce sequential playback to keep multi-turn interactions aligned
        "allow_playback_repeats": False,
        # Don't record on exceptions (avoid recording failed requests)
        "record_on_exception": False,
    }


@pytest.fixture(scope="module")
def vcr_cassette_dir(request: pytest.FixtureRequest) -> str:
    """Return the cassette directory for the current test module."""
    test_dir = pathlib.Path(request.node.fspath).parent
    return str(test_dir / "cassettes")


def pytest_recording_configure(config: pytest.Config, vcr: vcr.VCR) -> None:
    """Register custom matchers for pytest-recording VCR instances."""
    if "llm_body" not in vcr.matchers:
        vcr.register_matcher("llm_body", llm_request_matcher)


# --- VCR Bypass Mechanism ---
@pytest.fixture(autouse=True)
def vcr_bypass_for_streaming(request: pytest.FixtureRequest) -> None:
    """
    Automatically disable VCR for tests marked with 'no_vcr'.

    This fixture addresses VCR.py issue #927 where MockStream doesn't implement
    the readany() method required by aiohttp 3.12+ for streaming responses.

    Usage:
    ------
    @pytest.mark.no_vcr
    @pytest.mark.llm_integration
    async def test_streaming_functionality():
        # This test will make real API calls, bypassing VCR.py
        pass

    Benefits:
    ---------
    - Allows streaming tests to work with aiohttp 3.12+
    - Preserves VCR.py benefits for non-streaming tests
    - Clean separation between recorded and live tests
    - Automatic test skipping in CI without API keys
    """
    # Check if the test is marked with 'no_vcr'
    if request.node.get_closest_marker("no_vcr"):
        # Import here to avoid circular imports

        # Monkey patch VCR to be a no-op for this test
        original_use_cassette = vcr.VCR.use_cassette

        def disabled_use_cassette(
            self: Any,  # noqa: ANN401  # VCR patching requires Any type
            path: str | None = None,
            **kwargs: Any,  # noqa: ANN401
        ) -> Any:  # noqa: ANN401
            """Return a no-op context manager that doesn't record or replay."""

            return nullcontext()

        # Apply the patch for the duration of this test
        vcr.VCR.use_cassette = disabled_use_cassette

        # Restore original behavior after test
        def restore() -> None:
            vcr.VCR.use_cassette = original_use_cassette

        request.addfinalizer(restore)


@pytest.fixture(scope="session", autouse=True)
def setup_fastapi_test_config() -> Generator[None]:
    """
    Sets up a default test configuration for the FastAPI app.
    This ensures all tests have a valid, writable document_storage_path.
    """

    # Store original config to restore later
    original_config = getattr(fastapi_app.state, "config", None)

    # Create temporary directories for the test session
    with (
        tempfile.TemporaryDirectory(prefix="fa_test_docs_") as doc_dir,
        tempfile.TemporaryDirectory(prefix="fa_test_attach_") as attach_dir,
    ):
        # Create subdirectory for mailbox
        mailbox_dir = pathlib.Path(attach_dir) / "raw_mailbox_dumps"
        mailbox_dir.mkdir(exist_ok=True)

        # Create a test config with writable paths using AppConfig
        test_config = AppConfig(
            document_storage_path=doc_dir,
            attachment_storage_path=attach_dir,
            mailbox_raw_dir=str(mailbox_dir),
            dev_mode=False,  # Use production mode for tests
        )

        # Set the test config
        fastapi_app.state.config = test_config

        # Also ensure docs_user_dir is properly set for documentation API tests
        docs_user_dir = pathlib.Path(__file__).parent.parent / "docs" / "user"
        if docs_user_dir.exists():
            fastapi_app.state.docs_user_dir = docs_user_dir
            logger.info(f"Set docs_user_dir for tests: {docs_user_dir}")

        logger.info(f"Set up global test config for FastAPI app: {test_config}")

        yield

        # Restore original config
        if original_config is not None:
            fastapi_app.state.config = original_config
        elif hasattr(fastapi_app.state, "config"):
            # Remove config if it didn't exist before
            del fastapi_app.state.config


# --- Telegram Test API Server Fixtures ---


@pytest.fixture(scope="session")
def telegram_test_server_session() -> Generator[Any]:
    """Session-scoped fixture that starts telegram-test-api once.

    Like radicale_server_session: starts server once per test session.
    This fixture manages the Node.js telegram-test-api subprocess.

    Yields:
        TelegramTestServer instance with the server running.
    """
    port = find_free_port()
    server = TelegramTestServer(port=port)

    # Run async start in sync context (like Radicale does)
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(server.start())
        logger.info(f"telegram-test-api session server started on port {port}")
        yield server
    finally:
        loop.run_until_complete(server.stop())
        loop.close()
        logger.info("telegram-test-api session server stopped")
