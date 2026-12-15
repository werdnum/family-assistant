import uuid
from collections.abc import AsyncGenerator
from typing import TYPE_CHECKING, Any, NamedTuple
from unittest.mock import AsyncMock, create_autospec

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncEngine
from telegram import Bot
from telegram.ext import Application, JobQueue

from family_assistant.assistant import Assistant
from family_assistant.config_models import AppConfig
from family_assistant.llm import LLMInterface
from family_assistant.processing import ProcessingService
from family_assistant.storage.database import Database
from family_assistant.telegram.handler import TelegramUpdateHandler
from family_assistant.telegram.interface import (
    TelegramChatInterface,
)  # For type hinting mock_confirmation_manager
from family_assistant.tools.infrastructure import ToolsProvider
from tests.mocks.mock_llm import LLMOutput as MockLLMOutput
from tests.mocks.mock_llm import RuleBasedMockLLMClient

if TYPE_CHECKING:
    from tests.mocks.telegram_test_server import TelegramTestClient

from tests.mocks.telegram_test_server import TelegramTestServer


# Define a named tuple to hold the fixture results for easier access
class TelegramHandlerTestFixture(NamedTuple):
    assistant: Assistant  # Add the assistant instance
    handler: TelegramUpdateHandler
    bot: Bot  # Real bot that talks to telegram-test-api
    mock_llm: LLMInterface
    mock_confirmation_manager: (
        AsyncMock  # Mock on confirmation_manager.request_confirmation
    )
    application: Application[Any, Any, Any, Any, Any, JobQueue[Any]]  # Real application
    processing_service: (
        ProcessingService  # This is assistant.default_processing_service
    )
    tools_provider: (
        ToolsProvider  # This is assistant.default_processing_service.tools_provider
    )
    database: Database
    telegram_client: "TelegramTestClient"  # For verifying bot responses


@pytest.fixture
# ast-grep-ignore: no-dict-any - config overrides mirror the raw AppConfig schema
def telegram_config_overrides() -> dict[str, Any]:
    """Top-level config keys a test file wants set differently.

    Overridden by a test module that needs the assistant configured another way
    -- ``users``, say, which is where a canonical user's display name lives.
    Shallow: a key given here replaces the fixture's value for it outright,
    which keeps the seam obvious rather than merging two shapes silently.
    """
    return {}


@pytest_asyncio.fixture(scope="function")
async def telegram_handler_fixture(
    db_engine: AsyncEngine,
    telegram_test_server_session: TelegramTestServer,
    # ast-grep-ignore: no-dict-any - config overrides mirror the raw AppConfig schema
    telegram_config_overrides: dict[str, Any],
) -> AsyncGenerator[TelegramHandlerTestFixture]:
    """
    Sets up the environment for testing TelegramUpdateHandler using the Assistant class.

    Uses telegram-test-api for realistic HTTP-level testing instead of mocking the bot.
    The bot makes real HTTP calls to the test server, which records all messages.
    Tests can verify bot responses using the telegram_client.
    """
    # 1. Create Mock LLM (still needed for controlled responses)
    mock_llm_client = RuleBasedMockLLMClient(
        rules=[],
        default_response=MockLLMOutput(
            content="Default mock response (no rule matched)"
        ),
    )

    # 2. Prepare Configuration for Assistant
    # Use the test server URL for realistic HTTP-level testing
    test_profile_id = "default_assistant_test_profile"
    # Token must be in format <numeric_id>:<secret> for telegram-bot-api-mock
    # Generate a unique token for each test to isolate updates in the shared server
    # bot_id must be a pure positive integer, so use uuid int and take last 9 digits
    unique_bot_id = str(uuid.uuid4().int)[-9:]
    telegram_token = f"{unique_bot_id}:ABC-DEF1234ghIkl-zyx57W2v1u123ew11"

    # ast-grep-ignore: no-dict-any - test config has mixed-type fields matching external schema
    test_config: dict[str, Any] = {
        "telegram_token": telegram_token,
        "telegram_api_base_url": telegram_test_server_session.get_bot_api_url(),
        "allowed_user_ids": [123, 12345],  # Include user_id used in tests
        "developer_chat_id": None,
        "model": "mock-model-for-testing",  # Will be overridden
        "embedding_model": "mock-deterministic-embedder",
        "embedding_dimensions": 10,
        "database_url": str(db_engine.url),  # Use the test DB engine
        "server_url": "http://localhost:8123",  # Test server URL
        "document_storage_path": "/tmp/test_docs",
        "attachment_storage_path": "/tmp/test_attachments",
        "default_service_profile_id": test_profile_id,
        "service_profiles": [
            {
                "id": test_profile_id,
                "description": "Test default profile",
                "processing_config": {
                    "prompts": {"system_prompt": "Test System Prompt"},
                    "calendar_config": {},
                    "timezone": "UTC",
                    "history_compact_at_tokens": 100_000,
                    "history_max_age_hours": 1,
                    "llm_model": "mock-model-for-testing-profile",  # Will be overridden
                    "delegation_security_level": "none",  # Allow tools for tests
                },
                "tools_config": {
                    "mcp_initialization_timeout_seconds": 5,
                },
                "tools_policy": {
                    "default_decision": "deny",
                    "rules": [
                        {
                            "match": {
                                "names": [
                                    "add_or_update_note",
                                    "send_message_to_user",
                                ]
                            },
                            "decision": "allow",
                            "priority": 10,
                        }
                    ],
                },
                "chat_id_to_name_map": {12345: "TestUser"},
                "slash_commands": [],
            }
        ],
        "mcp_config": {"mcpServers": {}},
        "indexing_pipeline_config": {"processors": []},
        "message_batching_config": {
            "strategy": "none",  # This *should* pick NoBatchMessageBatcher
            "delay_seconds": 0,  # If DefaultMessageBatcher is picked, make delay 0
        },
        "llm_parameters": {},
        # Add any other minimal required config keys by Assistant
        "openrouter_api_key": None,
        "gemini_api_key": None,
        "willyweather_api_key": None,
        "willyweather_location_id": None,
    }

    test_config.update(telegram_config_overrides)

    # 3. Instantiate Assistant with LLM Override and Database Engine
    assistant_app = Assistant(
        config=AppConfig.model_validate(test_config),
        llm_client_overrides={test_profile_id: mock_llm_client},
        database_engine=db_engine,  # Pass the actual test engine, not just the URL
    )

    # 4. Setup Dependencies
    # This will create TelegramService, ProcessingService, etc.
    # The TelegramService will use a real Application with a Bot that talks to
    # telegram-test-api server (configured via telegram_api_base_url).
    await assistant_app.setup_dependencies()

    # Ensure TelegramService and its application are created
    assert assistant_app.telegram_service is not None
    assert assistant_app.telegram_service.application is not None

    # Get the real application and bot
    real_application = assistant_app.telegram_service.application
    real_bot = real_application.bot

    # Create a test client for verifying bot responses (for realistic testing)
    # Use fixed IDs that match what tests expect (tests use chat_id=123, user_id=12345)
    telegram_client = telegram_test_server_session.get_client(
        token=telegram_token,
        user_id=12345,
        chat_id=123,
        first_name="TestUser",
        user_name="testuser",
    )

    # Mock the ConfirmationUIManager's request_confirmation method
    # The ConfirmationUIManager is now part of TelegramChatInterface
    assert assistant_app.telegram_service.chat_interface is not None
    # Ensure the chat_interface is indeed a TelegramChatInterface for this mock
    assert isinstance(
        assistant_app.telegram_service.chat_interface, TelegramChatInterface
    )

    # Patch the method on the confirmation_manager instance within TelegramService
    assert assistant_app.telegram_service is not None  # Ensure telegram_service exists
    assert assistant_app.telegram_service.confirmation_manager is not None
    original_request_confirmation = (
        assistant_app.telegram_service.confirmation_manager.request_confirmation
    )
    # Autospecced against the real method, so a call with the wrong signature
    # fails; defaults to no confirmation.
    mock_request_confirmation_method = create_autospec(
        original_request_confirmation, spec_set=True, return_value=False
    )
    assistant_app.telegram_service.confirmation_manager.request_confirmation = (
        mock_request_confirmation_method
    )

    # Also patch the update_handler's confirmation_manager since it has its own reference
    assert assistant_app.telegram_service.update_handler is not None
    assistant_app.telegram_service.update_handler.confirmation_manager.request_confirmation = mock_request_confirmation_method

    # 5. Yield Fixture Components
    # Ensure default_processing_service and its tools_provider are set
    assert assistant_app.default_processing_service is not None
    assert assistant_app.default_processing_service.tools_provider is not None
    assert (
        assistant_app.telegram_service.update_handler is not None
    )  # Changed handler to update_handler

    fixture_tuple = TelegramHandlerTestFixture(
        assistant=assistant_app,
        handler=assistant_app.telegram_service.update_handler,
        bot=real_bot,  # Real bot that talks to telegram-test-api
        mock_llm=mock_llm_client,
        mock_confirmation_manager=mock_request_confirmation_method,
        application=real_application,  # Real application
        processing_service=assistant_app.default_processing_service,
        tools_provider=assistant_app.default_processing_service.tools_provider,
        database=Database(engine=db_engine),
        telegram_client=telegram_client,  # For verifying bot responses
    )
    yield fixture_tuple

    # 6. Teardown
    # Restore original request_confirmation if it was patched
    if (
        assistant_app.telegram_service is not None  # Ensure telegram_service exists
        and assistant_app.telegram_service.confirmation_manager is not None
        and hasattr(
            assistant_app.telegram_service.confirmation_manager, "request_confirmation"
        )
        and assistant_app.telegram_service.confirmation_manager.request_confirmation
        is mock_request_confirmation_method
    ):
        assistant_app.telegram_service.confirmation_manager.request_confirmation = (
            original_request_confirmation
        )

    await assistant_app.stop_services()  # Gracefully stop assistant's services
