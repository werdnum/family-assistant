"""The turn budget the model is shown: its steps and, for unattended turns, its time."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

import pytest

from family_assistant.config_models import AppConfig, ToolsConfig
from family_assistant.delegation_security import DelegationSecurityLevel
from family_assistant.llm import ToolCallFunction, ToolCallItem
from family_assistant.llm.messages import AssistantMessage, UserMessage
from family_assistant.llm.providers.anthropic_client import (
    AnthropicClient,
    request_binding_prefix,
)
from family_assistant.processing import ProcessingService, ProcessingServiceConfig
from family_assistant.processing.turn_budget import TurnDeadline, turn_budget_note
from family_assistant.storage.database import Database
from family_assistant.utils.clock import MockClock
from tests.mocks.mock_llm import LLMOutput, MatcherArgs, RuleBasedMockLLMClient
from tests.mocks.mock_tools_provider import MockToolsProvider

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine

    from family_assistant.llm.messages import LLMMessage

START = datetime(2026, 12, 8, 9, 0, tzinfo=UTC)
THIRTY_MINUTES = TurnDeadline.starting(START, 1800)


def test_a_turn_with_a_deadline_is_shown_its_time_and_steps_from_the_start() -> None:
    note = turn_budget_note(
        now=START + timedelta(minutes=12, seconds=30),
        deadline=THIRTY_MINUTES,
        step=1,
        max_steps=50,
    )

    assert note is not None
    assert "step 1 of 50" in note
    assert "12 minutes of this turn's 30 minutes have passed" in note
    assert "17 minutes remain" in note


def test_a_turn_without_a_deadline_gets_no_note() -> None:
    assert turn_budget_note(now=START, deadline=None, step=40, max_steps=50) is None


def test_a_session_that_counts_no_steps_is_told_the_limit() -> None:
    note = turn_budget_note(
        now=START, deadline=THIRTY_MINUTES, step=None, max_steps=100
    )

    assert note is not None
    assert "at most 100 steps" in note
    assert "30 minutes remain" in note
    assert turn_budget_note(now=START, deadline=None, step=None, max_steps=100) is None


def test_an_overrun_deadline_reads_as_no_time_left() -> None:
    note = turn_budget_note(
        now=START + timedelta(minutes=31), deadline=THIRTY_MINUTES, step=3, max_steps=50
    )

    assert note is not None
    assert "under a minute remain" in note


def test_the_deadline_counts_down_from_its_start() -> None:
    assert THIRTY_MINUTES.remaining_seconds(START + timedelta(minutes=10)) == 1200


async def _tool_round_with_deadline(
    db_engine: AsyncEngine, clock: MockClock
) -> tuple[list[list[LLMMessage]], Database]:
    """Run a two-request turn with a deadline; return each request's messages."""
    requests: list[list[LLMMessage]] = []

    async def check_status(exec_context: object) -> str:
        clock.advance(timedelta(minutes=5))
        return "All systems normal."

    def respond(args: MatcherArgs) -> LLMOutput:
        requests.append(list(args["messages"]))
        if len(requests) == 1:
            return LLMOutput(
                content=None,
                tool_calls=[
                    ToolCallItem(
                        id="call-1",
                        type="function",
                        function=ToolCallFunction(name="check_status", arguments={}),
                    )
                ],
            )
        return LLMOutput(content="Everything is fine.")

    tools = MockToolsProvider()
    tools.add_tool("check_status", check_status)
    service = ProcessingService(
        llm_client=RuleBasedMockLLMClient(rules=[(lambda _args: True, respond)]),
        tools_provider=tools,
        service_config=ProcessingServiceConfig(
            prompts={},
            timezone=ZoneInfo("UTC"),
            history_compact_at_tokens=100_000,
            history_max_age_hours=1,
            tools_config=ToolsConfig(),
            delegation_security_level=DelegationSecurityLevel.CONFIRM,
            id="budget_profile",
            max_iterations=20,
        ),
        context_providers=[],
        server_url="http://test.com",
        app_config=AppConfig(),
        clock=clock,
    )
    db_context = Database(engine=db_engine)
    result = await service.handle_chat_interaction(
        db_context=db_context,
        interface_type="test",
        conversation_id="budget-conversation",
        trigger_content_parts=[{"type": "text", "text": "Check the status."}],
        trigger_interface_message_id=None,
        user_name="Test User",
        turn_deadline=THIRTY_MINUTES,
    )
    assert result.text_reply == "Everything is fine."
    return requests, db_context


@pytest.mark.asyncio
async def test_each_request_ends_with_the_current_budget(
    db_engine: AsyncEngine,
) -> None:
    requests, _ = await _tool_round_with_deadline(db_engine, MockClock(START))

    notes = [request[-1] for request in requests]
    assert all(
        isinstance(note, UserMessage) and note.is_turn_scaffolding for note in notes
    )
    assert "step 1 of 20" in str(notes[0].content)
    assert "30 minutes remain" in str(notes[0].content)
    assert "step 2 of 20" in str(notes[1].content)
    assert "25 minutes remain" in str(notes[1].content)


@pytest.mark.asyncio
async def test_no_budget_note_is_saved(db_engine: AsyncEngine) -> None:
    clock = MockClock(START)
    _, db_context = await _tool_round_with_deadline(db_engine, clock)

    saved = await db_context.message_history.get_recent(
        interface_type="test",
        conversation_id="budget-conversation",
        limit=20,
        processing_profile_id="budget_profile",
        current_time=clock.now(),
    )
    assert not any("[Turn budget]" in str(message.content) for message in saved)


@pytest.mark.asyncio
async def test_thinking_from_an_earlier_step_stays_bound(
    db_engine: AsyncEngine,
) -> None:
    """Each request extends the last, so Anthropic keeps the earlier step's thinking.

    Anthropic binds a response's thinking to the exact prefix it was produced
    against; a budget note that the next request replaced would unbind it.
    """
    requests, _ = await _tool_round_with_deadline(db_engine, MockClock(START))
    client = AnthropicClient(api_key="test", model="claude-opus-5-5")
    first_prefix = request_binding_prefix(
        client._assemble_request(requests[0], None, None, streaming=True)
    )
    second = [
        message.model_copy(
            update={
                "provider_metadata": {
                    "provider": "anthropic",
                    "thinking_blocks": [
                        {"type": "thinking", "thinking": "plan", "signature": "sig"}
                    ],
                    "thinking_prefix": first_prefix,
                }
            }
        )
        if isinstance(message, AssistantMessage)
        else message
        for message in requests[1]
    ]

    params = client._assemble_request(second, None, None, streaming=True)

    replayed = [
        block["type"]
        for message in params["messages"]
        if message["role"] == "assistant"
        for block in message["content"]
    ]
    assert "thinking" in replayed


@pytest.mark.asyncio
async def test_an_interactive_turn_sends_no_budget_note(
    db_engine: AsyncEngine,
) -> None:
    requests: list[list[LLMMessage]] = []

    def respond(args: MatcherArgs) -> LLMOutput:
        requests.append(list(args["messages"]))
        return LLMOutput(content="Hello.")

    service = ProcessingService(
        llm_client=RuleBasedMockLLMClient(rules=[(lambda _args: True, respond)]),
        tools_provider=MockToolsProvider(),
        service_config=ProcessingServiceConfig(
            prompts={},
            timezone=ZoneInfo("UTC"),
            history_compact_at_tokens=100_000,
            history_max_age_hours=1,
            tools_config=ToolsConfig(),
            delegation_security_level=DelegationSecurityLevel.CONFIRM,
            id="budget_profile",
        ),
        context_providers=[],
        server_url="http://test.com",
        app_config=AppConfig(),
    )

    await service.handle_chat_interaction(
        db_context=Database(engine=db_engine),
        interface_type="test",
        conversation_id="interactive-conversation",
        trigger_content_parts=[{"type": "text", "text": "Hi"}],
        trigger_interface_message_id=None,
        user_name="Test User",
    )

    assert not any(
        "[Turn budget]" in str(message.content)
        for request in requests
        for message in request
    )
