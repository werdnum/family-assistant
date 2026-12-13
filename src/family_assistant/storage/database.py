"""Commit-as-you-go database access.

Two types share one query surface and differ in exactly one way: when the work
becomes durable.

``Database`` is a stateless handle. Every operation on it acquires a
connection, begins a transaction, executes, commits, and releases — so the
write is durable the moment the call returns, and the handle can be passed
freely across turns, tasks, and tool calls without holding anything open.

``DatabaseTransaction`` is the explicit atomic block, for the sequences where
rollback is load-bearing:

    async with db.transaction() as txn:
        run_id = await txn.delegation_runs.create_run(...)
        await txn.tasks.enqueue(DELEGATED_PROFILE_RUN_TASK_TYPE, ...)

The two are deliberately **not** subtypes of each other. A function that must
run inside its caller's transaction takes ``DatabaseTransaction``; everything
else takes ``Database``. ``ToolExecutionContext.db_context`` is typed
``Database``, which makes "transaction held across a tool call"
unrepresentable rather than a code-review catch.

See docs/design/db-commit-as-you-go.md.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import random
import sqlite3
import weakref
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import Table, insert, select, update
from sqlalchemy.exc import (
    DBAPIError,
    InvalidRequestError,
    MultipleResultsFound,
    NoResultFound,
)
from sqlalchemy.sql import Delete, Insert, Update

from family_assistant.memory.limits import MemoryLimits
from family_assistant.request_side_effects import mark_state_changed
from family_assistant.storage.sync_tracking import (
    COUNTER_ROW_ID,
    SYNC_CURSOR_COLUMN,
    sync_cursor_counter_table,
    sync_tombstones_table,
    sync_wakeup_for,
    synced_table,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine
    from types import TracebackType

    from sqlalchemy import TextClause
    from sqlalchemy.engine import CursorResult
    from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
    from sqlalchemy.sql import Select

    from family_assistant.storage.repositories import (
        ArtifactReviewRepository,
        AutomationsRepository,
        CalendarProvenanceRepository,
        ChatGPTPlanRepository,
        ConfirmationRequestsRepository,
        ConversationSharesRepository,
        ConversationSummariesRepository,
        ConversationThreadsRepository,
        DelegationRunsRepository,
        EmailRepository,
        ErrorLogsRepository,
        EventsRepository,
        HistoryCompactionRepository,
        IosPushTokenRepository,
        MCPEventCursorsRepository,
        MemoryChangeLogRepository,
        MemoryReviewRepository,
        MemoryStoreRepository,
        MessageHistoryRepository,
        NotesRepository,
        OAuthConnectionsRepository,
        PushSubscriptionRepository,
        ScheduleAutomationsRepository,
        ScriptsRepository,
        TaintAuditEventsRepository,
        TasksRepository,
        TurnFeedbackRepository,
        UserQuestionsRepository,
        VectorRepository,
        VoiceSessionsRepository,
        WorkerTasksRepository,
    )
    from family_assistant.storage.repositories.a2a_tasks import A2ATasksRepository
    from family_assistant.storage.repositories.claude_agent_sessions import (
        ClaudeAgentSessionsRepository,
    )
    from family_assistant.storage.repositories.sync import SyncRepository

logger = logging.getLogger(__name__)

# PostgreSQL SQLSTATE codes - the authoritative way to identify error types
# See: https://www.postgresql.org/docs/current/errcodes-appendix.html
# The only failures a replay can fix: the transaction rolled back cleanly and
# nothing it wrote reached the database.
PGCODE_SERIALIZATION_FAILURE = "40001"  # Concurrent transaction conflict
PGCODE_DEADLOCK_DETECTED = "40P01"  # Two processes blocked each other


class AmbientTransactionError(RuntimeError):
    """A ``Database`` handle was used inside an open transaction.

    Opening a second transaction scope from inside ``async with
    db.transaction():`` is a hard deadlock on SQLite (whose engine lock is
    already held by the enclosing block) and, on PostgreSQL, a silent write on
    another connection that escapes the enclosing rollback. Both are worse than
    an exception, so the handle refuses.

    The fix is one of: use the transaction object (``txn.notes...``) instead of
    the handle; hoist the handle work to before the block; or, for genuine
    fire-and-forget work, spawn it with :func:`spawn_detached`.
    """


# Set for the duration of an explicit transaction. Deliberately inherited by
# child tasks with no identity-based exemption: an *awaited* child that reaches
# the handle is exactly the dangerous case -- on SQLite the parent waits on the
# child while the child waits on the parent's engine lock.
_AMBIENT_TRANSACTION: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "family_assistant_ambient_db_transaction", default=False
)


def in_transaction() -> bool:
    """Whether an explicit transaction is open in this context.

    Exposed so tests can assert the boundaries the guard itself cannot see --
    that no LLM call or tool dispatch happens with a transaction open.
    """
    return _AMBIENT_TRANSACTION.get()


def spawn_detached[T](
    coro: Coroutine[Any, Any, T],
    *,
    name: str | None = None,
) -> asyncio.Task[T]:
    """Start ``coro`` in a task that does not inherit an ambient transaction.

    For fire-and-forget work that must not be tied to the caller's transaction
    — the database log handler is the canonical user. Its writes then merely
    queue behind the enclosing block on SQLite's engine lock instead of being
    rejected by the ambient-transaction guard.
    """
    context = contextvars.copy_context()
    context.run(_AMBIENT_TRANSACTION.set, False)
    return asyncio.create_task(coro, name=name, context=context)


# Deployment-level history taint epoch (taint_policy.history_taint_epoch),
# registered per engine. Database handles are created from a bare engine at
# dozens of call sites, so the epoch is attached to the engine once at startup
# instead of being re-threaded through every creation site. Weak keys keep
# short-lived test engines from accumulating entries.
_ENGINE_HISTORY_TAINT_EPOCHS: weakref.WeakKeyDictionary[AsyncEngine, datetime] = (
    weakref.WeakKeyDictionary()
)

# SQLite funnels every connection through one StaticPool connection, so two
# transaction scopes on one engine would otherwise silently share a single
# transaction. A per-engine lock held from begin to commit serializes them
# instead. All transactions are short under commit-as-you-go, so the
# serialization is cheap.
_ENGINE_TRANSACTION_LOCKS: weakref.WeakKeyDictionary[AsyncEngine, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)

# Conversation-memory limits (memory_config), registered per engine at startup
# for the same reason as the taint epoch above.
_ENGINE_MEMORY_LIMITS: weakref.WeakKeyDictionary[AsyncEngine, MemoryLimits] = (
    weakref.WeakKeyDictionary()
)


def set_engine_history_taint_epoch(
    engine: AsyncEngine,
    epoch: datetime | None,
) -> None:
    """Attach the deployment history taint epoch to a database engine.

    Called once at application startup with
    ``taint_policy.history_taint_epoch``. ``None`` (the default for engines
    that were never configured) disables the pre-epoch amnesty, preserving the
    conservative legacy-fallback behavior.
    """
    if epoch is None:
        _ENGINE_HISTORY_TAINT_EPOCHS.pop(engine, None)
        return
    if epoch.tzinfo is None:
        msg = "history taint epoch must be timezone-aware"
        raise ValueError(msg)
    _ENGINE_HISTORY_TAINT_EPOCHS[engine] = epoch


def _engine_history_taint_epoch(engine: AsyncEngine) -> datetime | None:
    """Return the history taint epoch configured on an engine, if any."""
    return _ENGINE_HISTORY_TAINT_EPOCHS.get(engine)


def set_engine_memory_limits(engine: AsyncEngine, limits: MemoryLimits) -> None:
    """Attach the deployment's conversation-memory limits to a database engine.

    Called once at startup from ``memory_config``. Registered per engine for
    the same reason as the taint epoch above: handles are created from a bare
    engine at dozens of call sites, and the memory store's shape must be the
    same one whichever of them a write arrives through.
    """
    _ENGINE_MEMORY_LIMITS[engine] = limits


def _engine_transaction_lock(engine: AsyncEngine) -> asyncio.Lock | None:
    """Return the transaction-scope lock for ``engine``, or None if unneeded."""
    if engine.dialect.name != "sqlite":
        return None
    lock = _ENGINE_TRANSACTION_LOCKS.get(engine)
    if lock is None:
        lock = asyncio.Lock()
        _ENGINE_TRANSACTION_LOCKS[engine] = lock
    return lock


async def dispose_engine(engine: AsyncEngine) -> None:
    """Dispose ``engine`` without racing a transaction still running on it.

    On SQLite every transaction runs on the StaticPool's one connection.
    Disposing closes that connection, and the close awaits, so a background
    task can check the connection out in the meantime, find it closed, and
    start reconnecting. StaticPool.dispose then fails with
    ``KeyError: 'connection'``. Holding the transaction lock keeps any
    transaction from running while the pool is disposed. Work that starts
    afterwards connects to the recreated pool.
    """
    lock = _engine_transaction_lock(engine)
    if lock is None:
        await engine.dispose()
        return
    async with lock:
        await engine.dispose()


def sanitize_text_for_postgres(text: str | None) -> str | None:
    """
    Sanitize text content for storage in PostgreSQL TEXT columns.

    PostgreSQL TEXT columns don't allow null bytes (\\x00) which can appear in:
    - Browser console output from Playwright
    - Binary data accidentally treated as text
    - External API responses with embedded null bytes

    This function:
    1. Removes null bytes (PostgreSQL doesn't allow them in TEXT)
    2. Handles invalid UTF-8 surrogate characters by replacing them
    3. Preserves valid control characters (tabs, newlines, ANSI escapes)

    Args:
        text: The text to sanitize, or None

    Returns:
        Sanitized text safe for PostgreSQL, or None if input was None
    """
    if text is None:
        return None

    # Remove null bytes - PostgreSQL doesn't allow them in TEXT columns
    text = text.replace("\x00", "")

    # Handle potential surrogate characters or other encoding issues
    # by round-tripping through UTF-8 with error replacement
    # This catches lone surrogates (U+D800-U+DFFF) and replaces them
    try:
        text = text.encode("utf-8", errors="surrogatepass").decode(
            "utf-8", errors="replace"
        )
    except UnicodeDecodeError, UnicodeEncodeError:
        # If encoding fails completely, replace all problematic chars
        text = text.encode("utf-8", errors="replace").decode("utf-8", errors="replace")

    return text


def _is_sqlite_lock_error(orig: BaseException | None) -> bool:
    """Whether SQLite refused the write because something else held the lock.

    Reported before the transaction does any work, so a replay is safe.
    """
    if not isinstance(orig, sqlite3.OperationalError):
        return False
    message = str(orig).lower()
    return "database is locked" in message or "database table is locked" in message


def _is_retryable(exc: DBAPIError) -> bool:
    """Whether a failed unit of work is worth replaying.

    An allowlist, deliberately. ``atomic()`` replays the entire closure, so a
    retry is only correct for failures the database guarantees rolled back:
    PostgreSQL serialization failures and deadlocks, and SQLite lock
    contention. Everything else is either deterministic (a replay reproduces
    it) or of unknown outcome -- a connection dropped mid-commit above all,
    where the server may well have committed. Replaying that would write a
    second message-history row, or a second task under a fresh uuid, instead
    of surfacing the uncertainty to the caller.
    """
    pgcode = getattr(exc.orig, "pgcode", None)
    if pgcode is not None:
        return pgcode in {PGCODE_SERIALIZATION_FAILURE, PGCODE_DEADLOCK_DETECTED}
    return _is_sqlite_lock_error(exc.orig)


@dataclass(frozen=True)
class ExecuteResult:
    """The parts of a statement's result that outlive its connection.

    A handle operation commits and releases its connection before returning, so
    a live ``CursorResult`` would already be closed by the time the caller read
    it. Results are therefore materialized at execution time, which also makes
    the value safe to hold across an ``await``.
    """

    rowcount: int
    # ast-grep-ignore: no-dict-any - database rows have dynamic columns from query
    rows: list[dict[str, Any]] = field(default_factory=list)
    inserted_primary_key: tuple[Any, ...] | None = None
    lastrowid: int | None = None

    # The accessors below mirror SQLAlchemy's ``Result`` names and strictness
    # for the materialized subset, so a RETURNING statement reads the same way
    # it did against a live cursor.

    # ast-grep-ignore: no-dict-any - database rows have dynamic columns from query
    def all(self) -> list[dict[str, Any]]:
        """Every returned row."""
        return self.rows

    # ast-grep-ignore: no-dict-any - database rows have dynamic columns from query
    def one(self) -> dict[str, Any]:
        """The single returned row, or raise."""
        if not self.rows:
            raise NoResultFound("No row was returned")
        if len(self.rows) > 1:
            raise MultipleResultsFound("Multiple rows were returned for one()")
        return self.rows[0]

    # ast-grep-ignore: no-dict-any - database rows have dynamic columns from query
    def one_or_none(self) -> dict[str, Any] | None:
        """The single returned row, None if there were none, or raise if many."""
        if len(self.rows) > 1:
            raise MultipleResultsFound("Multiple rows were returned for one_or_none()")
        return self.rows[0] if self.rows else None

    def scalar_one(self) -> Any:  # noqa: ANN401 - the value's type is the caller's column type
        """The first column of the single returned row, or raise."""
        return next(iter(self.one().values()))

    def scalar_one_or_none(self) -> Any:  # noqa: ANN401 - the value's type is the caller's column type
        """The first column of the single returned row, or None."""
        row = self.one_or_none()
        return next(iter(row.values())) if row else None


def _materialize(result: CursorResult[Any]) -> ExecuteResult:
    """Read everything from ``result`` that must survive the commit."""
    rowcount = result.rowcount
    rows = (
        [dict(mapping) for mapping in result.mappings().all()]
        if result.returns_rows
        else []
    )

    inserted_primary_key: tuple[Any, ...] | None = None
    lastrowid: int | None = None
    if result.is_insert:
        # Both raise InvalidRequestError for inserts they don't apply to
        # (executemany, RETURNING, backends without a rowid).
        with contextlib.suppress(InvalidRequestError, AttributeError):
            primary_key = result.inserted_primary_key
            if primary_key is not None:
                inserted_primary_key = tuple(primary_key)
        with contextlib.suppress(InvalidRequestError, AttributeError):
            lastrowid = result.lastrowid

    return ExecuteResult(
        rowcount=rowcount,
        rows=rows,
        inserted_primary_key=inserted_primary_key,
        lastrowid=lastrowid,
    )


class DatabaseExecutor(ABC):
    """The query surface repositories are written against.

    Implemented by both :class:`Database` and :class:`DatabaseTransaction`, so
    a repository method works identically whether it was reached through the
    handle (own transaction, committed on return) or from inside a caller's
    explicit block (joins it).
    """

    def __init__(self) -> None:
        self._repositories: dict[type, object] = {}

    # --- Query surface -----------------------------------------------------

    @property
    @abstractmethod
    def engine(self) -> AsyncEngine:
        """The engine this executor runs against."""

    @property
    def dialect_name(self) -> str:
        """The SQLAlchemy dialect name, e.g. ``postgresql`` or ``sqlite``."""
        return self.engine.dialect.name

    @property
    def memory_limits(self) -> MemoryLimits:
        """The conversation-memory limits every memory write on this executor obeys."""
        return _ENGINE_MEMORY_LIMITS.get(self.engine, MemoryLimits.DEFAULTS)

    @property
    def history_taint_epoch(self) -> datetime | None:
        """The deployment history taint epoch configured on this engine, if any."""
        return _engine_history_taint_epoch(self.engine)

    @abstractmethod
    async def execute(
        self,
        query: Select | Insert | Update | Delete | TextClause,
        # ast-grep-ignore: no-dict-any - raw SQL bind parameters with dynamic column names
        params: dict[str, Any] | None = None,
    ) -> ExecuteResult:
        """Execute a statement and return its materialized result."""

    @abstractmethod
    async def atomic[T](
        self,
        body: Callable[[DatabaseTransaction], Awaitable[T]],
        *,
        log_errors: bool = True,
    ) -> T:
        """Run ``body`` as one atomic unit.

        On a :class:`Database` handle this opens a transaction, runs the
        closure, and commits — replaying the whole closure after a rollback if
        the failure was retryable. On a :class:`DatabaseTransaction` it joins:
        the closure runs once against the ambient transaction and retry belongs
        to whoever opened it.

        The closure form (rather than ``async with``) exists precisely so the
        body *can* be re-entered on retry, which means a closure must confine
        its side effects to the transaction.
        """

    async def fetch_all(
        self,
        query: Select | TextClause,
        # ast-grep-ignore: no-dict-any - raw SQL bind parameters with dynamic column names
        params: dict[str, Any] | None = None,
        # ast-grep-ignore: no-dict-any - database rows have dynamic columns from query
    ) -> list[dict[str, Any]]:
        """Execute a query and return all rows as dictionaries."""
        return (await self.execute(query, params)).rows

    async def fetch_one(
        self,
        query: Select | TextClause,
        # ast-grep-ignore: no-dict-any - raw SQL bind parameters with dynamic column names
        params: dict[str, Any] | None = None,
        # ast-grep-ignore: no-dict-any - database row has dynamic columns from query
    ) -> dict[str, Any] | None:
        """Execute a query and return the first row, or None."""
        rows = (await self.execute(query, params)).rows
        return rows[0] if rows else None

    async def fetch_value(
        self,
        query: Select | TextClause,
        # ast-grep-ignore: no-dict-any - raw SQL bind parameters with dynamic column names
        params: dict[str, Any] | None = None,
    ) -> Any:  # noqa: ANN401 - the value's type is the caller's column type
        """Execute a query and return the first column of the first row."""
        row = await self.fetch_one(query, params)
        if row is None:
            return None
        return next(iter(row.values()), None)

    async def init_vector_db(self) -> None:
        """Initialize vector database components."""
        await self.vector.init_db()

    # --- Repository namespace ---------------------------------------------

    def _repository[T](self, repository_class: type[T]) -> T:
        cached = self._repositories.get(repository_class)
        if cached is None:
            cached = repository_class(self)  # type: ignore[call-arg] # every repository takes an executor
            self._repositories[repository_class] = cached
        return cached  # type: ignore[return-value] # keyed by its own class

    @property
    def history_compaction(self) -> HistoryCompactionRepository:
        """Get the history compaction event repository instance."""
        from family_assistant.storage.repositories.history_compaction import (  # noqa: PLC0415
            HistoryCompactionRepository,
        )

        return self._repository(HistoryCompactionRepository)

    @property
    def memory_change_log(self) -> MemoryChangeLogRepository:
        """Get the memory change log repository instance."""
        from family_assistant.storage.repositories.memory_change_log import (  # noqa: PLC0415
            MemoryChangeLogRepository,
        )

        return self._repository(MemoryChangeLogRepository)

    @property
    def memory_review(self) -> MemoryReviewRepository:
        """Get the memory review watermark and enablement repository instance."""
        from family_assistant.storage.repositories.memory_review import (  # noqa: PLC0415
            MemoryReviewRepository,
        )

        return self._repository(MemoryReviewRepository)

    @property
    def memory_store(self) -> MemoryStoreRepository:
        """Get the household memory store repository instance."""
        from family_assistant.storage.repositories.memory_store import (  # noqa: PLC0415
            MemoryStoreRepository,
        )

        return self._repository(MemoryStoreRepository)

    @property
    def calendar_provenance(self) -> CalendarProvenanceRepository:
        """Get durable provenance for assistant-written calendar events."""
        from family_assistant.storage.repositories import (  # noqa: PLC0415
            CalendarProvenanceRepository,
        )

        return self._repository(CalendarProvenanceRepository)

    @property
    def artifact_review(self) -> ArtifactReviewRepository:
        """Get the artifact review and human confirmation repository."""
        from family_assistant.storage.repositories.artifact_review import (  # noqa: PLC0415 - lazy import to avoid circular dependency
            ArtifactReviewRepository,
        )

        return self._repository(ArtifactReviewRepository)

    @property
    def notes(self) -> NotesRepository:
        """Get the notes repository instance."""
        from family_assistant.storage.repositories import (  # noqa: PLC0415
            NotesRepository,
        )

        return self._repository(NotesRepository)

    @property
    def chatgpt_plan(self) -> ChatGPTPlanRepository:
        """Get the ChatGPT plan sign-in repository instance."""
        from family_assistant.storage.repositories import (  # noqa: PLC0415
            ChatGPTPlanRepository,
        )

        return self._repository(ChatGPTPlanRepository)

    @property
    def claude_agent_sessions(self) -> ClaudeAgentSessionsRepository:
        """Get the stored Claude Code sessions repository instance."""
        from family_assistant.storage.repositories.claude_agent_sessions import (  # noqa: PLC0415
            ClaudeAgentSessionsRepository,
        )

        return self._repository(ClaudeAgentSessionsRepository)

    @property
    def oauth_connections(self) -> OAuthConnectionsRepository:
        """Get the OAuth connections repository instance."""
        from family_assistant.storage.repositories import (  # noqa: PLC0415
            OAuthConnectionsRepository,
        )

        return self._repository(OAuthConnectionsRepository)

    @property
    def tasks(self) -> TasksRepository:
        """Get the tasks repository instance."""
        from family_assistant.storage.repositories import (  # noqa: PLC0415
            TasksRepository,
        )

        return self._repository(TasksRepository)

    @property
    def sync(self) -> SyncRepository:
        """Get the client sync repository instance."""
        # Repositories import this module, so a module-level import would be a cycle.
        from family_assistant.storage.repositories.sync import (  # noqa: PLC0415
            SyncRepository,
        )

        return self._repository(SyncRepository)

    @property
    def turn_feedback(self) -> TurnFeedbackRepository:
        """Get the turn feedback repository instance."""
        from family_assistant.storage.repositories import (  # noqa: PLC0415
            TurnFeedbackRepository,
        )

        return self._repository(TurnFeedbackRepository)

    @property
    def voice_sessions(self) -> VoiceSessionsRepository:
        """Get the voice session setup record repository instance."""
        from family_assistant.storage.repositories import (  # noqa: PLC0415
            VoiceSessionsRepository,
        )

        return self._repository(VoiceSessionsRepository)

    @property
    def message_history(self) -> MessageHistoryRepository:
        """Get the message history repository instance."""
        from family_assistant.storage.repositories import (  # noqa: PLC0415
            MessageHistoryRepository,
        )

        return self._repository(MessageHistoryRepository)

    @property
    def email(self) -> EmailRepository:
        """Get the email repository instance."""
        from family_assistant.storage.repositories import (  # noqa: PLC0415
            EmailRepository,
        )

        return self._repository(EmailRepository)

    @property
    def delegation_runs(self) -> DelegationRunsRepository:
        """Get the delegation runs repository instance."""
        from family_assistant.storage.repositories import (  # noqa: PLC0415
            DelegationRunsRepository,
        )

        return self._repository(DelegationRunsRepository)

    @property
    def confirmation_requests(self) -> ConfirmationRequestsRepository:
        """Get the confirmation requests repository instance."""
        from family_assistant.storage.repositories import (  # noqa: PLC0415
            ConfirmationRequestsRepository,
        )

        return self._repository(ConfirmationRequestsRepository)

    @property
    def user_questions(self) -> UserQuestionsRepository:
        """Get the user questions repository instance."""
        from family_assistant.storage.repositories import (  # noqa: PLC0415
            UserQuestionsRepository,
        )

        return self._repository(UserQuestionsRepository)

    @property
    def conversation_shares(self) -> ConversationSharesRepository:
        """Get the conversation shares repository instance."""
        from family_assistant.storage.repositories import (  # noqa: PLC0415
            ConversationSharesRepository,
        )

        return self._repository(ConversationSharesRepository)

    @property
    def conversation_summaries(self) -> ConversationSummariesRepository:
        """Get the conversation summaries repository instance."""
        from family_assistant.storage.repositories import (  # noqa: PLC0415
            ConversationSummariesRepository,
        )

        return self._repository(ConversationSummariesRepository)

    @property
    def conversation_threads(self) -> ConversationThreadsRepository:
        """Get the conversation threads repository instance."""
        from family_assistant.storage.repositories import (  # noqa: PLC0415
            ConversationThreadsRepository,
        )

        return self._repository(ConversationThreadsRepository)

    @property
    def error_logs(self) -> ErrorLogsRepository:
        """Get the error logs repository instance."""
        from family_assistant.storage.repositories import (  # noqa: PLC0415
            ErrorLogsRepository,
        )

        return self._repository(ErrorLogsRepository)

    @property
    def events(self) -> EventsRepository:
        """Get the events repository instance."""
        from family_assistant.storage.repositories import (  # noqa: PLC0415
            EventsRepository,
        )

        return self._repository(EventsRepository)

    @property
    def vector(self) -> VectorRepository:
        """Get the vector repository instance."""
        from family_assistant.storage.repositories import (  # noqa: PLC0415
            VectorRepository,
        )

        return self._repository(VectorRepository)

    @property
    def schedule_automations(self) -> ScheduleAutomationsRepository:
        """Get the schedule automations repository instance."""
        from family_assistant.storage.repositories import (  # noqa: PLC0415
            ScheduleAutomationsRepository,
        )

        return self._repository(ScheduleAutomationsRepository)

    @property
    def automations(self) -> AutomationsRepository:
        """Get the unified automations repository instance."""
        from family_assistant.storage.repositories import (  # noqa: PLC0415
            AutomationsRepository,
        )

        return self._repository(AutomationsRepository)

    @property
    def push_subscriptions(self) -> PushSubscriptionRepository:
        """Get the push subscriptions repository instance."""
        from family_assistant.storage.repositories import (  # noqa: PLC0415
            PushSubscriptionRepository,
        )

        return self._repository(PushSubscriptionRepository)

    @property
    def ios_push_tokens(self) -> IosPushTokenRepository:
        """Get the iOS push tokens repository instance."""
        from family_assistant.storage.repositories import (  # noqa: PLC0415
            IosPushTokenRepository,
        )

        return self._repository(IosPushTokenRepository)

    @property
    def mcp_event_cursors(self) -> MCPEventCursorsRepository:
        """Get the MCP event cursors repository instance."""
        from family_assistant.storage.repositories import (  # noqa: PLC0415
            MCPEventCursorsRepository,
        )

        return self._repository(MCPEventCursorsRepository)

    @property
    def worker_tasks(self) -> WorkerTasksRepository:
        """Get the worker tasks repository instance."""
        from family_assistant.storage.repositories import (  # noqa: PLC0415
            WorkerTasksRepository,
        )

        return self._repository(WorkerTasksRepository)

    @property
    def a2a_tasks(self) -> A2ATasksRepository:
        """Get the A2A tasks repository instance."""
        from family_assistant.storage.repositories.a2a_tasks import (  # noqa: PLC0415
            A2ATasksRepository,
        )

        return self._repository(A2ATasksRepository)

    @property
    def scripts(self) -> ScriptsRepository:
        """Get the scripts repository instance."""
        from family_assistant.storage.repositories import (  # noqa: PLC0415
            ScriptsRepository,
        )

        return self._repository(ScriptsRepository)

    @property
    def taint_audit_events(self) -> TaintAuditEventsRepository:
        """Get the runtime taint audit events repository instance."""
        from family_assistant.storage.repositories import (  # noqa: PLC0415
            TaintAuditEventsRepository,
        )

        return self._repository(TaintAuditEventsRepository)


class Database(DatabaseExecutor):
    """A stateless handle whose every operation commits before it returns.

    Not a context manager. Hold one for as long as you like; it owns no
    connection between calls.
    """

    def __init__(
        self,
        engine: AsyncEngine,
        max_retries: int = 3,
        base_delay: float = 0.5,
        memory_limits: MemoryLimits | None = None,
    ) -> None:
        """
        Args:
            engine: SQLAlchemy AsyncEngine for dependency injection.
            max_retries: Attempts for a unit of work that fails retryably.
            base_delay: Base delay in seconds for exponential backoff.
            memory_limits: Conversation-memory limits for this handle only.
                Deployment-wide limits belong on the engine
                (:func:`set_engine_memory_limits`), so that every handle sees
                them; this override is for tests that exercise a cap.
        """
        super().__init__()
        self._engine = engine
        self.max_retries = max_retries
        self.base_delay = base_delay
        self._memory_limits = memory_limits

    @property
    def engine(self) -> AsyncEngine:
        """The engine this handle runs against."""
        return self._engine

    @property
    def memory_limits(self) -> MemoryLimits:
        """This handle's override, else the engine's, else the defaults."""
        if self._memory_limits is not None:
            return self._memory_limits
        return super().memory_limits

    def transaction(self) -> DatabaseTransaction:
        """Open an explicit atomic block.

        Use for the sequences where rollback is load-bearing; everything else
        belongs on the handle. Nothing inside the block may reach this handle
        (see :class:`AmbientTransactionError`), and nothing inside it may run
        an LLM call or a tool dispatch.
        """
        return DatabaseTransaction(self)

    async def execute(
        self,
        query: Select | Insert | Update | Delete | TextClause,
        # ast-grep-ignore: no-dict-any - raw SQL bind parameters with dynamic column names
        params: dict[str, Any] | None = None,
    ) -> ExecuteResult:
        """Execute one statement in its own transaction, committed on return."""

        async def run(txn: DatabaseTransaction) -> ExecuteResult:
            return await txn.execute(query, params)

        return await self.atomic(run)

    async def atomic[T](
        self,
        body: Callable[[DatabaseTransaction], Awaitable[T]],
        *,
        log_errors: bool = True,
    ) -> T:
        """Run ``body`` in its own transaction, replaying it on retryable failure."""
        _reject_ambient_transaction("Database.atomic()")

        for attempt in range(self.max_retries):
            transaction = self.transaction()
            try:
                async with transaction as txn:
                    return await body(txn)
            except DBAPIError as e:
                if not _is_retryable(e):
                    if log_errors:
                        logger.exception(f"Non-retryable database error: {e}")
                    else:
                        logger.debug(f"Non-retryable database error (suppressed): {e}")
                    raise
                if attempt == self.max_retries - 1:
                    if log_errors:
                        logger.error(
                            "Max retries exceeded for retryable database error. Raising."
                        )
                    else:
                        logger.debug(
                            "Max retries exceeded for retryable database error (suppressed). Raising."
                        )
                    raise
                delay = self.base_delay * (2**attempt) + random.uniform(
                    0, self.base_delay
                )
                if log_errors:
                    logger.warning(
                        f"Retryable DBAPIError (attempt {attempt + 1}/{self.max_retries}): "
                        f"{e}. Retrying in {delay:.2f}s."
                    )
                else:
                    logger.debug(
                        f"Retryable DBAPIError (attempt {attempt + 1}/{self.max_retries}): "
                        f"{e}. Retrying in {delay:.2f}s."
                    )
                await asyncio.sleep(delay)

        raise RuntimeError("Database operation failed after multiple retries")


class DatabaseTransaction(DatabaseExecutor):
    """One connection, one transaction, committed when the block exits.

    Obtained from :meth:`Database.transaction` or passed to an
    :meth:`DatabaseExecutor.atomic` closure. Statement failures raise
    immediately: an ``async with`` body cannot be re-entered, and retrying
    inside an aborted transaction is futile.
    """

    def __init__(self, database: Database) -> None:
        super().__init__()
        self._database = database
        self._connection: AsyncConnection | None = None
        self._lock: asyncio.Lock | None = None
        self._token: contextvars.Token[bool] | None = None
        self._transaction_cm: Any = None
        self._on_commit_callbacks: list[Callable[[], Any]] = []
        # Allocated by the first write to a synced table; every synced row this
        # transaction writes carries it. See storage/sync_tracking.py.
        self._sync_cursor: int | None = None

    @property
    def engine(self) -> AsyncEngine:
        """The engine this transaction runs against."""
        return self._database.engine

    @property
    def memory_limits(self) -> MemoryLimits:
        """The limits of the handle this transaction was opened from."""
        return self._database.memory_limits

    @property
    def connection(self) -> AsyncConnection:
        """The live connection, for the few callers that need one directly.

        Savepoints (``conn.begin_nested()``) and ORM sessions bound to a
        connection are the legitimate users; both require a guaranteed
        enclosing transaction, which is exactly what this type provides.
        """
        if self._connection is None:
            raise RuntimeError("DatabaseTransaction is not active")
        return self._connection

    async def __aenter__(self) -> DatabaseTransaction:
        """Acquire a connection and begin the transaction."""
        if self._connection is not None:
            raise RuntimeError("DatabaseTransaction is not reentrant")
        _reject_ambient_transaction("Database.transaction()")

        self._lock = _engine_transaction_lock(self.engine)
        if self._lock is not None:
            await self._lock.acquire()
        try:
            self._transaction_cm = self.engine.begin()
            self._connection = await self._transaction_cm.__aenter__()
        except BaseException:
            self._release_lock()
            raise
        self._token = _AMBIENT_TRANSACTION.set(True)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Commit the transaction, or roll it back if the block raised."""
        if self._transaction_cm is None:
            return
        committed = False
        try:
            await self._transaction_cm.__aexit__(exc_type, exc_val, exc_tb)
            committed = exc_type is None
        finally:
            if self._token is not None:
                _AMBIENT_TRANSACTION.reset(self._token)
                self._token = None
            self._connection = None
            self._transaction_cm = None
            self._release_lock()
            callbacks, self._on_commit_callbacks = self._on_commit_callbacks, []

        if committed:
            for callback in callbacks:
                callback()

    def _release_lock(self) -> None:
        if self._lock is not None:
            self._lock.release()
            self._lock = None

    async def execute(
        self,
        query: Select | Insert | Update | Delete | TextClause,
        # ast-grep-ignore: no-dict-any - raw SQL bind parameters with dynamic column names
        params: dict[str, Any] | None = None,
    ) -> ExecuteResult:
        """Execute a statement on this transaction's connection."""
        if isinstance(query, Insert | Update | Delete):
            # Reported as the write is issued rather than on commit, so a
            # caller deciding whether to abandon this request sees it even if
            # the surrounding transaction has not finished. Raw TextClause
            # writes go unreported; this project queries symbolically.
            mark_state_changed()
            query = await self._stamp_for_sync(query)
        connection = self.connection
        result = (
            await connection.execute(query, params)
            if params
            else await connection.execute(query)
        )
        return _materialize(result)

    async def atomic[T](
        self,
        body: Callable[[DatabaseTransaction], Awaitable[T]],
        *,
        log_errors: bool = True,
    ) -> T:
        """Join this transaction: run ``body`` once, with retry owned by its opener."""
        return await body(self)

    async def _stamp_for_sync(
        self, query: Insert | Update | Delete
    ) -> Insert | Update | Delete:
        """Stamp a write to a synced table with this transaction's cursor.

        Inserts and updates set ``sync_cursor``; a delete first leaves a
        tombstone for every row it is about to remove. Doing it here, for every
        symbolic write, is what lets clients trust that nothing changes without
        a cursor moving. See docs/design/mobile-state-sync.md.
        """
        table = query.table
        if not isinstance(table, Table):
            return query
        spec = synced_table(table.name)
        if spec is None:
            return query
        cursor = await self._allocate_sync_cursor()
        if isinstance(query, Delete):
            await self._record_tombstones(query, table, cursor)
            return query
        if isinstance(query, Insert) and _multi_row_values(query):
            stamped = _stamp_multi_row_insert(query, cursor)
        else:
            stamped = query.values({SYNC_CURSOR_COLUMN: cursor})
        if isinstance(stamped, Insert):
            _stamp_upsert_update(stamped, cursor)
        return stamped

    async def _allocate_sync_cursor(self) -> int:
        if self._sync_cursor is not None:
            return self._sync_cursor
        # The row lock taken here is held until this transaction ends, so any
        # other writer to a synced table waits for this one to commit before it
        # can take the next cursor: cursors become visible in order.
        result = await self.execute(
            update(sync_cursor_counter_table)
            .where(sync_cursor_counter_table.c.id == COUNTER_ROW_ID)
            .values(value=sync_cursor_counter_table.c.value + 1)
            .returning(sync_cursor_counter_table.c.value)
        )
        if not result.rows:
            raise RuntimeError(
                "sync_cursor_counter has no row; the schema was created without it"
            )
        self._sync_cursor = int(result.rows[0]["value"])
        engine = self.engine
        self.on_commit(lambda: sync_wakeup_for(engine).notify())
        return self._sync_cursor

    async def _record_tombstones(
        self, query: Delete, table: Table, cursor: int
    ) -> None:
        spec = synced_table(table.name)
        assert spec is not None
        selected = [table.c[spec.entity_column].label("entity_id")]
        if spec.conversation_column is not None:
            selected.append(table.c[spec.conversation_column].label("conversation_id"))
        if spec.owner_column is not None:
            selected.append(table.c[spec.owner_column].label("owner_user_id"))
        doomed = select(*selected)
        if query.whereclause is not None:
            doomed = doomed.where(query.whereclause)
        rows = (await self.execute(doomed)).rows
        if not rows:
            return
        deleted_at = datetime.now(UTC)
        await self.execute(
            insert(sync_tombstones_table).values([
                {
                    SYNC_CURSOR_COLUMN: cursor,
                    "kind": spec.kind,
                    "entity_id": str(row["entity_id"]),
                    "conversation_id": row.get("conversation_id"),
                    "owner_user_id": row.get("owner_user_id"),
                    "deleted_at": deleted_at,
                }
                for row in rows
            ])
        )

    def on_commit(self, callback: Callable[[], Any]) -> Callable[[], Any]:
        """Register a callback to run once this transaction has committed.

        Held on the transaction object rather than on SQLAlchemy's ``commit``
        connection event, which fires *before* the DBAPI commit: a worker woken
        from there can poll a queue whose row is not yet visible, and the
        callback would still run if the commit then failed. These run after the
        transaction context has exited successfully, and are discarded with the
        transaction on rollback -- so a replayed ``atomic()`` closure
        re-registers them and they fire exactly once, after the commit that
        actually succeeded.

        Args:
            callback: A callable to be executed after commit.

        Returns:
            The original callback for chaining.
        """
        # Accessing the connection asserts the transaction is active, so a
        # callback cannot be registered on a finished transaction.
        _ = self.connection
        self._on_commit_callbacks.append(callback)
        return callback


# SQLAlchemy keeps the rows of ``insert(...).values([row, ...])`` here; a scalar
# ``.values()`` cannot be added to that form, so the stamp goes into each row.
_MULTI_VALUES_ATTRIBUTE = "_multi_values"


# ast-grep-ignore: no-dict-any - insert rows map column keys to arbitrary bound values
def _multi_row_values(statement: Insert) -> tuple[list[dict[Any, Any]], ...]:
    return getattr(statement, _MULTI_VALUES_ATTRIBUTE, ())


def _stamp_multi_row_insert(statement: Insert, cursor: int) -> Insert:
    # SQLAlchemy's own copy step for generative edits; the caller's statement is untouched.
    stamped = statement._generate()
    setattr(
        stamped,
        _MULTI_VALUES_ATTRIBUTE,
        tuple(
            [{**row, SYNC_CURSOR_COLUMN: cursor} for row in rows]
            for rows in _multi_row_values(statement)
        ),
    )
    return stamped


def _stamp_upsert_update(statement: Insert, cursor: int) -> None:
    """Carry the cursor into an upsert's ``ON CONFLICT DO UPDATE`` branch.

    ``Insert.values`` stamps the row the statement would insert, but when the
    row already exists the update branch is what runs, and it sets only the
    columns its ``set_`` names. Both dialects keep that list on the conflict
    clause as ``update_values_to_set``.
    """
    clause = getattr(statement, "_post_values_clause", None)
    to_set = getattr(clause, "update_values_to_set", None)
    if to_set is None:
        return
    for key, _value in to_set:
        if getattr(key, "name", key) == SYNC_CURSOR_COLUMN:
            return
    to_set.append((SYNC_CURSOR_COLUMN, cursor))


def _reject_ambient_transaction(operation: str) -> None:
    if _AMBIENT_TRANSACTION.get():
        raise AmbientTransactionError(
            f"{operation} was called inside an open database transaction. "
            "Use the transaction object instead of the handle, hoist the work "
            "to before the block, or spawn genuinely detached work with "
            "storage.database.spawn_detached()."
        )
