"""Fail-fast and parity behavior tests for the processing module."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from zoneinfo import ZoneInfo

import pytest

from family_assistant.config_loader import load_config
from family_assistant.config_models import AppConfig, ToolsConfig
from family_assistant.delegation_security import DelegationSecurityLevel
from family_assistant.llm import (
    LLMOutput,
    LLMStreamEvent,
    ToolCallFunction,
    ToolCallItem,
)
from family_assistant.llm.decision_factory import DecisionModels
from family_assistant.llm.messages import (
    AssistantMessage,
    ErrorMessage,
    SystemMessage,
    ToolMessage,
    UserMessage,
)
from family_assistant.llm.model_selection import (
    ModelTierClientMissing,
    ModelTierEligibility,
    ModelTierOption,
    ResolvedModelSelection,
)
from family_assistant.processing import ProcessingService, ProcessingServiceConfig
from family_assistant.processing.attachments import AttachmentProcessor
from family_assistant.processing.context import ContextPreparer
from family_assistant.processing.types import ToolExecutionResult
from family_assistant.security.taint import TurnTaintState
from family_assistant.services.attachment_registry import (
    AttachmentMetadata,
    AttachmentRegistry,
)
from family_assistant.storage.database import Database
from family_assistant.tools.types import (
    ToolAttachment,
    ToolCallReviewTurnState,
    ToolResult,
)
from family_assistant.utils.clock import SystemClock
from tests.mocks.fake_decision_model import FakeDecisionModelClient
from tests.mocks.mock_llm import (  # pylint: disable=no-name-in-module
    RuleBasedMockLLMClient,
)
from tests.mocks.recording_async_call import RecordingAsyncCall
from tests.mocks.recording_chat_interface import RecordingChatInterface

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from datetime import datetime
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncEngine

    from family_assistant.interfaces import ChatInterface
    from family_assistant.llm.messages import ContentPartDict
    from family_assistant.storage.database import DatabaseExecutor
    from family_assistant.tools.types import ToolDefinition, ToolExecutionContext


class SimpleToolsProvider:
    async def get_tool_definitions(self) -> list[ToolDefinition]:
        return []

    async def execute_tool(
        self,
        name: str,
        # ast-grep-ignore: no-dict-any - tool args are dynamic
        arguments: dict[str, Any],
        context: ToolExecutionContext,
        call_id: str | None = None,
    ) -> str | ToolResult:
        return ""

    async def close(self) -> None:
        pass


class RecordingContextToolsProvider(SimpleToolsProvider):
    """Records the ToolExecutionContext fields the caller forwarded to a tool call."""

    def __init__(self) -> None:
        self.recorded_chat_interfaces: dict[str, ChatInterface] | None = None
        self.recorded_user_id: str | None = None
        self.recorded_subconversation_id: str | None = None

    async def get_tool_definitions(self) -> list[ToolDefinition]:
        return [
            {
                "type": "function",
                "function": {
                    "name": "example_tool",
                    "description": "Records the context it was called with.",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ]

    async def execute_tool(
        self,
        name: str,
        # ast-grep-ignore: no-dict-any - tool args are dynamic
        arguments: dict[str, Any],
        context: ToolExecutionContext,
        call_id: str | None = None,
    ) -> str | ToolResult:
        del name, arguments, call_id
        self.recorded_chat_interfaces = context.chat_interfaces
        self.recorded_user_id = context.user_id
        self.recorded_subconversation_id = context.subconversation_id
        return "recorded"


class _FixedResultToolsProvider(SimpleToolsProvider):
    """Answers every tool call with the same result."""

    def __init__(self, result: str | ToolResult) -> None:
        self.result = result

    async def execute_tool(
        self,
        name: str,
        # ast-grep-ignore: no-dict-any - tool args are dynamic
        arguments: dict[str, Any],
        context: ToolExecutionContext,
        call_id: str | None = None,
    ) -> str | ToolResult:
        del name, arguments, context, call_id
        return self.result


class _OneAttachmentRegistry(AttachmentRegistry):
    """A registry whose only attachment is the metadata it was given."""

    def __init__(
        self, storage_path: Path, db_engine: AsyncEngine, metadata: AttachmentMetadata
    ) -> None:
        super().__init__(storage_path=str(storage_path), db_engine=db_engine)
        self.metadata = metadata

    async def get_attachment(
        self,
        db_context: DatabaseExecutor,
        attachment_id: str,
        *,
        acting_user_id: str | None,
    ) -> AttachmentMetadata | None:
        del db_context, acting_user_id
        return self.metadata if attachment_id == self.metadata.attachment_id else None


class _UnqueryableAttachmentRegistry(AttachmentRegistry):
    """A registry whose recent-attachments query fails."""

    async def get_recent_attachments_for_conversation(
        self,
        db_context: DatabaseExecutor,
        conversation_id: str,
        max_age: datetime,
        *,
        acting_user_id: str | None,
    ) -> list[AttachmentMetadata]:
        del db_context, conversation_id, max_age, acting_user_id
        raise RuntimeError("attachment context query failed")


class _UnwritableAttachmentRegistry(AttachmentRegistry):
    """A registry that cannot store tool attachments."""

    async def store_and_register_tool_attachment(
        self,
        file_content: bytes,
        filename: str,
        content_type: str,
        tool_name: str,
        description: str | None = None,
        conversation_id: str | None = None,
        message_id: int | None = None,
        owner_user_id: str | None = None,
        # ast-grep-ignore: no-dict-any - mirrors the overridden signature
        metadata: dict[str, Any] | None = None,
        db_context: DatabaseExecutor | None = None,
        *,
        taint_state: TurnTaintState,
    ) -> AttachmentMetadata:
        del file_content, filename, content_type, tool_name, description
        del conversation_id, message_id, owner_user_id, metadata, db_context
        del taint_state
        raise RuntimeError("attachment storage failed")


def _tool_result(call_id: str, auto_attachment_ids: list[str]) -> ToolExecutionResult:
    return ToolExecutionResult(
        stream_event=LLMStreamEvent(
            type="tool_result",
            tool_call_id=call_id,
            tool_result="ok",
        ),
        llm_message=ToolMessage(
            tool_call_id=call_id,
            content="ok",
            name="example_tool",
        ),
        auto_attachment_ids=auto_attachment_ids,
        explicit_attachment_ids=None,
    )


def _make_llm_that_calls_example_tool_once() -> RuleBasedMockLLMClient:
    tool_call = ToolCallItem(
        id="call-recording",
        type="function",
        function=ToolCallFunction(name="example_tool", arguments="{}"),
    )

    # ast-grep-ignore: no-dict-any - mirrors MatcherArgs, the mock LLM's matcher kwargs type
    def has_tool_result(args: dict[str, Any]) -> bool:
        return any(isinstance(message, ToolMessage) for message in args["messages"])

    return RuleBasedMockLLMClient(
        rules=[
            (
                lambda args: not has_tool_result(args),
                LLMOutput(content=None, tool_calls=[tool_call]),
            ),
        ],
        default_response=LLMOutput(content="done"),
    )


def _default_llm() -> RuleBasedMockLLMClient:
    return RuleBasedMockLLMClient(rules=[], default_response=LLMOutput(content="ok"))


def _make_service(
    llm_client: RuleBasedMockLLMClient | None = None,
    max_iterations: int = 5,
) -> ProcessingService:
    config = ProcessingServiceConfig(
        prompts={"system_prompt": "You are a helper."},
        timezone=ZoneInfo("UTC"),
        history_compact_at_tokens=100_000,
        history_max_age_hours=24,
        tools_config=ToolsConfig(),
        delegation_security_level=DelegationSecurityLevel.CONFIRM,
        id="processing_fail_fast_test",
        max_iterations=max_iterations,
    )
    return ProcessingService(
        llm_client=llm_client
        or RuleBasedMockLLMClient(
            rules=[],
            default_response=LLMOutput(content="ok"),
        ),
        tools_provider=SimpleToolsProvider(),
        service_config=config,
        context_providers=[],
        server_url="http://testserver",
        app_config=AppConfig(),
    )


@pytest.mark.asyncio
async def test_a_tier_with_no_client_built_is_an_internal_error_not_a_refusal(
    db_engine: AsyncEngine,
) -> None:
    """A deployment that admits more tiers than it built is a defect, not a no.

    The gate already admitted this tier, so telling the requester to choose
    differently would blame them for something only an operator can fix -- and
    the web layer would render it as a 400 rather than the 500 it is.
    """
    service = _make_service()
    service.service_config.tier_eligibility = ModelTierEligibility(
        default_tier="standard",
        selectable=(ModelTierOption(id="standard", label="Standard"),),
        auto=frozenset({"standard"}),
    )

    with pytest.raises(ModelTierClientMissing, match="standard"):
        await service.handle_chat_interaction(
            db_context=Database(db_engine),
            interface_type="web",
            conversation_id="conversation-missing-tier-client",
            trigger_content_parts=[{"type": "text", "text": "Hello"}],
            trigger_interface_message_id=None,
            user_name="Test User",
        )


@pytest.mark.asyncio
async def test_sync_forwards_chat_interfaces_to_process_message(
    db_engine: AsyncEngine,
) -> None:
    tools_provider = RecordingContextToolsProvider()
    service = _make_service(llm_client=_make_llm_that_calls_example_tool_once())
    service.tools_provider = tools_provider
    service.tool_executor.tools_provider = tools_provider
    web_interface = RecordingChatInterface()

    db_context = Database(db_engine)
    result = await service.handle_chat_interaction(
        db_context=db_context,
        interface_type="test",
        conversation_id="conv_sync_forwarding",
        trigger_content_parts=[{"type": "text", "text": "hello"}],
        trigger_interface_message_id="msg-1",
        user_name="tester",
        chat_interfaces={"web": web_interface},
    )

    assert not result.has_error
    assert tools_provider.recorded_chat_interfaces is not None
    assert tools_provider.recorded_chat_interfaces["web"] is web_interface


@pytest.mark.asyncio
async def test_stream_forwards_user_and_subconversation_to_process_message_stream(
    db_engine: AsyncEngine,
) -> None:
    tools_provider = RecordingContextToolsProvider()
    service = _make_service(llm_client=_make_llm_that_calls_example_tool_once())
    service.tools_provider = tools_provider
    service.tool_executor.tools_provider = tools_provider

    db_context = Database(db_engine)
    events: list[LLMStreamEvent] = []
    async for event in service.handle_chat_interaction_stream(
        db_context=db_context,
        interface_type="test",
        conversation_id="conv_stream_forwarding",
        trigger_content_parts=[{"type": "text", "text": "hello"}],
        trigger_interface_message_id="msg-2",
        user_name="tester",
        user_id="user-123",
        subconversation_id="sub-abc",
    ):
        events.append(event)

    assert not any(event.type == "error" for event in events)
    assert tools_provider.recorded_user_id == "user-123"
    assert tools_provider.recorded_subconversation_id == "sub-abc"

    saved_messages = await db_context.message_history.get_recent(
        interface_type="test",
        conversation_id="conv_stream_forwarding",
        limit=10,
        max_age=timedelta(hours=24),
        processing_profile_id=service.service_config.id,
        subconversation_id="sub-abc",
        current_time=service.clock.now(),
    )
    assert any(
        isinstance(message, ToolMessage) and message.tool_call_id == "call-recording"
        for message in saved_messages
    )


@pytest.mark.asyncio
async def test_sync_persists_errors_as_error_messages(db_engine: AsyncEngine) -> None:
    service = _make_service()

    async def fake_process_message_stream(
        **kwargs: object,
    ) -> AsyncIterator[tuple[LLMStreamEvent, AssistantMessage | None]]:
        # An unreachable yield is what makes this an async generator.
        if False:  # pylint: disable=using-constant-test
            yield (LLMStreamEvent(type="done"), None)
        raise RuntimeError("boom")

    service.process_message_stream = fake_process_message_stream  # type: ignore[method-assign]

    db_context = Database(db_engine)
    result = await service.handle_chat_interaction(
        db_context=db_context,
        interface_type="test",
        conversation_id="conv_sync_error_message",
        trigger_content_parts=[{"type": "text", "text": "hello"}],
        trigger_interface_message_id="msg-3",
        user_name="tester",
    )

    assert result.has_error

    saved_messages = await db_context.message_history.get_recent(
        interface_type="test",
        conversation_id="conv_sync_error_message",
        limit=10,
        max_age=timedelta(hours=24),
        processing_profile_id=service.service_config.id,
        subconversation_id=None,
        current_time=service.clock.now(),
    )
    error_messages = [
        message for message in saved_messages if isinstance(message, ErrorMessage)
    ]
    assert error_messages
    assert any("boom" in (message.error_traceback or "") for message in error_messages)


@pytest.mark.asyncio
async def test_stream_persists_errors_as_error_messages(db_engine: AsyncEngine) -> None:
    service = _make_service()

    async def fake_process_message_stream(
        **kwargs: object,
    ) -> AsyncIterator[tuple[LLMStreamEvent, AssistantMessage | None]]:
        # An unreachable yield is what makes this an async generator.
        if False:  # pylint: disable=using-constant-test
            yield (LLMStreamEvent(type="done"), None)
        raise RuntimeError("stream boom")

    service.process_message_stream = fake_process_message_stream  # type: ignore[method-assign]

    db_context = Database(db_engine)
    events: list[LLMStreamEvent] = []
    async for event in service.handle_chat_interaction_stream(
        db_context=db_context,
        interface_type="test",
        conversation_id="conv_stream_error_message",
        trigger_content_parts=[{"type": "text", "text": "hello"}],
        trigger_interface_message_id="msg-4",
        user_name="tester",
    ):
        events.append(event)

    assert any(event.type == "error" for event in events)

    saved_messages = await db_context.message_history.get_recent(
        interface_type="test",
        conversation_id="conv_stream_error_message",
        limit=10,
        max_age=timedelta(hours=24),
        processing_profile_id=service.service_config.id,
        subconversation_id=None,
        current_time=service.clock.now(),
    )
    error_messages = [
        message for message in saved_messages if isinstance(message, ErrorMessage)
    ]
    assert error_messages
    assert any(
        "stream boom" in (message.error_traceback or "") for message in error_messages
    )


async def test_steer_echo_is_published_only_after_it_is_persisted(
    db_engine: AsyncEngine,
) -> None:
    """A user_input echo must not reach the client before its row is written.

    The web client treats the echo as proof its steering message was delivered
    and stops tracking it for recovery. Publishing before the save would let a
    failed write leave the message existing nowhere -- neither persisted nor
    acted on, and no longer recoverable by the sender.
    """
    service = _make_service()
    steer_text = "actually, focus on tomorrow"

    async def fake_process_message_stream(
        **kwargs: object,
    ) -> AsyncIterator[tuple[LLMStreamEvent, UserMessage | AssistantMessage | None]]:
        yield (
            LLMStreamEvent(type="user_input", content=steer_text, input_id="input-1"),
            UserMessage(content=steer_text),
        )
        yield (
            LLMStreamEvent(type="content", content="done"),
            AssistantMessage(content="done"),
        )

    service.process_message_stream = fake_process_message_stream  # type: ignore[method-assign]

    original_save = service._save_history_message

    async def failing_save(*args: object, **kwargs: object) -> object:
        message = kwargs.get("message")
        if isinstance(message, UserMessage) and message.content == steer_text:
            raise RuntimeError("history write failed")
        return await original_save(*args, **kwargs)  # type: ignore[arg-type]

    service._save_history_message = failing_save  # type: ignore[method-assign]

    events: list[LLMStreamEvent] = []
    async for event in service.handle_chat_interaction_stream(
        db_context=Database(db_engine),
        interface_type="test",
        conversation_id="conv_steer_echo_order",
        trigger_content_parts=[{"type": "text", "text": "hello"}],
        trigger_interface_message_id="msg-echo",
        user_name="tester",
    ):
        events.append(event)

    assert not any(event.type == "user_input" for event in events), (
        "The echo was published even though its row was never written, so the "
        "client would treat an unpersisted message as delivered"
    )
    assert any(event.type == "error" for event in events)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mime_type", "expected_display_type"),
    [
        ("image/png", "image"),
        ("video/mp4", "video"),
        ("audio/mpeg", "audio"),
        ("application/pdf", "document"),
        ("text/plain", "file"),
        (None, "file"),
    ],
)
async def test_done_event_attachment_type_reflects_mime_type(
    mime_type: str | None,
    expected_display_type: str,
    monkeypatch: pytest.MonkeyPatch,
    db_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    """The display type on the stream's done event, not the private helper that fills it in."""

    class SingleToolThenContentLLM:
        def __init__(self) -> None:
            self.call_count = 0

        async def generate_response_stream(
            self,
            *,
            messages: list[object],
            tools: list[dict[str, object]] | None,
            tool_choice: str,
        ) -> AsyncIterator[LLMStreamEvent]:
            self.call_count += 1
            if self.call_count == 1:
                yield LLMStreamEvent(
                    type="tool_call",
                    tool_call=ToolCallItem(
                        id="call-1",
                        type="function",
                        function=ToolCallFunction(name="example_tool", arguments="{}"),
                    ),
                )
                yield LLMStreamEvent(type="done", metadata={})
                return

            yield LLMStreamEvent(type="content", content="final answer")
            yield LLMStreamEvent(type="done", metadata={})

    service = _make_service(llm_client=cast("Any", SingleToolThenContentLLM()))
    monkeypatch.setattr(
        service.tool_executor,
        "execute",
        RecordingAsyncCall(_tool_result("call-1", ["att-1"])),
    )
    service.attachment_processor.attachment_registry = _OneAttachmentRegistry(
        tmp_path,
        db_engine,
        AttachmentMetadata(
            attachment_id="att-1",
            source_type="tool",
            source_id="example_tool",
            # The registry's column is non-null; None stands for a row whose
            # MIME type a caller could not determine.
            mime_type=cast("str", mime_type),
            description="an attachment",
            size=123,
        ),
    )

    done_event = None
    async for event, _message in service.llm_loop.run_stream(
        db_context=Database(db_engine),
        messages=[
            SystemMessage(content="system"),
            UserMessage(content="hello"),
        ],
        interface_type="test",
        conversation_id="conv",
        user_name="tester",
        turn_id="turn",
        chat_interface=None,
        llm_client=service.llm_client,
        model_selection=ResolvedModelSelection.unselected(None),
        processing_service=service,
    ):
        if event.type == "done":
            done_event = event

    assert done_event is not None
    assert done_event.metadata is not None
    attachments = done_event.metadata.get("attachments")
    assert attachments is not None
    assert attachments[0]["type"] == expected_display_type


@pytest.mark.no_db
def test_tool_execution_result_applies_attachment_updates_consistently() -> None:
    result = ToolExecutionResult(
        stream_event=LLMStreamEvent(type="tool_result", tool_call_id="call-1"),
        llm_message=ToolMessage(
            tool_call_id="call-1",
            content="ok",
            name="example_tool",
        ),
        auto_attachment_ids=["auto-1", "auto-2"],
        explicit_attachment_ids=["explicit-1"],
    )
    pending_attachment_ids = ["existing", "auto-1"]

    result.apply_attachment_updates(pending_attachment_ids)

    assert pending_attachment_ids == ["explicit-1"]


@pytest.mark.asyncio
async def test_final_iteration_tool_calls_do_not_raise_processing_error(
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool_call = ToolCallItem(
        id="call_final_iteration",
        type="function",
        function=ToolCallFunction(name="example_tool", arguments='{"x": 1}'),
    )
    llm_client = RuleBasedMockLLMClient(
        rules=[],
        default_response=LLMOutput(content=None, tool_calls=[tool_call]),
    )
    service = _make_service(llm_client=llm_client, max_iterations=1)
    recorded_calls: list[str] = []

    async def recording_execute(*args: object, **kwargs: object) -> ToolExecutionResult:
        del args
        tool_call_item_obj = cast("ToolCallItem", kwargs["tool_call_item_obj"])
        recorded_calls.append(tool_call_item_obj.id)
        raise AssertionError(
            "tool_executor.execute must not run a call skipped by the iteration limit"
        )

    monkeypatch.setattr(service.tool_executor, "execute", recording_execute)

    db_context = Database(db_engine)
    result = await service.handle_chat_interaction(
        db_context=db_context,
        interface_type="test",
        conversation_id="conv_final_iteration_tool_calls",
        trigger_content_parts=[{"type": "text", "text": "hello"}],
        trigger_interface_message_id="msg-final-1",
        user_name="tester",
    )

    assert not result.has_error
    assert recorded_calls == []

    saved_messages = await db_context.message_history.get_recent(
        interface_type="test",
        conversation_id="conv_final_iteration_tool_calls",
        limit=10,
        max_age=timedelta(hours=24),
        processing_profile_id=service.service_config.id,
        subconversation_id=None,
        current_time=service.clock.now(),
    )
    tool_messages = [
        message for message in saved_messages if isinstance(message, ToolMessage)
    ]
    matching = [
        message
        for message in tool_messages
        if message.tool_call_id == "call_final_iteration"
    ]
    assert len(matching) == 1
    assert "not executed" in matching[0].content
    assert "iteration limit" in matching[0].content
    assert matching[0].error_traceback == "max_iterations_reached"


@pytest.mark.asyncio
async def test_sync_fails_fast_when_tool_executor_raises_unexpected_exception(
    db_engine: AsyncEngine,
) -> None:
    tool_call = ToolCallItem(
        id="call_executor_crash_sync",
        type="function",
        function=ToolCallFunction(name="example_tool", arguments='{"x": 1}'),
    )
    llm_client = RuleBasedMockLLMClient(
        rules=[],
        default_response=LLMOutput(content=None, tool_calls=[tool_call]),
    )
    service = _make_service(llm_client=llm_client, max_iterations=3)
    service.tool_executor.execute = RecordingAsyncCall(  # type: ignore[method-assign]
        RuntimeError("unexpected tool executor crash")
    )

    db_context = Database(db_engine)
    result = await service.handle_chat_interaction(
        db_context=db_context,
        interface_type="test",
        conversation_id="conv_executor_crash_sync",
        trigger_content_parts=[{"type": "text", "text": "hello"}],
        trigger_interface_message_id="msg-executor-crash-sync",
        user_name="tester",
    )

    assert result.has_error
    assert result.error_traceback is not None
    assert "unexpected tool executor crash" in result.error_traceback

    saved_messages = await db_context.message_history.get_recent(
        interface_type="test",
        conversation_id="conv_executor_crash_sync",
        limit=10,
        max_age=timedelta(hours=24),
        processing_profile_id=service.service_config.id,
        subconversation_id=None,
        current_time=service.clock.now(),
    )
    assert any(isinstance(message, ErrorMessage) for message in saved_messages)


@pytest.mark.asyncio
async def test_stream_emits_error_when_tool_executor_raises_unexpected_exception(
    db_engine: AsyncEngine,
) -> None:
    tool_call = ToolCallItem(
        id="call_executor_crash_stream",
        type="function",
        function=ToolCallFunction(name="example_tool", arguments='{"x": 1}'),
    )
    llm_client = RuleBasedMockLLMClient(
        rules=[],
        default_response=LLMOutput(content=None, tool_calls=[tool_call]),
    )
    service = _make_service(llm_client=llm_client, max_iterations=3)
    service.tool_executor.execute = RecordingAsyncCall(  # type: ignore[method-assign]
        RuntimeError("unexpected tool executor crash")
    )

    db_context = Database(db_engine)
    events: list[LLMStreamEvent] = []
    async for event in service.handle_chat_interaction_stream(
        db_context=db_context,
        interface_type="test",
        conversation_id="conv_executor_crash_stream",
        trigger_content_parts=[{"type": "text", "text": "hello"}],
        trigger_interface_message_id="msg-executor-crash-stream",
        user_name="tester",
    ):
        events.append(event)

    assert any(event.type == "error" for event in events)

    saved_messages = await db_context.message_history.get_recent(
        interface_type="test",
        conversation_id="conv_executor_crash_stream",
        limit=10,
        max_age=timedelta(hours=24),
        processing_profile_id=service.service_config.id,
        subconversation_id=None,
        current_time=service.clock.now(),
    )
    assert any(isinstance(message, ErrorMessage) for message in saved_messages)


@pytest.mark.no_db
@pytest.mark.asyncio
async def test_context_aggregate_context_raises_on_provider_failure() -> None:
    class BrokenProvider:
        name = "broken-provider"

        async def get_context_fragments(self, acting_user_id: str | None) -> list[str]:
            raise RuntimeError("provider failed")

    config = ProcessingServiceConfig(
        prompts={},
        timezone=ZoneInfo("UTC"),
        history_compact_at_tokens=100_000,
        history_max_age_hours=24,
        tools_config=ToolsConfig(),
        delegation_security_level=DelegationSecurityLevel.CONFIRM,
        id="context-fail-fast",
    )
    preparer = ContextPreparer(
        context_providers=[BrokenProvider()],
        config=config,
        clock=SystemClock(),
    )

    with pytest.raises(
        RuntimeError,
        match="Context provider 'broken-provider' failed to provide fragments",
    ):
        await preparer.aggregate_context(acting_user_id=None)


@pytest.mark.no_db
def test_render_system_prompt_raises_on_unknown_placeholder() -> None:
    service = _make_service()
    service.service_config.prompts["system_prompt"] = (
        "Link: {server_url}/automations/{automation_id}"
    )

    with pytest.raises(
        ValueError,
        match="System prompt template contains unknown placeholders: automation_id",
    ):
        service.format_system_prompt(user_name="tester")


@pytest.mark.no_db
def test_render_system_prompt_allows_escaped_literal_braces() -> None:
    service = _make_service()
    service.service_config.prompts["system_prompt"] = (
        "Link: {server_url}/automations/{{automation_id}}"
    )

    rendered_prompt = service.format_system_prompt(user_name="tester")

    assert "http://testserver/automations/{automation_id}" in rendered_prompt


@pytest.mark.no_db
def test_render_system_prompt_supports_placeholder_adjacent_to_escaped_braces() -> None:
    service = _make_service()
    service.service_config.prompts["system_prompt"] = "Wrapped: {{{server_url}}}"

    rendered_prompt = service.format_system_prompt(user_name="tester")

    assert "{http://testserver}" in rendered_prompt


@pytest.mark.no_db
def test_all_processing_profile_system_prompts_can_be_rendered() -> None:
    """What startup validation checks, over every shipped profile."""
    app_config = load_config(load_dotenv_file=False)

    profile_processing_configs = [
        (
            "default_profile_settings",
            app_config.default_profile_settings.processing_config,
        ),
        *(
            (profile.id, profile.processing_config)
            for profile in app_config.service_profiles
        ),
    ]

    for profile_id, processing_config in profile_processing_configs:
        service = _make_service()
        service.service_config.id = profile_id
        service.service_config.prompts = processing_config.prompts

        service.validate_system_prompt_renders()

        assert service.format_system_prompt(user_name="tester"), profile_id


class _DelegateAdvertisingToolsProvider(SimpleToolsProvider):
    async def get_tool_definitions(self) -> list[ToolDefinition]:
        return [
            {
                "type": "function",
                "function": {
                    "name": "delegate_to_service",
                    "description": "Delegate to another profile.",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ]


def _registry_with_profiles() -> Any:  # noqa: ANN401 - test stub registry
    return cast(
        "Any",
        {
            "browser_profile": SimpleNamespace(
                service_config=SimpleNamespace(
                    id="browser_profile",
                    description="Drives a web browser.",
                    tier_eligibility=ModelTierEligibility(),
                )
            ),
            "tiered_profile": SimpleNamespace(
                service_config=SimpleNamespace(
                    id="tiered_profile",
                    description="Thinks hard.",
                    tier_eligibility=ModelTierEligibility(
                        default_tier="standard",
                        selectable=(
                            ModelTierOption(id="standard", label="Standard"),
                            ModelTierOption(
                                id="deep", label="Deep", description="Hard problems."
                            ),
                        ),
                        auto=frozenset({"standard", "deep"}),
                        delegation=(
                            ModelTierOption(id="gpt_6_sol", label="GPT-6 Sol"),
                        ),
                    ),
                )
            ),
            "bare_profile": SimpleNamespace(
                service_config=SimpleNamespace(
                    id="bare_profile",
                    description="",
                    tier_eligibility=ModelTierEligibility(),
                )
            ),
        },
    )


@pytest.mark.no_db
def test_render_available_service_profiles_without_registry() -> None:
    service = _make_service()

    assert not service.render_available_service_profiles()


@pytest.mark.no_db
def test_render_available_service_profiles_lists_registry_profiles() -> None:
    service = _make_service()
    service.processing_services_registry = _registry_with_profiles()

    rendered = service.render_available_service_profiles()

    assert "- ID: browser_profile, Description: Drives a web browser." in rendered
    assert "- ID: bare_profile, Description: No description available." in rendered


@pytest.mark.no_db
def test_the_catalog_advertises_only_tiers_a_delegation_may_actually_ask_for() -> None:
    """A tier the target would refuse from another profile is not a suggestion."""
    service = _make_service()
    service.processing_services_registry = _registry_with_profiles()

    rendered = service.render_available_service_profiles()

    assert "- deep (Deep): Hard problems." in rendered
    # The target's own default needs no naming, and a pinned profile has none.
    assert "standard" not in rendered
    assert "model_tier" not in rendered.split("tiered_profile")[0]


@pytest.mark.no_db
def test_the_catalog_lists_delegation_presets_apart_from_tiers() -> None:
    """Naming a specific model is a different choice from a capability level."""
    service = _make_service()
    service.processing_services_registry = _registry_with_profiles()

    rendered = service.render_available_service_profiles()

    tiers_at = rendered.index("Optional `model_tier` values")
    presets_at = rendered.index("Specific models this profile can be run on")
    assert tiers_at < rendered.index("- deep (Deep)") < presets_at
    assert rendered.index("- gpt_6_sol (GPT-6 Sol)") > presets_at


@pytest.mark.no_db
def test_the_catalog_can_be_narrowed_to_named_targets() -> None:
    service = _make_service()
    service.processing_services_registry = _registry_with_profiles()

    rendered = service.render_available_service_profiles(only={"bare_profile"})

    assert "- ID: bare_profile," in rendered
    assert "browser_profile" not in rendered


@pytest.mark.no_db
def test_the_catalog_lists_presets_most_profiles_share_once() -> None:
    """Inherited presets would otherwise repeat under nearly every profile."""
    sol = ModelTierOption(id="gpt_6_sol", label="GPT-6 Sol")
    kimi = ModelTierOption(id="kimi_k3", label="Kimi K3")

    def profile(profile_id: str, *presets: ModelTierOption) -> SimpleNamespace:
        return SimpleNamespace(
            service_config=SimpleNamespace(
                id=profile_id,
                description=profile_id,
                tier_eligibility=ModelTierEligibility(
                    default_tier="standard",
                    selectable=(ModelTierOption(id="standard", label="Standard"),),
                    auto=frozenset({"standard"}),
                    delegation=presets,
                ),
            )
        )

    service = _make_service()
    service.processing_services_registry = cast(
        "Any",
        {
            "first": profile("first", sol, kimi),
            "second": profile("second", sol, kimi),
            "odd_one": profile("odd_one", kimi),
            "none": profile("none"),
        },
    )

    rendered = service.render_available_service_profiles()

    assert rendered.count("- gpt_6_sol (GPT-6 Sol)") == 1
    assert rendered.index("- gpt_6_sol (GPT-6 Sol)") < rendered.index("- ID: first")
    assert rendered.count("any of the specific models listed above") == 2
    odd_one = rendered.split("- ID: odd_one")[1].split("- ID: none")[0]
    assert "- kimi_k3 (Kimi K3)" in odd_one
    assert "Specific models" not in rendered.split("- ID: none")[1]


@pytest.mark.no_db
def test_the_catalog_omits_targets_that_refuse_this_profile() -> None:
    """The delegation tool rejects these, so advertising them only invites failure."""

    def profile(profile_id: str, sources: list[str] | None) -> SimpleNamespace:
        return SimpleNamespace(
            service_config=SimpleNamespace(
                id=profile_id,
                description=profile_id,
                tier_eligibility=ModelTierEligibility(),
                allowed_delegation_sources=sources,
            )
        )

    service = _make_service()
    service.processing_services_registry = cast(
        "Any",
        {
            "open_to_all": profile("open_to_all", None),
            "open_to_me": profile("open_to_me", ["processing_fail_fast_test"]),
            "closed": profile("closed", []),
            "someone_else": profile("someone_else", ["council"]),
        },
    )

    rendered = service.render_available_service_profiles()

    assert "- ID: open_to_all" in rendered
    assert "- ID: open_to_me" in rendered
    assert "closed" not in rendered
    assert "someone_else" not in rendered


@pytest.mark.no_db
@pytest.mark.asyncio
async def test_delegation_catalog_addition_empty_when_cannot_delegate() -> None:
    service = _make_service()
    service.processing_services_registry = _registry_with_profiles()

    assert not await service.delegation_catalog_addition()


@pytest.mark.no_db
@pytest.mark.asyncio
async def test_delegation_catalog_addition_lists_profiles_when_advertised() -> None:
    service = _make_service()
    service.tools_provider = _DelegateAdvertisingToolsProvider()
    service.processing_services_registry = _registry_with_profiles()

    addition = await service.delegation_catalog_addition()

    assert "delegate_to_service" in addition
    assert "- ID: browser_profile, Description: Drives a web browser." in addition


@pytest.mark.asyncio
async def test_process_content_parts_missing_attachment_id_raises(
    db_engine: AsyncEngine, tmp_path: Path
) -> None:
    processor = AttachmentProcessor(
        attachment_registry=AttachmentRegistry(str(tmp_path), db_engine),
        app_config=AppConfig(),
        clock=SystemClock(),
    )

    with pytest.raises(ValueError, match="missing required 'attachment_id'"):
        await processor.process_content_parts(
            db_context=Database(db_engine),
            conversation_id="conv",
            content_parts=cast("list[ContentPartDict]", [{"type": "attachment"}]),
            acting_user_id=None,
            llm_client=_default_llm(),
        )


@pytest.mark.asyncio
async def test_process_content_parts_missing_attachment_metadata_raises(
    db_engine: AsyncEngine, tmp_path: Path
) -> None:
    processor = AttachmentProcessor(
        attachment_registry=AttachmentRegistry(str(tmp_path), db_engine),
        app_config=AppConfig(),
        clock=SystemClock(),
    )

    with pytest.raises(ValueError, match="was not found in attachment registry"):
        await processor.process_content_parts(
            db_context=Database(db_engine),
            conversation_id="conv",
            content_parts=cast(
                "list[ContentPartDict]",
                [{"type": "attachment", "attachment_id": "att-1"}],
            ),
            acting_user_id=None,
            llm_client=_default_llm(),
        )


@pytest.mark.asyncio
async def test_process_content_parts_missing_attachment_content_raises(
    db_engine: AsyncEngine, tmp_path: Path
) -> None:
    registry = AttachmentRegistry(str(tmp_path), db_engine)
    db_context = Database(db_engine)
    # A metadata row with no stored file behind it.
    await registry.register_attachment(
        db_context=db_context,
        attachment_id="att-1",
        source_type="user",
        source_id="user-1",
        mime_type="text/plain",
        description="A file that was never stored",
        size=10,
    )
    processor = AttachmentProcessor(
        attachment_registry=registry,
        app_config=AppConfig(),
        clock=SystemClock(),
    )

    with pytest.raises(RuntimeError, match="content could not be retrieved"):
        await processor.process_content_parts(
            db_context=db_context,
            conversation_id="conv",
            content_parts=cast(
                "list[ContentPartDict]",
                [{"type": "attachment", "attachment_id": "att-1"}],
            ),
            acting_user_id=None,
            llm_client=_default_llm(),
        )


@pytest.mark.asyncio
async def test_convert_urls_to_data_uris_invalid_internal_url_raises(
    db_engine: AsyncEngine, tmp_path: Path
) -> None:
    processor = AttachmentProcessor(
        attachment_registry=AttachmentRegistry(str(tmp_path), db_engine),
        app_config=AppConfig(),
        clock=SystemClock(),
    )

    with pytest.raises(ValueError, match="Invalid attachment URL format"):
        await processor.convert_urls_to_data_uris(
            Database(db_engine),
            [
                {
                    "type": "image_url",
                    "image_url": {"url": "/api/attachments/not-a-uuid"},
                }
            ],
            acting_user_id=None,
        )


@pytest.mark.asyncio
async def test_convert_urls_to_data_uris_missing_file_raises(
    db_engine: AsyncEngine, tmp_path: Path
) -> None:
    registry = AttachmentRegistry(str(tmp_path), db_engine)
    db_context = Database(db_engine)
    # A metadata row with no stored file behind it.
    await registry.register_attachment(
        db_context=db_context,
        attachment_id="550e8400-e29b-41d4-a716-446655440000",
        source_type="user",
        source_id="user-1",
        mime_type="image/png",
        description="An image that was never stored",
        size=10,
    )
    processor = AttachmentProcessor(
        attachment_registry=registry,
        app_config=AppConfig(),
        clock=SystemClock(),
    )

    with pytest.raises(FileNotFoundError, match="Attachment file not found"):
        await processor.convert_urls_to_data_uris(
            db_context,
            [
                {
                    "type": "image_url",
                    "image_url": {
                        "url": "/api/attachments/550e8400-e29b-41d4-a716-446655440000"
                    },
                }
            ],
            acting_user_id=None,
        )


@pytest.mark.asyncio
async def test_extract_conversation_context_propagates_registry_failures(
    db_engine: AsyncEngine, tmp_path: Path
) -> None:
    processor = AttachmentProcessor(
        attachment_registry=_UnqueryableAttachmentRegistry(str(tmp_path), db_engine),
        app_config=AppConfig(),
        clock=SystemClock(),
    )

    with pytest.raises(RuntimeError, match="attachment context query failed"):
        await processor.extract_conversation_context(
            db_context=Database(db_engine),
            conversation_id="conv",
            max_age_hours=24,
            prompts={},
            acting_user_id=None,
        )


@pytest.mark.asyncio
async def test_stream_done_attachment_metadata_lookup_propagates_failures(
    db_engine: AsyncEngine, tmp_path: Path
) -> None:
    class TwoStepToolThenContentLLM:
        def __init__(self) -> None:
            self.call_count = 0

        async def generate_response_stream(
            self,
            *,
            messages: list[object],
            tools: list[dict[str, object]] | None,
            tool_choice: str,
        ) -> AsyncIterator[LLMStreamEvent]:
            self.call_count += 1
            if self.call_count == 1:
                yield LLMStreamEvent(
                    type="tool_call",
                    tool_call=ToolCallItem(
                        id="call-1",
                        type="function",
                        function=ToolCallFunction(name="example_tool", arguments="{}"),
                    ),
                )
                yield LLMStreamEvent(type="done", metadata={})
                return

            yield LLMStreamEvent(type="content", content="final answer")
            yield LLMStreamEvent(type="done", metadata={})

    service = _make_service(llm_client=cast("Any", TwoStepToolThenContentLLM()))
    service.tool_executor.execute = RecordingAsyncCall(  # type: ignore[method-assign]
        _tool_result("call-1", ["missing-att"])
    )
    service.attachment_processor.attachment_registry = AttachmentRegistry(
        str(tmp_path), db_engine
    )

    with pytest.raises(
        ValueError, match="Missing metadata for pending attachment 'missing-att'"
    ):
        async for _event, _message in service.llm_loop.run_stream(
            db_context=Database(db_engine),
            messages=[
                SystemMessage(content="system"),
                UserMessage(content="hello"),
            ],
            interface_type="test",
            conversation_id="conv",
            user_name="tester",
            turn_id="turn",
            chat_interface=None,
            llm_client=service.llm_client,
            model_selection=ResolvedModelSelection.unselected(None),
            processing_service=service,
        ):
            pass


@pytest.mark.asyncio
async def test_denial_escalation_ends_after_complete_tool_result_batch_without_model(
    db_engine: AsyncEngine,
) -> None:
    class ModelCallMustNotRepeat:
        def __init__(self) -> None:
            self.call_count = 0

        async def generate_response_stream(
            self,
            *,
            messages: list[object],
            tools: list[dict[str, object]] | None,
            tool_choice: str,
        ) -> AsyncIterator[LLMStreamEvent]:
            del messages, tools, tool_choice
            self.call_count += 1
            if self.call_count > 1:
                raise AssertionError("termination must prevent another model call")
            for call_id in ("denied-call", "batch-peer-call"):
                yield LLMStreamEvent(
                    type="tool_call",
                    tool_call=ToolCallItem(
                        id=call_id,
                        type="function",
                        function=ToolCallFunction(name="example_tool", arguments="{}"),
                    ),
                )
            yield LLMStreamEvent(type="done", metadata={})

    llm_client = ModelCallMustNotRepeat()
    service = _make_service(llm_client=cast("Any", llm_client))

    async def execute_with_terminal_escalation(
        tool_call: ToolCallItem,
        **kwargs: object,
    ) -> ToolExecutionResult:
        review_state = cast("ToolCallReviewTurnState", kwargs["tool_call_review_state"])
        if tool_call.id == "denied-call":
            review_state.terminal_denial_escalation_message = (
                "Automatic review stopped this turn after repeated denials."
            )
            # Let the peer finish first to prove termination waits for the full
            # parallel batch rather than returning with an unanswered tool call.
            # ast-grep-ignore: no-asyncio-sleep-in-tests - Yield to the peer task.
            await asyncio.sleep(0)
        return ToolExecutionResult(
            stream_event=LLMStreamEvent(
                type="tool_result",
                tool_call_id=tool_call.id,
                tool_result=f"result for {tool_call.id}",
            ),
            llm_message=ToolMessage(
                tool_call_id=tool_call.id,
                content=f"result for {tool_call.id}",
                name="example_tool",
            ),
        )

    service.tool_executor.execute = execute_with_terminal_escalation  # type: ignore[method-assign]
    emitted: list[tuple[LLMStreamEvent, object | None]] = []
    async for event, message in service.llm_loop.run_stream(
        db_context=Database(db_engine),
        messages=[
            SystemMessage(content="system"),
            UserMessage(content="hello"),
        ],
        interface_type="test",
        conversation_id="conv",
        user_name="tester",
        turn_id="turn",
        chat_interface=None,
        llm_client=service.llm_client,
        model_selection=ResolvedModelSelection.unselected(None),
        processing_service=service,
    ):
        emitted.append((event, message))

    tool_results = [
        (index, event.tool_call_id)
        for index, (event, _message) in enumerate(emitted)
        if event.type == "tool_result"
    ]
    terminal_content_index = next(
        index
        for index, (event, _message) in enumerate(emitted)
        if event.type == "content"
        and event.content
        == "Automatic review stopped this turn after repeated denials."
    )
    assert {call_id for _index, call_id in tool_results} == {
        "denied-call",
        "batch-peer-call",
    }
    assert all(index < terminal_content_index for index, _call_id in tool_results)
    assert llm_client.call_count == 1
    final_message = emitted[-1][1]
    assert isinstance(final_message, AssistantMessage)
    assert (
        final_message.content
        == "Automatic review stopped this turn after repeated denials."
    )


@pytest.mark.asyncio
async def test_stream_attachment_selection_failure_uses_capped_auto_queue(
    db_engine: AsyncEngine, tmp_path: Path
) -> None:
    class TwoStepToolThenContentLLM:
        def __init__(self) -> None:
            self.call_count = 0

        async def generate_response_stream(
            self,
            *,
            messages: list[object],
            tools: list[dict[str, object]] | None,
            tool_choice: str,
        ) -> AsyncIterator[LLMStreamEvent]:
            self.call_count += 1
            if self.call_count == 1:
                yield LLMStreamEvent(
                    type="tool_call",
                    tool_call=ToolCallItem(
                        id="call-1",
                        type="function",
                        function=ToolCallFunction(name="example_tool", arguments="{}"),
                    ),
                )
                yield LLMStreamEvent(
                    type="tool_call",
                    tool_call=ToolCallItem(
                        id="call-2",
                        type="function",
                        function=ToolCallFunction(name="example_tool", arguments="{}"),
                    ),
                )
                yield LLMStreamEvent(type="done", metadata={})
                return

            yield LLMStreamEvent(type="content", content="final answer")
            yield LLMStreamEvent(type="done", metadata={})

    registry = AttachmentRegistry(storage_path=str(tmp_path), db_engine=db_engine)
    db_context = Database(db_engine)
    stored_ids: list[str] = []
    for index in (1, 2):
        metadata = await registry.store_and_register_tool_attachment(
            file_content=f"image-{index}".encode(),
            filename=f"att-{index}.jpg",
            content_type="image/jpeg",
            tool_name="example_tool",
            description=f"Attachment {index}",
            db_context=db_context,
            taint_state=TurnTaintState.empty(),
        )
        stored_ids.append(metadata.attachment_id)

    decision_client = FakeDecisionModelClient(fail=True)
    service = _make_service(llm_client=cast("Any", TwoStepToolThenContentLLM()))
    service.attachment_registry = registry
    service.decision_models = DecisionModels.single(decision_client)
    service.app_config.attachment_selection_threshold = 0
    service.app_config.max_response_attachments = 1
    results_by_call_id = {
        "call-1": _tool_result("call-1", [stored_ids[0]]),
        "call-2": _tool_result("call-2", [stored_ids[1]]),
    }

    async def execute_by_call_id(
        tool_call: ToolCallItem, **kwargs: object
    ) -> ToolExecutionResult:
        del kwargs
        return results_by_call_id[tool_call.id]

    service.tool_executor.execute = execute_by_call_id  # type: ignore[method-assign]

    done_event = None
    async for event, _message in service.llm_loop.run_stream(
        db_context=db_context,
        messages=[
            SystemMessage(content="system"),
            UserMessage(content="hello"),
        ],
        interface_type="test",
        conversation_id="conv",
        user_name="tester",
        turn_id="turn",
        chat_interface=None,
        llm_client=service.llm_client,
        model_selection=ResolvedModelSelection.unselected(None),
        processing_service=service,
    ):
        if event.type == "done":
            done_event = event

    assert done_event is not None
    assert done_event.metadata is not None
    attachment_ids = done_event.metadata.get("attachment_ids")
    assert attachment_ids == [sorted(stored_ids)[0]]
    assert len(decision_client.calls) == 1


@pytest.mark.asyncio
async def test_tool_executor_propagates_attachment_storage_failures(
    db_engine: AsyncEngine, tmp_path: Path
) -> None:
    service = _make_service()
    service.tool_executor.tools_provider = _FixedResultToolsProvider(
        ToolResult(
            text="ok",
            attachments=[
                ToolAttachment(
                    mime_type="image/png",
                    content=b"test-bytes",
                    description="test attachment",
                )
            ],
        )
    )
    service.tool_executor.attachment_registry = _UnwritableAttachmentRegistry(
        str(tmp_path), db_engine
    )

    tool_call = ToolCallItem(
        id="call_attachment_store_fail",
        type="function",
        function=ToolCallFunction(name="tool_with_attachment", arguments="{}"),
    )

    with pytest.raises(RuntimeError, match="attachment storage failed"):
        await service.tool_executor.execute(
            tool_call_item_obj=tool_call,
            interface_type="test",
            conversation_id="conv",
            user_name="tester",
            turn_id="turn",
            db_context=Database(db_engine),
            chat_interface=None,
            request_confirmation_callback=None,
        )


@pytest.mark.asyncio
async def test_tool_executor_propagates_attach_to_response_metadata_failures(
    db_engine: AsyncEngine, tmp_path: Path
) -> None:
    service = _make_service()
    service.tool_executor.tools_provider = _FixedResultToolsProvider(
        '{"status":"attachments_queued","attachment_ids":["missing-attachment"]}'
    )
    service.tool_executor.attachment_registry = AttachmentRegistry(
        str(tmp_path), db_engine
    )

    tool_call = ToolCallItem(
        id="call_attach_metadata_fail",
        type="function",
        function=ToolCallFunction(name="attach_to_response", arguments="{}"),
    )

    with pytest.raises(
        ValueError,
        match="attach_to_response referenced unknown attachment",
    ):
        await service.tool_executor.execute(
            tool_call_item_obj=tool_call,
            interface_type="test",
            conversation_id="conv",
            user_name="tester",
            turn_id="turn",
            db_context=Database(db_engine),
            chat_interface=None,
            request_confirmation_callback=None,
        )


@pytest.mark.asyncio
async def test_tool_executor_rejects_missing_tool_call_id(
    db_engine: AsyncEngine,
) -> None:
    service = _make_service()
    tool_call = ToolCallItem(
        id="",
        type="function",
        function=ToolCallFunction(name="example_tool", arguments="{}"),
    )

    with pytest.raises(ValueError, match="Tool call must include a non-empty id"):
        await service.tool_executor.execute(
            tool_call_item_obj=tool_call,
            interface_type="test",
            conversation_id="conv",
            user_name="tester",
            turn_id="turn",
            db_context=Database(db_engine),
            chat_interface=None,
            request_confirmation_callback=None,
        )


def test_large_result_attachments_are_not_queued_for_display() -> None:
    """Auto-converted oversized results stay out of the response attachments."""
    result = ToolExecutionResult(
        stream_event=LLMStreamEvent(type="tool_result", tool_call_id="call-1"),
        llm_message=ToolMessage(
            tool_call_id="call-1",
            content="ok",
            name="example_tool",
        ),
        auto_attachment_ids=["chart-1"],
        large_result_attachment_ids=["large-1"],
    )
    pending_attachment_ids: list[str] = []

    result.apply_attachment_updates(pending_attachment_ids)

    assert pending_attachment_ids == ["chart-1"]
