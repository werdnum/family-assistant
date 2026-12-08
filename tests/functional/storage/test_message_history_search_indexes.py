"""The message-history keyword search query and the indexes that back it.

An index whose expression or predicate drifts from the query's is silently
ignored by the planner, and under ``ORDER BY timestamp DESC, internal_id DESC
LIMIT n`` the planner can also fall back to walking ``ix_message_history_timestamp``
backwards and re-stemming every row in scope. Nothing in result-only tests
would catch either regression; the query stays right and just times out on
production data. So these tests check the PostgreSQL query plan as well as the
results.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import text

from family_assistant.llm.messages import AssistantMessage, ToolMessage, UserMessage
from family_assistant.llm.tool_call import ToolCallFunction, ToolCallItem
from family_assistant.storage.database import Database
from family_assistant.storage.message_history import (
    MESSAGE_HISTORY_CONTENT_ENGLISH_FTS_INDEX_NAME,
    MESSAGE_HISTORY_TOOL_CALLS_FTS_INDEX_NAME,
)
from family_assistant.storage.repositories.message_history import MessageHistoryQuery

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine

_BASE_TIME = datetime(2026, 12, 1, 9, 0, 0, tzinfo=UTC)
_TOOL_NAME_INDEX_NAME = "ix_message_history_tool_name"
_TIMESTAMP_INDEX_NAME = "ix_message_history_timestamp"
# Enough rows that the planner prefers the GIN indexes over a sequential scan
# even with default planner settings, and that a rescanned candidate step under
# nested loops would show loops > 1.
_PLAN_TEST_ROWS = 400


async def _seed_history(db: Database, *, row_count: int) -> None:
    for index in range(row_count):
        ts = _BASE_TIME + timedelta(seconds=index)
        extra = " biometric passport renewal" if index < 10 else ""
        await db.message_history.add_message(
            UserMessage.from_trusted_user(
                content=(
                    f"Message number {index} discussing ordinary household errands "
                    f"and scheduling notes for the week.{extra}"
                )
            ),
            interface_type="web",
            conversation_id=f"conv-{index % 5}",
            timestamp=ts,
            turn_id=f"turn-{index}",
            processing_profile_id=(
                "default_assistant" if index % 2 == 0 else "complex_tasks"
            ),
            subconversation_id=None if index % 3 else f"sub-{index}",
            user_id="user-a",
        )
    await db.message_history.add_message(
        AssistantMessage(
            content=None,
            tool_calls=[
                ToolCallItem(
                    id="call-passport",
                    type="function",
                    function=ToolCallFunction(
                        name="add_calendar_event",
                        arguments={"summary": "Renewing passports appointment"},
                    ),
                )
            ],
        ),
        interface_type="web",
        conversation_id="conv-0",
        timestamp=_BASE_TIME + timedelta(seconds=row_count + 1),
        turn_id="turn-tool",
        processing_profile_id="default_assistant",
        user_id="user-a",
    )
    await db.message_history.add_message(
        ToolMessage(
            tool_call_id="call-passport",
            name="add_calendar_event",
            content="Event created successfully.",
        ),
        interface_type="web",
        conversation_id="conv-0",
        timestamp=_BASE_TIME + timedelta(seconds=row_count + 2),
        turn_id="turn-tool",
        processing_profile_id="default_assistant",
        user_id="user-a",
    )


def _wide_keyword_query(query: str, *, limit: int = 5) -> MessageHistoryQuery:
    return MessageHistoryQuery(
        query=query,
        scope="same_user",
        current_conversation_id="conv-0",
        current_user_id="user-a",
        processing_profile_id="*",
        subconversation_id="*",
        limit=limit,
    )


async def _explain(
    engine: AsyncEngine,
    query: MessageHistoryQuery,
    *,
    analyze: bool = False,
    session_settings: tuple[str, ...] = (),
) -> list[str]:
    db = Database(engine=engine)
    statement = db.message_history.build_history_query_statement(query)
    prefix = "EXPLAIN (ANALYZE)" if analyze else "EXPLAIN"
    async with engine.connect() as conn:
        await conn.execute(text("ANALYZE message_history"))
        for setting in session_settings:
            await conn.execute(text(f"SET {setting} = off"))
        compiled = statement.compile(
            dialect=conn.dialect, compile_kwargs={"literal_binds": True}
        )
        rows = await conn.execute(text(f"{prefix} {compiled}"))
        return list(rows.scalars().all())


@pytest.mark.asyncio
@pytest.mark.postgres
async def test_keyword_history_search_plan_uses_all_three_indexes_under_order_by_limit(
    db_engine: AsyncEngine,
) -> None:
    """Wide-scope keyword search under ORDER BY ... LIMIT uses the FTS/B-tree indexes
    and never walks the timestamp index backwards."""
    if db_engine.dialect.name != "postgresql":
        pytest.skip("Full-text indexes and query plans are PostgreSQL-only")

    db = Database(engine=db_engine)
    await _seed_history(db, row_count=_PLAN_TEST_ROWS)

    plan_lines = await _explain(
        db_engine,
        _wide_keyword_query("absenttermthatmatchesnothing"),
        analyze=True,
        session_settings=("enable_seqscan",),
    )
    plan = "\n".join(plan_lines)

    assert MESSAGE_HISTORY_CONTENT_ENGLISH_FTS_INDEX_NAME in plan, plan
    assert MESSAGE_HISTORY_TOOL_CALLS_FTS_INDEX_NAME in plan, plan
    assert _TOOL_NAME_INDEX_NAME in plan, plan
    assert _TIMESTAMP_INDEX_NAME not in plan, plan


@pytest.mark.asyncio
@pytest.mark.postgres
async def test_keyword_history_search_prefers_content_gin_without_disabling_seqscan(
    db_engine: AsyncEngine,
) -> None:
    """With default planner settings, an absent term under ORDER BY ... LIMIT
    still picks the English content GIN index instead of walking timestamp."""
    if db_engine.dialect.name != "postgresql":
        pytest.skip("Full-text indexes and query plans are PostgreSQL-only")

    db = Database(engine=db_engine)
    await _seed_history(db, row_count=_PLAN_TEST_ROWS)

    plan_lines = await _explain(
        db_engine,
        _wide_keyword_query("absenttermthatmatchesnothing"),
        analyze=True,
    )
    plan = "\n".join(plan_lines)

    assert MESSAGE_HISTORY_CONTENT_ENGLISH_FTS_INDEX_NAME in plan, plan
    assert _TIMESTAMP_INDEX_NAME not in plan, plan


@pytest.mark.asyncio
@pytest.mark.postgres
async def test_keyword_history_index_scans_run_once_even_under_a_nested_loop(
    db_engine: AsyncEngine,
) -> None:
    """Materialized candidate CTEs run each index scan once regardless of join shape."""
    if db_engine.dialect.name != "postgresql":
        pytest.skip("Full-text indexes and query plans are PostgreSQL-only")

    db = Database(engine=db_engine)
    await _seed_history(db, row_count=_PLAN_TEST_ROWS)

    plan_lines = await _explain(
        db_engine,
        _wide_keyword_query("biometric"),
        analyze=True,
        session_settings=(
            "enable_seqscan",
            "enable_hashjoin",
            "enable_mergejoin",
            "enable_material",
        ),
    )
    plan = "\n".join(plan_lines)

    expected_indexes = (
        MESSAGE_HISTORY_CONTENT_ENGLISH_FTS_INDEX_NAME,
        MESSAGE_HISTORY_TOOL_CALLS_FTS_INDEX_NAME,
        _TOOL_NAME_INDEX_NAME,
    )
    index_scans = [
        line for line in plan_lines if any(name in line for name in expected_indexes)
    ]
    assert len(index_scans) == len(expected_indexes), plan
    assert all(line.rstrip().endswith("loops=1)") for line in index_scans), plan


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query", "expected_roles"),
    [
        ("absenttermthatmatchesnothing", []),
        ("the and", []),
        ("passport", ["user"]),
        ("renew", ["user"]),
        ("dentist", ["assistant"]),
        ("98765", ["assistant"]),
        ("plumbing", ["assistant"]),
        ("ADD_CALENDAR_EVENT", ["tool", "assistant"]),
    ],
)
async def test_keyword_history_search_matches_expected_rows(
    db_engine: AsyncEngine,
    query: str,
    expected_roles: list[str],
) -> None:
    """Keyword search matches content stems, tool_calls arguments (dict or JSON
    string), and tool_name across wide scope, and returns empty when absent."""
    db = Database(engine=db_engine)
    await db.message_history.add_message(
        UserMessage.from_trusted_user(content="We renewed both passports yesterday"),
        interface_type="web",
        conversation_id="conv-stem",
        timestamp=_BASE_TIME,
        turn_id="turn-stem",
        processing_profile_id="default_assistant",
        user_id="user-a",
    )
    await db.message_history.add_message(
        AssistantMessage(
            content=None,
            tool_calls=[
                ToolCallItem(
                    id="call-1",
                    type="function",
                    function=ToolCallFunction(
                        name="add_calendar_event",
                        arguments={"summary": "Dentist checkup", "booking_id": 98765},
                    ),
                )
            ],
        ),
        interface_type="web",
        conversation_id="conv-tool",
        timestamp=_BASE_TIME + timedelta(seconds=1),
        turn_id="turn-tool",
        processing_profile_id="complex_tasks",
        subconversation_id="sub-1",
        user_id="user-a",
    )
    await db.message_history.add_message(
        AssistantMessage(
            content=None,
            tool_calls=[
                ToolCallItem(
                    id="call-2",
                    type="function",
                    function=ToolCallFunction(
                        name="add_note",
                        arguments='{"title": "Plumbing quote"}',
                    ),
                )
            ],
        ),
        interface_type="web",
        conversation_id="conv-tool-str",
        timestamp=_BASE_TIME + timedelta(seconds=2),
        turn_id="turn-tool-str",
        processing_profile_id="complex_tasks",
        subconversation_id="sub-2",
        user_id="user-a",
    )
    await db.message_history.add_message(
        ToolMessage(
            tool_call_id="call-1",
            name="add_calendar_event",
            content="Scheduled.",
        ),
        interface_type="web",
        conversation_id="conv-tool",
        timestamp=_BASE_TIME + timedelta(seconds=3),
        turn_id="turn-tool",
        processing_profile_id="complex_tasks",
        subconversation_id="sub-1",
        user_id="user-a",
    )

    rows = await db.message_history.query_history(_wide_keyword_query(query))

    assert [row["role"] for row in rows] == expected_roles
