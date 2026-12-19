"""The sweep that writes conversation-list summaries.

See docs/design/conversation-list-summaries.md: a conversation is summarized
once it has gone quiet, again after it moves on, and the list carries the
summary beside the latest-message preview.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

import pytest

from family_assistant.config_models import ConversationSummaryConfig
from family_assistant.conversation_summaries import (
    MAX_SUMMARY_CHARS,
    ConversationSummarizer,
    clean_summary,
    make_conversation_summary_sweep_handler,
    run_conversation_summary_sweep,
)
from family_assistant.llm import LLMOutput
from family_assistant.llm.messages import AssistantMessage, UserMessage
from family_assistant.services.turn_resumption import (
    TurnLeaseRegistry,
    TurnResumePayload,
)
from family_assistant.storage.database import Database
from family_assistant.threads.listing import Viewer, list_home_threads
from family_assistant.tools.types import ToolExecutionContext
from family_assistant.utils.clock import MockClock
from family_assistant.web.conversation_stream_hub import ConversationStreamHub
from tests.mocks.mock_llm import RuleBasedMockLLMClient

if TYPE_CHECKING:
    from collections.abc import Callable

    from sqlalchemy.ext.asyncio import AsyncEngine

    from family_assistant.llm.messages import LLMMessage
    from family_assistant.tools.types import ToolDefinition
    from tests.mocks.mock_llm import MatcherArgs

NOW = datetime(2026, 10, 8, 9, 0, tzinfo=UTC)
OWNER = "alice"
CONFIG = ConversationSummaryConfig(
    enabled=True, idle_seconds=60, lookback_days=30, batch_size=10
)


async def _add_exchange(
    db: Database,
    conversation_id: str,
    user_text: str,
    assistant_text: str,
    *,
    at: datetime,
) -> None:
    turn_id = f"{conversation_id}-{at.isoformat()}"
    await db.message_history.add_message(
        UserMessage.from_trusted_user(content=user_text),
        interface_type="web",
        conversation_id=conversation_id,
        timestamp=at,
        turn_id=turn_id,
        processing_profile_id="default_assistant",
        user_id=OWNER,
    )
    await db.message_history.add_message(
        AssistantMessage(content=assistant_text),
        interface_type="web",
        conversation_id=conversation_id,
        timestamp=at,
        turn_id=turn_id,
        processing_profile_id="default_assistant",
        user_id=None,
    )


def _transcript_contains(text: str) -> Callable[[MatcherArgs], bool]:
    def matcher(args: MatcherArgs) -> bool:
        return any(text in str(message.content) for message in args["messages"])

    return matcher


def _summarizer(llm: RuleBasedMockLLMClient) -> ConversationSummarizer:
    return ConversationSummarizer(llm, prompt="Label it.", timeout_seconds=5)


class _StallingLLMClient(RuleBasedMockLLMClient):
    """Never answers its first ``stalls`` calls, then answers normally."""

    def __init__(self, *, stalls: int, default_response: LLMOutput) -> None:
        super().__init__(rules=[], default_response=default_response)
        self._stalls_left = stalls
        self.attempts = 0

    async def generate_response(
        self,
        messages: list[LLMMessage],
        tools: list[ToolDefinition] | None = None,
        tool_choice: str | None = "auto",
    ) -> LLMOutput:
        self.attempts += 1
        if self._stalls_left > 0:
            self._stalls_left -= 1
            await asyncio.Event().wait()
        return await super().generate_response(messages, tools, tool_choice)


def _impatient_summarizer(llm: RuleBasedMockLLMClient) -> ConversationSummarizer:
    return ConversationSummarizer(llm, prompt="Label it.", timeout_seconds=0.05)


async def _listed_summaries(db: Database) -> dict[str, str | None]:
    rows, _ = await db.message_history.get_conversation_summaries(
        include_subconversations=False
    )
    return {row["conversation_id"]: row["summary"] for row in rows}


@pytest.mark.asyncio
async def test_a_quiet_conversation_is_listed_with_its_summary(
    db_engine: AsyncEngine,
) -> None:
    db = Database(engine=db_engine)
    await _add_exchange(
        db,
        "conv-party",
        "Help me plan Sam's birthday party",
        "Happy to. Where would you like to hold it?",
        at=NOW - timedelta(minutes=5),
    )
    llm = RuleBasedMockLLMClient(
        rules=[
            (
                _transcript_contains("Sam's birthday party"),
                LLMOutput(content="Sam's birthday party planning"),
            )
        ]
    )

    await run_conversation_summary_sweep(
        db, summarizer=_summarizer(llm), config=CONFIG, now_fn=lambda: NOW
    )

    assert await _listed_summaries(db) == {
        "conv-party": "Sam's birthday party planning"
    }


@pytest.mark.asyncio
async def test_a_conversation_still_in_progress_is_not_summarized(
    db_engine: AsyncEngine,
) -> None:
    db = Database(engine=db_engine)
    await _add_exchange(
        db, "conv-live", "What's for dinner?", "Pasta?", at=NOW - timedelta(seconds=10)
    )
    llm = RuleBasedMockLLMClient(rules=[], default_response=LLMOutput(content="x"))

    await run_conversation_summary_sweep(
        db, summarizer=_summarizer(llm), config=CONFIG, now_fn=lambda: NOW
    )

    assert llm.get_calls() == []


@pytest.mark.asyncio
async def test_a_conversation_whose_turn_is_still_running_is_not_summarized(
    db_engine: AsyncEngine,
) -> None:
    db = Database(engine=db_engine)
    await db.message_history.add_message(
        UserMessage.from_trusted_user(content="Research flights to Tokyo in May"),
        interface_type="web",
        conversation_id="conv-running",
        timestamp=NOW - timedelta(minutes=5),
        turn_id="turn-running",
        processing_profile_id="default_assistant",
        user_id=OWNER,
    )
    await TurnLeaseRegistry().arm(
        db.tasks,
        TurnResumePayload(
            resumer="web_stream",
            interface_type="web",
            conversation_id="conv-running",
            turn_id="turn-running",
            user_id=OWNER,
            user_name="Alice",
            processing_profile_id="default_assistant",
        ),
    )
    llm = RuleBasedMockLLMClient(rules=[], default_response=LLMOutput(content="x"))

    await run_conversation_summary_sweep(
        db, summarizer=_summarizer(llm), config=CONFIG, now_fn=lambda: NOW
    )

    assert llm.get_calls() == []


@pytest.mark.asyncio
async def test_a_summarized_conversation_is_not_summarized_again_until_it_moves_on(
    db_engine: AsyncEngine,
) -> None:
    db = Database(engine=db_engine)
    await _add_exchange(
        db, "conv-a", "Book the dentist", "Booked.", at=NOW - timedelta(minutes=5)
    )
    llm = RuleBasedMockLLMClient(
        rules=[], default_response=LLMOutput(content="Dentist booking")
    )
    await run_conversation_summary_sweep(
        db, summarizer=_summarizer(llm), config=CONFIG, now_fn=lambda: NOW
    )

    await run_conversation_summary_sweep(
        db,
        summarizer=_summarizer(llm),
        config=CONFIG,
        now_fn=lambda: NOW + timedelta(minutes=2),
    )

    assert len(llm.get_calls()) == 1


@pytest.mark.asyncio
async def test_new_messages_replace_the_summary(db_engine: AsyncEngine) -> None:
    db = Database(engine=db_engine)
    await _add_exchange(
        db, "conv-a", "Book the dentist", "Booked.", at=NOW - timedelta(minutes=10)
    )
    await run_conversation_summary_sweep(
        db,
        summarizer=_summarizer(
            RuleBasedMockLLMClient(
                rules=[], default_response=LLMOutput(content="Dentist booking")
            )
        ),
        config=CONFIG,
        now_fn=lambda: NOW - timedelta(minutes=8),
    )
    await _add_exchange(
        db,
        "conv-a",
        "Actually move it to Thursday",
        "Moved to Thursday 3pm.",
        at=NOW - timedelta(minutes=5),
    )
    llm = RuleBasedMockLLMClient(
        rules=[
            (
                _transcript_contains("move it to Thursday"),
                LLMOutput(content="Dentist moved to Thursday 3pm"),
            )
        ]
    )

    await run_conversation_summary_sweep(
        db, summarizer=_summarizer(llm), config=CONFIG, now_fn=lambda: NOW
    )

    assert await _listed_summaries(db) == {"conv-a": "Dentist moved to Thursday 3pm"}


@pytest.mark.asyncio
async def test_a_failed_attempt_keeps_the_previous_summary_and_is_not_retried(
    db_engine: AsyncEngine,
) -> None:
    db = Database(engine=db_engine)
    await _add_exchange(
        db, "conv-a", "Book the dentist", "Booked.", at=NOW - timedelta(minutes=10)
    )
    await run_conversation_summary_sweep(
        db,
        summarizer=_summarizer(
            RuleBasedMockLLMClient(
                rules=[], default_response=LLMOutput(content="Dentist booking")
            )
        ),
        config=CONFIG,
        now_fn=lambda: NOW - timedelta(minutes=8),
    )
    await _add_exchange(
        db, "conv-a", "Thanks", "You're welcome.", at=NOW - timedelta(minutes=5)
    )
    failing = RuleBasedMockLLMClient(rules=[], default_response=LLMOutput(content=""))
    await run_conversation_summary_sweep(
        db, summarizer=_summarizer(failing), config=CONFIG, now_fn=lambda: NOW
    )

    await run_conversation_summary_sweep(
        db,
        summarizer=_summarizer(failing),
        config=CONFIG,
        now_fn=lambda: NOW + timedelta(minutes=2),
    )

    assert len(failing.get_calls()) == 1
    assert await _listed_summaries(db) == {"conv-a": "Dentist booking"}


@pytest.mark.asyncio
async def test_a_timed_out_attempt_is_retried_once(db_engine: AsyncEngine) -> None:
    db = Database(engine=db_engine)
    await _add_exchange(
        db, "conv-a", "Book the dentist", "Booked.", at=NOW - timedelta(minutes=5)
    )
    llm = _StallingLLMClient(
        stalls=1, default_response=LLMOutput(content="Dentist booking")
    )

    await run_conversation_summary_sweep(
        db, summarizer=_impatient_summarizer(llm), config=CONFIG, now_fn=lambda: NOW
    )

    assert llm.attempts == 2
    assert await _listed_summaries(db) == {"conv-a": "Dentist booking"}


@pytest.mark.asyncio
async def test_repeated_timeouts_keep_the_previous_summary_with_a_warning(
    db_engine: AsyncEngine, caplog: pytest.LogCaptureFixture
) -> None:
    db = Database(engine=db_engine)
    await _add_exchange(
        db, "conv-a", "Book the dentist", "Booked.", at=NOW - timedelta(minutes=10)
    )
    await run_conversation_summary_sweep(
        db,
        summarizer=_summarizer(
            RuleBasedMockLLMClient(
                rules=[], default_response=LLMOutput(content="Dentist booking")
            )
        ),
        config=CONFIG,
        now_fn=lambda: NOW - timedelta(minutes=8),
    )
    await _add_exchange(
        db, "conv-a", "Thanks", "You're welcome.", at=NOW - timedelta(minutes=5)
    )
    stalled = _StallingLLMClient(
        stalls=2, default_response=LLMOutput(content="Never reached")
    )

    with caplog.at_level(
        logging.INFO, logger="family_assistant.conversation_summaries"
    ):
        await run_conversation_summary_sweep(
            db,
            summarizer=_impatient_summarizer(stalled),
            config=CONFIG,
            now_fn=lambda: NOW,
        )

    assert stalled.attempts == 2
    assert await _listed_summaries(db) == {"conv-a": "Dentist booking"}
    summary_records = [
        record
        for record in caplog.records
        if record.name == "family_assistant.conversation_summaries"
    ]
    assert not [r for r in summary_records if r.levelno >= logging.ERROR]
    assert any(
        r.levelno == logging.WARNING and "timed out" in r.getMessage()
        for r in summary_records
    )


@pytest.mark.asyncio
async def test_a_sweep_leaves_conversations_it_has_no_time_for_due(
    db_engine: AsyncEngine,
) -> None:
    db = Database(engine=db_engine)
    await _add_exchange(
        db, "conv-old", "Book the dentist", "Booked.", at=NOW - timedelta(minutes=10)
    )
    await _add_exchange(
        db, "conv-new", "Plan the party", "Planned.", at=NOW - timedelta(minutes=5)
    )
    stalled = _StallingLLMClient(
        stalls=2, default_response=LLMOutput(content="Never reached")
    )
    summarizer = _impatient_summarizer(stalled)

    await run_conversation_summary_sweep(
        db,
        summarizer=summarizer,
        config=CONFIG,
        now_fn=lambda: NOW,
        budget_seconds=summarizer.worst_case_seconds * 1.5,
    )

    assert stalled.attempts == 2
    llm = RuleBasedMockLLMClient(
        rules=[], default_response=LLMOutput(content="Dentist booking")
    )
    await run_conversation_summary_sweep(
        db,
        summarizer=_summarizer(llm),
        config=CONFIG,
        now_fn=lambda: NOW + timedelta(minutes=2),
    )
    assert len(llm.get_calls()) == 1
    assert (await _listed_summaries(db))["conv-old"] == "Dentist booking"


@pytest.mark.asyncio
async def test_conversations_outside_the_lookback_are_left_unsummarized(
    db_engine: AsyncEngine,
) -> None:
    db = Database(engine=db_engine)
    await _add_exchange(
        db, "conv-old", "Old question", "Old answer", at=NOW - timedelta(days=45)
    )
    llm = RuleBasedMockLLMClient(rules=[], default_response=LLMOutput(content="x"))

    await run_conversation_summary_sweep(
        db, summarizer=_summarizer(llm), config=CONFIG, now_fn=lambda: NOW
    )

    assert await _listed_summaries(db) == {"conv-old": None}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('"Dentist moved to Thursday"', "Dentist moved to Thursday"),
        ("Summary: Paella for 8\n\nExtra commentary", "Paella for 8"),
        ("   ", None),
        (None, None),
    ],
)
def test_clean_summary_reduces_the_answer_to_one_display_line(
    raw: str | None, expected: str | None
) -> None:
    assert clean_summary(raw) == expected


def test_clean_summary_truncates_an_overlong_answer_on_a_word() -> None:
    cleaned = clean_summary("word " * 60)

    assert cleaned is not None
    assert len(cleaned) <= MAX_SUMMARY_CHARS
    assert cleaned.endswith("word…")


@pytest.mark.asyncio
async def test_a_quiet_thread_is_summarized_for_viewers_but_hidden_from_homes_assistant(
    db_engine: AsyncEngine,
) -> None:
    db = Database(engine=db_engine)
    home_id = "home-1"
    thread_id = "t-party"
    await db.conversation_threads.designate_home(
        user_id=OWNER,
        interface_type="web",
        conversation_id=home_id,
        now=NOW - timedelta(hours=1),
    )
    await db.conversation_threads.create_thread(
        conversation_id=thread_id,
        home_conversation_id=home_id,
        interface_type="web",
        owner_user_id=OWNER,
        profile_id="default_assistant",
        title="Help me plan Sam's birthday party",
        title_taint=None,
        anchor_message_id=None,
        delegation_id=None,
        now=NOW - timedelta(minutes=10),
    )
    await _add_exchange(
        db,
        thread_id,
        "Help me plan Sam's birthday party",
        "Park Hall is booked for Saturday at 2pm. Ready to send invitations?",
        at=NOW - timedelta(minutes=5),
    )
    llm = RuleBasedMockLLMClient(
        rules=[
            (
                _transcript_contains("Park Hall"),
                LLMOutput(content="Sam's birthday party: Park Hall booked"),
            )
        ]
    )

    await run_conversation_summary_sweep(
        db, summarizer=_summarizer(llm), config=CONFIG, now_fn=lambda: NOW
    )

    viewer_threads = await list_home_threads(
        db,
        home_id,
        turn_running=lambda _cid: False,
        viewer=Viewer(user_id=OWNER, keys=frozenset({OWNER})),
    )
    assistant_threads = await list_home_threads(
        db,
        home_id,
        turn_running=lambda _cid: False,
        viewer=None,
    )

    assert len(viewer_threads) == 1
    assert viewer_threads[0].title == "Help me plan Sam's birthday party"
    assert viewer_threads[0].summary == "Sam's birthday party: Park Hall booked"
    assert len(assistant_threads) == 1
    assert assistant_threads[0].title == "Help me plan Sam's birthday party"
    assert assistant_threads[0].summary is None


@pytest.mark.asyncio
async def test_summary_sweep_pings_owner_for_assistant_started_thread_without_user_reply(
    db_engine: AsyncEngine,
) -> None:
    db = Database(engine=db_engine)
    home_id = "web_conv_home"
    thread_with_seed = "web_conv_seeded_thread"
    thread_without_user_rows = "web_conv_wake_thread"
    await db.conversation_threads.designate_home(
        user_id=OWNER,
        interface_type="web",
        conversation_id=home_id,
        now=NOW - timedelta(hours=1),
    )
    for conversation_id, title in (
        (thread_with_seed, "Hot water quotes"),
        (thread_without_user_rows, "Morning check · 8 Oct"),
    ):
        await db.conversation_threads.create_thread(
            conversation_id=conversation_id,
            home_conversation_id=home_id,
            interface_type="web",
            owner_user_id=OWNER,
            profile_id="default_assistant",
            title=title,
            title_taint=None,
            anchor_message_id=None,
            delegation_id=None,
            now=NOW - timedelta(minutes=10),
        )
    # Assistant-started thread: internal seed carries the login user_id, only
    # the assistant reply is visible.
    await db.message_history.add_message(
        UserMessage.from_trusted_user(content="Get hot water quotes."),
        interface_type="web",
        conversation_id=thread_with_seed,
        timestamp=NOW - timedelta(minutes=6),
        turn_id="seed-turn",
        processing_profile_id="default_assistant",
        user_id="alice-web-login",
        is_internal=True,
    )
    await db.message_history.add_message(
        AssistantMessage(content="Acme quoted $1,850 for a heat pump."),
        interface_type="web",
        conversation_id=thread_with_seed,
        timestamp=NOW - timedelta(minutes=5),
        turn_id="seed-turn",
        processing_profile_id="default_assistant",
        user_id=None,
    )
    # Wake thread with no user_id on message rows: falls back to thread.owner_user_id.
    await db.message_history.add_message(
        AssistantMessage(content="Rain expected after 3pm today."),
        interface_type="web",
        conversation_id=thread_without_user_rows,
        timestamp=NOW - timedelta(minutes=4),
        turn_id="wake-turn",
        processing_profile_id="default_assistant",
        user_id=None,
    )

    hub = ConversationStreamHub()
    seed_sub = hub.subscribe_activity(user_id="alice-web-login")
    owner_sub = hub.subscribe_activity(user_id=OWNER)
    llm = RuleBasedMockLLMClient(
        rules=[
            (
                _transcript_contains("Acme quoted"),
                LLMOutput(content="Hot water quotes: Acme $1,850"),
            ),
            (
                _transcript_contains("Rain expected"),
                LLMOutput(content="Afternoon rain forecast"),
            ),
        ]
    )
    handler = make_conversation_summary_sweep_handler(
        summarizer=_summarizer(llm),
        config=CONFIG,
        stream_hub=hub,
    )
    exec_context = ToolExecutionContext(
        interface_type="system",
        conversation_id="system",
        user_name="System",
        turn_id="sweep-1",
        db_context=db,
        processing_service=None,
        clock=MockClock(NOW),
        event_sources=None,
        plugins=None,
        credential_resolvers=None,
        attachment_registry=None,
        api_backend=None,
        timezone=ZoneInfo("UTC"),
    )

    try:
        await handler(exec_context, {})
        seed_event = seed_sub.queue.get_nowait()
        owner_event = owner_sub.queue.get_nowait()
    finally:
        hub.unsubscribe_activity(seed_sub.queue)
        hub.unsubscribe_activity(owner_sub.queue)

    assert seed_event.conversation_id == thread_with_seed
    assert seed_event.reason == "summary"
    assert owner_event.conversation_id == thread_without_user_rows
    assert owner_event.reason == "summary"
