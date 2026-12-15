"""History compaction events: the window changes only at events, and only so.

See docs/design/history-compaction.md.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select

from family_assistant.llm import LLMOutput
from family_assistant.llm.base import ContextLengthError
from family_assistant.llm.messages import AssistantMessage, ToolMessage
from family_assistant.llm.tool_call import ToolCallFunction, ToolCallItem
from family_assistant.processing.history_window import CHARS_PER_TOKEN
from family_assistant.storage.database import Database
from family_assistant.storage.history_compaction import (
    HistoryScope,
    history_compaction_events_table,
)
from family_assistant.tools.catalog import LOCAL_TOOL_REGISTRATIONS
from tests.functional.history_window_helpers import (
    CONVERSATION_ID,
    PROFILE_ID,
    Recorder,
    make_service,
    run_turn,
    seed_turn,
    texts,
    user_message,
)
from tests.mocks.mock_llm import RuleBasedMockLLMClient

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine

    from family_assistant.llm.messages import LLMMessage, MessageReasoningInfo
    from family_assistant.tools.types import ToolDefinition
    from family_assistant.utils.clock import MockClock

HISTORY_TOOLS = [
    registration
    for registration in LOCAL_TOOL_REGISTRATIONS
    if registration.name == "get_message_history"
]
SCOPE = HistoryScope(
    interface_type="telegram",
    conversation_id=CONVERSATION_ID,
    processing_profile_id=PROFILE_ID,
    subconversation_id=None,
)


async def _seed_tool_heavy_turns(db: Database, mock_clock: MockClock) -> None:
    for index in range(3):
        await seed_turn(
            db,
            mock_clock,
            f"Request {index}",
            f"Answer {index}",
            tool_calls=3,
            tool_result="r" * 2_000,
        )


@pytest.mark.asyncio
async def test_a_budget_event_reduces_older_tool_calls_to_stubs(
    db_engine: AsyncEngine, mock_clock: MockClock
) -> None:
    db = Database(db_engine)
    await _seed_tool_heavy_turns(db, mock_clock)
    recorder = Recorder()
    await run_turn(
        make_service(mock_clock, recorder, budget_chars=8_000, tools=HISTORY_TOOLS),
        db,
        "Next",
    )

    request = recorder.requests[0]
    text = texts(request)
    assert "Request 0" in text
    assert "Answer 0" in text
    assert "[Called lookup 3 times" in text
    assert "get_message_history(turn_id=" in text
    assert "r" * 2_000 not in text
    event = await db.history_compaction.latest(SCOPE)
    assert event is not None
    assert event.reason == "budget"


@pytest.mark.asyncio
async def test_a_masked_turn_keeps_the_outcome_of_each_state_changing_call(
    db_engine: AsyncEngine, mock_clock: MockClock
) -> None:
    db = Database(db_engine)
    await seed_turn(
        db,
        mock_clock,
        "Remind me about the plumber",
        "Reminder set.",
        tool_calls=1,
        tool_name="schedule_reminder",
        tool_result="Reminder task_42 scheduled for Fri 15:00\n" + "detail " * 600,
    )
    await seed_turn(
        db,
        mock_clock,
        "Look things up",
        "Found them.",
        tool_calls=3,
        tool_result="r" * 2_000,
    )
    recorder = Recorder()
    tools = [
        *HISTORY_TOOLS,
        *(
            registration
            for registration in LOCAL_TOOL_REGISTRATIONS
            if registration.name == "schedule_reminder"
        ),
    ]
    await run_turn(
        make_service(mock_clock, recorder, budget_chars=8_000, tools=tools),
        db,
        "Next",
    )

    text = texts(recorder.requests[0])
    assert "Reminder set." in text
    assert "Rest of this schedule_reminder result hidden" in text
    assert "Reminder task_42 scheduled for Fri 15:00 detail" in text
    assert "detail " * 600 not in text


@pytest.mark.asyncio
async def test_without_history_retrieval_tool_turns_are_dropped_whole(
    db_engine: AsyncEngine, mock_clock: MockClock
) -> None:
    db = Database(db_engine)
    await _seed_tool_heavy_turns(db, mock_clock)
    recorder = Recorder()
    await run_turn(make_service(mock_clock, recorder, budget_chars=8_000), db, "Next")

    text = texts(recorder.requests[0])
    assert "Request 0" not in text
    assert "[Called" not in text


@pytest.mark.asyncio
async def test_between_events_the_window_only_appends(
    db_engine: AsyncEngine, mock_clock: MockClock
) -> None:
    db = Database(db_engine)
    await _seed_tool_heavy_turns(db, mock_clock)
    recorder = Recorder()
    service = make_service(
        mock_clock, recorder, budget_chars=8_000, tools=HISTORY_TOOLS
    )
    await run_turn(service, db, "First after compaction")
    mock_clock.advance(timedelta(minutes=1))
    await run_turn(service, db, "Second after compaction")

    first, second = recorder.requests[0], recorder.requests[1]
    assert second[: len(first)] == first


@pytest.mark.asyncio
async def test_a_turn_that_ages_out_leaves_at_the_next_event(
    db_engine: AsyncEngine, mock_clock: MockClock
) -> None:
    db = Database(db_engine)
    await seed_turn(db, mock_clock, "Old request", "Old answer")
    recorder = Recorder()
    service = make_service(
        mock_clock, recorder, budget_chars=40_000, max_age_hours=2, min_turns=0
    )
    await run_turn(service, db, "Soon after")
    mock_clock.advance(timedelta(hours=3))
    await run_turn(service, db, "Much later")

    assert "Old request" in texts(recorder.requests[0])
    assert "Old request" not in texts(recorder.requests[1])
    event = await db.history_compaction.latest(SCOPE)
    assert event is not None
    assert event.reason == "age"


@pytest.mark.asyncio
async def test_an_idle_gap_is_an_event(
    db_engine: AsyncEngine, mock_clock: MockClock
) -> None:
    db = Database(db_engine)
    await seed_turn(db, mock_clock, "Earlier request", "Earlier answer")
    mock_clock.advance(timedelta(hours=1))
    recorder = Recorder()
    await run_turn(
        make_service(mock_clock, recorder, budget_chars=40_000, idle_gap_minutes=30),
        db,
        "Back again",
    )

    event = await db.history_compaction.latest(SCOPE)
    assert event is not None
    assert event.reason == "idle"
    assert not event.changed


@pytest.mark.asyncio
async def test_thinking_after_a_changed_turn_is_stripped(
    db_engine: AsyncEngine, mock_clock: MockClock
) -> None:
    db = Database(db_engine)
    await seed_turn(
        db,
        mock_clock,
        "Big request",
        "Big answer",
        tool_calls=3,
        tool_result="r" * 3_000,
    )
    turn_id = str(uuid.uuid4())
    for message in (
        user_message("Small request"),
        AssistantMessage(
            content="Small answer",
            provider_metadata={
                "provider": "anthropic",
                "thinking_blocks": [
                    {"type": "thinking", "thinking": "hm", "signature": "s"}
                ],
            },
        ),
    ):
        await db.message_history.add_message(
            message,
            interface_type="telegram",
            conversation_id=CONVERSATION_ID,
            timestamp=mock_clock.now(),
            turn_id=turn_id,
            processing_profile_id=PROFILE_ID,
        )
        mock_clock.advance(timedelta(seconds=1))
    recorder = Recorder()
    await run_turn(
        make_service(mock_clock, recorder, budget_chars=4_000, tools=HISTORY_TOOLS),
        db,
        "Next",
    )

    answer = next(
        message
        for message in recorder.requests[0]
        if isinstance(message, AssistantMessage) and message.content == "Small answer"
    )
    assert answer.provider_metadata is None


@pytest.mark.asyncio
async def test_an_unfinished_turn_is_left_out_of_an_event(
    db_engine: AsyncEngine, mock_clock: MockClock
) -> None:
    db = Database(db_engine)
    await _seed_tool_heavy_turns(db, mock_clock)
    # A turn interrupted after a tool call: its final reply may yet be written.
    unfinished = str(uuid.uuid4())

    async def add(message: LLMMessage) -> None:
        await db.message_history.add_message(
            message,
            interface_type="telegram",
            conversation_id=CONVERSATION_ID,
            timestamp=mock_clock.now(),
            turn_id=unfinished,
            processing_profile_id=PROFILE_ID,
        )

    await add(user_message("Unfinished request"))
    await add(
        AssistantMessage(
            tool_calls=[
                ToolCallItem(
                    id="pending",
                    type="function",
                    function=ToolCallFunction(name="lookup", arguments="{}"),
                )
            ]
        )
    )
    mock_clock.advance(timedelta(minutes=1))
    recorder = Recorder()
    service = make_service(
        mock_clock, recorder, budget_chars=8_000, tools=HISTORY_TOOLS
    )
    await run_turn(service, db, "Meanwhile")
    await add(AssistantMessage(content="Unfinished answer, now finished"))
    mock_clock.advance(timedelta(minutes=1))
    await run_turn(service, db, "Afterwards")

    event = await db.history_compaction.latest(SCOPE)
    assert event is not None
    assert unfinished in event.open_turn_keys
    assert "Unfinished request" in texts(recorder.requests[0])
    assert "Unfinished answer, now finished" in texts(recorder.requests[1])


@pytest.mark.asyncio
async def test_an_abandoned_turn_stops_counting_as_open(
    db_engine: AsyncEngine, mock_clock: MockClock
) -> None:
    """A turn that never got a terminal row is held open only while it could
    still be running; then the next event decides it like any other."""
    db = Database(db_engine)
    abandoned = str(uuid.uuid4())

    async def add(message: LLMMessage) -> None:
        await db.message_history.add_message(
            message,
            interface_type="telegram",
            conversation_id=CONVERSATION_ID,
            timestamp=mock_clock.now(),
            turn_id=abandoned,
            processing_profile_id=PROFILE_ID,
        )

    await add(user_message("Abandoned request"))
    await add(
        AssistantMessage(
            tool_calls=[
                ToolCallItem(
                    id="call",
                    type="function",
                    function=ToolCallFunction(name="lookup", arguments="{}"),
                )
            ]
        )
    )
    await add(ToolMessage(tool_call_id="call", name="lookup", content="x" * 20_000))
    mock_clock.advance(timedelta(minutes=1))
    recorder = Recorder()
    service = make_service(
        mock_clock, recorder, budget_chars=8_000, tools=HISTORY_TOOLS
    )
    await run_turn(service, db, "Meanwhile")
    first = await db.history_compaction.latest(SCOPE)
    assert first is not None
    assert abandoned in first.open_turn_keys

    mock_clock.advance(timedelta(minutes=45))
    await run_turn(service, db, "Much later")

    event = await db.history_compaction.latest(SCOPE)
    assert event is not None
    assert abandoned not in event.open_turn_keys
    assert "x" * 20_000 in texts(recorder.requests[0])
    assert "x" * 20_000 not in texts(recorder.requests[1])


@pytest.mark.asyncio
async def test_a_dropped_quiet_turn_returns_once_it_writes_again(
    db_engine: AsyncEngine, mock_clock: MockClock
) -> None:
    """A turn dropped while it looked abandoned, which then finishes after all,
    is back in the window rather than held to the drop."""
    db = Database(db_engine)
    quiet = str(uuid.uuid4())

    async def add(message: LLMMessage) -> None:
        await db.message_history.add_message(
            message,
            interface_type="telegram",
            conversation_id=CONVERSATION_ID,
            timestamp=mock_clock.now(),
            turn_id=quiet,
            processing_profile_id=PROFILE_ID,
        )

    await add(user_message("Slow request"))
    await add(
        AssistantMessage(
            tool_calls=[
                ToolCallItem(
                    id="call",
                    type="function",
                    function=ToolCallFunction(name="lookup", arguments="{}"),
                )
            ]
        )
    )
    await add(ToolMessage(tool_call_id="call", name="lookup", content="x" * 20_000))
    mock_clock.advance(timedelta(minutes=45))
    recorder = Recorder()
    await run_turn(
        make_service(mock_clock, recorder, budget_chars=8_000, min_turns=0), db, "Hi"
    )
    assert "Slow request" not in texts(recorder.requests[0])

    await add(AssistantMessage(content="Slow answer, at last"))
    mock_clock.advance(timedelta(minutes=1))
    await run_turn(make_service(mock_clock, recorder, budget_chars=100_000), db, "Ok")

    assert "Slow answer, at last" in texts(recorder.requests[1])


class _RejectsOnceIfLong(RuleBasedMockLLMClient):
    """Rejects the first request whose history is over a size, as a provider would."""

    def __init__(self, recorder: Recorder, limit_chars: int) -> None:
        super().__init__(
            rules=[(recorder, LLMOutput(content="Noted.", tool_calls=None))]
        )
        self._limit_chars = limit_chars
        self.rejected = 0

    async def generate_response(
        self,
        messages: list[LLMMessage],
        tools: list[ToolDefinition] | None = None,
        tool_choice: str | None = "auto",
    ) -> LLMOutput:
        if not self.rejected and len(texts(messages)) > self._limit_chars:
            self.rejected += 1
            raise ContextLengthError("too long", provider="mock", model="mock")
        return await super().generate_response(messages, tools, tool_choice)


@pytest.mark.asyncio
async def test_a_context_length_rejection_compacts_and_retries(
    db_engine: AsyncEngine, mock_clock: MockClock
) -> None:
    db = Database(db_engine)
    await _seed_tool_heavy_turns(db, mock_clock)
    recorder = Recorder()
    client = _RejectsOnceIfLong(recorder, limit_chars=10_000)
    await run_turn(
        make_service(
            mock_clock,
            recorder,
            budget_chars=100_000,
            tools=HISTORY_TOOLS,
            llm_client=client,
        ),
        db,
        "Next",
    )

    assert client.rejected == 1
    assert len(texts(recorder.requests[0])) <= 10_000
    assert not any(
        isinstance(message, ToolMessage) and message.content == "r" * 2_000
        for message in recorder.requests[0][:2]
    )
    event = await db.history_compaction.latest(SCOPE)
    assert event is not None
    assert event.reason == "context_length"


async def _add(
    db: Database,
    message: LLMMessage,
    *,
    turn_id: str,
    mock_clock: MockClock,
    reasoning_info: MessageReasoningInfo | None = None,
) -> None:
    await db.message_history.add_message(
        message,
        interface_type="telegram",
        conversation_id=CONVERSATION_ID,
        turn_id=turn_id,
        processing_profile_id=PROFILE_ID,
        timestamp=mock_clock.now(),
        reasoning_info=reasoning_info,
    )


async def _seed_heavy_working_turn(db: Database, mock_clock: MockClock) -> None:
    """A tool-heavy turn like the QBO one: a plan, code and paths, and bulk."""
    turn_id = str(uuid.uuid4())
    await _add(
        db,
        user_message("Work out how to reconcile the QBO export"),
        turn_id=turn_id,
        mock_clock=mock_clock,
    )
    for index in range(3):
        mock_clock.advance(timedelta(seconds=1))
        call_id = f"{turn_id}-{index}"
        await _add(
            db,
            AssistantMessage(
                content=f"Step {index}: reading the ledger with reconcile.py",
                tool_calls=[
                    ToolCallItem(
                        id=call_id,
                        type="function",
                        function=ToolCallFunction(
                            name="lookup",
                            arguments=(
                                '{"path": "/workspace/qbo/reconcile.py", '
                                '"code": "match(invoices, payments)"}'
                            ),
                        ),
                    )
                ],
            ),
            turn_id=turn_id,
            mock_clock=mock_clock,
        )
        await _add(
            db,
            ToolMessage(
                tool_call_id=call_id,
                name="lookup",
                content=f"ledger-{index} " + "row " * 15_000,
            ),
            turn_id=turn_id,
            mock_clock=mock_clock,
        )
    mock_clock.advance(timedelta(seconds=1))
    await _add(
        db,
        AssistantMessage(
            content="Plan: run reconcile.py in /workspace/qbo, then post the matches."
        ),
        turn_id=turn_id,
        mock_clock=mock_clock,
    )
    mock_clock.advance(timedelta(minutes=1))


@pytest.mark.asyncio
async def test_a_follow_up_to_a_tool_heavy_turn_keeps_its_working_details(
    db_engine: AsyncEngine, mock_clock: MockClock
) -> None:
    db = Database(db_engine)
    await _seed_tool_heavy_turns(db, mock_clock)
    await _seed_heavy_working_turn(db, mock_clock)
    recorder = Recorder()
    service = make_service(
        mock_clock, recorder, budget_chars=100_000, min_turns=1, tools=HISTORY_TOOLS
    )

    await run_turn(service, db, "let's do it")

    text = texts(recorder.requests[0])
    event = await db.history_compaction.latest(SCOPE)
    assert event is not None
    assert event.reason == "budget"
    # Every older turn keeps its request, its answer and its calls, with only
    # the tool results hidden.
    for index in range(3):
        assert f"Request {index}" in text
        assert f"Answer {index}" in text
    assert "lookup result hidden to save space (2000 chars)" in text
    assert "r" * 2_000 not in text
    # The turn being followed up keeps its plan, its code and its paths, and
    # the start and end of each large result.
    assert "Plan: run reconcile.py in /workspace/qbo" in text
    assert "Step 2: reading the ledger with reconcile.py" in text
    request_calls = [
        call.function.arguments
        for message in recorder.requests[0]
        if isinstance(message, AssistantMessage)
        for call in message.tool_calls or ()
    ]
    assert (
        request_calls.count(
            '{"path": "/workspace/qbo/reconcile.py", "code": "match(invoices, payments)"}'
        )
        == 3
    )
    assert "ledger-2 row" in text
    assert "chars of this lookup result hidden to save space" in text
    assert "row " * 15_000 not in text
    assert sorted(decision.mode.value for decision in event.decisions.values()) == [
        "masked",
        "masked",
        "masked",
        "trimmed",
    ]


async def _seed_reported_turn(
    db: Database, mock_clock: MockClock, prompt_tokens: int
) -> None:
    """A short turn whose reply recorded the provider's count of its prompt."""
    turn_id = str(uuid.uuid4())
    await _add(
        db, user_message("Short request"), turn_id=turn_id, mock_clock=mock_clock
    )
    mock_clock.advance(timedelta(seconds=1))
    await _add(
        db,
        AssistantMessage(content="Short answer"),
        turn_id=turn_id,
        mock_clock=mock_clock,
        reasoning_info={"provider": "google", "prompt_tokens": prompt_tokens},
    )
    mock_clock.advance(timedelta(minutes=1))


@pytest.mark.asyncio
async def test_the_providers_prompt_count_triggers_compaction(
    db_engine: AsyncEngine, mock_clock: MockClock
) -> None:
    db = Database(db_engine)
    await _seed_tool_heavy_turns(db, mock_clock)
    # The window is about 20k characters, far under a 100k-token trigger by
    # any estimate; the provider counted the whole prompt at 120k.
    await _seed_reported_turn(db, mock_clock, prompt_tokens=120_000)
    recorder = Recorder()

    await run_turn(
        make_service(mock_clock, recorder, budget_chars=400_000, tools=HISTORY_TOOLS),
        db,
        "Next",
    )

    event = await db.history_compaction.latest(SCOPE)
    assert event is not None
    assert event.reason == "budget"
    table = history_compaction_events_table
    row = await db.fetch_one(select(table.c.details).where(table.c.id == event.id))
    assert row is not None
    details = row["details"]
    assert details["compact_at_tokens"] == 100_000
    assert details["compact_to_tokens"] == 50_000
    assert details["reported_prompt_tokens"] == 120_000
    # What is not history -- system prompt, tools -- is what the provider
    # counted beyond the window's estimate, and comes off the target first, so
    # the event aims well below the trigger.
    overhead = details["overhead_tokens"]
    assert overhead > 100_000
    assert details["target_chars"] == max(0, 50_000 - overhead) * CHARS_PER_TOKEN
    assert details["size_after"] < details["size_before"]


@pytest.mark.asyncio
async def test_a_prompt_counted_under_the_trigger_does_not_compact(
    db_engine: AsyncEngine, mock_clock: MockClock
) -> None:
    db = Database(db_engine)
    await _seed_tool_heavy_turns(db, mock_clock)
    await _seed_reported_turn(db, mock_clock, prompt_tokens=90_000)
    recorder = Recorder()

    await run_turn(
        make_service(mock_clock, recorder, budget_chars=400_000, tools=HISTORY_TOOLS),
        db,
        "Next",
    )

    assert await db.history_compaction.latest(SCOPE) is None
    assert "r" * 2_000 in texts(recorder.requests[0])
