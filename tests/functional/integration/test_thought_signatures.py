"""Functional tests for thought signature round-trip through ProcessingService."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast
from zoneinfo import ZoneInfo

import pytest

from family_assistant.config_models import AppConfig, ToolsConfig
from family_assistant.delegation_security import DelegationSecurityLevel
from family_assistant.llm import LLMOutput, ToolCallFunction, ToolCallItem
from family_assistant.llm.google_types import (
    GeminiProviderMetadata,
    GeminiThoughtSignature,
)
from family_assistant.llm.messages import AssistantMessage
from family_assistant.processing import ProcessingService, ProcessingServiceConfig
from family_assistant.storage.database import Database
from family_assistant.tools.infrastructure import LocalToolsProvider
from family_assistant.tools.metadata import (
    ToolRegistration,
    ToolTag,
    make_local_tool_metadata,
)
from tests.mocks.mock_llm import MatcherArgs, RuleBasedMockLLMClient

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine

    from family_assistant.tools.types import ToolDefinition


def _thought_signature_bytes(provider_metadata: object) -> bytes | None:
    """Decode a tool call's thought signature from either form the Google client accepts."""
    if isinstance(provider_metadata, dict):
        provider_metadata = GeminiProviderMetadata.from_dict(
            cast("dict[str, Any]", provider_metadata)
        )
    if (
        isinstance(provider_metadata, GeminiProviderMetadata)
        and provider_metadata.thought_signature
    ):
        return provider_metadata.thought_signature.to_google_format()
    return None


async def _test_tool(query: str) -> str:
    return f"Tool executed successfully: {query}"


def _build_processing_service(llm_client: RuleBasedMockLLMClient) -> ProcessingService:
    registration = ToolRegistration(
        definition=cast(
            "ToolDefinition",
            {
                "type": "function",
                "function": {
                    "name": "test_tool",
                    "description": "A test tool",
                    "parameters": {
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                    },
                },
            },
        ),
        implementation=_test_tool,
        metadata=make_local_tool_metadata([ToolTag.READ_ONLY, ToolTag.OUTPUT_TRUSTED]),
    )
    config = ProcessingServiceConfig(
        prompts={"system_prompt": "You are a helpful assistant."},
        timezone=ZoneInfo("UTC"),
        history_compact_at_tokens=100_000,
        history_max_age_hours=24,
        tools_config=ToolsConfig(),
        delegation_security_level=DelegationSecurityLevel.CONFIRM,
        id="test_profile",
    )
    return ProcessingService(
        llm_client=llm_client,
        tools_provider=LocalToolsProvider(registrations=[registration]),
        service_config=config,
        context_providers=[],
        server_url="http://testserver",
        app_config=AppConfig(),
    )


@pytest.mark.asyncio
async def test_thought_signatures_persist_and_roundtrip(
    db_engine: AsyncEngine,
) -> None:
    """Test that thought signatures are persisted to database and reconstructed on next call."""
    thought_sig = GeminiThoughtSignature(b"mock_thought_123")
    first_response = LLMOutput(
        content="I'll use the test tool",
        tool_calls=[
            ToolCallItem(
                id="call_1",
                type="function",
                function=ToolCallFunction(
                    name="test_tool",
                    arguments='{"query": "test"}',
                ),
                provider_metadata=GeminiProviderMetadata(thought_signature=thought_sig),
            )
        ],
    )
    second_response = LLMOutput(content="Tool executed successfully")

    def _has_no_tool_messages(args: MatcherArgs) -> bool:
        return not any(m.role == "tool" for m in args["messages"])

    mock_llm = RuleBasedMockLLMClient(
        rules=[(_has_no_tool_messages, first_response)],
        default_response=second_response,
    )
    processing_service = _build_processing_service(mock_llm)

    db_context = Database(db_engine)
    result = await processing_service.handle_chat_interaction(
        db_context=db_context,
        interface_type="test",
        conversation_id="test_conv_123",
        trigger_content_parts=[{"type": "text", "text": "Use test tool"}],
        trigger_interface_message_id="msg_1",
        user_name="Test User",
    )

    assert result.assistant_message_internal_id is not None

    stored_messages = await db_context.message_history.get_recent(
        interface_type="test",
        conversation_id="test_conv_123",
        limit=10,
    )
    assistant_msg = next(
        (msg for msg in stored_messages if msg.role == "assistant" and msg.tool_calls),
        None,
    )
    assert assistant_msg is not None
    assert isinstance(assistant_msg.provider_metadata, GeminiProviderMetadata)
    assert assistant_msg.provider_metadata.thought_signature is not None
    assert (
        assistant_msg.provider_metadata.thought_signature.to_google_format()
        == b"mock_thought_123"
    )

    # The follow-up call after the tool ran hands the signature back to the
    # model on the tool call it belongs to, which is where the Google client
    # reads it from when building the request.
    calls = mock_llm.get_calls()
    assert len(calls) == 2
    replayed_tool_calls = {
        tool_call.id: tool_call
        for message in calls[1]["kwargs"]["messages"]
        if isinstance(message, AssistantMessage) and message.tool_calls
        for tool_call in message.tool_calls
    }
    assert "call_1" in replayed_tool_calls
    assert (
        _thought_signature_bytes(replayed_tool_calls["call_1"].provider_metadata)
        == b"mock_thought_123"
    )


@pytest.mark.asyncio
async def test_thought_signatures_without_tool_calls(
    db_engine: AsyncEngine,
) -> None:
    """Test that thought signatures are preserved for responses without tool calls."""
    thought_sig = GeminiThoughtSignature(b"mock_thought_456")
    mock_llm = RuleBasedMockLLMClient(
        rules=[],
        default_response=LLMOutput(
            content="Here's my response",
            provider_metadata=GeminiProviderMetadata(thought_signature=thought_sig),
        ),
    )
    processing_service = _build_processing_service(mock_llm)

    db_context = Database(db_engine)
    result = await processing_service.handle_chat_interaction(
        db_context=db_context,
        interface_type="test",
        conversation_id="test_conv_456",
        trigger_content_parts=[{"type": "text", "text": "Simple question"}],
        trigger_interface_message_id="msg_2",
        user_name="Test User",
    )

    assert result.assistant_message_internal_id is not None

    stored_messages = await db_context.message_history.get_recent(
        interface_type="test",
        conversation_id="test_conv_456",
        limit=10,
    )
    assistant_msg = next(
        (msg for msg in stored_messages if msg.role == "assistant"),
        None,
    )
    assert assistant_msg is not None
    assert isinstance(assistant_msg.provider_metadata, GeminiProviderMetadata)
    assert assistant_msg.provider_metadata.thought_signature is not None
    assert (
        assistant_msg.provider_metadata.thought_signature.to_google_format()
        == b"mock_thought_456"
    )
