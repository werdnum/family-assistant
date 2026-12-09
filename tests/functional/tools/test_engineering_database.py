"""Functional tests for engineering diagnostic tools with real database.

These tests run query_database and read_error_logs against a real database
engine (both SQLite and PostgreSQL via the db_engine fixture) to catch issues
that unit tests with mocks cannot detect -- such as SET TRANSACTION READ ONLY
failing on an active PostgreSQL transaction.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import insert, text
from sqlalchemy.exc import DBAPIError

from family_assistant.storage import error_logs_table
from family_assistant.storage.database import Database, DatabaseTransaction
from family_assistant.tools.engineering import query_database, read_error_logs
from family_assistant.tools.types import ToolExecutionContext

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine


def _make_exec_context(db: Database) -> ToolExecutionContext:
    return ToolExecutionContext(
        interface_type="test",
        conversation_id="test_conversation",
        user_name="test_user",
        turn_id=None,
        db_context=db,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )


async def _insert_error_log(
    db: Database,
    *,
    logger_name: str = "test.module",
    level: str = "ERROR",
    message: str = "Test error",
) -> None:
    """Insert an error log entry using raw SQL to avoid lastrowid issues on PostgreSQL."""
    stmt = insert(error_logs_table).values(
        logger_name=logger_name,
        level=level.upper(),
        message=message,
    )
    await db.execute(stmt)


# --- query_database tests ---


@pytest.mark.asyncio
async def test_query_database_select_on_fresh_connection(
    db_engine: AsyncEngine,
) -> None:
    """query_database should work with a real database engine."""
    db = Database(engine=db_engine)
    exec_context = _make_exec_context(db)
    result = await query_database(exec_context, "SELECT 1 AS val")
    data = result.get_data()
    assert isinstance(data, dict)
    assert "error" not in data
    assert data["row_count"] == 1
    assert data["rows"][0]["val"] == 1


@pytest.mark.asyncio
async def test_query_database_works_after_prior_queries(
    db_engine: AsyncEngine,
) -> None:
    """query_database must work even after other queries on the same db_context.

    This is the key regression test: on PostgreSQL, SET TRANSACTION READ ONLY
    fails if the active transaction has already executed queries. The fix uses
    a separate connection via engine.begin() so this should always succeed.
    """
    db = Database(engine=db_engine)
    # Simulate prior activity on the shared connection (like message
    # history fetching that happens before tool execution in production)
    await db.execute(text("SELECT 1"))

    exec_context = _make_exec_context(db)
    result = await query_database(exec_context, "SELECT 1 AS val")
    data = result.get_data()
    assert isinstance(data, dict)
    assert "error" not in data, f"query_database failed: {data.get('error')}"
    assert data["row_count"] == 1


@pytest.mark.asyncio
async def test_query_database_passes_literals_verbatim(
    db_engine: AsyncEngine,
) -> None:
    """Colons, ``%`` and ``?`` inside string literals are query text, not
    parameters: a regex such as ``(?:data-fa-name|...)`` used to fail with
    "A value is required for bind parameter 'data'"."""
    literal = "(?:data-fa-name|aria-label)=%s ?"
    db = Database(engine=db_engine)
    exec_context = _make_exec_context(db)
    result = await query_database(exec_context, f"SELECT '{literal}' AS val")
    data = result.get_data()
    assert isinstance(data, dict)
    assert "error" not in data, f"query_database failed: {data.get('error')}"
    assert data["rows"][0]["val"] == literal


@pytest.mark.asyncio
async def test_query_database_postgres_regex_with_noncapturing_group(
    db_engine: AsyncEngine,
) -> None:
    """The query shape from the production failure: a PostgreSQL regex with
    a non-capturing group whose first word follows the colon."""
    if db_engine.dialect.name != "postgresql":
        pytest.skip("POSIX regex operators are PostgreSQL-only")

    db = Database(engine=db_engine)
    exec_context = _make_exec_context(db)
    result = await query_database(
        exec_context,
        "SELECT 'data-fa-name=\"x\"' ~ '(?:data-fa-name|aria-label)=' AS matched",
    )
    data = result.get_data()
    assert isinstance(data, dict)
    assert "error" not in data, f"query_database failed: {data.get('error')}"
    assert data["rows"][0]["matched"] is True


@pytest.mark.asyncio
async def test_query_database_rejects_mutation(
    db_engine: AsyncEngine,
) -> None:
    """Non-SELECT queries should be rejected before hitting the database."""
    db = Database(engine=db_engine)
    exec_context = _make_exec_context(db)
    result = await query_database(
        exec_context, "INSERT INTO notes (title) VALUES ('hack')"
    )
    data = result.get_data()
    assert isinstance(data, dict)
    assert "error" in data
    assert "Only SELECT queries" in data["error"]


@pytest.mark.asyncio
async def test_query_database_returns_plan_for_explain(
    db_engine: AsyncEngine,
) -> None:
    """EXPLAIN of a SELECT reaches the database and returns plan rows."""
    db = Database(engine=db_engine)
    exec_context = _make_exec_context(db)
    query = (
        "EXPLAIN (ANALYZE, BUFFERS) SELECT * FROM notes WHERE title = 'x'"
        if db_engine.dialect.name == "postgresql"
        else "EXPLAIN QUERY PLAN SELECT * FROM notes WHERE title = 'x'"
    )
    result = await query_database(exec_context, query)
    data = result.get_data()
    assert isinstance(data, dict)
    assert "error" not in data, f"query_database failed: {data.get('error')}"
    assert data["row_count"] >= 1


@pytest.mark.asyncio
async def test_query_database_read_only_blocks_writes_on_postgres(
    db_engine: AsyncEngine,
) -> None:
    """On PostgreSQL, SET TRANSACTION READ ONLY should block a write that
    passes sqlparse's SELECT-only validation, as defense-in-depth.

    ``SELECT nextval(...)`` parses as a SELECT statement, so it slips past
    ``_is_select_only``; the PostgreSQL read-only transaction guard must be
    what actually rejects it, and the sequence must not advance.
    """
    if db_engine.dialect.name != "postgresql":
        pytest.skip("SET TRANSACTION READ ONLY is a PostgreSQL-only defense")

    db = Database(engine=db_engine)
    before = await db.execute(text("SELECT last_value FROM error_logs_id_seq"))
    before_value = before.rows[0]["last_value"]

    exec_context = _make_exec_context(db)
    result = await query_database(exec_context, "SELECT nextval('error_logs_id_seq')")
    data = result.get_data()
    assert isinstance(data, dict)
    assert "error" in data
    assert "read-only" in data["error"].lower()

    after = await db.execute(text("SELECT last_value FROM error_logs_id_seq"))
    assert after.rows[0]["last_value"] == before_value


@pytest.mark.asyncio
async def test_query_database_returns_real_table_data(
    db_engine: AsyncEngine,
) -> None:
    """query_database should return actual data from application tables."""
    db = Database(engine=db_engine)
    exec_context = _make_exec_context(db)
    # error_logs table always exists after schema init
    result = await query_database(
        exec_context,
        "SELECT COUNT(*) AS cnt FROM error_logs",
    )
    data = result.get_data()
    assert isinstance(data, dict)
    assert "error" not in data
    assert data["row_count"] == 1
    assert data["rows"][0]["cnt"] == 0
    assert data["truncated"] is False


@pytest.mark.asyncio
async def test_query_database_invalid_table_returns_error(
    db_engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Querying a non-existent table should return an error, not crash, and not log as ERROR."""
    db = Database(engine=db_engine)
    exec_context = _make_exec_context(db)
    with caplog.at_level(logging.DEBUG):
        result = await query_database(
            exec_context, "SELECT * FROM nonexistent_table_xyz"
        )
    data = result.get_data()
    assert isinstance(data, dict)
    assert "error" in data

    # Verify no ERROR logs were emitted (neither from Database.atomic nor query_database)
    error_records = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert not error_records, f"Expected no ERROR logs, got: {error_records}"

    # Verify query_database logged at WARNING without exc_info
    warning_records = [
        r
        for r in caplog.records
        if r.levelno == logging.WARNING
        and r.name == "family_assistant.tools.engineering"
    ]
    assert len(warning_records) == 1
    assert "query_database failed" in warning_records[0].message
    assert warning_records[0].exc_info is None


@pytest.mark.asyncio
async def test_query_database_syntax_error_returns_error_without_error_log(
    db_engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Ad-hoc SQL syntax mistakes should return an error without logging ERROR."""
    db = Database(engine=db_engine)
    exec_context = _make_exec_context(db)
    with caplog.at_level(logging.DEBUG):
        result = await query_database(exec_context, "SELECT FROM")
    data = result.get_data()
    assert isinstance(data, dict)
    assert "error" in data

    error_records = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert not error_records, f"Expected no ERROR logs, got: {error_records}"


@pytest.mark.asyncio
async def test_normal_app_database_error_still_logs_error(
    db_engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Normal application database errors must still log at ERROR level with exc_info."""
    db = Database(engine=db_engine)
    with caplog.at_level(logging.DEBUG), pytest.raises(DBAPIError):
        await db.execute(text("SELECT * FROM nonexistent_table_app_code"))

    error_records = [
        r
        for r in caplog.records
        if r.levelno >= logging.ERROR and r.name == "family_assistant.storage.database"
    ]
    assert len(error_records) == 1
    assert "Non-retryable database error" in error_records[0].message
    assert error_records[0].exc_info is not None


@pytest.mark.asyncio
async def test_database_atomic_log_errors_control(
    db_engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Database.atomic log_errors parameter controls whether errors are logged as ERROR."""
    db = Database(engine=db_engine)

    async def _failing_query(txn: DatabaseTransaction) -> None:
        await txn.connection.execute(text("SELECT * FROM nonexistent_suppressed"))

    # When log_errors=False, no ERROR log is emitted
    with caplog.at_level(logging.DEBUG), pytest.raises(DBAPIError):
        await db.atomic(_failing_query, log_errors=False)

    error_records = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert not error_records, (
        f"Expected no ERROR logs when suppressed, got: {error_records}"
    )

    caplog.clear()

    # When log_errors=True, ERROR log with traceback is emitted
    with caplog.at_level(logging.DEBUG), pytest.raises(DBAPIError):
        await db.atomic(_failing_query, log_errors=True)

    error_records = [
        r
        for r in caplog.records
        if r.levelno >= logging.ERROR and r.name == "family_assistant.storage.database"
    ]
    assert len(error_records) == 1
    assert "Non-retryable database error" in error_records[0].message
    assert error_records[0].exc_info is not None


# --- read_error_logs tests ---


@pytest.mark.asyncio
async def test_read_error_logs_empty(
    db_engine: AsyncEngine,
) -> None:
    """read_error_logs returns empty list when no logs exist."""
    db = Database(engine=db_engine)
    exec_context = _make_exec_context(db)
    result = await read_error_logs(exec_context)
    data = result.get_data()
    assert isinstance(data, dict)
    assert data["count"] == 0
    assert data["logs"] == []


@pytest.mark.asyncio
async def test_read_error_logs_returns_inserted_logs(
    db_engine: AsyncEngine,
) -> None:
    """read_error_logs should return logs that were inserted."""
    db = Database(engine=db_engine)
    await _insert_error_log(db, level="ERROR", message="Something went wrong")
    await _insert_error_log(db, level="WARNING", message="Something might be wrong")

    exec_context = _make_exec_context(db)
    result = await read_error_logs(exec_context)
    data = result.get_data()
    assert isinstance(data, dict)
    assert data["count"] == 2


@pytest.mark.asyncio
async def test_read_error_logs_filters_by_level(
    db_engine: AsyncEngine,
) -> None:
    """read_error_logs should respect the level filter."""
    db = Database(engine=db_engine)
    await _insert_error_log(db, level="ERROR", message="An error")
    await _insert_error_log(db, level="WARNING", message="A warning")

    exec_context = _make_exec_context(db)
    result = await read_error_logs(exec_context, level="ERROR")
    data = result.get_data()
    assert isinstance(data, dict)
    assert data["count"] == 1
    assert data["logs"][0]["level"] == "ERROR"
    assert data["logs"][0]["message"] == "An error"


@pytest.mark.asyncio
async def test_read_error_logs_respects_limit(
    db_engine: AsyncEngine,
) -> None:
    """read_error_logs should respect the limit parameter."""
    db = Database(engine=db_engine)
    for i in range(5):
        await _insert_error_log(db, message=f"Error {i}")

    exec_context = _make_exec_context(db)
    result = await read_error_logs(exec_context, limit=2)
    data = result.get_data()
    assert isinstance(data, dict)
    assert data["count"] == 2


@pytest.mark.asyncio
async def test_read_error_logs_limit_capped_at_200(
    db_engine: AsyncEngine,
) -> None:
    """Limit values above 200 should be clamped to 200, and the clamp must
    actually bound the rows fetched, not just the echoed filter value."""
    db = Database(engine=db_engine)
    await db.execute(
        insert(error_logs_table).values([
            {
                "logger_name": "test.module",
                "level": "ERROR",
                "message": f"Error {i}",
            }
            for i in range(201)
        ])
    )
    exec_context = _make_exec_context(db)
    result = await read_error_logs(exec_context, limit=500)
    data = result.get_data()
    assert isinstance(data, dict)
    assert data["filters"]["limit"] == 200
    assert data["count"] == 200
    assert len(data["logs"]) == 200


@pytest.mark.asyncio
async def test_read_error_logs_negative_limit_clamped(
    db_engine: AsyncEngine,
) -> None:
    """Negative limit values should be clamped to 1, and the clamp must
    actually bound the rows fetched, not just the echoed filter value."""
    db = Database(engine=db_engine)
    await _insert_error_log(db, message="first")
    await _insert_error_log(db, message="second")
    exec_context = _make_exec_context(db)
    result = await read_error_logs(exec_context, limit=-1)
    data = result.get_data()
    assert isinstance(data, dict)
    assert data["filters"]["limit"] == 1
    assert data["count"] == 1
    assert len(data["logs"]) == 1


@pytest.mark.asyncio
async def test_read_error_logs_includes_traceback_omits_extra_data_by_default(
    db_engine: AsyncEngine,
) -> None:
    """Tracebacks are always returned; extra_data is omitted unless requested."""
    db = Database(engine=db_engine)
    stmt = insert(error_logs_table).values(
        logger_name="test.module",
        level="ERROR",
        message="boom",
        traceback="Traceback (most recent call last): frame",
        extra_data={"secret": "value"},
    )
    await db.execute(stmt)

    exec_context = _make_exec_context(db)
    result = await read_error_logs(exec_context)
    data = result.get_data()
    assert isinstance(data, dict)
    assert data["count"] == 1
    # Traceback (code structure, low risk) is always included.
    assert data["logs"][0]["traceback"] == "Traceback (most recent call last): frame"
    # extra_data (arbitrary logged JSON) is stripped by default.
    assert "extra_data" not in data["logs"][0]
    assert data["filters"]["include_extra_data"] is False


@pytest.mark.asyncio
async def test_read_error_logs_includes_extra_data_when_requested(
    db_engine: AsyncEngine,
) -> None:
    db = Database(engine=db_engine)
    stmt = insert(error_logs_table).values(
        logger_name="test.module",
        level="ERROR",
        message="boom",
        extra_data={"request_id": "abc123"},
    )
    await db.execute(stmt)

    exec_context = _make_exec_context(db)
    result = await read_error_logs(exec_context, include_extra_data=True)
    data = result.get_data()
    assert isinstance(data, dict)
    assert data["logs"][0]["extra_data"] == {"request_id": "abc123"}


@pytest.mark.asyncio
async def test_read_error_logs_respects_since_hours(
    db_engine: AsyncEngine,
) -> None:
    """since_hours excludes logs older than the window."""
    now = datetime.now(UTC)
    db = Database(engine=db_engine)
    await db.execute(
        insert(error_logs_table).values(
            logger_name="test.module",
            level="ERROR",
            message="recent",
            timestamp=now - timedelta(hours=1),
        )
    )
    await db.execute(
        insert(error_logs_table).values(
            logger_name="test.module",
            level="ERROR",
            message="old",
            timestamp=now - timedelta(hours=48),
        )
    )

    exec_context = _make_exec_context(db)
    result = await read_error_logs(exec_context, since_hours=24)
    data = result.get_data()
    assert isinstance(data, dict)
    messages = {log["message"] for log in data["logs"]}
    assert "recent" in messages
    assert "old" not in messages
    assert data["filters"]["since_hours"] == 24


@pytest.mark.asyncio
async def test_read_error_logs_rejects_non_bool_extra_data_flag(
    db_engine: AsyncEngine,
) -> None:
    """A truthy non-bool (e.g. the string "true" from a script kwarg) is rejected.

    The policy matcher compares exact types, so a deny rule on
    ``include_extra_data: true`` never fires for the string ``"true"``; the tool
    must therefore refuse non-bool values instead of treating them as truthy.
    """
    db = Database(engine=db_engine)
    stmt = insert(error_logs_table).values(
        logger_name="test.module",
        level="ERROR",
        message="boom",
        extra_data={"secret": "value"},
    )
    await db.execute(stmt)

    exec_context = _make_exec_context(db)
    result = await read_error_logs(
        exec_context,
        include_extra_data="true",  # type: ignore[arg-type]  # exercising script-kwarg type bypass
    )
    data = result.get_data()
    assert isinstance(data, dict)
    assert "error" in data
    assert "boolean" in data["error"]


@pytest.mark.asyncio
async def test_read_error_logs_default_window_excludes_old_logs(
    db_engine: AsyncEngine,
) -> None:
    """The window is always bounded: omitting since_hours means 7 days, not all logs."""
    now = datetime.now(UTC)
    db = Database(engine=db_engine)
    await db.execute(
        insert(error_logs_table).values(
            logger_name="test.module",
            level="ERROR",
            message="recent",
            timestamp=now - timedelta(hours=1),
        )
    )
    await db.execute(
        insert(error_logs_table).values(
            logger_name="test.module",
            level="ERROR",
            message="ancient",
            timestamp=now - timedelta(hours=200),
        )
    )

    exec_context = _make_exec_context(db)
    result = await read_error_logs(exec_context)
    data = result.get_data()
    assert isinstance(data, dict)
    messages = {log["message"] for log in data["logs"]}
    assert "recent" in messages
    assert "ancient" not in messages
    assert data["filters"]["since_hours"] == 168


@pytest.mark.asyncio
async def test_read_error_logs_rejects_non_positive_window(
    db_engine: AsyncEngine,
) -> None:
    """Non-positive since_hours used to mean 'unbounded'; it is now rejected."""
    db = Database(engine=db_engine)
    exec_context = _make_exec_context(db)
    result = await read_error_logs(exec_context, since_hours=0)
    data = result.get_data()
    assert isinstance(data, dict)
    assert "error" in data
    assert "positive" in data["error"]


@pytest.mark.asyncio
async def test_read_error_logs_caps_window_at_retention(
    db_engine: AsyncEngine,
) -> None:
    """since_hours is capped at 720 (the 30-day retention default), and the
    cap must actually bound the query, not just the echoed filter value."""
    now = datetime.now(UTC)
    db = Database(engine=db_engine)
    await db.execute(
        insert(error_logs_table).values(
            logger_name="test.module",
            level="ERROR",
            message="within retention",
            timestamp=now - timedelta(hours=700),
        )
    )
    await db.execute(
        insert(error_logs_table).values(
            logger_name="test.module",
            level="ERROR",
            message="beyond retention",
            timestamp=now - timedelta(hours=800),
        )
    )

    exec_context = _make_exec_context(db)
    result = await read_error_logs(exec_context, since_hours=100_000)
    data = result.get_data()
    assert isinstance(data, dict)
    assert data["filters"]["since_hours"] == 720
    messages = {log["message"] for log in data["logs"]}
    assert "within retention" in messages
    assert "beyond retention" not in messages
