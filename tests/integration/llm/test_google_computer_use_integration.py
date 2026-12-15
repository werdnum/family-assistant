"""Integration tests for the Gemini Computer Use profile."""

import logging
import os
import socket
from collections.abc import AsyncGenerator
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from google.genai import types
from sqlalchemy.ext.asyncio import AsyncEngine

from family_assistant.assistant import Assistant
from family_assistant.config_models import AppConfig
from family_assistant.llm.messages import AssistantMessage, UserMessage
from family_assistant.llm.model_selection import ResolvedModelSelection
from family_assistant.llm.providers.google_genai_client import GoogleGenAIClient
from family_assistant.storage.database import Database
from family_assistant.tools.computer_use import (
    BrowserSession,
    close_browser_session,
    computer_use_click,
    computer_use_navigate,
    get_browser_session,
)
from family_assistant.tools.types import ToolDefinition, ToolExecutionContext

logger = logging.getLogger(__name__)

# All tests in this module require either a valid GEMINI_API_KEY or a real
# browser environment. Exclude from default CI backend runs.
pytestmark = pytest.mark.llm_integration


@pytest.fixture
def require_internet() -> None:
    """Skip browser navigation tests when the external site is unreachable."""
    try:
        with socket.create_connection(("example.com", 80), timeout=3):
            pass
    except OSError:
        pytest.skip(
            "No external network access (required for browser navigation tests)"
        )


@pytest.fixture
async def gemini_client() -> AsyncGenerator[GoogleGenAIClient]:
    """Create a GoogleGenAIClient instance for testing."""
    api_key = os.getenv("GEMINI_API_KEY", "dummy_key")
    # Use gemini-3.8-flash with explicit enable_computer_use flag
    client = GoogleGenAIClient(
        api_key=api_key,
        model="gemini-3.8-flash",
        enable_url_context=False,
        enable_google_search=False,
        enable_computer_use=True,
    )
    yield client
    await client.close()


def _browser_exec_context(
    conversation_id: str, db_context: Database
) -> ToolExecutionContext:
    """A top-level turn's context, outside any tool-call batch."""
    return ToolExecutionContext(
        interface_type="test",
        conversation_id=conversation_id,
        user_name="test_user",
        turn_id=None,
        db_context=db_context,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )


@pytest.fixture
def mock_exec_context(db_engine: AsyncEngine) -> ToolExecutionContext:
    """A ToolExecutionContext for driving the browser tools directly."""
    return _browser_exec_context("test-conversation", Database(engine=db_engine))


class _RecordingGenerateContent:
    """Stands in for the SDK's async generate_content, returning a fixed response."""

    def __init__(self, response: types.GenerateContentResponse) -> None:
        self.response = response
        self.calls: list[dict[str, object]] = []

    async def __call__(self, **kwargs: object) -> types.GenerateContentResponse:
        self.calls.append(kwargs)
        return self.response


@pytest.fixture
async def browser_session(
    mock_exec_context: ToolExecutionContext,
) -> AsyncGenerator[BrowserSession]:
    """Create and cleanup a browser session for testing."""
    session = await get_browser_session(mock_exec_context)
    yield session
    await close_browser_session(mock_exec_context)


@pytest.mark.llm_integration
@pytest.mark.asyncio
async def test_computer_use_tool_injection(gemini_client: GoogleGenAIClient) -> None:
    """Test that the Computer Use tool is injected when enable_computer_use is True."""

    # Verify the enable_computer_use flag is set
    assert gemini_client.enable_computer_use

    # We want to verify that `tools` in the config contains the ComputerUse tool
    generate_content = _RecordingGenerateContent(
        types.GenerateContentResponse(
            candidates=[
                types.Candidate(
                    content=types.Content(
                        role="model", parts=[types.Part(text="Response")]
                    )
                )
            ]
        )
    )
    with patch.object(
        gemini_client.client.aio.models, "generate_content", new=generate_content
    ):
        # Call generate_response with some dummy messages
        messages = [UserMessage(content="Navigate to google.com")]

        # We pass some dummy tools to verify filtering logic too
        dummy_tools: list[ToolDefinition] = [
            {
                "type": "function",
                "function": {
                    "name": "click",  # Should be filtered out
                    "description": "Manual click",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "other_tool",  # Should be kept
                    "description": "Some other tool",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
        ]

        await gemini_client.generate_response(messages, tools=dummy_tools)

        # Verify arguments passed to generate_content
        assert len(generate_content.calls) == 1
        config = generate_content.calls[0].get("config")
        assert config is not None
        assert isinstance(config, types.GenerateContentConfig)

        # Check tools
        tools_passed = config.tools
        assert tools_passed is not None

        # Verify ComputerUse tool is present
        has_computer_use = False
        for tool in tools_passed:
            # Use isinstance for proper type narrowing
            if isinstance(tool, types.Tool) and tool.computer_use:
                has_computer_use = True
                assert (
                    tool.computer_use.environment
                    == types.Environment.ENVIRONMENT_BROWSER
                )
                assert tool.computer_use.enable_prompt_injection_detection is True
                break

        assert has_computer_use, (
            f"Computer Use tool was not injected. Tools: {tools_passed}"
        )

        # Verify manual 'click' was filtered out, but 'other_tool' remains
        has_click = False
        has_other_tool = False

        for tool in tools_passed:
            # Use isinstance for proper type narrowing
            if isinstance(tool, types.Tool) and tool.function_declarations:
                for func in tool.function_declarations:
                    if func.name == "click":
                        has_click = True
                    if func.name == "other_tool":
                        has_other_tool = True

        assert not has_click, "Manual 'click' tool definition should be filtered out"
        assert has_other_tool, "'other_tool' should be preserved"


@pytest.mark.llm_integration
@pytest.mark.asyncio
async def test_computer_use_end_to_end_flow(gemini_client: GoogleGenAIClient) -> None:
    """Test the end-to-end flow of tool calling and response handling with Computer Use."""
    # This test verifies that the client correctly processes a Computer Use function call
    # and prepares the next request.

    # 1. The model returns a 'click' call
    generate_content = _RecordingGenerateContent(
        types.GenerateContentResponse(
            candidates=[
                types.Candidate(
                    content=types.Content(
                        role="model",
                        parts=[
                            types.Part(
                                function_call=types.FunctionCall(
                                    name="click",
                                    args={"x": 500, "y": 300},
                                    id="call_123",
                                )
                            )
                        ],
                    )
                )
            ],
            usage_metadata=types.GenerateContentResponseUsageMetadata(),
        )
    )
    with patch.object(
        gemini_client.client.aio.models, "generate_content", new=generate_content
    ):
        # Execute
        messages = [UserMessage(content="Click the button")]
        response = await gemini_client.generate_response(messages)

        # Verify we got a tool call
        assert response.tool_calls is not None
        assert len(response.tool_calls) == 1
        tool_call = response.tool_calls[0]
        assert tool_call.function.name == "click"
        assert tool_call.function.arguments == {"x": 500, "y": 300}


@pytest.mark.llm_integration
@pytest.mark.skipif(
    os.getenv("GEMINI_API_KEY") is None, reason="Requires GEMINI_API_KEY"
)
@pytest.mark.asyncio
async def test_real_gemini_computer_use_protocol() -> None:
    """
    Test against the real Gemini API to verify the protocol works.

    This test sends a request to the real model (if key is present) and verifies
    it doesn't crash when configured with Computer Use.
    """
    api_key = os.environ["GEMINI_API_KEY"]
    client = GoogleGenAIClient(
        api_key=api_key,
        model="gemini-3.8-flash",
        enable_computer_use=True,
    )

    try:
        # We don't need to actually execute a browser action here (that's heavy),
        # but we want to verify the model accepts our tool configuration.
        # We'll ask it something that *might* trigger a tool call or at least a text response.
        messages = [UserMessage(content="What is the current time?")]

        # We pass no extra tools, relying on the auto-injection
        response = await client.generate_response(messages)

        # We just want to ensure we got a valid response (text or tool call)
        # and no API error about invalid tool configuration.
        assert response.content is not None or response.tool_calls is not None

    finally:
        await client.close()


# --- Integration tests that test the actual tool code ---


class TestComputerUseTools:
    """Integration tests for Computer Use tool functions with real Playwright."""

    @pytest.mark.asyncio
    async def test_browser_session_lifecycle(
        self, mock_exec_context: ToolExecutionContext
    ) -> None:
        """Test that browser sessions are properly created and cleaned up."""
        # Get a session
        session1 = await get_browser_session(mock_exec_context)
        assert session1 is not None
        assert session1.page is None  # Not initialized until ensure_page()

        # Same context should return same session
        session2 = await get_browser_session(mock_exec_context)
        assert session1 is session2

        # Ensure page creates browser resources
        page = await session1.ensure_page()
        assert page is not None
        assert session1.browser is not None
        assert session1.context is not None
        assert session1.playwright is not None

        # Cleanup
        await close_browser_session(mock_exec_context)

        # Session should be removed
        session3 = await get_browser_session(mock_exec_context)
        assert session3 is not session1

        # Cleanup the new session
        await close_browser_session(mock_exec_context)

    @pytest.mark.asyncio
    async def test_navigate_tool(
        self,
        require_internet: None,
        mock_exec_context: ToolExecutionContext,
        browser_session: BrowserSession,
    ) -> None:
        """Test navigation to a URL using the actual tool function."""
        # Navigate to example.com
        result = await computer_use_navigate(mock_exec_context, "https://example.com")

        # Verify we got a ToolResult with URL and screenshot
        assert result is not None
        assert result.data is not None
        assert isinstance(result.data, dict)
        assert "url" in result.data
        assert "example.com" in result.data["url"]

        # Verify we got a screenshot attachment
        assert result.attachments is not None
        assert len(result.attachments) == 1
        attachment = result.attachments[0]
        assert attachment.mime_type == "image/png"
        assert attachment.content is not None
        assert len(attachment.content) > 0

        # Verify we're on the right page
        page = await browser_session.ensure_page()
        assert "example.com" in page.url

    @pytest.mark.asyncio
    async def test_navigate_adds_protocol(
        self,
        require_internet: None,
        mock_exec_context: ToolExecutionContext,
        browser_session: BrowserSession,
    ) -> None:
        """Test that navigate adds https:// if protocol is missing."""
        # Navigate without protocol
        result = await computer_use_navigate(mock_exec_context, "example.com")

        assert result is not None
        assert result.data is not None
        assert isinstance(result.data, dict)
        assert result.data["url"].startswith("https://")

        # Verify the URL has https
        page = await browser_session.ensure_page()
        assert page.url.startswith("https://")

    @pytest.mark.asyncio
    async def test_click_tool(
        self,
        require_internet: None,
        mock_exec_context: ToolExecutionContext,
        browser_session: BrowserSession,
    ) -> None:
        """Test clicking at coordinates using the actual tool function."""
        # First navigate to a page
        await computer_use_navigate(mock_exec_context, "https://example.com")

        # Click at the center of the screen (normalized coordinates)
        result = await computer_use_click(mock_exec_context, x=500, y=500)

        # Verify we got a ToolResult with URL and screenshot
        assert result is not None
        assert result.data is not None
        assert isinstance(result.data, dict)
        assert "url" in result.data

        # Verify we got a screenshot attachment
        assert result.attachments is not None
        assert len(result.attachments) == 1
        attachment = result.attachments[0]
        assert attachment.mime_type == "image/png"
        assert attachment.content is not None
        assert len(attachment.content) > 0


@pytest.mark.llm_integration
@pytest.mark.skipif(
    os.getenv("GEMINI_API_KEY") is None, reason="Requires GEMINI_API_KEY"
)
@pytest.mark.asyncio
async def test_computer_use_browser_navigation_e2e(db_engine: AsyncEngine) -> None:
    """
    End-to-end integration test of browser automation with Gemini Computer Use.

    This test uses the full Assistant/ProcessingService stack to verify:
    1. LLM receives a task and decides what browser actions to take
    2. ProcessingService executes tools through LocalToolsProvider
    3. Tool results (screenshots) are sent back to the LLM
    4. Loop continues until task completion

    The task: Navigate to example.com and report the page heading.
    """
    api_key = os.environ["GEMINI_API_KEY"]

    # Create a browser profile configuration for testing
    test_profile_id = "browser_test_profile"
    # ast-grep-ignore: no-dict-any - Test configuration for AppConfig
    test_config: dict[str, Any] = {
        "gemini_api_key": api_key,
        "database_url": str(db_engine.url),
        "default_service_profile_id": test_profile_id,
        "service_profiles": [
            {
                "id": test_profile_id,
                "description": "Browser test profile with computer use",
                "processing_config": {
                    "provider": "google",
                    "llm_model": "gemini-3.8-flash",
                    "enable_computer_use": True,
                    "max_iterations": 15,
                    "prompts": {
                        "system_prompt": (
                            "You are a browser automation assistant. "
                            "Use the browser tools to navigate and interact with web pages."
                        )
                    },
                    "timezone": "UTC",
                    "history_compact_at_tokens": 100_000,
                    "history_max_age_hours": 1,
                    "delegation_security_level": "unrestricted",
                },
                "tools_config": {},
                "tools_policy": {
                    "default_decision": "deny",
                    "rules": [
                        {
                            "match": {
                                "names": [
                                    "click",
                                    "double_click",
                                    "triple_click",
                                    "middle_click",
                                    "right_click",
                                    "mouse_down",
                                    "mouse_up",
                                    "move",
                                    "type",
                                    "press_key",
                                    "key_down",
                                    "key_up",
                                    "hotkey",
                                    "scroll",
                                    "drag_and_drop",
                                    "navigate",
                                    "go_back",
                                    "go_forward",
                                    "take_screenshot",
                                    "wait",
                                ]
                            },
                            "decision": "allow",
                            "priority": 10,
                        }
                    ],
                },
            }
        ],
        "mcp_config": {"mcpServers": {}},
        # Minimal config for other required fields
        "telegram_enabled": False,
        "telegram_token": None,
        "allowed_user_ids": [],
        "developer_chat_id": None,
        "model": "gemini-3.8-flash",
        "embedding_model": "mock-deterministic-embedder",
        "embedding_dimensions": 10,
        "server_url": "http://localhost:8000",
        "document_storage_path": "/tmp/test_docs",
        "attachment_storage_path": "/tmp/test_attachments",
        "indexing_pipeline_config": {"processors": []},
        "message_batching_config": {"strategy": "none", "delay_seconds": 0},
        "llm_parameters": {},
    }

    # Create Assistant with the test configuration
    assistant = Assistant(
        config=AppConfig.model_validate(test_config),
        database_engine=db_engine,
    )

    try:
        # Setup dependencies (creates ProcessingService, tools_provider, etc.)
        await assistant.setup_dependencies()

        assert assistant.default_processing_service is not None
        processing_service = assistant.default_processing_service

        # Create a database context for the test
        db_context = Database(engine=db_engine)
        # Process the user's request through the full stack
        # The ProcessingService will handle the LLM → tool → result loop
        (
            turn_messages,
            reasoning_info,
            attachment_ids,
        ) = await processing_service.process_message(
            db_context=db_context,
            messages=[
                UserMessage(
                    content=(
                        "Navigate to https://example.com and tell me what the "
                        "main heading (h1) on the page says. "
                        "Use the browser tools to navigate there."
                    ),
                )
            ],
            interface_type="test",
            conversation_id="e2e-browser-test",
            user_name="TestUser",
            turn_id="turn-1",
            chat_interface=None,
            llm_client=processing_service.llm_client,
            model_selection=ResolvedModelSelection.unselected(None),
        )

        # Find the final assistant response
        final_response = None
        for msg in reversed(turn_messages):
            if isinstance(msg, AssistantMessage) and msg.content:
                final_response = msg.content
                break

        logger.info(f"Final response: {final_response}")
        logger.info(f"Total messages in turn: {len(turn_messages)}")

        # Verify the task was completed - response should mention "Example Domain"
        assert final_response is not None, "No final assistant response received"
        assert "Example Domain" in final_response, (
            f"Expected 'Example Domain' in response, got: {final_response}"
        )

    finally:
        # Cleanup: close any browser sessions
        # The conversation_id used by ProcessingService for tool context
        await close_browser_session(
            _browser_exec_context("e2e-browser-test", Database(engine=db_engine))
        )

        # Shutdown assistant
        await assistant.stop_services()


@pytest.mark.llm_integration
@pytest.mark.skipif(
    os.getenv("GEMINI_API_KEY") is None, reason="Requires GEMINI_API_KEY"
)
@pytest.mark.asyncio
async def test_grab_screenshot_of_website(db_engine: AsyncEngine) -> None:
    """
    Test the 'grab a screenshot of website X' use case.

    This is a core use case for Computer Use: user asks to take a screenshot
    of a website and the system returns the screenshot in attachments.

    Verifies:
    1. User can request a screenshot of a website
    2. ProcessingService correctly executes browser tools
    3. Screenshot is captured and returned as an attachment
    """
    api_key = os.environ["GEMINI_API_KEY"]

    test_profile_id = "screenshot_test_profile"
    # ast-grep-ignore: no-dict-any - Test configuration for AppConfig
    test_config: dict[str, Any] = {
        "gemini_api_key": api_key,
        "database_url": str(db_engine.url),
        "default_service_profile_id": test_profile_id,
        "service_profiles": [
            {
                "id": test_profile_id,
                "description": "Screenshot test profile with computer use",
                "processing_config": {
                    "provider": "google",
                    "llm_model": "gemini-3.8-flash",
                    "enable_computer_use": True,
                    "max_iterations": 10,
                    "prompts": {
                        "system_prompt": (
                            "You are a browser automation assistant. "
                            "Use the browser tools to navigate and take screenshots."
                        )
                    },
                    "timezone": "UTC",
                    "history_compact_at_tokens": 100_000,
                    "history_max_age_hours": 1,
                    "delegation_security_level": "unrestricted",
                },
                "tools_config": {},
                "tools_policy": {
                    "default_decision": "deny",
                    "rules": [
                        {
                            "match": {
                                "names": [
                                    "click",
                                    "double_click",
                                    "triple_click",
                                    "middle_click",
                                    "right_click",
                                    "mouse_down",
                                    "mouse_up",
                                    "move",
                                    "type",
                                    "press_key",
                                    "key_down",
                                    "key_up",
                                    "hotkey",
                                    "scroll",
                                    "drag_and_drop",
                                    "navigate",
                                    "go_back",
                                    "go_forward",
                                    "take_screenshot",
                                    "wait",
                                ]
                            },
                            "decision": "allow",
                            "priority": 10,
                        }
                    ],
                },
            }
        ],
        "mcp_config": {"mcpServers": {}},
        "telegram_enabled": False,
        "telegram_token": None,
        "allowed_user_ids": [],
        "developer_chat_id": None,
        "model": "gemini-3.8-flash",
        "embedding_model": "mock-deterministic-embedder",
        "embedding_dimensions": 10,
        "server_url": "http://localhost:8000",
        "document_storage_path": "/tmp/test_docs",
        "attachment_storage_path": "/tmp/test_attachments",
        "indexing_pipeline_config": {"processors": []},
        "message_batching_config": {"strategy": "none", "delay_seconds": 0},
        "llm_parameters": {},
    }

    assistant = Assistant(
        config=AppConfig.model_validate(test_config),
        database_engine=db_engine,
    )

    try:
        await assistant.setup_dependencies()

        assert assistant.default_processing_service is not None
        processing_service = assistant.default_processing_service

        db_context = Database(engine=db_engine)
        # User asks to take a screenshot of a website
        (
            turn_messages,
            reasoning_info,
            attachment_ids,
        ) = await processing_service.process_message(
            db_context=db_context,
            messages=[
                UserMessage(
                    content=(
                        "Please take a screenshot of https://example.com. "
                        "Navigate to the website and capture what you see."
                    ),
                )
            ],
            interface_type="test",
            conversation_id="screenshot-test",
            user_name="TestUser",
            turn_id="turn-1",
            chat_interface=None,
            llm_client=processing_service.llm_client,
            model_selection=ResolvedModelSelection.unselected(None),
        )

        # Find the final assistant response
        final_response = None
        for msg in reversed(turn_messages):
            if isinstance(msg, AssistantMessage) and msg.content:
                final_response = msg.content
                break

        logger.info(f"Final response: {final_response}")
        logger.info(f"Attachment IDs: {attachment_ids}")
        logger.info(f"Total messages in turn: {len(turn_messages)}")

        # Verify screenshot was taken
        # The attachment_ids list should contain the screenshot attachment
        assert final_response is not None, "No final assistant response received"

        # The response should indicate the screenshot was taken
        # and there should be at least one attachment (the screenshot)
        assert attachment_ids is not None and len(attachment_ids) > 0, (
            f"Expected screenshot attachment(s), got: {attachment_ids}. "
            f"Response: {final_response}"
        )

        logger.info(
            f"Screenshot test passed: {len(attachment_ids)} attachment(s) captured"
        )

    finally:
        await close_browser_session(
            _browser_exec_context("screenshot-test", Database(engine=db_engine))
        )
        await assistant.stop_services()
