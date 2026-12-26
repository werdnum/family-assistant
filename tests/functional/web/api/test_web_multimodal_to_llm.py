"""
Functional tests verifying Web UI attachments are passed to LLM.

Tests use real AttachmentRegistry and ProcessingService, faking only the LLM,
and check the message RuleBasedMockLLMClient recorded.

These tests verify that video, audio, and document attachments sent via the
web chat API are correctly passed to the LLM, not just images.
"""

import base64
import io
import tempfile
from collections.abc import AsyncGenerator, Generator
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from PIL import Image
from sqlalchemy.ext.asyncio import AsyncEngine

from family_assistant.config_models import AppConfig, ToolsConfig
from family_assistant.context_providers import (
    KnownUsersContextProvider,
    NotesContextProvider,
)
from family_assistant.delegation_security import DelegationSecurityLevel
from family_assistant.processing import ProcessingService, ProcessingServiceConfig
from family_assistant.services.attachment_registry import AttachmentRegistry
from family_assistant.storage import init_db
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
from family_assistant.web.app_creator import app as actual_app
from family_assistant.web.web_chat_interface import WebChatInterface
from tests.functional.web.conftest import run_chat_turn_stream
from tests.mocks.mock_llm import (
    RuleBasedMockLLMClient,
    get_message_media,
    get_message_role,
)

# ============================================================================
# Synthetic media
# ============================================================================


def _png_bytes() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (100, 100), color="blue").save(buffer, format="PNG")
    return buffer.getvalue()


MP4_BYTES = (
    b"\x00\x00\x00\x18"  # box size (24 bytes)
    b"ftyp"  # box type
    b"mp42"  # major brand
    b"\x00\x00\x00\x00"  # minor version
    b"mp42"  # compatible brand 1
    b"isom"  # compatible brand 2
) + b"\x00" * 100  # padding
MP3_BYTES = b"ID3" + b"\x00" * 100  # fake MP3 with ID3 header
PDF_BYTES = b"%PDF-1.4\n%test PDF content\n%%EOF"


# ============================================================================
# Fixtures
# ============================================================================


@pytest_asyncio.fixture(scope="function")
async def db_context(
    db_engine: AsyncEngine,
) -> AsyncGenerator[Database]:
    """Provides a Database for a single test function."""
    ctx = Database(engine=db_engine)
    yield ctx


@pytest.fixture(scope="function")
def mock_processing_service_config() -> ProcessingServiceConfig:
    """Provides a mock ProcessingServiceConfig for tests."""
    return ProcessingServiceConfig(
        prompts={
            "system_prompt": "You are a test assistant. Server URL: {server_url}."
        },
        timezone=ZoneInfo("UTC"),
        history_compact_at_tokens=100_000,
        history_max_age_hours=24,
        tools_config=ToolsConfig(),
        delegation_security_level=DelegationSecurityLevel.CONFIRM,
        id="multimodal_api_test_profile",
    )


@pytest.fixture(scope="function")
def mock_llm_client() -> RuleBasedMockLLMClient:
    """Provides a RuleBasedMockLLMClient for tests."""
    return RuleBasedMockLLMClient(rules=[])


@pytest_asyncio.fixture(scope="function")
async def test_tools_provider(
    mock_processing_service_config: ProcessingServiceConfig,
) -> ToolsProvider:
    """Provides a ToolsProvider configured for testing."""
    local_provider = LocalToolsProvider(
        registrations=local_tool_registrations,
        embedding_generator=None,
    )

    composite_provider = CompositeToolsProvider(providers=[local_provider])
    await composite_provider.get_tool_definitions()

    policy_provider = PolicyEnforcingToolsProvider(
        wrapped_provider=composite_provider,
        policy_engine=PolicyEngine.from_policy_config(
            ToolPolicyConfig(default_decision=ToolPolicyDecision.ALLOW)
        ),
    )
    await policy_provider.get_tool_definitions()
    return policy_provider


@pytest.fixture(scope="function")
def test_attachment_registry(
    db_engine: AsyncEngine,
) -> "Generator[AttachmentRegistry]":
    """Provides an AttachmentRegistry with temp storage for tests."""
    with tempfile.TemporaryDirectory() as temp_storage:
        registry = AttachmentRegistry(
            storage_path=temp_storage,
            db_engine=db_engine,
        )
        yield registry


@pytest.fixture(scope="function")
def test_processing_service(
    mock_llm_client: RuleBasedMockLLMClient,
    test_tools_provider: ToolsProvider,
    mock_processing_service_config: ProcessingServiceConfig,
    db_engine: AsyncEngine,
    test_attachment_registry: AttachmentRegistry,
) -> ProcessingService:
    """Creates a ProcessingService instance with mock/test components."""

    def get_entered_db_context_for_provider() -> Database:
        new_ctx = Database(engine=db_engine)
        return new_ctx

    notes_provider = NotesContextProvider(
        get_db_context_func=get_entered_db_context_for_provider,
        prompts=mock_processing_service_config.prompts,
        read_policy=NoteReadPolicy.UNRESTRICTED,
    )
    known_users_provider = KnownUsersContextProvider(
        chat_id_to_name_map={}, prompts=mock_processing_service_config.prompts
    )
    context_providers = [notes_provider, known_users_provider]

    return ProcessingService(
        llm_client=mock_llm_client,
        tools_provider=test_tools_provider,
        service_config=mock_processing_service_config,
        context_providers=context_providers,
        server_url="http://testserver",
        app_config=AppConfig(),
        attachment_registry=test_attachment_registry,
    )


@pytest_asyncio.fixture(scope="function")
async def app_fixture(
    db_engine: AsyncEngine,
    test_processing_service: ProcessingService,
    test_tools_provider: ToolsProvider,
    mock_llm_client: RuleBasedMockLLMClient,
    test_attachment_registry: AttachmentRegistry,
) -> AsyncGenerator[FastAPI]:
    """Creates a FastAPI application instance for testing."""
    app = FastAPI(
        title=actual_app.title,
        docs_url=actual_app.docs_url,
        redoc_url=actual_app.redoc_url,
        middleware=actual_app.user_middleware,
    )
    app.include_router(actual_app.router)

    app.state.processing_service = test_processing_service
    app.state.tools_provider = test_tools_provider
    app.state.database_engine = db_engine
    app.state.config = AppConfig(
        database_url=str(db_engine.url),
    )
    app.state.llm_client = mock_llm_client
    app.state.debug_mode = False

    app.state.web_chat_interface = WebChatInterface(db_engine)
    app.state.attachment_registry = test_attachment_registry

    temp_db_ctx = Database(engine=db_engine)
    await init_db(db_engine)
    await temp_db_ctx.init_vector_db()

    yield app


@pytest_asyncio.fixture(scope="function")
async def test_client(app_fixture: FastAPI) -> AsyncGenerator[AsyncClient]:
    """Provides an HTTPX AsyncClient for the test FastAPI app."""
    transport = ASGITransport(app=app_fixture)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("attachment_type", "mime_type", "filename", "media_bytes"),
    [
        pytest.param("image", "image/png", "test_image.png", _png_bytes(), id="image"),
        pytest.param("video", "video/mp4", "test_video.mp4", MP4_BYTES, id="video"),
        pytest.param("audio", "audio/mpeg", "song.mp3", MP3_BYTES, id="audio"),
        pytest.param("document", "application/pdf", "report.pdf", PDF_BYTES, id="pdf"),
    ],
)
async def test_upload_passed_to_llm(
    test_client: AsyncClient,
    mock_llm_client: RuleBasedMockLLMClient,
    attachment_type: str,
    mime_type: str,
    filename: str,
    media_bytes: bytes,
) -> None:
    """Media uploaded via the web chat API should be in the LLM's user message."""
    encoded = base64.b64encode(media_bytes).decode("ascii")

    response = await run_chat_turn_stream(
        test_client,
        {
            "prompt": "What is in this file?",
            "attachments": [
                {
                    "type": attachment_type,
                    "content": f"data:{mime_type};base64,{encoded}",
                    "name": filename,
                }
            ],
        },
    )

    assert response.status_code == 200
    [call] = mock_llm_client.get_calls()
    user_message = next(
        msg for msg in call["kwargs"]["messages"] if get_message_role(msg) == "user"
    )
    assert get_message_media(user_message, mime_type) == [media_bytes]
