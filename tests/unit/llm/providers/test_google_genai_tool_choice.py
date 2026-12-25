"""Unit tests for Google GenAI tool_choice parameter handling.

Tests the tool_choice parameter implementation in GoogleGenAIClient, verifying
that different tool_choice values correctly configure the FunctionCallingConfig.
These cover the generateContent path (``use_interactions_api: false``); the
Interactions mapping is tested in ``test_gemini_interactions.py``.
"""

from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import patch

import pytest
from google.genai import types

from family_assistant.llm import UserMessage
from family_assistant.llm.providers.google_genai_client import GoogleGenAIClient
from family_assistant.tools.types import ToolDefinition
from tests.mocks.recording_async_call import RecordedCall, RecordingAsyncCall


def text_response(text: str) -> types.GenerateContentResponse:
    return types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                content=types.Content(role="model", parts=[types.Part(text=text)])
            )
        ]
    )


async def stream_of(
    *responses: types.GenerateContentResponse,
) -> AsyncIterator[types.GenerateContentResponse]:
    for response in responses:
        yield response


def sent_config(calls: list[RecordedCall]) -> types.GenerateContentConfig:
    """The generation config of the single call made to the SDK."""
    assert len(calls) == 1
    config = calls[0].kwargs["config"]
    assert isinstance(config, types.GenerateContentConfig)
    return config


@pytest.fixture
def google_client() -> GoogleGenAIClient:
    """Create a GoogleGenAIClient instance for testing."""
    return GoogleGenAIClient(
        api_key="test_key_for_unit_tests",
        model="gemini-2.0-flash",
        use_interactions_api=False,
    )


class TestGoogleGenAIToolChoice:
    """Tests for tool_choice parameter handling in Google GenAI client."""

    @pytest.fixture
    def sample_tools(self) -> list[ToolDefinition]:
        """Create sample tool definitions for testing."""
        return [
            {
                "type": "function",
                "function": {
                    "name": "attach_to_response",
                    "description": "Attach file to response",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "filename": {
                                "type": "string",
                                "description": "Name of file",
                            }
                        },
                        "required": ["filename"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "search_calendar",
                    "description": "Search calendar events",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "query": {"type": "string", "description": "Search query"}
                        },
                        "required": ["query"],
                    },
                },
            },
        ]

    # ast-grep-ignore: no-dict-any - Sample messages use generic list[Any] for test flexibility
    @pytest.fixture
    def sample_messages(self) -> list[Any]:
        """Create sample messages for testing."""
        return [UserMessage(content="Hello, can you help me?")]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("tool_choice", "allowed_names"),
        [
            pytest.param("required", [], id="required"),
            pytest.param(
                "attach_to_response", ["attach_to_response"], id="attach_to_response"
            ),
            pytest.param("search_calendar", ["search_calendar"], id="search_calendar"),
        ],
    )
    async def test_forced_tool_choice(
        self,
        google_client: GoogleGenAIClient,
        sample_tools: list[ToolDefinition],
        sample_messages: list[Any],
        tool_choice: str,
        allowed_names: list[str],
    ) -> None:
        """'required' forces any tool; a tool name also restricts the call to it."""
        generate = RecordingAsyncCall(text_response("Tool response"))
        with patch.object(
            google_client.client.aio.models, "generate_content", new=generate
        ):
            await google_client.generate_response(
                sample_messages,
                tools=sample_tools,
                tool_choice=tool_choice,
            )

        config = sent_config(generate.calls)

        assert config.tool_config is not None
        calling_config = config.tool_config.function_calling_config
        assert calling_config is not None
        assert calling_config.mode == types.FunctionCallingConfigMode.ANY
        assert (calling_config.allowed_function_names or []) == allowed_names

        assert config.tools
        assert config.automatic_function_calling is not None
        assert config.automatic_function_calling.disable is True

    @pytest.mark.asyncio
    async def test_tool_choice_auto_no_restrictive_config(
        self,
        google_client: GoogleGenAIClient,
        sample_tools: list[ToolDefinition],
        sample_messages: list[Any],
    ) -> None:
        """Test that tool_choice='auto' doesn't set restrictive tool config."""
        generate = RecordingAsyncCall(text_response("Tool response"))
        with patch.object(
            google_client.client.aio.models, "generate_content", new=generate
        ):
            # Call generate_response with tool_choice="auto" (default)
            await google_client.generate_response(
                sample_messages,
                tools=sample_tools,
                tool_choice="auto",
            )

            config = sent_config(generate.calls)

            # "auto" relies on the model's default behaviour
            assert (
                config.tool_config is None
                or config.tool_config.function_calling_config is None
            )

    @pytest.mark.asyncio
    async def test_tool_choice_none(
        self,
        google_client: GoogleGenAIClient,
        sample_tools: list[ToolDefinition],
        sample_messages: list[Any],
    ) -> None:
        """Test that tool_choice='none' sets mode NONE and sends no tools."""
        generate = RecordingAsyncCall(text_response("Text only response"))
        with patch.object(
            google_client.client.aio.models, "generate_content", new=generate
        ):
            # Call generate_response with tool_choice="none"
            await google_client.generate_response(
                sample_messages,
                tools=sample_tools,
                tool_choice="none",
            )

            config = sent_config(generate.calls)

            # Verify tool_config is set with mode NONE
            assert config.tool_config is not None
            assert config.tool_config.function_calling_config is not None

            assert (
                config.tool_config.function_calling_config.mode
                == types.FunctionCallingConfigMode.NONE
            )
            assert not config.tools

    @pytest.mark.asyncio
    async def test_tool_choice_with_empty_tools_list(
        self,
        google_client: GoogleGenAIClient,
        sample_messages: list[Any],
    ) -> None:
        """Test tool_choice behavior when no tools are provided."""
        generate = RecordingAsyncCall(text_response("Response without tools"))
        with patch.object(
            google_client.client.aio.models, "generate_content", new=generate
        ):
            # Call generate_response without tools
            await google_client.generate_response(
                sample_messages,
                tools=[],
                tool_choice="required",
            )

            config = sent_config(generate.calls)

            # When tools are empty, config.tools should be empty/None
            assert config.tools is None or len(config.tools) == 0


class TestGoogleGenAIToolChoiceStreaming:
    """Tests for tool_choice parameter in streaming mode."""

    @pytest.fixture
    def sample_tools(self) -> list[ToolDefinition]:
        """Create sample tool definitions for testing."""
        return [
            {
                "type": "function",
                "function": {
                    "name": "test_tool",
                    "description": "A test tool",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "param": {"type": "string", "description": "A parameter"}
                        },
                        "required": ["param"],
                    },
                },
            }
        ]

    @pytest.fixture
    def sample_messages(self) -> list[Any]:
        """Create sample messages for testing."""
        return [UserMessage(content="Hello")]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("tool_choice", "mode", "allowed_names"),
        [
            pytest.param(
                "required", types.FunctionCallingConfigMode.ANY, [], id="required"
            ),
            pytest.param(
                "test_tool",
                types.FunctionCallingConfigMode.ANY,
                ["test_tool"],
                id="test_tool",
            ),
            pytest.param("none", types.FunctionCallingConfigMode.NONE, [], id="none"),
        ],
    )
    async def test_stream_tool_choice(
        self,
        google_client: GoogleGenAIClient,
        sample_tools: list[ToolDefinition],
        sample_messages: list[Any],
        tool_choice: str,
        mode: types.FunctionCallingConfigMode,
        allowed_names: list[str],
    ) -> None:
        """Test that each tool_choice configures function calling when streaming."""
        stream = RecordingAsyncCall(stream_of(text_response("Streamed")))
        with patch.object(
            google_client.client.aio.models, "generate_content_stream", new=stream
        ):
            async for _ in google_client.generate_response_stream(
                sample_messages,
                tools=sample_tools,
                tool_choice=tool_choice,
            ):
                pass

        config = sent_config(stream.calls)

        assert config.tool_config is not None
        calling_config = config.tool_config.function_calling_config
        assert calling_config is not None
        assert calling_config.mode == mode
        assert (calling_config.allowed_function_names or []) == allowed_names
