"""Repository for message history storage operations."""

import json
import logging
import random
import re
import uuid
from collections import OrderedDict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, NotRequired, TypedDict, cast

from sqlalchemy import Select, String, and_, case, insert, or_, select, union, update
from sqlalchemy.sql import cast as sa_cast
from sqlalchemy.sql import func as sql_func
from sqlalchemy.sql import functions as func
from sqlalchemy.sql.elements import ColumnElement

from family_assistant.llm.content_parts import can_inline_attachment_bytes
from family_assistant.llm.google_types import GeminiProviderMetadata
from family_assistant.llm.messages import (
    AssistantMessage,
    ContentPart,
    ErrorMessage,
    ImageUrlContentPart,
    LLMMessage,
    MessageAttachmentMetadata,
    MessageReasoningInfo,
    MessageWithMetadata,
    ProviderMetadataDict,
    SystemMessage,
    TextContentPart,
    ToolMessage,
    UserMessage,
    full_prompt_tokens,
)
from family_assistant.llm.tool_call import ToolCallFunction, ToolCallItem
from family_assistant.security.taint import (
    LEGACY_MISSING_TAINT_METADATA_LABEL,
    LEGACY_TAINT_METADATA_VERSIONS,
    PRE_ORIGIN_TAINT_METADATA_VERSION,
    TAINT_METADATA_VERSION,
    SourceTrustTier,
    TaintMetadata,
    TaintSource,
    TaintSourceType,
    TurnTaintState,
    amnestied_history_taint_metadata,
    coerce_taint_metadata,
    merge_history_taint,
    strip_legacy_labeled_echoes,
)
from family_assistant.storage.base import attachment_metadata_table
from family_assistant.storage.conversation_summaries import (
    conversation_summaries_table,
)
from family_assistant.storage.conversation_threads import (
    conversation_homes_table,
    conversation_threads_table,
)
from family_assistant.storage.database import DatabaseExecutor, DatabaseTransaction
from family_assistant.storage.delegation_runs import (
    delegation_wake_record_content,
    is_delegation_wake_trigger,
)
from family_assistant.storage.message_history import (
    MESSAGE_CONTENT_ENGLISH_TSVECTOR,
    MESSAGE_CONTENT_SEARCH_CONFIG,
    MESSAGE_CONTENT_TSVECTOR,
    MESSAGE_HISTORY_FTS_SEARCH_CONFIG,
    MESSAGE_HISTORY_SOURCE_TYPE,
    MESSAGE_TOOL_CALLS_ENGLISH_TSVECTOR,
    message_history_table,
)
from family_assistant.storage.repositories.base import BaseRepository
from family_assistant.storage.tasks import TaskPriority
from family_assistant.storage.turn_feedback import turn_feedback_table
from family_assistant.storage.types import (
    ConversationSummaryRow,
    MessageHistoryRow,
    ReviewRejectionNoticeDict,
)
from family_assistant.storage.user_questions import user_questions_table
from family_assistant.storage.vector import delete_documents_by_source

logger = logging.getLogger(__name__)

_MAX_ASSISTANT_ROWS_PER_TOOL_EXAMPLE = 20
_DEFAULT_MESSAGE_HISTORY_LIMIT = 20
_MAX_MESSAGE_HISTORY_LIMIT = 100
_MAX_CONTEXT_MESSAGES_PER_SIDE = 10
_LATEST_MODEL_SELECTION_SCAN_ROWS = 20

MESSAGE_HISTORY_INDEX_DELAY = timedelta(minutes=2)
"""How long a persisted row waits before its turn is indexed.

Long enough that an ordinary turn -- including its tool calls -- has finished
by the time the first of its indexing tasks runs, and short enough that a turn
becomes semantically searchable while the conversation is still going on.
"""

MESSAGE_HISTORY_INDEX_JITTER = timedelta(seconds=60)
"""Spread applied on top of the delay, so a turn's tasks do not come due at once.

The tasks of one turn are identical, and the first to run is what saves the
rest a provider call -- but only if it has finished before they start. Rows
that landed together would otherwise become due together and be handed to
different workers in the same instant.
"""

MessageHistoryScope = Literal["current_conversation", "same_user", "all_accessible"]
MessageHistorySearchMode = Literal["structured", "semantic", "hybrid"]


class MessageHistoryTaintDiagnosticsRow(TypedDict):
    """One grouped message-history taint inventory row."""

    status: Literal["classified", "malformed", "missing", "not_applicable"]
    interface_type: str
    role: str
    processing_profile_id: str | None
    tool_name: str | None
    metadata_version: str | None
    max_tier: str | None
    pre_epoch: bool | None
    oldest_timestamp: datetime
    newest_timestamp: datetime
    count: int


_HISTORY_ROLES_REQUIRING_TAINT_METADATA = {"user", "assistant", "tool"}

# Once-per-conversation guard for the post-epoch missing-metadata regression
# alarm, so one broken write path does not emit an ERROR line on every history
# read of every turn. Process-local log dedup only; carries no policy state.
_POST_EPOCH_MISSING_METADATA_LOGGED: OrderedDict[str, None] = OrderedDict()
_POST_EPOCH_MISSING_METADATA_LOGGED_LIMIT = 1024


def _should_log_post_epoch_missing_metadata(conversation_key: str) -> bool:
    """Return whether this conversation's regression alarm was not yet logged."""
    if conversation_key in _POST_EPOCH_MISSING_METADATA_LOGGED:
        _POST_EPOCH_MISSING_METADATA_LOGGED.move_to_end(conversation_key)
        return False
    _POST_EPOCH_MISSING_METADATA_LOGGED[conversation_key] = None
    while (
        len(_POST_EPOCH_MISSING_METADATA_LOGGED)
        > _POST_EPOCH_MISSING_METADATA_LOGGED_LIMIT
    ):
        _POST_EPOCH_MISSING_METADATA_LOGGED.popitem(last=False)
    return True


def _stored_activated_tools(value: object) -> list[str] | None:
    """The activation list as stored; JSON columns can come back as text."""
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, list):
        return None
    return [name for name in value if isinstance(name, str)] or None


def _aware_timestamp(value: object) -> datetime | None:
    """A row's timestamp as an aware datetime; SQLite round-trips drop the zone."""
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


def _is_pre_epoch_row(timestamp: object, history_taint_epoch: datetime) -> bool:
    """Return whether a row predates the configured history taint epoch.

    Rows without a usable timestamp are treated as post-epoch so they keep the
    conservative fallback behavior. Naive timestamps (SQLite round-trips drop
    the offset) are interpreted as UTC, matching the storage convention.
    """
    if not isinstance(timestamp, datetime):
        return False
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=UTC)
    return timestamp < history_taint_epoch


# ast-grep-ignore: no-dict-any - attachment metadata as stored on the history row
def _attachment_mime_type(attachment: Mapping[str, Any]) -> str:
    """The MIME type a stored attachment row carries, under either key."""
    for key in ("mime_type", "content_type"):
        value = attachment.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


# ast-grep-ignore: no-dict-any - attachment metadata as stored on the history row
def _describe_attachment(attachment: Mapping[str, Any]) -> str:
    """Name an attachment whose bytes are not being replayed to the model.

    The id is the load-bearing part: it is what the assistant passes to its
    attachment tools, or to a profile that can read the file, so a type no
    provider takes inline is still reachable on a later turn.
    """
    described = [
        str(value)
        for value in (
            attachment.get("filename") or attachment.get("description") or "attachment",
            _attachment_mime_type(attachment),
            attachment.get("attachment_id"),
        )
        if value
    ]
    return f"[File: {', '.join(described)}]"


def _message_history_taint_metadata(
    msg: Mapping[str, Any],
    *,
    history_taint_epoch: datetime | None,
) -> TaintMetadata | None:
    raw_metadata = msg.get("taint_metadata_json")
    if history_taint_epoch is not None and _is_pre_epoch_row(
        msg.get("timestamp"), history_taint_epoch
    ):
        return amnestied_history_taint_metadata(raw_metadata)

    if history_taint_epoch is not None and isinstance(raw_metadata, dict):
        # Sources labeled ``legacy_missing_taint_metadata`` inside persisted
        # runtime_v1 metadata are second-hand echoes of another row's read-time
        # fallback (never a first-hand attribution). They are dropped
        # regardless of the row's timestamp when the epoch amnesty is enabled,
        # so an active conversation whose rows re-baked such an echo can
        # self-heal rather than seeding unknown_external forever. First-hand
        # missing metadata (a null ``taint_metadata_json``) is handled below
        # and is unaffected.
        return strip_legacy_labeled_echoes(raw_metadata)

    taint_metadata = coerce_taint_metadata(raw_metadata)
    if taint_metadata is not None:
        return taint_metadata

    role = msg.get("role")
    if role not in _HISTORY_ROLES_REQUIRING_TAINT_METADATA:
        return None

    internal_id = msg.get("internal_id")
    if history_taint_epoch is None:
        logger.warning(
            "legacy_missing_taint_metadata: message_history row %s role=%s has no "
            "runtime taint metadata; treating as unknown_external until backfilled.",
            internal_id,
            role,
        )
    else:
        conversation_id = msg.get("conversation_id")
        if _should_log_post_epoch_missing_metadata(str(conversation_id)):
            logger.error(
                "post_epoch_missing_taint_metadata: message_history row %s in "
                "conversation %s (role=%s, tool_name=%s, timestamp=%s) was written "
                "after taint_policy.history_taint_epoch without runtime taint "
                "metadata; treating as unknown_external. This indicates a "
                "regression in a message-history write path.",
                internal_id,
                conversation_id,
                role,
                msg.get("tool_name"),
                msg.get("timestamp"),
            )
    return (
        TurnTaintState
        .empty()
        .add_source(
            TaintSource(
                source_type=TaintSourceType.MANUAL,
                source_id=str(internal_id) if internal_id is not None else None,
                tier=SourceTrustTier.UNKNOWN_EXTERNAL,
                labels=frozenset({LEGACY_MISSING_TAINT_METADATA_LABEL}),
                reason=(
                    "Message history row predates runtime taint metadata; "
                    "defaulting to unknown_external."
                ),
            ),
            from_history=True,
        )
        .to_metadata()
    )


def _subconversation_filter(
    subconversation_id: str | None,
    *,
    include_main: bool = False,
) -> ColumnElement[bool] | None:
    """Build the subconversation scope filter, or ``None`` for no filter.

    ``"*"`` matches every subconversation (no filter); ``None`` restricts to the
    main conversation (``IS NULL``); any other value matches that subconversation,
    and the main conversation too when ``include_main`` is set.
    """
    if subconversation_id == "*":
        return None
    if subconversation_id is None:
        return message_history_table.c.subconversation_id.is_(None)
    if include_main:
        return or_(
            message_history_table.c.subconversation_id.is_(None),
            message_history_table.c.subconversation_id == subconversation_id,
        )
    return message_history_table.c.subconversation_id == subconversation_id


def _exact_subconversation_condition(
    subconversation_id: str | None,
) -> ColumnElement[bool]:
    """One subconversation exactly; ``None`` is the main conversation."""
    if subconversation_id is None:
        return message_history_table.c.subconversation_id.is_(None)
    return message_history_table.c.subconversation_id == subconversation_id


def _visible_message_condition() -> ColumnElement[bool]:
    """Return the predicate for rows shown through user-facing history APIs."""
    return message_history_table.c.is_internal.is_(False)


_EXCERPT_CONTEXT_BEFORE = 40
_EXCERPT_LENGTH = 140


def _prefix_tsquery(term: str) -> ColumnElement[Any]:
    """A tsquery for tokens starting with ``term``, in the index's text config.

    ``term`` is passed as one quoted lexeme so PostgreSQL's parser tokenizes it
    exactly as it tokenized the indexed content: an address or a decimal stays a
    single token, where splitting it on punctuation here would require pieces
    the index never stored.
    """
    quoted = term.replace("\\", "\\\\").replace("'", "''")
    return sql_func.to_tsquery(MESSAGE_CONTENT_SEARCH_CONFIG, f"'{quoted}':*")


def _excerpt_around(content: str, term: str) -> str:
    """A one-line snippet of ``content`` around the first occurrence of ``term``.

    If the database matched a word that differs from ``term`` in case folding
    alone, the snippet starts at the beginning of the message instead.
    """
    flattened = " ".join(content.split())
    position = flattened.lower().find(term)
    start = max(position - _EXCERPT_CONTEXT_BEFORE, 0) if position >= 0 else 0
    excerpt = flattened[start : start + _EXCERPT_LENGTH]
    if start > 0:
        excerpt = f"…{excerpt}"
    if start + _EXCERPT_LENGTH < len(flattened):
        excerpt = f"{excerpt}…"
    return excerpt


@dataclass(frozen=True, slots=True)
class MessageHistoryQuery:
    """Structured query input for message history retrieval."""

    query: str | None = None
    search_mode: MessageHistorySearchMode = "structured"
    conversation_id: str | None = None
    scope: MessageHistoryScope = "same_user"
    roles: tuple[str, ...] = ()
    tool_names: tuple[str, ...] = ()
    start_time: datetime | None = None
    end_time: datetime | None = None
    has_attachments: bool | None = None
    has_error: bool | None = None
    processing_profile_id: str | None = None
    subconversation_id: str | None = None
    # With a specific subconversation_id, also match main-conversation rows.
    subconversation_includes_main: bool = False
    limit: int = _DEFAULT_MESSAGE_HISTORY_LIMIT
    include_context: int = 0
    # Exact lookups: a row matches if it carries any of these ids.
    message_ids: tuple[int, ...] = ()
    turn_ids: tuple[str, ...] = ()
    tool_call_ids: tuple[str, ...] = ()
    # Pages an exact lookup: only rows written after this message id.
    after_message_id: int | None = None
    interface_type: str | None = None
    current_conversation_id: str | None = None
    current_user_id: str | None = None
    include_internal: bool = False

    @property
    def is_exact_lookup(self) -> bool:
        return bool(self.message_ids or self.turn_ids or self.tool_call_ids)

    @property
    def interface_filter(self) -> str | None:
        """The interface rows must match, or ``None`` when the scope spans them.

        A same-user search with a known user covers that person's conversations
        on every interface (Telegram, web, voice), since the user filter already
        confines it to them. Without a user it is pinned to the current
        conversation, and that conversation's id is only unique per interface.
        """
        if self.scope == "same_user" and self.current_user_id:
            return None
        return self.interface_type


class MessageHistoryAccessDeniedError(ValueError):
    """Raised when a message-history query requests a disallowed scope."""


class MessageHistoryToolCallSummary(TypedDict):
    """Compact tool-call summary returned by message-history queries."""

    id: str
    name: str
    arguments: str | dict[str, object]
    arguments_length: NotRequired[int]


class MessageHistorySummary(TypedDict):
    """Compact message-history result returned to tool callers."""

    message_id: int
    interface_type: str
    conversation_id: str
    turn_id: str | None
    thread_root_id: int | None
    timestamp: str
    role: str
    user_id: str | None
    processing_profile_id: str | None
    subconversation_id: str | None
    content: str | None
    tool_name: str | None
    tool_call_id: str | None
    tool_calls: list[MessageHistoryToolCallSummary]
    has_error: bool
    has_attachments: bool
    attachment_count: int
    content_offset: NotRequired[int]
    content_length: NotRequired[int]
    context: NotRequired[list["MessageHistorySummary"]]


@dataclass(frozen=True, slots=True)
class ToolHistoryExample:
    """Historical tool call example reconstructed from persisted message history."""

    tool_name: str
    # ast-grep-ignore: no-dict-any - Persisted tool arguments vary by tool and are reconstructed from JSON
    arguments: dict[str, Any]
    result_content: str
    conversation_id: str
    tool_call_id: str


THREAD_VISIBLE_ROLES: tuple[str, ...] = ("user", "assistant", "error")
"""Roles a reader of a thread sees: its messages, and a failed turn's error.

One definition for a thread's latest message, the failure it implies, and the
reader's unread count, so they cannot disagree about what is visible.
"""


@dataclass(frozen=True, slots=True)
class UserMessageTally:
    """The messages a user wrote in one conversation: how many, and the first."""

    count: int
    first_content: str | None


@dataclass(frozen=True, slots=True)
class LatestVisibleMessage:
    """A conversation's newest visible message."""

    internal_id: int
    role: str
    content: str
    timestamp: datetime
    turn_id: str | None


@dataclass(frozen=True, slots=True)
class HomeMessage:
    """A message a reader of Home sees, with its taint resolved."""

    role: str
    content: str
    timestamp: datetime
    taint_metadata: TaintMetadata | None


def _nth_copy_time(start: datetime, index: int) -> datetime:
    """When the ``index``-th row of a copy is stamped.

    A microsecond apart rather than all at ``start``: the messages endpoint
    pages by timestamp alone, and a page boundary falling inside a run of equal
    timestamps would skip the rest of the run.
    """
    return start + timedelta(microseconds=index)


@dataclass(frozen=True, slots=True)
class MovedTurnRows:
    """Where a moved turn's rows went: its copies, and the marker left behind."""

    copied_ids: tuple[int, ...]
    marker_id: int


class MessageHistoryRepository(BaseRepository):
    """Repository for managing message history in the database."""

    async def get_taint_diagnostics(
        self,
        *,
        history_taint_epoch: datetime | None = None,
    ) -> list[MessageHistoryTaintDiagnosticsRow]:
        """Return a distinct-row inventory of persisted history taint state.

        When ``history_taint_epoch`` is provided, each group is additionally
        split by whether its rows predate the epoch, so operators can verify
        that post-epoch rows carry metadata before enabling enforce mode.
        """
        max_tier = (
            message_history_table.c
            .taint_metadata_json["max_tier"]
            .as_string()
            .label("max_tier")
        )
        group_columns: list[ColumnElement[Any]] = [
            message_history_table.c.interface_type,
            message_history_table.c.role,
            message_history_table.c.processing_profile_id,
            message_history_table.c.tool_name,
            message_history_table.c.taint_metadata_version,
            max_tier,
        ]
        if history_taint_epoch is not None:
            # SQLite stores naive UTC strings, so compare with the naive-UTC
            # representation there; PostgreSQL timestamptz handles the offset.
            history_taint_epoch = history_taint_epoch.astimezone(UTC)
            group_columns.append(
                case(
                    (message_history_table.c.timestamp < history_taint_epoch, True),
                    else_=False,
                ).label("pre_epoch")
            )
        stmt = (
            select(
                *group_columns,
                func.min(message_history_table.c.timestamp).label("oldest_timestamp"),
                func.max(message_history_table.c.timestamp).label("newest_timestamp"),
                func.count(message_history_table.c.internal_id).label("count"),
            )
            .group_by(*group_columns)
            .order_by(*group_columns)
        )
        rows = await self._db.fetch_all(stmt)
        valid_tiers = {tier.config_value for tier in SourceTrustTier}
        valid_versions = {
            TAINT_METADATA_VERSION,
            PRE_ORIGIN_TAINT_METADATA_VERSION,
            *LEGACY_TAINT_METADATA_VERSIONS,
            "legacy_inferred",
        }
        diagnostics: list[MessageHistoryTaintDiagnosticsRow] = []
        for row in rows:
            role = str(row["role"])
            metadata_version = row["taint_metadata_version"]
            tier = row["max_tier"]
            if metadata_version is None and tier is None:
                status: Literal[
                    "classified", "malformed", "missing", "not_applicable"
                ] = (
                    "missing"
                    if role in _HISTORY_ROLES_REQUIRING_TAINT_METADATA
                    else "not_applicable"
                )
            elif metadata_version not in valid_versions or tier not in valid_tiers:
                status = "malformed"
            else:
                status = "classified"
            diagnostics.append(
                MessageHistoryTaintDiagnosticsRow(
                    status=status,
                    interface_type=str(row["interface_type"]),
                    role=role,
                    processing_profile_id=(
                        str(row["processing_profile_id"])
                        if row["processing_profile_id"] is not None
                        else None
                    ),
                    tool_name=(
                        str(row["tool_name"]) if row["tool_name"] is not None else None
                    ),
                    metadata_version=(
                        str(metadata_version) if metadata_version is not None else None
                    ),
                    max_tier=str(tier) if tier is not None else None,
                    pre_epoch=(
                        bool(row["pre_epoch"])
                        if history_taint_epoch is not None
                        else None
                    ),
                    oldest_timestamp=row["oldest_timestamp"],
                    newest_timestamp=row["newest_timestamp"],
                    count=int(row["count"]),
                )
            )
        return diagnostics

    def build_history_query_statement(self, query: MessageHistoryQuery) -> Select[Any]:
        """Build the SELECT statement for ``query_history``."""
        limit = min(max(query.limit, 1), _MAX_MESSAGE_HISTORY_LIMIT)
        if query.query and self._db.dialect_name == "postgresql":
            return self._build_postgres_keyword_history_statement(query, limit=limit)

        conditions = self._build_history_query_conditions(query)
        if query.query:
            conditions.append(self._sqlite_text_query_condition(query.query))
        # A lookup by id reads a turn or a call in the order it was written,
        # which ``after_message_id`` pages through; a search wants the newest
        # matches first.
        order = (
            (message_history_table.c.internal_id.asc(),)
            if query.is_exact_lookup
            else (
                message_history_table.c.timestamp.desc(),
                message_history_table.c.internal_id.desc(),
            )
        )
        return (
            select(message_history_table)
            .where(*conditions)
            .order_by(*order)
            .limit(limit)
        )

    @staticmethod
    def _sqlite_text_query_condition(text_query: str) -> ColumnElement[bool]:
        like_pattern = f"%{text_query.lower()}%"
        return or_(
            sql_func.lower(message_history_table.c.content).like(like_pattern),
            sql_func.lower(message_history_table.c.tool_name).like(like_pattern),
            sql_func.lower(sa_cast(message_history_table.c.tool_calls, String)).like(
                like_pattern
            ),
        )

    def _build_postgres_keyword_history_statement(
        self, query: MessageHistoryQuery, *, limit: int
    ) -> Select[Any]:
        """Build an index-first PostgreSQL statement for keyword history searches.

        Each candidate branch matches its own index (English GIN on ``content``,
        partial English GIN on ``tool_calls``, B-tree on ``tool_name``).
        Materializing the candidate union and the filtered ``(internal_id,
        timestamp)`` set before ``ORDER BY ... LIMIT`` fences the planner away
        from walking ``ix_message_history_timestamp`` backwards and detoasting
        every row in scope when a term is rare or absent, and ensures each
        index scan runs once.
        """
        assert query.query is not None
        non_text_conditions = self._build_history_query_conditions(query)
        tsquery = sql_func.plainto_tsquery(
            MESSAGE_HISTORY_FTS_SEARCH_CONFIG, query.query
        )
        tool_name_candidates = tuple(dict.fromkeys((query.query, query.query.lower())))

        keyword_candidates = (
            union(
                select(message_history_table.c.internal_id).where(
                    MESSAGE_CONTENT_ENGLISH_TSVECTOR.bool_op("@@")(tsquery)
                ),
                select(message_history_table.c.internal_id).where(
                    message_history_table.c.tool_calls.is_not(None),
                    MESSAGE_TOOL_CALLS_ENGLISH_TSVECTOR.bool_op("@@")(tsquery),
                ),
                select(message_history_table.c.internal_id).where(
                    message_history_table.c.tool_name.in_(tool_name_candidates)
                ),
            )
            .cte("keyword_candidates")
            .prefix_with("MATERIALIZED")
        )

        filtered_candidates = (
            select(
                message_history_table.c.internal_id,
                message_history_table.c.timestamp,
            )
            .select_from(
                message_history_table.join(
                    keyword_candidates,
                    message_history_table.c.internal_id
                    == keyword_candidates.c.internal_id,
                )
            )
            .where(*non_text_conditions)
            .cte("filtered_candidates")
            .prefix_with("MATERIALIZED")
        )

        if query.is_exact_lookup:
            filtered_order = (filtered_candidates.c.internal_id.asc(),)
            outer_order = (message_history_table.c.internal_id.asc(),)
        else:
            filtered_order = (
                filtered_candidates.c.timestamp.desc(),
                filtered_candidates.c.internal_id.desc(),
            )
            outer_order = (
                message_history_table.c.timestamp.desc(),
                message_history_table.c.internal_id.desc(),
            )

        top_ids = (
            select(filtered_candidates.c.internal_id)
            .order_by(*filtered_order)
            .limit(limit)
            .cte("top_ids")
            .prefix_with("MATERIALIZED")
        )

        return (
            select(message_history_table)
            .select_from(
                message_history_table.join(
                    top_ids,
                    message_history_table.c.internal_id == top_ids.c.internal_id,
                )
            )
            .order_by(*outer_order)
        )

    async def query_history(
        self, query: MessageHistoryQuery
    ) -> list[MessageHistoryRow]:
        """Query message history with structured filters and conservative access scope."""
        stmt = self.build_history_query_statement(query)
        rows = await self._db.fetch_all(stmt)
        return [self._process_message_row_as_dict(row) for row in rows]

    async def rows_matching(
        self, condition: ColumnElement[bool]
    ) -> list[MessageHistoryRow]:
        """Every row matching ``condition``, oldest first, fully deserialized.

        The primitive for a caller that owns its own selection predicate -- the
        memory review's eligibility rule, which is about contributing profiles
        and enablement moments rather than about message history -- and needs
        the same deserialization every other read of this table gets.
        """
        rows = await self._db.fetch_all(
            select(message_history_table)
            .where(condition)
            .order_by(message_history_table.c.internal_id.asc())
        )
        return [self._process_message_row_as_dict(row) for row in rows]

    async def hydrate_history_results(
        self,
        rows: list[MessageHistoryRow],
        *,
        include_context: int,
        access_query: MessageHistoryQuery | None = None,
    ) -> list[MessageHistorySummary]:
        """Return compact result objects with optional neighboring context."""
        bounded_context = min(max(include_context, 0), _MAX_CONTEXT_MESSAGES_PER_SIDE)
        hydrated: list[MessageHistorySummary] = []
        for row in rows:
            result = self.summarize_message_row(row)
            if bounded_context:
                context_rows = await self.get_context_around_message(
                    row,
                    per_side=bounded_context,
                    access_query=access_query,
                )
                result["context"] = [
                    self.summarize_message_row(context_row)
                    for context_row in context_rows
                ]
            hydrated.append(result)
        return hydrated

    async def get_context_around_message(
        self,
        row: MessageHistoryRow,
        *,
        per_side: int,
        access_query: MessageHistoryQuery | None = None,
    ) -> list[MessageHistoryRow]:
        """Fetch neighboring rows around a message within the same conversation boundary."""
        if per_side <= 0:
            return [row]

        base_conditions: list[ColumnElement[bool]] = [
            message_history_table.c.interface_type == row["interface_type"],
            message_history_table.c.conversation_id == row["conversation_id"],
        ]
        if access_query is None or not access_query.include_internal:
            base_conditions.append(_visible_message_condition())
        processing_profile_id = row.get("processing_profile_id")
        if processing_profile_id is None:
            base_conditions.append(
                message_history_table.c.processing_profile_id.is_(None)
            )
        else:
            base_conditions.append(
                message_history_table.c.processing_profile_id == processing_profile_id
            )

        subconversation_id = row.get("subconversation_id")
        if subconversation_id is None:
            base_conditions.append(message_history_table.c.subconversation_id.is_(None))
        else:
            base_conditions.append(
                message_history_table.c.subconversation_id == subconversation_id
            )
        if access_query is not None and access_query.scope == "same_user":
            if access_query.current_user_id:
                user_access_conditions: list[ColumnElement[bool]] = [
                    message_history_table.c.user_id == access_query.current_user_id
                ]
                if access_query.current_conversation_id == row["conversation_id"]:
                    user_access_conditions.append(
                        and_(
                            message_history_table.c.user_id.is_(None),
                            message_history_table.c.conversation_id
                            == access_query.current_conversation_id,
                        )
                    )
                base_conditions.append(or_(*user_access_conditions))
            elif (
                access_query.current_conversation_id is None
                or row["conversation_id"] != access_query.current_conversation_id
            ):
                raise MessageHistoryAccessDeniedError(
                    "same_user context requires a user_id or current conversation."
                )

        timestamp = row["timestamp"]
        internal_id = row["internal_id"]
        before_stmt = (
            select(message_history_table)
            .where(
                *base_conditions,
                or_(
                    message_history_table.c.timestamp < timestamp,
                    and_(
                        message_history_table.c.timestamp == timestamp,
                        message_history_table.c.internal_id < internal_id,
                    ),
                ),
            )
            .order_by(
                message_history_table.c.timestamp.desc(),
                message_history_table.c.internal_id.desc(),
            )
            .limit(per_side)
        )
        after_stmt = (
            select(message_history_table)
            .where(
                *base_conditions,
                or_(
                    message_history_table.c.timestamp > timestamp,
                    and_(
                        message_history_table.c.timestamp == timestamp,
                        message_history_table.c.internal_id > internal_id,
                    ),
                ),
            )
            .order_by(
                message_history_table.c.timestamp.asc(),
                message_history_table.c.internal_id.asc(),
            )
            .limit(per_side)
        )

        before_rows = [
            self._process_message_row_as_dict(context_row)
            for context_row in await self._db.fetch_all(before_stmt)
        ]
        after_rows = [
            self._process_message_row_as_dict(context_row)
            for context_row in await self._db.fetch_all(after_stmt)
        ]
        before_rows.reverse()
        return [*before_rows, row, *after_rows]

    async def get_rows_by_search_references(
        self,
        *,
        turn_ids: tuple[str, ...],
        internal_ids: tuple[int, ...],
        access_query: MessageHistoryQuery,
    ) -> list[MessageHistoryRow]:
        """Hydrate vector-search source references through message_history with ACL filters."""
        if not turn_ids and not internal_ids:
            return []

        conditions = self._build_history_query_conditions(
            MessageHistoryQuery(
                scope=access_query.scope,
                conversation_id=access_query.conversation_id,
                roles=access_query.roles,
                tool_names=access_query.tool_names,
                start_time=access_query.start_time,
                end_time=access_query.end_time,
                has_attachments=access_query.has_attachments,
                has_error=access_query.has_error,
                processing_profile_id=access_query.processing_profile_id,
                subconversation_id=access_query.subconversation_id,
                subconversation_includes_main=access_query.subconversation_includes_main,
                interface_type=access_query.interface_type,
                current_conversation_id=access_query.current_conversation_id,
                current_user_id=access_query.current_user_id,
                limit=access_query.limit,
                include_internal=access_query.include_internal,
            ),
        )
        reference_conditions: list[ColumnElement[bool]] = []
        if turn_ids:
            reference_conditions.append(message_history_table.c.turn_id.in_(turn_ids))
        if internal_ids:
            reference_conditions.append(
                message_history_table.c.internal_id.in_(internal_ids)
            )

        stmt = (
            select(message_history_table)
            .where(*conditions, or_(*reference_conditions))
            .order_by(
                message_history_table.c.timestamp.asc(),
                message_history_table.c.internal_id.asc(),
            )
        )
        rows = await self._db.fetch_all(stmt)
        grouped_turn_rows: dict[str, list[MessageHistoryRow]] = {}
        grouped_internal_rows: dict[int, MessageHistoryRow] = {}
        for db_row in rows:
            message_row = self._process_message_row_as_dict(db_row)
            turn_id = message_row.get("turn_id")
            if turn_id:
                grouped_turn_rows.setdefault(turn_id, []).append(message_row)
            else:
                grouped_internal_rows.setdefault(
                    message_row["internal_id"],
                    message_row,
                )

        ordered_rows: list[MessageHistoryRow] = []
        seen_internal_ids: set[int] = set()
        for turn_id in turn_ids:
            for message_row in grouped_turn_rows.get(turn_id, []):
                internal_id = message_row["internal_id"]
                if internal_id not in seen_internal_ids:
                    ordered_rows.append(message_row)
                    seen_internal_ids.add(internal_id)
        for internal_id in internal_ids:
            if (
                internal_id in grouped_internal_rows
                and internal_id not in seen_internal_ids
            ):
                ordered_rows.append(grouped_internal_rows[internal_id])
                seen_internal_ids.add(internal_id)

        return ordered_rows[:_MAX_MESSAGE_HISTORY_LIMIT]

    async def get_index_source_ids_for_query(
        self,
        query: MessageHistoryQuery,
        *,
        limit: int = 5000,
    ) -> list[str]:
        """Return indexed document source IDs allowed by structured history filters."""
        bounded_limit = min(max(limit, 1), 5000)
        conditions = self._build_history_query_conditions(query)
        stmt = (
            select(
                message_history_table.c.internal_id,
                message_history_table.c.turn_id,
            )
            .where(*conditions)
            .order_by(
                message_history_table.c.timestamp.desc(),
                message_history_table.c.internal_id.desc(),
            )
            .limit(bounded_limit)
        )

        source_ids: list[str] = []
        seen_source_ids: set[str] = set()
        for row in await self._db.fetch_all(stmt):
            turn_id = row["turn_id"]
            source_id = (
                f"message_turn:{turn_id}"
                if turn_id
                else f"message_row:{row['internal_id']}"
            )
            if source_id not in seen_source_ids:
                source_ids.append(source_id)
                seen_source_ids.add(source_id)
        return source_ids

    async def get_indexable_message_groups(
        self,
        *,
        turn_id: str | None = None,
        internal_id: int | None = None,
        after_internal_id: int | None = None,
        limit: int = 50,
    ) -> tuple[list[list[MessageHistoryRow]], int | None]:
        """Return turn-level groups to project into the document index."""
        bounded_limit = min(max(limit, 1), 200)
        seed_conditions: list[ColumnElement[bool]] = []
        seed_conditions.append(_visible_message_condition())
        if turn_id is not None:
            seed_conditions.append(message_history_table.c.turn_id == turn_id)
        if internal_id is not None:
            seed_conditions.append(message_history_table.c.internal_id == internal_id)
        if after_internal_id is not None:
            seed_conditions.append(
                message_history_table.c.internal_id > after_internal_id
            )

        seed_stmt = (
            select(message_history_table)
            .where(*seed_conditions)
            .order_by(message_history_table.c.internal_id.asc())
            .limit(bounded_limit)
        )
        seed_rows = [
            self._process_message_row_as_dict(row)
            for row in await self._db.fetch_all(seed_stmt)
        ]
        if not seed_rows:
            return [], None

        groups: list[list[MessageHistoryRow]] = []
        seen_sources: set[str] = set()
        for seed_row in seed_rows:
            source_key = self.get_index_source_id(seed_row)
            if source_key in seen_sources:
                continue
            seen_sources.add(source_key)

            if seed_row.get("turn_id"):
                group_stmt = (
                    select(message_history_table)
                    .where(
                        message_history_table.c.turn_id == seed_row["turn_id"],
                        _visible_message_condition(),
                    )
                    .order_by(
                        message_history_table.c.timestamp.asc(),
                        message_history_table.c.internal_id.asc(),
                    )
                )
                group_rows = [
                    self._process_message_row_as_dict(row)
                    for row in await self._db.fetch_all(group_stmt)
                ]
            else:
                group_rows = [seed_row]

            if group_rows:
                groups.append(group_rows)

        return groups, seed_rows[-1]["internal_id"]

    @staticmethod
    def get_index_source_id(row: MessageHistoryRow) -> str:
        """Return the stable document source ID for a message-history row."""
        turn_id = row.get("turn_id")
        if turn_id:
            return f"message_turn:{turn_id}"
        return f"message_row:{row['internal_id']}"

    def _build_history_query_conditions(
        self,
        query: MessageHistoryQuery,
    ) -> list[ColumnElement[bool]]:
        """Build SQLAlchemy structured/ACL filter conditions for message-history queries."""
        conditions: list[ColumnElement[bool]] = []
        if not query.include_internal:
            conditions.append(_visible_message_condition())
        if query.scope == "all_accessible":
            raise MessageHistoryAccessDeniedError(
                "The all_accessible scope is not enabled for message history."
            )
        if query.scope == "current_conversation":
            if not query.current_conversation_id:
                raise MessageHistoryAccessDeniedError(
                    "current_conversation scope requires the current conversation."
                )
            if (
                query.conversation_id is not None
                and query.conversation_id != query.current_conversation_id
            ):
                raise MessageHistoryAccessDeniedError(
                    "current_conversation scope cannot query another conversation."
                )
            conditions.append(
                message_history_table.c.conversation_id == query.current_conversation_id
            )
            if query.interface_type:
                conditions.append(
                    message_history_table.c.interface_type == query.interface_type
                )
        elif query.scope == "same_user":
            if query.current_user_id:
                user_access_conditions = [
                    message_history_table.c.user_id == query.current_user_id
                ]
                if query.current_conversation_id and (
                    query.conversation_id is None
                    or query.conversation_id == query.current_conversation_id
                ):
                    current_conversation_conditions = [
                        message_history_table.c.user_id.is_(None),
                        message_history_table.c.conversation_id
                        == query.current_conversation_id,
                    ]
                    if query.interface_type:
                        current_conversation_conditions.append(
                            message_history_table.c.interface_type
                            == query.interface_type
                        )
                    user_access_conditions.append(
                        and_(*current_conversation_conditions)
                    )
                conditions.append(or_(*user_access_conditions))
                if query.conversation_id:
                    conditions.append(
                        message_history_table.c.conversation_id == query.conversation_id
                    )
            else:
                if not query.current_conversation_id:
                    raise MessageHistoryAccessDeniedError(
                        "same_user scope requires a user_id or current conversation."
                    )
                if (
                    query.conversation_id is not None
                    and query.conversation_id != query.current_conversation_id
                ):
                    raise MessageHistoryAccessDeniedError(
                        "same_user scope without a user_id cannot query another conversation."
                    )
                conditions.append(
                    message_history_table.c.conversation_id
                    == query.current_conversation_id
                )
            if query.interface_filter:
                conditions.append(
                    message_history_table.c.interface_type == query.interface_filter
                )

        id_conditions: list[ColumnElement[bool]] = []
        if query.message_ids:
            id_conditions.append(
                message_history_table.c.internal_id.in_(query.message_ids)
            )
        if query.turn_ids:
            id_conditions.append(message_history_table.c.turn_id.in_(query.turn_ids))
        if query.tool_call_ids:
            id_conditions.append(
                message_history_table.c.tool_call_id.in_(query.tool_call_ids)
            )
            id_conditions.extend(
                sa_cast(message_history_table.c.tool_calls, String).contains(
                    f'"id": {json.dumps(tool_call_id)}'
                )
                for tool_call_id in query.tool_call_ids
            )
        if id_conditions:
            conditions.append(or_(*id_conditions))
        if query.after_message_id is not None:
            conditions.append(
                message_history_table.c.internal_id > query.after_message_id
            )
        if query.roles:
            conditions.append(message_history_table.c.role.in_(query.roles))
        if query.tool_names:
            tool_name_conditions: list[ColumnElement[bool]] = [
                message_history_table.c.tool_name.in_(query.tool_names)
            ]
            for tool_name in query.tool_names:
                tool_name_conditions.append(
                    sa_cast(message_history_table.c.tool_calls, String).contains(
                        f'"name": "{tool_name}"'
                    )
                )
            conditions.append(or_(*tool_name_conditions))
        if query.start_time:
            conditions.append(message_history_table.c.timestamp >= query.start_time)
        if query.end_time:
            conditions.append(message_history_table.c.timestamp <= query.end_time)
        if query.has_attachments is True:
            conditions.append(message_history_table.c.attachments.is_not(None))
        elif query.has_attachments is False:
            conditions.append(message_history_table.c.attachments.is_(None))
        if query.has_error is True:
            conditions.append(
                or_(
                    message_history_table.c.role == "error",
                    message_history_table.c.error_traceback.is_not(None),
                )
            )
        elif query.has_error is False:
            conditions.append(
                and_(
                    message_history_table.c.role != "error",
                    message_history_table.c.error_traceback.is_(None),
                )
            )

        if query.processing_profile_id != "*":
            if query.processing_profile_id is None:
                conditions.append(
                    message_history_table.c.processing_profile_id.is_(None)
                )
            else:
                conditions.append(
                    message_history_table.c.processing_profile_id
                    == query.processing_profile_id
                )

        subconversation_condition = _subconversation_filter(
            query.subconversation_id,
            include_main=query.subconversation_includes_main,
        )
        if subconversation_condition is not None:
            conditions.append(subconversation_condition)

        return conditions

    @staticmethod
    def summarize_message_row(row: MessageHistoryRow) -> MessageHistorySummary:
        """Convert a message row into compact JSON-safe metadata for tools."""
        tool_calls = row.get("tool_calls")
        summarized_tool_calls: list[MessageHistoryToolCallSummary] = []
        if isinstance(tool_calls, list):
            for tool_call in tool_calls:
                if isinstance(tool_call, ToolCallItem):
                    summarized_tool_calls.append({
                        "id": tool_call.id,
                        "name": tool_call.function.name,
                        "arguments": tool_call.function.arguments,
                    })

        attachments = row.get("attachments")
        attachment_count = len(attachments) if isinstance(attachments, list) else 0
        return {
            "message_id": row["internal_id"],
            "interface_type": row["interface_type"],
            "conversation_id": row["conversation_id"],
            "turn_id": row["turn_id"],
            "thread_root_id": row["thread_root_id"],
            "timestamp": row["timestamp"].isoformat(),
            "role": row["role"],
            "user_id": row["user_id"],
            "processing_profile_id": row["processing_profile_id"],
            "subconversation_id": row["subconversation_id"],
            "content": row["content"],
            "tool_name": row["tool_name"],
            "tool_call_id": row["tool_call_id"],
            "tool_calls": summarized_tool_calls,
            "has_error": row["role"] == "error" or bool(row["error_traceback"]),
            "has_attachments": attachment_count > 0,
            "attachment_count": attachment_count,
        }

    async def add_message(
        self,
        message: LLMMessage,
        *,
        interface_type: str,
        conversation_id: str,
        timestamp: datetime,
        interface_message_id: str | None = None,
        turn_id: str | None = None,
        thread_root_id: int | None = None,
        processing_profile_id: str | None = None,
        subconversation_id: str | None = None,
        user_id: str | None = None,
        reasoning_info: MessageReasoningInfo | None = None,
        attachments: list[MessageAttachmentMetadata] | None = None,
        is_internal: bool = False,
    ) -> int:
        """
        Stores a typed LLMMessage in the history table.

        The message content fields (role, content, tool_calls, etc.) are extracted from the
        LLMMessage object. Metadata fields (interface_type, conversation_id, etc.) are passed
        as keyword arguments.

        Args:
            message: The typed LLMMessage to store.
            interface_type: Type of interface (e.g., 'telegram', 'web')
            conversation_id: Unique conversation identifier
            timestamp: Message timestamp (must be timezone-aware)
            interface_message_id: Interface-specific message ID
            turn_id: UUID linking messages within a turn
            thread_root_id: ID of the first message in the thread
            processing_profile_id: Processing profile used
            subconversation_id: Subconversation ID for delegation
            user_id: User identifier
            reasoning_info: LLM reasoning/usage info
            is_internal: Hide this row from user-facing history while keeping it
                available to LLM context.

        Returns:
            The stored message data including generated internal_id, or None on error
        """
        if timestamp.tzinfo is None:
            raise ValueError("Timestamp must be timezone-aware")

        # Extract message content fields from the typed LLMMessage
        role = message.role
        content: str | None = None
        tool_calls: list[ToolCallItem] | None = None
        tool_call_id: str | None = None
        tool_name: str | None = None
        error_traceback: str | None = None
        provider_metadata: ProviderMetadataDict | GeminiProviderMetadata | None = None
        activated_tools: list[str] | None = None
        suggested_responses: list[str] | None = None
        user_question_id: str | None = None
        taint_metadata = getattr(message, "taint_metadata", None)
        if isinstance(message, UserMessage):
            taint_metadata = message.authorship_taint_metadata
            if taint_metadata is None:
                raise ValueError(
                    "A persisted user message requires authorship_taint_metadata"
                )
        elif taint_metadata is None and role in _HISTORY_ROLES_REQUIRING_TAINT_METADATA:
            # Regression guard: every write path for taint-applicable roles must
            # supply runtime taint metadata. A row persisted without it is
            # escalated to unknown_external at read time, permanently tainting
            # the conversation, so surface the gap loudly (but keep writing).
            logger.error(
                "taint_metadata_missing_at_write: persisting %s-role message "
                "history row without runtime taint metadata "
                "(interface=%s conversation=%s tool=%s); it will be treated as "
                "unknown_external at read time.",
                role,
                interface_type,
                conversation_id,
                getattr(message, "name", None),
            )

        raw_content = getattr(message, "content", None)
        if raw_content is None or isinstance(raw_content, str):
            content = raw_content
        elif isinstance(raw_content, list):
            content = json.dumps([
                part.model_dump(mode="json") if hasattr(part, "model_dump") else part
                for part in raw_content
            ])
        else:
            content = json.dumps(raw_content)

        if isinstance(message, AssistantMessage):
            tool_calls = message.tool_calls
            provider_metadata = message.provider_metadata
            suggested_responses = message.suggested_responses
            user_question_id = message.user_question_id
        elif isinstance(message, ToolMessage):
            tool_call_id = message.tool_call_id
            tool_name = message.name
            error_traceback = message.error_traceback
            provider_metadata = message.provider_metadata
            activated_tools = message.activated_tools
            if attachments is None:
                attachments = message.attachments  # type: ignore[assignment]  # ToolAttachmentMetadata (TypedDict) is a dict at runtime
        elif isinstance(message, ErrorMessage):
            error_traceback = message.error_traceback

        return await self._insert_message(
            interface_type=interface_type,
            conversation_id=conversation_id,
            interface_message_id=interface_message_id,
            turn_id=turn_id,
            thread_root_id=thread_root_id,
            timestamp=timestamp,
            role=role,
            content=content,
            tool_calls=tool_calls,
            reasoning_info=reasoning_info,
            error_traceback=error_traceback,
            tool_call_id=tool_call_id,
            processing_profile_id=processing_profile_id,
            subconversation_id=subconversation_id,
            user_id=user_id,
            attachments=attachments,
            is_internal=is_internal,
            tool_name=tool_name,
            provider_metadata=provider_metadata,
            taint_metadata=taint_metadata,
            activated_tools=activated_tools,
            suggested_responses=suggested_responses,
            user_question_id=user_question_id,
        )

    async def _insert_message(
        self,
        interface_type: str,
        conversation_id: str,
        interface_message_id: str | None,
        turn_id: str | None,
        thread_root_id: int | None,
        timestamp: datetime,
        role: str,
        content: str | None,
        tool_calls: list[ToolCallItem] | None = None,
        reasoning_info: MessageReasoningInfo | None = None,
        error_traceback: str | None = None,
        tool_call_id: str | None = None,
        processing_profile_id: str | None = None,
        subconversation_id: str | None = None,
        user_id: str | None = None,
        attachments: list[MessageAttachmentMetadata] | None = None,
        is_internal: bool = False,
        tool_name: str | None = None,
        provider_metadata: ProviderMetadataDict | GeminiProviderMetadata | None = None,
        taint_metadata: TaintMetadata | None = None,
        activated_tools: list[str] | None = None,
        suggested_responses: list[str] | None = None,
        user_question_id: str | None = None,
    ) -> int:
        """
        Internal method that serializes and inserts a message into the database.

        Returns the generated internal_id, or None on error.
        """
        # Serialize tool_calls for JSON storage
        serialized_tool_calls = None
        if tool_calls:
            serialized_tool_calls = []
            for tc in tool_calls:
                if not isinstance(tc, ToolCallItem):
                    raise TypeError(
                        f"tool_calls must contain ToolCallItem objects; got {type(tc)}"
                    )
                if isinstance(tc.provider_metadata, GeminiProviderMetadata):
                    tc_dict = asdict(tc)
                    tc_dict["provider_metadata"] = tc.provider_metadata.to_dict()
                    serialized_tool_calls.append(tc_dict)
                else:
                    tc_dict = asdict(tc)
                    serialized_tool_calls.append(tc_dict)

        serialized_provider_metadata = None
        if provider_metadata:
            if isinstance(provider_metadata, GeminiProviderMetadata):
                serialized_provider_metadata = provider_metadata.to_dict()
            else:
                serialized_provider_metadata = provider_metadata

        values = {
            "interface_type": interface_type,
            "conversation_id": conversation_id,
            "interface_message_id": interface_message_id,
            "turn_id": turn_id,
            "thread_root_id": thread_root_id,
            "timestamp": timestamp,
            "role": role,
            "content": content,
            "tool_calls": serialized_tool_calls,
            "reasoning_info": reasoning_info,
            "tool_call_id": tool_call_id,
            "error_traceback": error_traceback,
            "processing_profile_id": processing_profile_id,
            "subconversation_id": subconversation_id,
            "attachments": attachments,
            "is_internal": is_internal,
            "tool_name": tool_name,
            "provider_metadata": serialized_provider_metadata,
            "activated_tools": activated_tools,
            "taint_metadata_json": taint_metadata,
            "taint_metadata_version": TAINT_METADATA_VERSION
            if taint_metadata is not None
            else None,
            "user_id": user_id,
            "suggested_responses": suggested_responses,
            "user_question_id": user_question_id,
        }

        # Remove None values except for fields that explicitly allow None
        values = {
            k: v
            for k, v in values.items()
            if v is not None
            or k
            in {
                "content",
                "interface_message_id",
                "turn_id",
                "thread_root_id",
                "tool_calls",
                "reasoning_info",
                "tool_call_id",
                "error_traceback",
                "processing_profile_id",
                "subconversation_id",
                "attachments",
                "is_internal",
                "tool_name",
                "provider_metadata",
                "taint_metadata_json",
                "taint_metadata_version",
                "user_id",
            }
        }

        async def _insert_and_enqueue(txn: DatabaseTransaction) -> int:
            """Persist the row and queue its indexing as one unit.

            Split, an enqueue failure reaches the caller as a failed
            ``add_message`` even though the row is already committed, so a
            caller that retries duplicates the message; and a row whose task
            never lands is silently absent from search for good.
            """
            stmt = (
                insert(message_history_table)
                .values(**values)
                .returning(message_history_table.c.internal_id)
            )
            result = await txn.execute(stmt)
            internal_id = cast("int", result.scalar_one())

            self._logger.info(
                f"Added message to history: role={role}, "
                f"interface={interface_type}, internal_id={internal_id}"
            )

            await self._enqueue_message_history_indexing_task(
                internal_id=internal_id,
                turn_id=turn_id,
                db=txn,
            )
            return internal_id

        # Deliberately unguarded. A database write failure here used to become
        # None, and callers that treat None as merely "no id" would carry on --
        # continuing an LLM turn whose prompt or assistant checkpoint was never
        # committed. Letting it propagate keeps a failed write looking like one.
        return await self._db.atomic(_insert_and_enqueue)

    async def _enqueue_message_history_indexing_task(
        self,
        *,
        internal_id: int,
        turn_id: str | None,
        db: DatabaseExecutor | None = None,
    ) -> None:
        """Queue indexing for newly persisted message history.

        Every row of a turn queues one of these, and each indexes the whole
        turn, so running them as the rows land embeds the same conversation
        once per row over a growing prefix of itself. The delay lets the turn
        finish first: the task that runs first covers the completed turn, and
        its siblings find their content already indexed and skip without a
        provider call.
        """
        payload: dict[str, object] = {"limit": 50}
        if turn_id:
            payload["turn_id"] = turn_id
        else:
            payload["internal_id"] = internal_id

        await (db if db is not None else self._db).tasks.enqueue(
            task_id=f"index_message_history_{uuid.uuid4()}",
            task_type="index_message_history_batch",
            payload=payload,
            scheduled_at=datetime.now(UTC)
            + MESSAGE_HISTORY_INDEX_DELAY
            + timedelta(
                seconds=random.uniform(0, MESSAGE_HISTORY_INDEX_JITTER.total_seconds())
            ),
            priority=TaskPriority.BACKGROUND,
        )

    async def get_recent(
        self,
        interface_type: str,
        conversation_id: str,
        limit: int | None = None,
        max_age: timedelta | None = None,
        processing_profile_id: str | None = None,
        subconversation_id: str | None = None,
        current_time: datetime | None = None,
        exclude_turn_id: str | None = None,
    ) -> list[LLMMessage]:
        """
        Retrieves recent message history for a conversation.

        Args:
            interface_type: Type of interface
            conversation_id: Conversation identifier
            limit: Maximum number of messages to return
            max_age: Maximum age of messages to return
            processing_profile_id: Filter by processing profile
            subconversation_id: Filter by subconversation ID
            current_time: Current time for calculating cutoff (defaults to now)
            exclude_turn_id: Omit the rows a turn has already written. For a
                caller reading "the conversation before this turn" on a path
                that persists its trigger before reading, where the row would
                otherwise come back as history of itself.

        Returns:
            List of typed LLMMessage objects in chronological order
        """
        now = current_time or datetime.now(UTC)
        cutoff = now - max_age if max_age else now - timedelta(hours=24)

        conditions = [
            message_history_table.c.interface_type == interface_type,
            message_history_table.c.conversation_id == conversation_id,
            message_history_table.c.timestamp >= cutoff,
        ]

        if exclude_turn_id is not None:
            conditions.append(
                or_(
                    message_history_table.c.turn_id.is_(None),
                    message_history_table.c.turn_id != exclude_turn_id,
                )
            )

        if processing_profile_id:
            conditions.append(
                message_history_table.c.processing_profile_id == processing_profile_id
            )

        # Filter by subconversation_id: None means main conversation only (IS NULL)
        if subconversation_id is None:
            conditions.append(message_history_table.c.subconversation_id.is_(None))
        else:
            conditions.append(
                message_history_table.c.subconversation_id == subconversation_id
            )

        # First, order by timestamp descending to get the most recent messages
        stmt = (
            select(message_history_table)
            .where(*conditions)
            .order_by(
                message_history_table.c.timestamp.desc(),
                message_history_table.c.internal_id.desc(),
            )
        )

        if limit:
            stmt = stmt.limit(limit)

        rows = await self._db.fetch_all(stmt)

        # Reverse the results to return them in chronological order (oldest first)
        # This ensures we get the N most recent messages but present them chronologically
        rows.reverse()

        return [self._process_message_row(row) for row in rows]

    async def get_recent_with_metadata(
        self,
        interface_type: str,
        conversation_id: str,
        limit: int | None = None,
        max_age: timedelta | None = None,
    ) -> list[MessageHistoryRow]:
        """
        Retrieves recent messages with database metadata (timestamp, internal_id, etc.).

        This method returns the full database rows including both message content and
        metadata fields. Use this when you need access to timestamps or other metadata.
        For just message content, use get_recent() which returns typed LLMMessage objects.

        Args:
            interface_type: Type of interface
            conversation_id: Conversation identifier
            limit: Maximum number of messages to return
            max_age: Maximum age of messages to return

        Returns:
            List of MessageHistoryRow with message content + metadata
        """
        if max_age:
            cutoff = datetime.now(UTC) - max_age
        else:
            cutoff = datetime.now(UTC) - timedelta(hours=24)

        stmt = (
            select(message_history_table)
            .where(
                message_history_table.c.interface_type == interface_type,
                message_history_table.c.conversation_id == conversation_id,
                message_history_table.c.timestamp >= cutoff,
            )
            .order_by(
                message_history_table.c.timestamp.asc(),
                message_history_table.c.internal_id.asc(),
            )
        )

        if limit:
            stmt = stmt.limit(limit)

        rows = await self._db.fetch_all(stmt)
        return [cast("MessageHistoryRow", dict(row)) for row in rows]

    async def get_recent_with_typed_metadata(
        self,
        interface_type: str,
        conversation_id: str,
        limit: int | None = None,
        max_age: timedelta | None = None,
        processing_profile_id: str | None = None,
        subconversation_id: str | None = None,
        thread_root_id: int | None = None,
    ) -> list[MessageWithMetadata]:
        """
        Retrieves recent messages with both typed content and database metadata.

        Use this when you need to filter by metadata fields (interface_message_id, timestamp)
        while maintaining type safety. For LLM context, use get_recent() instead.

        Args:
            interface_type: Type of interface
            conversation_id: Conversation identifier
            limit: Maximum number of messages to return
            max_age: Maximum age of messages to return
            processing_profile_id: Filter by processing profile
            subconversation_id: Filter by subconversation ID
            thread_root_id: Filter by thread root ID

        Returns:
            List of MessageWithMetadata objects in chronological order
        """
        cutoff = datetime.now(UTC) - max_age if max_age else None

        query = select(message_history_table).where(
            message_history_table.c.interface_type == interface_type,
            message_history_table.c.conversation_id == conversation_id,
        )

        if cutoff:
            query = query.where(message_history_table.c.timestamp >= cutoff)
        if processing_profile_id is not None:
            query = query.where(
                message_history_table.c.processing_profile_id == processing_profile_id
            )
        if subconversation_id is not None:
            query = query.where(
                message_history_table.c.subconversation_id == subconversation_id
            )
        if thread_root_id is not None:
            query = query.where(
                or_(
                    message_history_table.c.thread_root_id == thread_root_id,
                    message_history_table.c.internal_id == thread_root_id,
                )
            )
            self._logger.debug(
                f"Querying thread history for root {thread_root_id} with profile {processing_profile_id}"
            )

        query = query.order_by(
            message_history_table.c.timestamp.desc(),
            message_history_table.c.internal_id.desc(),
        )
        if limit:
            query = query.limit(limit)

        rows = await self._db.fetch_all(query)
        self._logger.debug(f"Fetched {len(rows)} rows for thread history query")
        rows = list(reversed(rows))  # Chronological order

        # Convert rows to MessageWithMetadata objects
        return [
            MessageWithMetadata(
                message=self._process_message_row(row),  # Returns typed LLMMessage
                internal_id=str(row["internal_id"]),
                interface_message_id=row["interface_message_id"],
                timestamp=row["timestamp"],
                conversation_id=row["conversation_id"],
                interface_type=row["interface_type"],
                user_id=row["user_id"],
                turn_id=row["turn_id"],
                thread_root_id=row["thread_root_id"],
            )
            for row in rows
        ]

    def _row_with_metadata(self, row: Mapping[str, Any]) -> MessageWithMetadata:
        timestamp = _aware_timestamp(row["timestamp"])
        if timestamp is None:
            raise ValueError(f"Message {row['internal_id']} has no timestamp")
        return MessageWithMetadata(
            message=self._process_message_row(row),
            internal_id=str(row["internal_id"]),
            interface_message_id=row["interface_message_id"],
            timestamp=timestamp,
            conversation_id=row["conversation_id"],
            interface_type=row["interface_type"],
            user_id=row["user_id"],
            turn_id=row["turn_id"],
            thread_root_id=row["thread_root_id"],
        )

    async def get_history_window_rows(
        self,
        *,
        interface_type: str,
        conversation_id: str,
        processing_profile_id: str,
        subconversation_id: str | None,
        after_internal_id: int,
        row_limit: int,
        exclude_turn_id: str | None = None,
    ) -> list[MessageWithMetadata]:
        """The rows of every turn written after ``after_internal_id``, whole.

        The newest ``row_limit`` such rows name the turns; each of those turns
        is then read in full, including rows at or below the id or beyond the
        limit, so no turn comes back split. Rows without a turn id are turns of
        their own. Oldest first.
        """
        scope = [
            message_history_table.c.interface_type == interface_type,
            message_history_table.c.conversation_id == conversation_id,
            message_history_table.c.processing_profile_id == processing_profile_id,
            _exact_subconversation_condition(subconversation_id),
        ]
        if exclude_turn_id is not None:
            scope.append(
                or_(
                    message_history_table.c.turn_id.is_(None),
                    message_history_table.c.turn_id != exclude_turn_id,
                )
            )
        newest = await self._db.fetch_all(
            select(message_history_table)
            .where(*scope, message_history_table.c.internal_id > after_internal_id)
            .order_by(
                message_history_table.c.timestamp.desc(),
                message_history_table.c.internal_id.desc(),
            )
            .limit(row_limit)
        )
        rows_by_id = {row["internal_id"]: row for row in newest}
        turn_ids = {row["turn_id"] for row in newest if row["turn_id"] is not None}
        if turn_ids:
            for row in await self._db.fetch_all(
                select(message_history_table).where(
                    *scope, message_history_table.c.turn_id.in_(turn_ids)
                )
            ):
                rows_by_id.setdefault(row["internal_id"], row)
        return [
            self._row_with_metadata(row)
            for row in sorted(
                rows_by_id.values(),
                key=lambda row: (row["timestamp"], row["internal_id"]),
            )
        ]

    async def latest_turn_id(
        self,
        *,
        interface_type: str,
        conversation_id: str,
        subconversation_id: str | None,
        processing_profile_id: str,
        excluding_turn_id: str,
    ) -> str | None:
        """The turn of the newest row in this conversation for this profile.

        Rows of ``excluding_turn_id`` are skipped, so a turn can ask what came
        before it. None when the newest row has no turn, or there is none.
        """
        row = await self._db.fetch_one(
            select(message_history_table.c.turn_id)
            .where(
                message_history_table.c.interface_type == interface_type,
                message_history_table.c.conversation_id == conversation_id,
                _exact_subconversation_condition(subconversation_id),
                message_history_table.c.processing_profile_id == processing_profile_id,
                or_(
                    message_history_table.c.turn_id.is_(None),
                    message_history_table.c.turn_id != excluding_turn_id,
                ),
            )
            .order_by(message_history_table.c.internal_id.desc())
            .limit(1)
        )
        return row["turn_id"] if row is not None else None

    async def get_turn_rows_with_metadata(
        self,
        *,
        interface_type: str,
        conversation_id: str,
        subconversation_id: str | None,
        turn_ids: Collection[str] = (),
        internal_ids: Collection[int] = (),
    ) -> list[MessageWithMetadata]:
        """Every row of the named turns, and of the turns the named rows are in.

        Only rows in this conversation and subconversation: a turn id is not
        unique to one, because a turn that messages another conversation or
        delivers to a subconversation writes rows there under its own id. A
        named row without a turn id is a turn of its own. Oldest first.
        """
        if not turn_ids and not internal_ids:
            return []
        scope = [
            message_history_table.c.interface_type == interface_type,
            message_history_table.c.conversation_id == conversation_id,
            _exact_subconversation_condition(subconversation_id),
        ]
        wanted_turn_ids = set(turn_ids)
        named_rows = (
            await self._db.fetch_all(
                select(message_history_table).where(
                    *scope,
                    message_history_table.c.internal_id.in_(set(internal_ids)),
                )
            )
            if internal_ids
            else []
        )
        rows_by_id = {row["internal_id"]: row for row in named_rows}
        wanted_turn_ids.update(
            row["turn_id"] for row in named_rows if row["turn_id"] is not None
        )
        if wanted_turn_ids:
            for row in await self._db.fetch_all(
                select(message_history_table).where(
                    *scope, message_history_table.c.turn_id.in_(wanted_turn_ids)
                )
            ):
                rows_by_id.setdefault(row["internal_id"], row)
        return [
            self._row_with_metadata(row)
            for row in sorted(
                rows_by_id.values(),
                key=lambda row: (row["timestamp"], row["internal_id"]),
            )
        ]

    async def get_thread_turn_rows(
        self,
        *,
        interface_type: str,
        conversation_id: str,
        thread_root_id: int,
        processing_profile_id: str,
        subconversation_id: str | None,
    ) -> list[MessageWithMetadata]:
        """Every turn of a thread on one profile and subconversation, whole."""
        thread_rows = await self._db.fetch_all(
            select(
                message_history_table.c.internal_id, message_history_table.c.turn_id
            ).where(
                or_(
                    message_history_table.c.internal_id == thread_root_id,
                    message_history_table.c.thread_root_id == thread_root_id,
                ),
                message_history_table.c.processing_profile_id == processing_profile_id,
                _exact_subconversation_condition(subconversation_id),
            )
        )
        return await self.get_turn_rows_with_metadata(
            interface_type=interface_type,
            conversation_id=conversation_id,
            subconversation_id=subconversation_id,
            turn_ids={row["turn_id"] for row in thread_rows if row["turn_id"]},
            internal_ids={row["internal_id"] for row in thread_rows},
        )

    async def get_recent_tool_examples(
        self,
        *,
        interface_type: str,
        conversation_id: str,
        subconversation_id: str | None,
        tool_name: str,
        limit: int,
        user_id: str | None = None,
    ) -> list[ToolHistoryExample]:
        """Return recent successful tool examples from the same conversation or user."""
        if limit <= 0:
            return []

        same_conversation_conditions: list[ColumnElement[bool]] = [
            message_history_table.c.interface_type == interface_type,
            message_history_table.c.conversation_id == conversation_id,
        ]
        if subconversation_id is None:
            same_conversation_conditions.append(
                message_history_table.c.subconversation_id.is_(None)
            )
        else:
            same_conversation_conditions.append(
                message_history_table.c.subconversation_id == subconversation_id
            )

        examples = await self._fetch_tool_examples_for_scope(
            tool_name=tool_name,
            limit=limit,
            conditions=tuple(same_conversation_conditions),
        )
        if examples or user_id is None:
            return examples

        same_user_conditions: list[ColumnElement[bool]] = [
            message_history_table.c.interface_type == interface_type,
            message_history_table.c.user_id == user_id,
        ]
        if subconversation_id is None:
            same_user_conditions.append(
                message_history_table.c.subconversation_id.is_(None)
            )
        else:
            same_user_conditions.append(
                message_history_table.c.subconversation_id == subconversation_id
            )

        return await self._fetch_tool_examples_for_scope(
            tool_name=tool_name,
            limit=limit,
            conditions=tuple(same_user_conditions),
        )

    async def _fetch_tool_examples_for_scope(
        self,
        *,
        tool_name: str,
        limit: int,
        conditions: tuple[ColumnElement[bool], ...],
    ) -> list[ToolHistoryExample]:
        """Fetch reconstructed tool examples for a specific query scope."""
        stmt = (
            select(message_history_table)
            .where(
                message_history_table.c.role == "tool",
                message_history_table.c.tool_name == tool_name,
                message_history_table.c.error_traceback.is_(None),
                *conditions,
            )
            .order_by(
                message_history_table.c.timestamp.desc(),
                message_history_table.c.internal_id.desc(),
            )
            .limit(limit * 4)
        )
        tool_rows = await self._db.fetch_all(stmt)

        examples: list[ToolHistoryExample] = []
        for tool_row in tool_rows:
            tool_message = self._process_message_row_as_dict(tool_row)
            if not self._is_tool_message_usable_for_example(tool_message):
                continue

            tool_call_id = tool_message.get("tool_call_id")
            if not isinstance(tool_call_id, str) or not tool_call_id:
                continue
            tool_message_internal_id = cast("int", tool_message["internal_id"])
            tool_message_timestamp = cast("datetime", tool_message["timestamp"])

            assistant_conditions: list[ColumnElement[bool]] = [
                message_history_table.c.role == "assistant",
                message_history_table.c.interface_type
                == tool_message["interface_type"],
                message_history_table.c.conversation_id
                == tool_message["conversation_id"],
                message_history_table.c.tool_calls.is_not(None),
                or_(
                    message_history_table.c.timestamp < tool_message_timestamp,
                    (message_history_table.c.timestamp == tool_message_timestamp)
                    & (message_history_table.c.internal_id < tool_message_internal_id),
                ),
            ]
            tool_message_subconversation_id = tool_message.get("subconversation_id")
            if tool_message_subconversation_id is None:
                assistant_conditions.append(
                    message_history_table.c.subconversation_id.is_(None)
                )
            else:
                assistant_conditions.append(
                    message_history_table.c.subconversation_id
                    == tool_message_subconversation_id
                )

            assistant_stmt = (
                select(message_history_table)
                .where(*assistant_conditions)
                .order_by(
                    message_history_table.c.timestamp.desc(),
                    message_history_table.c.internal_id.desc(),
                )
                .limit(_MAX_ASSISTANT_ROWS_PER_TOOL_EXAMPLE)
            )
            assistant_rows = await self._db.fetch_all(assistant_stmt)

            arguments = self._extract_tool_arguments_from_assistant_rows(
                assistant_rows=tuple(dict(row) for row in assistant_rows),
                tool_call_id=tool_call_id,
                tool_name=tool_name,
            )
            if arguments is None:
                continue

            examples.append(
                ToolHistoryExample(
                    tool_name=tool_name,
                    arguments=arguments,
                    result_content=cast("str", tool_message["content"]),
                    conversation_id=cast("str", tool_message["conversation_id"]),
                    tool_call_id=tool_call_id,
                )
            )
            if len(examples) >= limit:
                break

        return examples

    @staticmethod
    def _is_tool_message_usable_for_example(
        tool_message: Mapping[str, Any],
    ) -> bool:
        """Return whether a persisted tool message is suitable for few-shot prompting."""
        content = tool_message.get("content")
        if not isinstance(content, str) or not content.strip():
            return False
        if content.startswith("Error:"):
            return False
        if content.startswith("{"):
            try:
                parsed = json.loads(content)
            except json.JSONDecodeError:
                parsed = None
            if (
                isinstance(parsed, dict)
                and set(parsed) == {"error"}
                and isinstance(parsed["error"], str)
            ):
                return False

        attachments = tool_message.get("attachments")
        if isinstance(attachments, list) and attachments:
            return False

        return len(content) <= 4000

    def _extract_tool_arguments_from_assistant_rows(
        self,
        *,
        assistant_rows: tuple[Mapping[str, Any], ...],
        tool_call_id: str,
        tool_name: str,
        # ast-grep-ignore: no-dict-any - Reconstructed tool arguments are dynamic JSON keyed by tool schema
    ) -> dict[str, Any] | None:
        """Find tool arguments for a persisted tool call by scanning assistant tool_calls."""
        for assistant_row in assistant_rows:
            assistant_message = self._process_message_row_as_dict(assistant_row)
            tool_calls = assistant_message.get("tool_calls")
            if not isinstance(tool_calls, list):
                continue

            for tool_call in tool_calls:
                if not isinstance(tool_call, ToolCallItem):
                    continue
                if tool_call.id != tool_call_id or tool_call.function.name != tool_name:
                    continue

                raw_arguments = tool_call.function.arguments
                if isinstance(raw_arguments, dict):
                    return cast("dict[str, Any]", raw_arguments)
                if not isinstance(raw_arguments, str):
                    return None

                try:
                    parsed_arguments = json.loads(raw_arguments)
                except json.JSONDecodeError:
                    return None
                if isinstance(parsed_arguments, dict):
                    return cast("dict[str, Any]", parsed_arguments)
                return None

        return None

    async def get_by_interface_id(
        self,
        interface_type: str,
        interface_message_id: str,
    ) -> LLMMessage | None:
        """
        Retrieves a message by its interface-specific ID.

        Args:
            interface_type: Type of interface
            interface_message_id: Interface-specific message ID

        Returns:
            Typed LLMMessage or None if not found
        """
        stmt = select(message_history_table).where(
            message_history_table.c.interface_type == interface_type,
            message_history_table.c.interface_message_id == interface_message_id,
        )

        row = await self._db.fetch_one(stmt)
        return self._process_message_row(row) if row else None

    async def get_row_by_interface_id(
        self,
        interface_type: str,
        interface_message_id: str,
    ) -> MessageHistoryRow | None:
        """
        Retrieves raw database row by interface-specific ID, including metadata.

        This method returns the full database row including metadata fields like
        internal_id, thread_root_id, and processing_profile_id that are not part
        of the LLMMessage content types.

        Args:
            interface_type: Type of interface
            interface_message_id: Interface-specific message ID

        Returns:
            Dict with all database fields including metadata, or None if not found
        """
        stmt = select(message_history_table).where(
            message_history_table.c.interface_type == interface_type,
            message_history_table.c.interface_message_id == interface_message_id,
        )

        row = await self._db.fetch_one(stmt)
        return cast("MessageHistoryRow", dict(row)) if row else None

    async def get_row_by_internal_id(
        self,
        internal_id: int,
    ) -> MessageHistoryRow | None:
        """
        Retrieves raw database row by internal database ID, including metadata.

        Args:
            internal_id: Internal database ID

        Returns:
            Dict with all database fields including metadata, or None if not found
        """
        stmt = select(message_history_table).where(
            message_history_table.c.internal_id == internal_id,
        )

        row = await self._db.fetch_one(stmt)
        return cast("MessageHistoryRow", dict(row)) if row else None

    async def get_merged_taint_metadata_for_subconversation(
        self,
        *,
        interface_type: str,
        conversation_id: str,
        subconversation_id: str | None,
    ) -> TaintMetadata | None:
        """Return merged taint metadata for every message in a scope.

        Used to recover the accumulated taint of a completed (sub)conversation —
        e.g. a delegated run that stopped after a tainted tool result but before
        persisting a final assistant row. Returns ``None`` only when the scope has
        no rows, so callers can fall back conservatively.
        """
        stmt = select(message_history_table).where(
            message_history_table.c.interface_type == interface_type,
            message_history_table.c.conversation_id == conversation_id,
        )
        if subconversation_id is None:
            stmt = stmt.where(message_history_table.c.subconversation_id.is_(None))
        else:
            stmt = stmt.where(
                message_history_table.c.subconversation_id == subconversation_id
            )
        stmt = stmt.order_by(message_history_table.c.internal_id.asc())

        rows = await self._db.fetch_all(stmt)
        if not rows:
            return None
        messages = [self._process_message_row(row) for row in rows]
        state = merge_history_taint(messages, preserve_origin=True)
        for message in messages:
            state = state.with_sensitive_reads_from(
                getattr(message, "taint_metadata", None)
            )
        return state.to_metadata()

    async def get_user_row_by_turn_id(
        self,
        turn_id: str,
    ) -> MessageHistoryRow | None:
        """Retrieves the user message row that started a processing turn."""
        return await self.get_first_row_by_turn_id(turn_id, role="user")

    async def get_first_row_by_turn_id(
        self,
        turn_id: str,
        *,
        role: Literal["user", "system"],
    ) -> MessageHistoryRow | None:
        """The turn's earliest row with ``role``: the trigger a turn was started by."""
        stmt = (
            select(message_history_table)
            .where(
                message_history_table.c.turn_id == turn_id,
                message_history_table.c.role == role,
            )
            .order_by(message_history_table.c.internal_id.asc())
            .limit(1)
        )

        row = await self._db.fetch_one(stmt)
        return cast("MessageHistoryRow", dict(row)) if row else None

    async def copy_turns(
        self,
        *,
        source_interface_type: str,
        source_conversation_id: str,
        turn_ids: Sequence[str],
        destination_conversation_id: str,
        destination_profile_id: str,
        timestamp: datetime,
    ) -> list[int]:
        """Copy whole top-level turns into another conversation, verbatim.

        Each row keeps its role, content, tool linkage, internal flag and taint
        exactly. Only where it lives changes: the destination conversation, at
        its top level, stamped with the destination's profile (history windows
        are scoped by profile, so an unstamped row would be invisible there),
        under a fresh turn id per source turn, at ``timestamp``. A copy is new
        to its destination, so it ages from when it was copied: an exchange
        older than the destination's history age would otherwise drop out of
        its window before the destination's first turn reads it. Rows keep
        their order by id. Interface message ids and thread roots point into
        the source conversation, so they are not carried.

        Callers go through ``family_assistant.threads.boundary``, which decides
        whether the copy is allowed at all.
        """
        if not turn_ids:
            return []
        rows = await self._top_level_turn_rows(
            self._db, source_interface_type, source_conversation_id, turn_ids
        )
        new_turn_ids = {turn_id: str(uuid.uuid4()) for turn_id in turn_ids}

        async def _copy(txn: DatabaseTransaction) -> list[int]:
            return [
                await self._insert_copy(
                    txn,
                    row,
                    conversation_id=destination_conversation_id,
                    processing_profile_id=destination_profile_id,
                    turn_id=new_turn_ids[row["turn_id"]],
                    timestamp=_nth_copy_time(timestamp, index),
                )
                for index, row in enumerate(rows)
            ]

        return await self._db.atomic(_copy)

    async def move_turn(
        self,
        *,
        source_interface_type: str,
        source_conversation_id: str,
        turn_id: str,
        destination_conversation_id: str,
        destination_profile_id: str,
        marker_content: str,
        now: datetime,
    ) -> MovedTurnRows:
        """Move one whole top-level turn into another conversation.

        The turn's rows are copied as :meth:`copy_turns` copies them, under a
        fresh turn id and stamped ``now``: a moved turn is the newest thing in
        its destination, and fresh ids keep it above any compaction point the
        destination has already passed. The originals are then deleted, with
        the attachments recorded against them following their copies and the
        turn's search index record going with them -- the copy is indexed
        afresh under its own turn id -- ratings of the turn are re-keyed to
        the copy, and a marker row, under the moved
        turn's id, records in the source where the turn went. Atomic.

        Callers go through ``family_assistant.threads.boundary``.

        Raises:
            LookupError: the source conversation has no top-level rows of
                ``turn_id``.
        """
        marker_taint = TurnTaintState.empty().to_metadata()
        moved_turn_id = str(uuid.uuid4())
        missing = LookupError(
            f"Turn {turn_id!r} has no rows in {source_conversation_id!r}."
        )

        async def _move(txn: DatabaseTransaction) -> MovedTurnRows:
            rows = await self._top_level_turn_rows(
                txn, source_interface_type, source_conversation_id, [turn_id]
            )
            if not rows:
                raise missing
            copied: list[int] = []
            for index, row in enumerate(rows):
                copy_id = await self._insert_copy(
                    txn,
                    row,
                    conversation_id=destination_conversation_id,
                    processing_profile_id=destination_profile_id,
                    turn_id=moved_turn_id,
                    timestamp=_nth_copy_time(now, index),
                    preserve_user_question_id=True,
                )
                await txn.execute(
                    update(attachment_metadata_table)
                    .where(attachment_metadata_table.c.message_id == row["internal_id"])
                    .values(
                        message_id=copy_id,
                        conversation_id=destination_conversation_id,
                    )
                )
                copied.append(copy_id)
            moved_question_ids = [
                str(row["user_question_id"])
                for row in rows
                if row.get("user_question_id") is not None
            ]
            if moved_question_ids:
                await txn.execute(
                    update(user_questions_table)
                    .where(user_questions_table.c.id.in_(moved_question_ids))
                    .values(
                        conversation_id=destination_conversation_id,
                        processing_profile_id=destination_profile_id,
                        turn_id=moved_turn_id,
                        updated_at=now,
                    )
                )
            deleted = await txn.execute(
                message_history_table.delete().where(
                    message_history_table.c.internal_id.in_([
                        row["internal_id"] for row in rows
                    ])
                )
            )
            if deleted.rowcount != len(rows):
                # A concurrent move took the turn first; rolling back keeps
                # this one from copying it a second time.
                raise missing
            await delete_documents_by_source(
                txn, MESSAGE_HISTORY_SOURCE_TYPE, f"message_turn:{turn_id}"
            )
            await txn.execute(
                update(turn_feedback_table)
                .where(turn_feedback_table.c.turn_id == turn_id)
                .values(turn_id=moved_turn_id)
            )
            result = await txn.execute(
                insert(message_history_table)
                .values(
                    interface_type=source_interface_type,
                    conversation_id=source_conversation_id,
                    # The moved turn's own id, so a retry of the request that
                    # started it finds the turn handled rather than running it
                    # again (see :meth:`moved_turn_conversation`).
                    turn_id=turn_id,
                    timestamp=now,
                    role="assistant",
                    content=marker_content,
                    # On the profile the turn ran on, so the source's history
                    # window shows the turn's absence where the turn was read.
                    processing_profile_id=rows[0]["processing_profile_id"],
                    subconversation_id=None,
                    taint_metadata_json=marker_taint,
                    taint_metadata_version=TAINT_METADATA_VERSION,
                    is_internal=False,
                    moved_to_conversation_id=destination_conversation_id,
                )
                .returning(message_history_table.c.internal_id)
            )
            return MovedTurnRows(
                copied_ids=tuple(copied),
                marker_id=cast("int", result.scalar_one()),
            )

        return await self._db.atomic(_move)

    async def add_thread_start_marker(
        self,
        *,
        interface_type: str,
        home_conversation_id: str,
        thread_conversation_id: str,
        content: str,
        now: datetime,
    ) -> int:
        """Record in Home that the user started a thread; returns the marker's id.

        The marker belongs to no turn and no profile: no turn can carry it
        anywhere, and no model's history window reads it.
        """
        result = await self._db.execute(
            insert(message_history_table)
            .values(
                interface_type=interface_type,
                conversation_id=home_conversation_id,
                turn_id=None,
                timestamp=now,
                role="assistant",
                content=content,
                processing_profile_id=None,
                subconversation_id=None,
                taint_metadata_json=TurnTaintState.empty().to_metadata(),
                taint_metadata_version=TAINT_METADATA_VERSION,
                is_internal=False,
                started_thread_conversation_id=thread_conversation_id,
            )
            .returning(message_history_table.c.internal_id)
        )
        return cast("int", result.scalar_one())

    async def add_review_rejection_notice(
        self,
        *,
        interface_type: str,
        conversation_id: str,
        notice: ReviewRejectionNoticeDict,
        key: str,
        content: str,
        taint_metadata: TaintMetadata,
        now: datetime,
    ) -> int | None:
        """Tell the user review refused to run an automation; returns the card's id.

        Returns ``None`` without writing when the conversation already holds a
        card with this ``key``: an unchanged automation refused on every firing
        posts once. Like a thread-start marker the card belongs to no turn and
        no profile, so no model's history window reads it.
        """

        async def _add(txn: DatabaseTransaction) -> int | None:
            existing = await txn.fetch_one(
                select(message_history_table.c.internal_id)
                .where(
                    message_history_table.c.conversation_id == conversation_id,
                    message_history_table.c.review_rejection_key == key,
                )
                .limit(1)
            )
            if existing is not None:
                return None
            result = await txn.execute(
                insert(message_history_table)
                .values(
                    interface_type=interface_type,
                    conversation_id=conversation_id,
                    turn_id=None,
                    timestamp=now,
                    role="assistant",
                    content=content,
                    processing_profile_id=None,
                    subconversation_id=None,
                    taint_metadata_json=taint_metadata,
                    taint_metadata_version=TAINT_METADATA_VERSION,
                    is_internal=False,
                    review_rejection=notice,
                    review_rejection_key=key,
                )
                .returning(message_history_table.c.internal_id)
            )
            return cast("int", result.scalar_one())

        return await self._db.atomic(_add)

    async def recent_home_messages(
        self,
        *,
        conversation_id: str,
        limit: int,
        history_taint_epoch: datetime | None,
    ) -> list[HomeMessage]:
        """The newest messages a reader of Home sees, newest last, at most ``limit``.

        Only what was said: tool rows have no place here, and the markers of
        moved turns and started threads are not messages. Taint is resolved as
        every other history read resolves it, so a row with none recorded is
        not taken for clean.
        """
        rows = await self._db.fetch_all(
            select(message_history_table)
            .where(
                message_history_table.c.conversation_id == conversation_id,
                message_history_table.c.subconversation_id.is_(None),
                message_history_table.c.is_internal.is_(False),
                message_history_table.c.role.in_(("user", "assistant")),
                message_history_table.c.content.isnot(None),
                message_history_table.c.moved_to_conversation_id.is_(None),
                message_history_table.c.started_thread_conversation_id.is_(None),
                message_history_table.c.review_rejection_key.is_(None),
            )
            .order_by(message_history_table.c.internal_id.desc())
            .limit(limit)
        )
        return [
            HomeMessage(
                role=row["role"],
                content=row["content"],
                timestamp=row["timestamp"],
                taint_metadata=_message_history_taint_metadata(
                    row, history_taint_epoch=history_taint_epoch
                ),
            )
            for row in reversed(rows)
        ]

    async def moved_turn_conversation(self, turn_id: str) -> str | None:
        """The conversation a turn was moved out of, if ``turn_id`` names a moved turn.

        A moved turn's rows are gone from its conversation; the marker left
        there keeps its id, so a retried request for the turn is recognised as
        already handled.
        """
        row = await self._db.fetch_one(
            select(message_history_table.c.conversation_id).where(
                message_history_table.c.turn_id == turn_id,
                message_history_table.c.moved_to_conversation_id.isnot(None),
            )
        )
        return row["conversation_id"] if row is not None else None

    async def turn_ids_leading_to(
        self,
        *,
        interface_type: str,
        conversation_id: str,
        turn_id: str,
        limit: int,
    ) -> list[str]:
        """``turn_id`` and the top-level turns before it, at most ``limit``, oldest first.

        Turns are ordered by when they started. Rows without a turn id and the
        markers of moved turns are not turns that can be carried anywhere, so
        they are skipped.
        """
        scope = (
            message_history_table.c.interface_type == interface_type,
            message_history_table.c.conversation_id == conversation_id,
            message_history_table.c.subconversation_id.is_(None),
            message_history_table.c.turn_id.isnot(None),
            message_history_table.c.moved_to_conversation_id.is_(None),
        )
        started = func.min(message_history_table.c.timestamp).label("started")
        anchor = await self._db.fetch_one(
            select(started).where(*scope, message_history_table.c.turn_id == turn_id)
        )
        if anchor is None or anchor["started"] is None:
            return []
        rows = await self._db.fetch_all(
            select(message_history_table.c.turn_id, started)
            .where(*scope)
            .group_by(message_history_table.c.turn_id)
            .having(started <= anchor["started"])
            .order_by(started.desc())
            .limit(limit)
        )
        return [row["turn_id"] for row in reversed(rows)]

    async def top_level_turn_rows(
        self,
        *,
        interface_type: str,
        conversation_id: str,
        turn_ids: Sequence[str],
    ) -> list[MessageHistoryRow]:
        """The rows :meth:`copy_turns` would copy for ``turn_ids``, oldest first."""
        if not turn_ids:
            return []
        rows = await self._top_level_turn_rows(
            self._db, interface_type, conversation_id, turn_ids
        )
        return [self._process_message_row_as_dict(row) for row in rows]

    @staticmethod
    async def _top_level_turn_rows(
        db: DatabaseExecutor,
        interface_type: str,
        conversation_id: str,
        turn_ids: Sequence[str],
    ) -> list[Mapping[str, Any]]:
        """The rows of whole top-level turns that can be carried elsewhere.

        A moved turn's marker shares the moved turn's id, but records where it
        went rather than being part of it, so it is never carried.
        """
        return list(
            await db.fetch_all(
                select(message_history_table)
                .where(
                    message_history_table.c.interface_type == interface_type,
                    message_history_table.c.conversation_id == conversation_id,
                    message_history_table.c.subconversation_id.is_(None),
                    message_history_table.c.turn_id.in_(list(turn_ids)),
                    message_history_table.c.moved_to_conversation_id.is_(None),
                )
                .order_by(message_history_table.c.internal_id.asc())
            )
        )

    async def _insert_copy(
        self,
        txn: DatabaseTransaction,
        row: Mapping[str, Any],
        *,
        conversation_id: str,
        processing_profile_id: str,
        turn_id: str,
        timestamp: datetime,
        preserve_user_question_id: bool = False,
    ) -> int:
        """Insert ``row`` verbatim at the top level of another conversation.

        Interface message ids and thread roots point into the source
        conversation, so they are not carried. ``user_question_id`` is only
        carried when the turn itself is being moved (which also relocates the
        linked ``user_questions`` row) so copied turns never duplicate an
        actionable prompt pointing back at the source conversation.
        """
        values = {
            column.name: row[column.name]
            for column in message_history_table.columns
            if column.name != "internal_id"
        }
        values.update(
            conversation_id=conversation_id,
            processing_profile_id=processing_profile_id,
            subconversation_id=None,
            turn_id=turn_id,
            timestamp=timestamp,
            interface_message_id=None,
            thread_root_id=None,
        )
        if not preserve_user_question_id:
            values["user_question_id"] = None
        metadata = row["provider_metadata"]
        if isinstance(metadata, dict) and metadata.get("provider") == "anthropic":
            # Anthropic thinking blocks are bound to the history before them,
            # which a copy does not share (see ``without_bound_thinking``).
            values["provider_metadata"] = None
        result = await txn.execute(
            insert(message_history_table)
            .values(**values)
            .returning(message_history_table.c.internal_id)
        )
        internal_id = cast("int", result.scalar_one())
        await self._enqueue_message_history_indexing_task(
            internal_id=internal_id, turn_id=turn_id, db=txn
        )
        return internal_id

    async def copy_message_as_echo(
        self,
        *,
        source_internal_id: int,
        destination_conversation_id: str,
        destination_profile_id: str,
        echoed_from_conversation_id: str,
        turn_id: str,
        timestamp: datetime,
    ) -> int:
        """Copy one assistant row into another conversation as an echo of it.

        The row keeps its role, content and taint exactly, and records the
        conversation it echoes. It is stamped with the destination's profile,
        at the top level, under ``turn_id``, as a row of its own: none of its
        tool linkage, reasoning or attachments are carried, since they belong
        to the turn it was written in.

        Callers go through ``family_assistant.threads.boundary``.
        """
        row = await self._db.fetch_one(
            select(message_history_table).where(
                message_history_table.c.internal_id == source_internal_id
            )
        )
        if row is None or row["role"] != "assistant":
            raise ValueError(
                f"Message {source_internal_id} is not an assistant row to echo."
            )
        result = await self._db.execute(
            insert(message_history_table)
            .values(
                interface_type=row["interface_type"],
                conversation_id=destination_conversation_id,
                interface_message_id=None,
                turn_id=turn_id,
                thread_root_id=None,
                timestamp=timestamp,
                role="assistant",
                content=row["content"],
                processing_profile_id=destination_profile_id,
                subconversation_id=None,
                user_id=row["user_id"],
                taint_metadata_json=row["taint_metadata_json"],
                taint_metadata_version=row["taint_metadata_version"],
                is_internal=False,
                echoed_from_conversation_id=echoed_from_conversation_id,
            )
            .returning(message_history_table.c.internal_id)
        )
        internal_id = cast("int", result.scalar_one())
        await self._enqueue_message_history_indexing_task(
            internal_id=internal_id, turn_id=turn_id
        )
        return internal_id

    async def has_terminal_reply_for_turn(self, turn_id: str) -> bool:
        """Whether the turn has a TERMINAL assistant row — a final reply, stopped
        marker, or error message.

        A terminal assistant row carries no tool_calls; an intermediate
        tool-calling iteration (preamble text + tool_calls) is NOT terminal, so a
        turn that crashed after such a row but before the final reply is still
        considered incomplete. Distinguishes a finished turn (reload shows the
        result) from one interrupted by a crash/restart mid-turn (no result).

        The tool_calls JSON column stores a None value as JSON ``null`` rather
        than SQL NULL, so a ``tool_calls IS NULL`` predicate wouldn't match it
        across engines; check the deserialized value in Python instead.
        """
        stmt = select(message_history_table.c.tool_calls).where(
            message_history_table.c.turn_id == turn_id,
            message_history_table.c.role == "assistant",
        )
        rows = await self._db.fetch_all(stmt)
        return any(not row["tool_calls"] for row in rows)

    async def turn_has_reply_in_conversation(
        self, *, conversation_id: str, turn_id: str
    ) -> bool:
        """Whether *turn_id* has a reply row in *conversation_id* itself,
        not in one of its delegated subconversations."""
        stmt = (
            select(message_history_table.c.internal_id)
            .where(
                message_history_table.c.conversation_id == conversation_id,
                message_history_table.c.turn_id == turn_id,
                # A turn that ended in an error is shown as its reply.
                message_history_table.c.role.in_(["assistant", "error"]),
                message_history_table.c.subconversation_id.is_(None),
            )
            .limit(1)
        )
        return await self._db.fetch_one(stmt) is not None

    async def get_assistant_reasoning_infos_for_turn(
        self, turn_id: str
    ) -> list[MessageReasoningInfo]:
        """The usage recorded on a turn's assistant rows, oldest first.

        Rows that recorded none are skipped. Read from the column directly:
        typed history messages do not carry it.
        """
        stmt = (
            select(message_history_table.c.reasoning_info)
            .where(
                message_history_table.c.turn_id == turn_id,
                message_history_table.c.role == "assistant",
            )
            .order_by(message_history_table.c.internal_id.asc())
        )
        infos: list[MessageReasoningInfo] = []
        for row in await self._db.fetch_all(stmt):
            value = row["reasoning_info"]
            if isinstance(value, str):
                value = json.loads(value)
            if isinstance(value, dict):
                infos.append(cast("MessageReasoningInfo", value))
        return infos

    async def get_latest_prompt_tokens(
        self,
        *,
        interface_type: str,
        conversation_id: str,
        processing_profile_id: str,
        subconversation_id: str | None,
        exclude_turn_id: str | None = None,
    ) -> int | None:
        """How large the profile's latest prompt here was, as the provider counted.

        Read off the newest assistant row that recorded usage, outside
        ``exclude_turn_id`` (the turn now starting, whose own calls have not
        happened yet). The scan is bounded like the model-selection read: a
        conversation whose recent replies recorded none reads as unknown.
        """
        conditions = [
            message_history_table.c.interface_type == interface_type,
            message_history_table.c.conversation_id == conversation_id,
            _exact_subconversation_condition(subconversation_id),
            message_history_table.c.processing_profile_id == processing_profile_id,
            message_history_table.c.role == "assistant",
        ]
        if exclude_turn_id is not None:
            conditions.append(
                or_(
                    message_history_table.c.turn_id.is_(None),
                    message_history_table.c.turn_id != exclude_turn_id,
                )
            )
        stmt = (
            select(message_history_table.c.reasoning_info)
            .where(*conditions)
            .order_by(message_history_table.c.internal_id.desc())
            .limit(_LATEST_MODEL_SELECTION_SCAN_ROWS)
        )
        for row in await self._db.fetch_all(stmt):
            value = row["reasoning_info"]
            if isinstance(value, str):
                value = json.loads(value)
            if isinstance(value, dict):
                tokens = full_prompt_tokens(cast("MessageReasoningInfo", value))
                if tokens is not None:
                    return tokens
        return None

    async def get_latest_model_selection_reasoning(
        self,
        conversation_id: str,
        *,
        subconversation_id: str | None,
        processing_profile_id: str,
    ) -> MessageReasoningInfo | None:
        """The usage on the profile's most recent reply or error that recorded a tier.

        What a conversation is currently running at is the tier its latest turn
        ran at, so this is where a tier choice is read back from. Scoped to one
        profile because a tier is a choice about that profile's inference, and
        to one subconversation because a delegated thread is another agent's
        conversation.

        Rows without a recorded selection -- a reply no model call produced --
        are skipped rather than ending the search. The scan is bounded: every
        model call stamps its row, so only a run of replies no model wrote can
        put the latest selection out of reach, and then the conversation reads
        as having none.
        """
        stmt = (
            select(message_history_table.c.reasoning_info)
            .where(
                message_history_table.c.conversation_id == conversation_id,
                _exact_subconversation_condition(subconversation_id),
                message_history_table.c.processing_profile_id == processing_profile_id,
                # A failed turn records its selection on its error row, and it
                # still said what tier the conversation is on: a turn that left
                # Deep and then failed has left it.
                message_history_table.c.role.in_(("assistant", "error")),
            )
            .order_by(message_history_table.c.internal_id.desc())
            .limit(_LATEST_MODEL_SELECTION_SCAN_ROWS)
        )
        for row in await self._db.fetch_all(stmt):
            value = row["reasoning_info"]
            if isinstance(value, str):
                value = json.loads(value)
            if isinstance(value, dict) and "model_tier_source" in value:
                return cast("MessageReasoningInfo", value)
        return None

    async def conversation_moved_past_turn(
        self,
        *,
        interface_type: str,
        conversation_id: str,
        turn_id: str,
    ) -> bool:
        """Whether the conversation has rows from any other turn after this one's.

        Row ids rather than timestamps decide "after", since they are assigned
        in commit order. Internal rows count: an automation wake that ran in
        the meantime is as much a later event as a new prompt.
        """
        last_turn_row = (
            select(func.max(message_history_table.c.internal_id))
            .where(message_history_table.c.turn_id == turn_id)
            .scalar_subquery()
        )
        stmt = (
            select(message_history_table.c.internal_id)
            .where(
                message_history_table.c.interface_type == interface_type,
                message_history_table.c.conversation_id == conversation_id,
                message_history_table.c.subconversation_id.is_(None),
                or_(
                    message_history_table.c.turn_id.is_(None),
                    message_history_table.c.turn_id != turn_id,
                ),
                message_history_table.c.internal_id > last_turn_row,
            )
            .limit(1)
        )
        return await self._db.fetch_one(stmt) is not None

    async def get_undelivered_terminal_reply(
        self,
        turn_id: str,
    ) -> MessageHistoryRow | None:
        """The turn's final assistant reply, if it was never delivered.

        A terminal reply carries no tool_calls (an intermediate tool-calling
        iteration is not terminal), and ``interface_message_id`` is set only
        once an interface has accepted it. A row matching both means generation
        finished but delivery did not -- so a retry can resume at delivery
        rather than running the turn again.

        A turn the model ended quietly also matches: its closing row is
        internal and is never delivered by design. Callers check
        ``is_internal`` and treat it as already settled, not as a reply to send.
        """
        stmt = (
            select(message_history_table)
            .where(
                message_history_table.c.turn_id == turn_id,
                message_history_table.c.role == "assistant",
                message_history_table.c.interface_message_id.is_(None),
            )
            .order_by(message_history_table.c.internal_id.desc())
        )
        rows = await self._db.fetch_all(stmt)
        # tool_calls stores None as JSON null rather than SQL NULL, so the
        # terminal check happens in Python (see has_terminal_reply_for_turn).
        terminal = [row for row in rows if not row["tool_calls"]]
        return cast("MessageHistoryRow", dict(terminal[0])) if terminal else None

    async def get_interface_type_for_conversation(
        self, conversation_id: str
    ) -> str | None:
        """
        Get the interface_type for a conversation by checking message history.

        This is used to detect which interface (telegram, web, etc.) a conversation
        belongs to, enabling cross-interface message routing.

        Args:
            conversation_id: The conversation identifier

        Returns:
            The interface_type string (e.g., "telegram", "web") or None if not found
        """
        stmt = (
            select(message_history_table.c.interface_type)
            .where(message_history_table.c.conversation_id == conversation_id)
            .limit(1)
        )

        row = await self._db.fetch_one(stmt)
        return row["interface_type"] if row else None

    async def get_conversation_owner_ids(self, conversation_id: str) -> set[str]:
        """Return the distinct, non-null ``user_id``s of user messages in a
        conversation, across all interface types.

        Used for ownership/authorization checks: a conversation "belongs to"
        whoever has authored a user message in it. An empty set means the
        conversation has no persisted user messages yet (brand new).
        """
        stmt = (
            select(message_history_table.c.user_id)
            .where(
                message_history_table.c.conversation_id == conversation_id,
                message_history_table.c.role == "user",
                message_history_table.c.user_id.is_not(None),
            )
            .distinct()
        )
        rows = await self._db.fetch_all(stmt)
        return {row["user_id"] for row in rows if row["user_id"] is not None}

    async def get_by_turn_id(
        self,
        turn_id: str,
        *,
        visible_only: bool = False,
        before: datetime | None = None,
    ) -> list[LLMMessage]:
        """
        Retrieves all messages for a specific turn.

        Args:
            turn_id: The turn identifier
            visible_only: Exclude internal rows -- machine-generated material
                the turn was given rather than anything a person sent. Callers
                asking "what did the human say here?" need this; callers
                reconstructing what the model saw do not.
            before: Exclude rows persisted at or after this time. A turn keeps
                accepting user input while it runs, so a caller reconstructing
                what the turn looked like at some earlier moment -- rather than
                how it ended -- has to say when.

        Returns:
            List of typed LLMMessage objects in the turn
        """
        stmt = (
            select(message_history_table)
            .where(message_history_table.c.turn_id == turn_id)
            .order_by(message_history_table.c.timestamp.asc())
        )
        if visible_only:
            stmt = stmt.where(_visible_message_condition())
        if before is not None:
            stmt = stmt.where(message_history_table.c.timestamp < before)

        rows = await self._db.fetch_all(stmt)
        return [self._process_message_row(row) for row in rows]

    async def get_earlier_user_turns(
        self,
        *,
        interface_type: str,
        conversation_id: str,
        subconversation_id: str | None,
        processing_profile_id: str | None,
        before_turn_id: str,
        turn_limit: int,
        max_age: timedelta,
    ) -> list[list[LLMMessage]]:
        """The visible user rows of the newest ``turn_limit`` turns before a turn.

        Scoped to one conversation, subconversation and processing profile --
        the same partition the history window reads, so the reviewer gets no
        context the delegating model could not see -- and to rows written in
        the ``max_age`` before ``before_turn_id`` began. Only user rows are read,
        so a turn's tool activity cannot crowd its request out of the row bound.
        Internal rows -- material a turn was given rather than anything a person
        sent -- are left out, as in :meth:`get_by_turn_id`. Turns oldest first,
        rows in order within each.
        """
        first = await self.get_first_row_by_turn_id(before_turn_id, role="user")
        if first is None or turn_limit <= 0:
            return []
        stmt = (
            select(message_history_table)
            .where(
                message_history_table.c.interface_type == interface_type,
                message_history_table.c.conversation_id == conversation_id,
                _exact_subconversation_condition(subconversation_id),
                _visible_message_condition(),
                message_history_table.c.role == "user",
                (
                    message_history_table.c.processing_profile_id.is_(None)
                    if processing_profile_id is None
                    else message_history_table.c.processing_profile_id
                    == processing_profile_id
                ),
                message_history_table.c.turn_id.is_not(None),
                message_history_table.c.turn_id != before_turn_id,
                message_history_table.c.timestamp < first["timestamp"],
                message_history_table.c.timestamp >= first["timestamp"] - max_age,
            )
            .order_by(
                message_history_table.c.timestamp.desc(),
                message_history_table.c.internal_id.desc(),
            )
            .limit(turn_limit * 20)
        )
        turns: dict[str, list[LLMMessage]] = {}
        for row in await self._db.fetch_all(stmt):
            turn_id = row["turn_id"]
            if turn_id not in turns and len(turns) == turn_limit:
                break
            turns.setdefault(turn_id, []).append(self._process_message_row(row))
        return [list(reversed(rows)) for rows in reversed(list(turns.values()))]

    async def get_row_before_turn(
        self,
        *,
        interface_type: str,
        conversation_id: str,
        subconversation_id: str | None,
        processing_profile_id: str | None,
        turn_id: str,
        max_age: timedelta,
    ) -> LLMMessage | None:
        """The newest row before a turn began, in the turn's partition.

        The same partition and age bound as :meth:`get_earlier_user_turns`, so
        the row is one the turn's model could have had in its history window.
        For a turn a person started, it is what that person was answering, if
        it has the shape of a delivered reply. Internal rows are included, as
        the history window includes them: a quiet turn's closing note is the
        row before, and the caller rejects it, rather than an older reply
        behind it being taken for what the person answered.
        """
        first = await self.get_first_row_by_turn_id(turn_id, role="user")
        if first is None:
            return None
        stmt = (
            select(message_history_table)
            .where(
                message_history_table.c.interface_type == interface_type,
                message_history_table.c.conversation_id == conversation_id,
                _exact_subconversation_condition(subconversation_id),
                (
                    message_history_table.c.processing_profile_id.is_(None)
                    if processing_profile_id is None
                    else message_history_table.c.processing_profile_id
                    == processing_profile_id
                ),
                message_history_table.c.timestamp < first["timestamp"],
                message_history_table.c.timestamp >= first["timestamp"] - max_age,
            )
            .order_by(
                message_history_table.c.timestamp.desc(),
                message_history_table.c.internal_id.desc(),
            )
            .limit(1)
        )
        row = await self._db.fetch_one(stmt)
        return self._process_message_row(row) if row is not None else None

    async def get_rows_by_turn_id(self, turn_id: str) -> list[MessageHistoryRow]:
        """A turn's rows with every stored field, oldest first.

        For callers that need what typed messages leave out, such as the
        attachments a tool row recorded.
        """
        stmt = (
            select(message_history_table)
            .where(message_history_table.c.turn_id == turn_id)
            .order_by(message_history_table.c.internal_id.asc())
        )
        rows = await self._db.fetch_all(stmt)
        return [self._process_message_row_as_dict(row) for row in rows]

    async def get_by_internal_ids(
        self,
        internal_ids: tuple[int, ...],
    ) -> list[LLMMessage]:
        """Retrieve typed messages by internal IDs in chronological order."""
        if not internal_ids:
            return []

        stmt = (
            select(message_history_table)
            .where(message_history_table.c.internal_id.in_(internal_ids))
            .order_by(
                message_history_table.c.timestamp.asc(),
                message_history_table.c.internal_id.asc(),
            )
        )

        rows = await self._db.fetch_all(stmt)
        return [self._process_message_row(row) for row in rows]

    async def get_contents_by_internal_ids(
        self, internal_ids: Collection[int]
    ) -> dict[int, str | None]:
        """The stored content of each row, keyed by internal id."""
        if not internal_ids:
            return {}
        rows = await self._db.fetch_all(
            select(
                message_history_table.c.internal_id,
                message_history_table.c.content,
            ).where(message_history_table.c.internal_id.in_(list(internal_ids)))
        )
        return {row["internal_id"]: row["content"] for row in rows}

    async def latest_visible_messages(
        self, conversation_ids: Collection[str]
    ) -> dict[str, LatestVisibleMessage]:
        """Each conversation's newest message a reader of it would see.

        Visible means a non-internal row of :data:`THREAD_VISIBLE_ROLES` with
        content, at the top level of the conversation. A failed turn's error
        row counts: it is what the reader sees, and it is how a failure shows.
        """
        if not conversation_ids:
            return {}
        visible = (
            message_history_table.c.conversation_id.in_(list(conversation_ids)),
            message_history_table.c.is_internal.is_(False),
            message_history_table.c.role.in_(THREAD_VISIBLE_ROLES),
            message_history_table.c.content.isnot(None),
            message_history_table.c.subconversation_id.is_(None),
        )
        latest = (
            select(
                message_history_table.c.conversation_id,
                func.max(message_history_table.c.internal_id).label("latest_id"),
            )
            .where(*visible)
            .group_by(message_history_table.c.conversation_id)
            .subquery()
        )
        rows = await self._db.fetch_all(
            select(
                message_history_table.c.conversation_id,
                message_history_table.c.internal_id,
                message_history_table.c.role,
                message_history_table.c.content,
                message_history_table.c.timestamp,
                message_history_table.c.turn_id,
            ).join(latest, message_history_table.c.internal_id == latest.c.latest_id)
        )
        return {
            row["conversation_id"]: LatestVisibleMessage(
                internal_id=row["internal_id"],
                role=row["role"],
                content=row["content"],
                timestamp=row["timestamp"],
                turn_id=row["turn_id"],
            )
            for row in rows
        }

    async def conversations_that_called(
        self, conversation_ids: Collection[str], tool_names: Collection[str]
    ) -> set[str]:
        """Which of ``conversation_ids`` hold a result of one of ``tool_names``
        at their top level."""
        if not conversation_ids or not tool_names:
            return set()
        rows = await self._db.fetch_all(
            select(message_history_table.c.conversation_id)
            .where(
                message_history_table.c.conversation_id.in_(list(conversation_ids)),
                message_history_table.c.tool_name.in_(list(tool_names)),
                message_history_table.c.subconversation_id.is_(None),
            )
            .distinct()
        )
        return {row["conversation_id"] for row in rows}

    async def user_message_tallies(
        self, conversation_ids: Collection[str]
    ) -> dict[str, UserMessageTally]:
        """How many visible messages the user wrote at the top level of each
        conversation, and the first of them.

        A conversation with none is left out.
        """
        if not conversation_ids:
            return {}
        rows = await self._db.fetch_all(
            select(
                message_history_table.c.conversation_id,
                func.count(message_history_table.c.internal_id).label("count"),
                func.min(message_history_table.c.internal_id).label("first_id"),
            )
            .where(
                message_history_table.c.conversation_id.in_(list(conversation_ids)),
                message_history_table.c.is_internal.is_(False),
                message_history_table.c.role == "user",
                message_history_table.c.subconversation_id.is_(None),
            )
            .group_by(message_history_table.c.conversation_id)
        )
        contents = await self.get_contents_by_internal_ids([
            row["first_id"] for row in rows
        ])
        return {
            row["conversation_id"]: UserMessageTally(
                count=row["count"], first_content=contents.get(row["first_id"])
            )
            for row in rows
        }

    async def get_by_thread_id(
        self,
        thread_root_id: int,
        processing_profile_id: str | None = None,
        subconversation_id: str | None = None,
    ) -> list[LLMMessage]:
        """
        Retrieves all messages in a thread.

        Args:
            thread_root_id: The root message ID of the thread
            processing_profile_id: Filter by processing profile

        Returns:
            List of typed LLMMessage objects in the thread, including the root message
        """
        # Include both the root message itself (where internal_id = thread_root_id)
        # and all child messages (where thread_root_id = thread_root_id)
        conditions = [
            or_(
                message_history_table.c.internal_id == thread_root_id,
                message_history_table.c.thread_root_id == thread_root_id,
            )
        ]

        if processing_profile_id:
            conditions.append(
                message_history_table.c.processing_profile_id == processing_profile_id
            )

        # Filter by subconversation_id to maintain isolation
        if subconversation_id is None:
            conditions.append(message_history_table.c.subconversation_id.is_(None))
        else:
            conditions.append(
                message_history_table.c.subconversation_id == subconversation_id
            )

        stmt = (
            select(message_history_table)
            .where(*conditions)
            .order_by(
                message_history_table.c.timestamp.asc(),
                message_history_table.c.internal_id.asc(),
            )
        )

        rows = await self._db.fetch_all(stmt)
        return [self._process_message_row(row) for row in rows]

    async def update_interface_id(
        self, internal_id: int, interface_message_id: str
    ) -> None:
        """
        Updates the interface message ID for a message.

        Args:
            internal_id: Internal database ID
            interface_message_id: New interface message ID
        """
        stmt = (
            update(message_history_table)
            .where(message_history_table.c.internal_id == internal_id)
            .values(interface_message_id=interface_message_id)
        )

        result = await self._db.execute(stmt)
        if result.rowcount == 0:
            self._logger.warning(
                f"No message found with internal_id {internal_id} to update interface ID"
            )

    async def update_attachments(
        self,
        internal_id: int,
        attachments: list[MessageAttachmentMetadata] | None,
    ) -> None:
        """
        Updates the stored attachments for a message.

        Args:
            internal_id: Internal database ID
            attachments: Attachment metadata to store
        """
        stmt = (
            update(message_history_table)
            .where(message_history_table.c.internal_id == internal_id)
            .values(attachments=attachments)
        )

        result = await self._db.execute(stmt)
        if result.rowcount == 0:  # type: ignore[attr-defined]  # SQLAlchemy runtime API.
            self._logger.warning(
                f"No message found with internal_id {internal_id} to update attachments"
            )

    async def update_error_traceback(
        self, internal_id: int, error_traceback: str
    ) -> None:
        """
        Updates the error traceback for a message.

        Args:
            internal_id: Internal database ID
            error_traceback: Error traceback to store
        """
        stmt = (
            update(message_history_table)
            .where(message_history_table.c.internal_id == internal_id)
            .values(error_traceback=error_traceback)
        )

        result = await self._db.execute(stmt)
        if result.rowcount == 0:
            self._logger.warning(
                f"No message found with internal_id {internal_id} to update error traceback"
            )

    async def get_conversation_messages_paginated(
        self,
        conversation_id: str,
        before: datetime | None = None,
        after: datetime | None = None,
        limit: int = 50,
        include_subconversations: bool = True,
        before_id: int | None = None,
    ) -> tuple[list[MessageHistoryRow], bool, bool]:
        """
        Get messages for a conversation with timestamp-based pagination.

        Args:
            conversation_id: The conversation identifier
            before_id: Get messages older than this message (for loading
                earlier by id, which a client holding the message knows exactly)
            before: Get messages before this timestamp (for loading earlier)
            after: Get messages after this timestamp (for loading newer)
            limit: Maximum number of messages to return
            include_subconversations: Include delegated subconversation rows

        Returns:
            Tuple of (messages, has_more_before, has_more_after)
        """
        subconversation_condition = (
            None
            if include_subconversations
            else message_history_table.c.subconversation_id.is_(None)
        )
        return await self._get_messages_paginated(
            conversation_id=conversation_id,
            subconversation_condition=subconversation_condition,
            before=before,
            after=after,
            limit=limit,
            before_id=before_id,
        )

    async def get_subconversation_messages_paginated(
        self,
        conversation_id: str,
        subconversation_id: str,
        before: datetime | None = None,
        after: datetime | None = None,
        limit: int = 50,
        before_id: int | None = None,
    ) -> tuple[list[MessageHistoryRow], bool, bool]:
        """Get paginated visible messages belonging to a single subconversation."""
        return await self._get_messages_paginated(
            conversation_id=conversation_id,
            subconversation_condition=(
                message_history_table.c.subconversation_id == subconversation_id
            ),
            before=before,
            after=after,
            limit=limit,
            before_id=before_id,
        )

    async def _get_messages_paginated(
        self,
        *,
        conversation_id: str,
        subconversation_condition: ColumnElement[bool] | None,
        before: datetime | None = None,
        after: datetime | None = None,
        limit: int = 50,
        before_id: int | None = None,
    ) -> tuple[list[MessageHistoryRow], bool, bool]:
        conditions = [
            message_history_table.c.conversation_id == conversation_id,
            _visible_message_condition(),
        ]
        if subconversation_condition is not None:
            conditions.append(subconversation_condition)

        # Add timestamp conditions
        if before_id is not None:
            # Page in the same (timestamp, internal_id) order as the latest page,
            # so a message whose timestamp is out of insertion order is neither
            # skipped nor repeated.
            anchor = await self._db.fetch_value(
                select(message_history_table.c.timestamp).where(
                    message_history_table.c.internal_id == before_id
                )
            )
            if anchor is None:
                conditions.append(message_history_table.c.internal_id < before_id)
            else:
                conditions.append(
                    or_(
                        message_history_table.c.timestamp < anchor,
                        and_(
                            message_history_table.c.timestamp == anchor,
                            message_history_table.c.internal_id < before_id,
                        ),
                    )
                )
            timestamp_order = message_history_table.c.timestamp.desc()
            internal_id_order = message_history_table.c.internal_id.desc()
        elif before:
            conditions.append(message_history_table.c.timestamp < before)
            timestamp_order = message_history_table.c.timestamp.desc()
            internal_id_order = message_history_table.c.internal_id.desc()
        elif after:
            conditions.append(message_history_table.c.timestamp > after)
            timestamp_order = message_history_table.c.timestamp.asc()
            internal_id_order = message_history_table.c.internal_id.asc()
        else:
            # Default: most recent messages
            timestamp_order = message_history_table.c.timestamp.desc()
            internal_id_order = message_history_table.c.internal_id.desc()

        # Fetch one extra message to determine if there are more
        stmt = (
            select(message_history_table)
            .where(*conditions)
            .order_by(timestamp_order, internal_id_order)
            .limit(limit + 1)
        )

        rows = await self._db.fetch_all(stmt)
        # Process rows to dicts with database fields preserved for API
        messages = [self._process_message_row_as_dict(row) for row in rows]

        # Check if we have more messages
        has_more = len(messages) > limit
        if has_more:
            messages = messages[:limit]

        # If we fetched in DESC order (before or default), reverse for chronological display
        if before_id is not None or before or not after:
            messages.reverse()

        # Determine has_more_before and has_more_after flags
        if before_id is not None or before:
            has_more_before = has_more
            # If we're loading "before", there are newer messages only if we found any messages
            has_more_after = len(messages) > 0
        elif after:
            # Check if there are actually messages before the 'after' timestamp
            before_conditions = [
                message_history_table.c.conversation_id == conversation_id,
                message_history_table.c.timestamp < after,
                _visible_message_condition(),
            ]
            if subconversation_condition is not None:
                before_conditions.append(subconversation_condition)
            check_before_stmt = (
                select(message_history_table.c.internal_id)
                .where(*before_conditions)
                .limit(1)
            )
            before_rows = await self._db.fetch_all(check_before_stmt)
            has_more_before = len(before_rows) > 0
            has_more_after = has_more
        else:
            # Default case: loading most recent
            has_more_before = has_more
            has_more_after = False

        return messages, has_more_before, has_more_after

    async def get_subconversation_message_count(
        self, conversation_id: str, subconversation_id: str
    ) -> int:
        """Get the total number of visible messages in a single subconversation."""
        stmt = select(
            func.count(message_history_table.c.internal_id).label("count")
        ).where(
            message_history_table.c.conversation_id == conversation_id,
            message_history_table.c.subconversation_id == subconversation_id,
            _visible_message_condition(),
        )
        row = await self._db.fetch_one(stmt)
        return row["count"] if row else 0

    async def get_conversation_message_count(
        self, conversation_id: str, include_subconversations: bool = True
    ) -> int:
        """
        Get the total number of messages in a conversation.

        Args:
            conversation_id: The conversation identifier
            include_subconversations: Include delegated subconversation rows

        Returns:
            Total number of messages in the conversation
        """
        conditions = [
            message_history_table.c.conversation_id == conversation_id,
            _visible_message_condition(),
        ]
        if not include_subconversations:
            conditions.append(message_history_table.c.subconversation_id.is_(None))

        stmt = select(
            func.count(message_history_table.c.internal_id).label("count")
        ).where(*conditions)

        row = await self._db.fetch_one(stmt)
        return row["count"] if row else 0

    async def get_latest_user_profile_id(
        self, conversation_id: str, include_subconversations: bool = False
    ) -> str | None:
        """Return the processing profile of the most recent user message.

        Clients adopt this when reopening a conversation so the follow-up turn is
        sent under the profile the conversation's (profile-partitioned) history was
        produced under. The most recent *user* row is used — not a delegated
        assistant row — so a thread that handed off to another profile (e.g.
        ``complex_tasks`` delegating to ``engineer``) still resumes as the profile
        the user was actually talking to. Computed independently of any message
        page limit, so adoption works even when the last user message is many
        rows back in a long, tool-heavy conversation.
        """
        conditions = [
            message_history_table.c.conversation_id == conversation_id,
            message_history_table.c.role == "user",
            message_history_table.c.processing_profile_id.is_not(None),
            _visible_message_condition(),
        ]
        if not include_subconversations:
            conditions.append(message_history_table.c.subconversation_id.is_(None))

        stmt = (
            select(message_history_table.c.processing_profile_id)
            .where(*conditions)
            .order_by(
                message_history_table.c.timestamp.desc(),
                message_history_table.c.internal_id.desc(),
            )
            .limit(1)
        )

        row = await self._db.fetch_one(stmt)
        return row["processing_profile_id"] if row else None

    async def get_messages_after(
        self,
        conversation_id: str,
        after: datetime,
        interface_type: str | None = None,
        limit: int = 100,
        subconversation_id: str | None = None,
    ) -> list[LLMMessage]:
        """
        Get messages created after a specific timestamp.

        Used for incremental sync in SSE and catch-up scenarios.

        Args:
            conversation_id: The conversation identifier
            after: Get messages created after this timestamp
            interface_type: Optional filter by interface type
            limit: Maximum number of messages to return (default 100)
            subconversation_id: Filter by subconversation. None means main conversation
                only; "*" includes all subconversations.

        Returns:
            List of typed LLMMessage objects in chronological order (oldest first)
        """
        conditions = [
            message_history_table.c.conversation_id == conversation_id,
            message_history_table.c.timestamp > after,
            _visible_message_condition(),
        ]

        if interface_type:
            conditions.append(message_history_table.c.interface_type == interface_type)
        subconversation_condition = _subconversation_filter(subconversation_id)
        if subconversation_condition is not None:
            conditions.append(subconversation_condition)

        stmt = (
            select(message_history_table)
            .where(*conditions)
            .order_by(
                message_history_table.c.timestamp.asc(),
                message_history_table.c.internal_id.asc(),
            )
            .limit(limit)
        )

        rows = await self._db.fetch_all(stmt)
        return [self._process_message_row(row) for row in rows]

    async def get_messages_after_as_dict(
        self,
        conversation_id: str,
        after: datetime,
        interface_type: str | None = None,
        limit: int = 100,
        subconversation_id: str | None = None,
    ) -> list[MessageHistoryRow]:
        """
        Get messages created after a specific timestamp as dicts with database fields.

        Used for SSE endpoints that need to send database metadata to the frontend.

        Args:
            conversation_id: The conversation identifier
            after: Get messages created after this timestamp
            interface_type: Optional filter by interface type
            limit: Maximum number of messages to return (default 100)
            subconversation_id: Filter by subconversation. None means main conversation
                only; "*" includes all subconversations.

        Returns:
            List of MessageHistoryRow in chronological order (oldest first)
        """
        conditions = [
            message_history_table.c.conversation_id == conversation_id,
            message_history_table.c.timestamp > after,
            _visible_message_condition(),
        ]

        if interface_type:
            conditions.append(message_history_table.c.interface_type == interface_type)
        subconversation_condition = _subconversation_filter(subconversation_id)
        if subconversation_condition is not None:
            conditions.append(subconversation_condition)

        stmt = (
            select(message_history_table)
            .where(*conditions)
            .order_by(
                message_history_table.c.timestamp.asc(),
                message_history_table.c.internal_id.asc(),
            )
            .limit(limit)
        )

        rows = await self._db.fetch_all(stmt)
        return [self._process_message_row_as_dict(row) for row in rows]

    def _process_message_row(self, row: Mapping[str, Any]) -> LLMMessage:
        """
        Process a message row from the database with proper type deserialization.

        Deserializes JSON fields and converts provider-specific metadata
        to proper typed objects for type safety. Returns a dict that can be
        used with database fields and converted to LLMMessage when needed.

        Args:
            row: Raw database row (Mapping from SQLAlchemy fetch_all/fetch_one)

        Returns:
            Dictionary with properly deserialized complex types
        """
        # ast-grep-ignore: no-dict-any - intermediate dict from raw SQLAlchemy row, progressively deserialized to typed LLMMessage
        msg: dict[str, Any] = dict(row)

        # Handle tool_calls deserialization: JSON columns return dicts/lists directly
        if isinstance(msg.get("tool_calls"), str):
            try:
                msg["tool_calls"] = json.loads(cast("str", msg["tool_calls"]))
            except json.JSONDecodeError:
                self._logger.warning(
                    f"Failed to parse tool_calls JSON for message {msg.get('internal_id')}"
                )
                msg["tool_calls"] = None

        # Deserialize provider_metadata within each tool call to typed objects
        if msg.get("tool_calls") and isinstance(msg["tool_calls"], list):
            tool_call_items = []
            for tc_dict in msg["tool_calls"]:
                if isinstance(tc_dict, ToolCallItem):
                    # Already a ToolCallItem, keep it as-is
                    tool_call_items.append(tc_dict)
                elif isinstance(tc_dict, dict):
                    item = self._tool_call_from_stored(
                        tc_dict, internal_id=msg.get("internal_id")
                    )
                    if item is not None:
                        tool_call_items.append(item)
                else:
                    self._logger.warning(
                        f"Unexpected tool_call type: {type(tc_dict)}, skipping"
                    )
            msg["tool_calls"] = tool_call_items

        # Handle reasoning_info deserialization
        if isinstance(msg.get("reasoning_info"), str):
            try:
                msg["reasoning_info"] = json.loads(cast("str", msg["reasoning_info"]))
            except json.JSONDecodeError:
                self._logger.warning(
                    f"Failed to parse reasoning_info JSON for message {msg.get('internal_id')}"
                )
                msg["reasoning_info"] = None

        # Handle attachments deserialization
        if isinstance(msg.get("attachments"), str):
            try:
                msg["attachments"] = json.loads(cast("str", msg["attachments"]))
            except json.JSONDecodeError:
                self._logger.warning(
                    f"Failed to parse attachments JSON for message {msg.get('internal_id')}"
                )
                msg["attachments"] = None

        # Handle provider_metadata deserialization at message level
        provider_metadata = msg.get("provider_metadata")
        if provider_metadata:
            if isinstance(provider_metadata, str):
                # String case: parse JSON first
                try:
                    provider_metadata = json.loads(provider_metadata)
                except json.JSONDecodeError:
                    self._logger.warning(
                        f"Failed to parse provider_metadata JSON for message {msg.get('internal_id')}"
                    )
                    provider_metadata = None

            # Convert Google provider metadata to typed object for in-app use
            if (
                isinstance(provider_metadata, dict)
                and provider_metadata.get("provider") == "google"
            ):
                provider_metadata = GeminiProviderMetadata.from_dict(provider_metadata)

            msg["provider_metadata"] = provider_metadata

        # Handle suggested_responses deserialization
        if isinstance(msg.get("suggested_responses"), str):
            try:
                msg["suggested_responses"] = json.loads(
                    cast("str", msg["suggested_responses"])
                )
            except json.JSONDecodeError:
                self._logger.warning(
                    f"Failed to parse suggested_responses JSON for message {msg.get('internal_id')}"
                )
                msg["suggested_responses"] = None

        msg["taint_metadata"] = _message_history_taint_metadata(
            msg, history_taint_epoch=self._db.history_taint_epoch
        )

        # Convert dict to typed LLMMessage
        return self._dict_to_typed_message(msg)

    def _tool_call_from_stored(
        self,
        tc_dict: Mapping[str, Any],
        *,
        internal_id: object = None,
    ) -> ToolCallItem | None:
        """Rebuild a stored tool call, or return ``None`` if it cannot be read.

        The writer serializes a ``ToolCallItem``, whose ``id``, ``type`` and
        ``function`` are all required, so a stored call missing any of them was
        written by an older shape of this code. Reading history is not the place
        to insist on the current shape: the row cannot be corrected from here,
        and raising would cost the reader the whole conversation -- in the chat
        API and the diagnostics export, both of which share this path -- over
        one archived call. It is skipped, and the row named, so the scope stays
        discoverable in the logs.

        Skipped, not repaired: a missing field has no defensible substitute.
        ``arguments`` is the one that tempts a default, and ``""`` is not a
        valid one -- it is not JSON, so it survives the read only to fail in
        the provider adapters, a turn later and a long way from the row that
        caused it.

        Shared by the two readers because the same strict reconstruction existed
        in both, which is how one of them raising went unnoticed until an
        extraction read every row.
        """
        provider_metadata = tc_dict.get("provider_metadata")
        if (
            isinstance(provider_metadata, dict)
            and provider_metadata.get("provider") == "google"
        ):
            provider_metadata = GeminiProviderMetadata.from_dict(provider_metadata)

        function = tc_dict.get("function")
        missing = [key for key in ("id", "type") if tc_dict.get(key) is None]
        if not isinstance(function, dict):
            missing.append("function")
        else:
            if function.get("name") is None:
                missing.append("function.name")
            if not isinstance(function.get("arguments"), str | dict):
                missing.append("function.arguments")
        if missing or not isinstance(function, dict):
            self._logger.warning(
                "Skipping malformed tool_call in message %s: missing %s",
                internal_id,
                ", ".join(missing),
            )
            return None

        return ToolCallItem(
            id=tc_dict["id"],
            type=tc_dict["type"],
            function=ToolCallFunction(
                name=function["name"],
                arguments=function["arguments"],
            ),
            provider_metadata=provider_metadata,
        )

    def _process_message_row_as_dict(self, row: Mapping[str, Any]) -> MessageHistoryRow:
        """
        Process a message row and return as dict with all database fields preserved.

        This method deserializes complex types (tool_calls, provider_metadata) while
        keeping all database fields (internal_id, timestamp, user_id, etc.).
        Use this for API endpoints that need complete message data.

        Args:
            row: Raw database row (Mapping from SQLAlchemy fetch_all/fetch_one)

        Returns:
            Dictionary with deserialized complex types and all database fields
        """
        # ast-grep-ignore: no-dict-any - intermediate dict from raw SQLAlchemy row before casting to MessageHistoryRow
        msg: dict[str, Any] = dict(row)

        # Handle tool_calls deserialization: JSON columns return dicts/lists directly
        if isinstance(msg.get("tool_calls"), str):
            try:
                msg["tool_calls"] = json.loads(cast("str", msg["tool_calls"]))
            except json.JSONDecodeError:
                self._logger.warning(
                    f"Failed to parse tool_calls JSON for message {msg.get('internal_id')}"
                )
                msg["tool_calls"] = None

        # Deserialize provider_metadata within each tool call to typed objects
        if msg.get("tool_calls") and isinstance(msg["tool_calls"], list):
            tool_call_items = []
            for tc_dict in msg["tool_calls"]:
                if isinstance(tc_dict, ToolCallItem):
                    # Already a ToolCallItem, keep it as-is
                    tool_call_items.append(tc_dict)
                elif isinstance(tc_dict, dict):
                    item = self._tool_call_from_stored(
                        tc_dict, internal_id=msg.get("internal_id")
                    )
                    if item is not None:
                        tool_call_items.append(item)
                else:
                    self._logger.warning(
                        f"Unexpected tool_call type: {type(tc_dict)}, skipping"
                    )
            msg["tool_calls"] = tool_call_items

        # Handle reasoning_info deserialization
        if isinstance(msg.get("reasoning_info"), str):
            try:
                msg["reasoning_info"] = json.loads(cast("str", msg["reasoning_info"]))
            except json.JSONDecodeError:
                self._logger.warning(
                    f"Failed to parse reasoning_info JSON for message {msg.get('internal_id')}"
                )
                msg["reasoning_info"] = None

        # Handle attachments deserialization
        if isinstance(msg.get("attachments"), str):
            try:
                msg["attachments"] = json.loads(cast("str", msg["attachments"]))
            except json.JSONDecodeError:
                self._logger.warning(
                    f"Failed to parse attachments JSON for message {msg.get('internal_id')}"
                )
                msg["attachments"] = None

        # Handle provider_metadata deserialization at message level
        provider_metadata = msg.get("provider_metadata")
        if provider_metadata:
            if isinstance(provider_metadata, str):
                # String case: parse JSON first
                try:
                    provider_metadata = json.loads(provider_metadata)
                except json.JSONDecodeError:
                    self._logger.warning(
                        f"Failed to parse provider_metadata JSON for message {msg.get('internal_id')}"
                    )
                    provider_metadata = None

            # Keep message-level provider_metadata as dict for now
            # (it has a different structure than tool-call-level provider_metadata)
            msg["provider_metadata"] = provider_metadata

        # Handle suggested_responses deserialization
        if isinstance(msg.get("suggested_responses"), str):
            try:
                msg["suggested_responses"] = json.loads(
                    cast("str", msg["suggested_responses"])
                )
            except json.JSONDecodeError:
                self._logger.warning(
                    f"Failed to parse suggested_responses JSON for message {msg.get('internal_id')}"
                )
                msg["suggested_responses"] = None

        msg["taint_metadata"] = _message_history_taint_metadata(
            msg, history_taint_epoch=self._db.history_taint_epoch
        )

        return cast("MessageHistoryRow", msg)

    # ast-grep-ignore: no-dict-any - intermediate dict from raw SQLAlchemy row, typed fields accessed by key
    def _dict_to_typed_message(self, msg: dict[str, Any]) -> LLMMessage:
        """
        Convert a processed message dict to a proper typed LLMMessage object.

        The dict should have been processed by _process_message_row to ensure
        proper deserialization of complex types (tool_calls as ToolCallItem objects,
        provider_metadata as typed objects, etc.).

        Args:
            msg: Dictionary with deserialized message data

        Returns:
            Appropriate typed LLMMessage (UserMessage, AssistantMessage, ToolMessage,
            SystemMessage, or ErrorMessage)

        Raises:
            ValueError: If role is unknown
        """
        role = msg.get("role")

        if role == "user":
            text_content_str = msg.get("content") or ""
            attachments = msg.get("attachments")

            # Replay every attachment the message carried. The MIME type decides
            # how, not the stored label: bytes a provider can read are inlined
            # from their URL, and anything else is named instead, because an
            # inline part of a type the adapter cannot read costs the turn
            # rather than the file. Keying on the label instead dropped whatever
            # a client had labelled generically, so a later turn answered as
            # though the file had never been sent.
            if attachments and isinstance(attachments, list):
                replayable = [att for att in attachments if att.get("content_url")]

                if replayable:
                    content_parts: list[ContentPart] = []
                    if text_content_str:
                        content_parts.append(
                            TextContentPart(type="text", text=text_content_str)
                        )
                    for att in replayable:
                        if can_inline_attachment_bytes(_attachment_mime_type(att)):
                            content_parts.append(
                                ImageUrlContentPart(
                                    type="image_url",
                                    image_url={"url": att["content_url"]},
                                    attachment_id=att.get("attachment_id"),
                                )
                            )
                        else:
                            content_parts.append(
                                TextContentPart(
                                    type="text", text=_describe_attachment(att)
                                )
                            )

                    return UserMessage(
                        content=content_parts,
                        taint_metadata=msg.get("taint_metadata"),
                        sent_at=_aware_timestamp(msg.get("timestamp")),
                    )

            # No multimodal attachments - return simple text content
            return UserMessage(
                content=text_content_str,
                taint_metadata=msg.get("taint_metadata"),
                sent_at=_aware_timestamp(msg.get("timestamp")),
            )
        elif role == "assistant":
            return AssistantMessage(
                content=msg.get("content"),
                tool_calls=msg.get("tool_calls"),
                provider_metadata=msg.get("provider_metadata"),
                taint_metadata=msg.get("taint_metadata"),
                ended_quietly=bool(msg.get("is_internal")),
                suggested_responses=msg.get("suggested_responses"),
                user_question_id=msg.get("user_question_id"),
            )
        elif role == "tool":
            return ToolMessage(
                tool_call_id=msg.get("tool_call_id") or "",
                content=msg.get("content") or "",
                name=msg.get("tool_name") or "",
                error_traceback=msg.get("error_traceback"),
                taint_metadata=msg.get("taint_metadata"),
                activated_tools=_stored_activated_tools(msg.get("activated_tools")),
            )
        elif role == "system":
            content = msg.get("content") or ""
            if is_delegation_wake_trigger(content):
                content = delegation_wake_record_content(content)
            return SystemMessage(
                content=content,
            )
        elif role == "error":
            return ErrorMessage(
                content=msg.get("content") or "",
                error_traceback=msg.get("error_traceback"),
            )
        else:
            raise ValueError(f"Unknown message role: {role}")

    async def get_all_grouped(
        self,
        interface_type: str | None = None,
        conversation_id: str | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        include_subconversations: bool = True,
        include_internal: bool = False,
    ) -> dict[tuple[str, str], list[MessageHistoryRow]]:
        """
        Retrieves all message history, grouped by (interface_type, conversation_id) and ordered by timestamp.

        Args:
            interface_type: Filter by interface type
            conversation_id: Filter by conversation ID
            date_from: Filter messages after this date (inclusive)
            date_to: Filter messages before this date (inclusive)
            include_subconversations: Include delegated subconversation rows
            include_internal: Include rows hidden from user-facing history

        Returns:
            Dictionary mapping (interface_type, conversation_id) tuples to lists of messages
        """
        # Build query conditions
        conditions = []
        if not include_internal:
            conditions.append(_visible_message_condition())
        if interface_type:
            conditions.append(message_history_table.c.interface_type == interface_type)
        if conversation_id:
            conditions.append(
                message_history_table.c.conversation_id == conversation_id
            )
        if date_from:
            conditions.append(message_history_table.c.timestamp >= date_from)
        if date_to:
            conditions.append(message_history_table.c.timestamp <= date_to)
        if not include_subconversations:
            conditions.append(message_history_table.c.subconversation_id.is_(None))

        stmt = select(message_history_table)
        if conditions:
            stmt = stmt.where(*conditions)

        stmt = stmt.order_by(
            message_history_table.c.interface_type,
            message_history_table.c.conversation_id,
            message_history_table.c.timestamp,
            message_history_table.c.internal_id,  # For stable chronological order
        )

        rows = await self._db.fetch_all(stmt)

        grouped_history: dict[tuple[str, str], list[MessageHistoryRow]] = {}

        for row in rows:
            msg = self._process_message_row_as_dict(row)
            key = (row["interface_type"], row["conversation_id"])

            if key not in grouped_history:
                grouped_history[key] = []
            grouped_history[key].append(msg)

        return grouped_history

    @staticmethod
    def _sole_owner_condition(
        owner_user_ids: set[str] | None,
    ) -> ColumnElement[bool] | None:
        """Build a WHERE condition restricting to conversations owned solely by
        ``owner_user_ids``.

        Returns ``None`` when no ownership filter is requested. Otherwise returns a
        correlated ``NOT EXISTS`` that excludes any conversation which has a user
        message carrying a non-null ``user_id`` outside the set. Conversations with
        no owning user message (brand-new / empty) are kept, matching the
        endpoint's "empty owner set counts as owned" semantics. Filtering happens
        in the query itself so both the page contents and the count agree.
        """
        if owner_user_ids is None:
            return None
        foreign = message_history_table.alias("foreign_owner")
        disqualifying_owner = (
            select(foreign.c.internal_id)
            .where(
                foreign.c.conversation_id == message_history_table.c.conversation_id,
                foreign.c.role == "user",
                foreign.c.user_id.is_not(None),
                foreign.c.user_id.notin_(owner_user_ids),
            )
            .exists()
        )
        return ~disqualifying_owner

    async def owned_conversation_ids(
        self, conversation_ids: Collection[str], owner_user_ids: set[str]
    ) -> set[str]:
        """Which of ``conversation_ids`` are solely owned by ``owner_user_ids``.

        The same predicate as the conversation list, so a conversation is
        offered to exactly the callers who could list it. A conversation with
        no rows at all is not returned.
        """
        if not conversation_ids:
            return set()
        conditions: list[ColumnElement[bool]] = [
            message_history_table.c.conversation_id.in_(list(conversation_ids))
        ]
        ownership = self._sole_owner_condition(owner_user_ids)
        if ownership is not None:
            conditions.append(ownership)
        rows = await self._db.fetch_all(
            select(message_history_table.c.conversation_id)
            .where(*conditions)
            .distinct()
        )
        return {row["conversation_id"] for row in rows}

    async def visible_rows_for_turns(
        self, conversation_ids: Collection[str], turn_ids: Collection[str]
    ) -> list[MessageHistoryRow]:
        """Visible rows of ``turn_ids`` in ``conversation_ids``, oldest first."""
        if not conversation_ids or not turn_ids:
            return []
        rows = await self._db.fetch_all(
            select(message_history_table)
            .where(
                message_history_table.c.conversation_id.in_(list(conversation_ids)),
                message_history_table.c.turn_id.in_(list(turn_ids)),
                message_history_table.c.subconversation_id.is_(None),
                _visible_message_condition(),
            )
            .order_by(message_history_table.c.internal_id)
        )
        return [self._process_message_row_as_dict(row) for row in rows]

    async def rows_changed_between(
        self,
        conversation_ids: Collection[str],
        *,
        after_cursor: int,
        through_cursor: int,
        limit: int,
    ) -> list[MessageHistoryRow]:
        """Rows of ``conversation_ids`` written in a cursor range, oldest first.

        Hidden rows are included, because a row that stopped being visible must
        reach the client as a removal; the caller sorts them out with
        ``is_internal``. Each row carries its ``sync_cursor``. Delegated
        subconversation rows are left out, as the messages endpoint leaves them
        out.
        """
        if not conversation_ids:
            return []
        rows = await self._db.fetch_all(
            select(message_history_table)
            .where(
                message_history_table.c.conversation_id.in_(list(conversation_ids)),
                message_history_table.c.subconversation_id.is_(None),
                message_history_table.c.sync_cursor > after_cursor,
                message_history_table.c.sync_cursor <= through_cursor,
            )
            .order_by(
                message_history_table.c.sync_cursor,
                message_history_table.c.internal_id,
            )
            .limit(limit)
        )
        return [self._process_message_row_as_dict(row) for row in rows]

    async def list_distinct_user_message_owner_ids(self) -> set[str]:
        """Return every distinct non-null ``user_id`` stored on a user message.

        The ownership filter compares stored ids against a literal set, but
        historical rows may carry un-normalized forms (mixed case, padded
        ``Name <email>``) that only ``canonicalize_owner_id`` can attribute.
        Enumerating the stored ids lets the caller canonicalize each one in
        Python and pass an exact concrete set into the query, keeping the
        DB-level filter faithful to the canonicalizer without expressing it in
        SQL. The result set is small in practice (one entry per distinct human
        or interface identity that has ever sent a message).
        """
        stmt = (
            select(message_history_table.c.user_id)
            .distinct()
            .where(
                message_history_table.c.role == "user",
                message_history_table.c.user_id.is_not(None),
            )
        )
        rows = await self._db.fetch_all(stmt)
        return {str(row["user_id"]) for row in rows}

    @staticmethod
    def _conversation_search_terms(search_query: str | None) -> list[str]:
        """Split a conversation-list search into the terms every result must contain.

        Splits on whitespace only, leaving the rest of the tokenizing to the
        database, and trims punctuation from each term's ends ("(3.25)", "renew,")
        so it can also be found literally for the excerpt.
        """
        terms = (
            re.sub(r"^\W+|\W+$", "", chunk)
            for chunk in (search_query or "").lower().split()
        )
        return list(dict.fromkeys(term for term in terms if term))

    def _content_matches_search_term(self, word: str) -> ColumnElement[bool]:
        """Whether a message's content has a word starting with ``word``.

        PostgreSQL matches words by prefix through the GIN index on
        ``MESSAGE_CONTENT_TSVECTOR``; SQLite falls back to a substring match.
        """
        if self._db.dialect_name == "postgresql":
            return MESSAGE_CONTENT_TSVECTOR.bool_op("@@")(_prefix_tsquery(word))
        return message_history_table.c.content.icontains(word, autoescape=True)

    async def get_conversation_summaries(
        self,
        interface_type: str | None = None,
        limit: int = 20,
        offset: int = 0,
        conversation_id: str | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        include_subconversations: bool = True,
        owner_user_ids: set[str] | None = None,
        search_query: str | None = None,
        ordinary_only: bool = False,
        conversation_ids: Collection[str] | None = None,
        include_count: bool = True,
    ) -> tuple[list[ConversationSummaryRow], int | None]:
        """
        Get conversation summaries with pagination, optimized for performance.

        Args:
            search_query: When provided, restrict results to conversations in which
                every whitespace-separated word appears (case-insensitively) in
                some visible user or assistant message -- not necessarily the
                same one. Each returned summary then carries a ``match_excerpt``
                from the most recent message containing the longest word.
            interface_type: Filter by interface type (None for all interfaces)
            limit: Maximum number of conversations to return
            offset: Number of conversations to skip for pagination
            conversation_id: Filter by specific conversation ID
            conversation_ids: Restrict to these conversations
            date_from: Filter conversations with messages after this date
            date_to: Filter conversations with messages before this date
            include_subconversations: Include delegated subconversation rows
            ordinary_only: Leave out Homes and their threads, which a client
                lists separately, so the page and the count cover only ordinary
                conversations.
            owner_user_ids: When provided, restrict results to conversations owned
                solely by these stored ``user_id``s. A conversation qualifies when
                it has no user message carrying a ``user_id`` (brand-new/empty) or
                every distinct such id is in this set. Both the page and the count
                are filtered, so ``count`` matches what the caller can page
                through. The caller passes the equivalence set of stored ids that
                canonicalize to its own identity (see
                ``UserIdentityResolver.owner_ids_canonicalizing_to``).
            include_count: When False, the total is not computed and ``None``
                is returned in its place. Counting every match costs more than
                the page itself for a common search term, so a client that
                pages until a short page skips it.

        Returns:
            Tuple of (summaries list, total count or ``None``)
        """
        ownership_condition = self._sole_owner_condition(owner_user_ids)

        # Build base conditions
        # A thread's marker is not what a conversation last said.
        base_conditions: list[ColumnElement[bool]] = [
            message_history_table.c.started_thread_conversation_id.is_(None)
        ]
        base_conditions.append(_visible_message_condition())
        base_conditions.append(message_history_table.c.role.in_(["user", "assistant"]))
        base_conditions.append(message_history_table.c.content.isnot(None))
        if ownership_condition is not None:
            base_conditions.append(ownership_condition)

        if interface_type:
            base_conditions.append(
                message_history_table.c.interface_type == interface_type
            )

        if conversation_id:
            base_conditions.append(
                message_history_table.c.conversation_id == conversation_id
            )

        if conversation_ids is not None:
            base_conditions.append(
                message_history_table.c.conversation_id.in_(list(conversation_ids))
            )

        if date_from:
            base_conditions.append(message_history_table.c.timestamp >= date_from)

        if date_to:
            base_conditions.append(message_history_table.c.timestamp <= date_to)

        if not include_subconversations:
            base_conditions.append(message_history_table.c.subconversation_id.is_(None))

        if ordinary_only:
            base_conditions.extend((
                message_history_table.c.conversation_id.not_in(
                    select(conversation_homes_table.c.conversation_id)
                ),
                message_history_table.c.conversation_id.not_in(
                    select(conversation_threads_table.c.conversation_id)
                ),
            ))

        search_terms = self._conversation_search_terms(search_query)
        # Rows a search term may match: the visible chat transcript, not tool
        # payloads, which would match nearly every conversation that used a tool.
        searchable_conditions = [
            _visible_message_condition(),
            message_history_table.c.role.in_(["user", "assistant"]),
            message_history_table.c.content.isnot(None),
        ]
        if not include_subconversations:
            searchable_conditions.append(
                message_history_table.c.subconversation_id.is_(None)
            )
        # A term may match anywhere in the conversation, so each is its own
        # conversation-level predicate rather than a filter on the rows
        # aggregated below: the latest-message preview and message count must
        # stay those of the whole conversation.
        for term in search_terms:
            base_conditions.append(
                message_history_table.c.conversation_id.in_(
                    select(message_history_table.c.conversation_id).where(
                        *searchable_conditions,
                        self._content_matches_search_term(term),
                    )
                )
            )

        # Select the requested page of *conversations* before computing anything
        # per-conversation. Ordering by each conversation's latest timestamp is
        # the same order as ordering by the latest message's timestamp, so this
        # picks exactly the page the final select returns -- but it lets the
        # latest-message and message-count lookups below run against `limit`
        # conversations instead of every conversation the caller owns. Doing
        # those aggregations first and paginating afterwards made the cost grow
        # with total history rather than page size, and stacking the resulting
        # group-by joins collapsed the planner's row estimates to 1 (against
        # thousands actual), which on PostgreSQL flipped the whole statement
        # into a nested-loop plan orders of magnitude slower than the hash-join
        # one.
        #
        # A CTE rather than a subquery: it is referenced twice below, and
        # inlining would evaluate this pagination scan once per reference.
        max_timestamp = func.max(message_history_table.c.timestamp).label(
            "max_timestamp"
        )
        page_cte = (
            select(
                message_history_table.c.conversation_id,
                max_timestamp,
            )
            .where(*base_conditions)
            .group_by(message_history_table.c.conversation_id)
            # conversation_id breaks ties on identical latest timestamps. Without
            # it the order within a tie is whatever the plan happens to produce,
            # which lets a client paging through the list see one conversation
            # twice and miss another.
            .order_by(
                max_timestamp.desc(),
                message_history_table.c.conversation_id.desc(),
            )
            .limit(limit)
            .offset(offset)
            .cte("conversation_page")
        )

        # Get the max internal_id for messages with the latest timestamp, to
        # break ties when several messages share that conversation's latest
        # timestamp.
        latest_id_subq = (
            select(
                message_history_table.c.conversation_id,
                func.max(message_history_table.c.internal_id).label("max_id"),
            )
            .join(
                page_cte,
                (message_history_table.c.conversation_id == page_cte.c.conversation_id)
                & (message_history_table.c.timestamp == page_cte.c.max_timestamp),
            )
            .where(*base_conditions)
            .group_by(message_history_table.c.conversation_id)
            .subquery()
        )

        # Get message counts per conversation (without content filter)
        count_conditions = []
        count_conditions.append(_visible_message_condition())
        count_conditions.append(message_history_table.c.role.in_(["user", "assistant"]))
        # No ownership condition here: this count is joined to the page, and
        # ownership is a property of the conversation, not of the row. Every
        # conversation on the page already satisfied it, so re-checking it would
        # re-run the correlated NOT EXISTS per counted row for no change in
        # result.

        if interface_type:
            count_conditions.append(
                message_history_table.c.interface_type == interface_type
            )

        if conversation_id:
            count_conditions.append(
                message_history_table.c.conversation_id == conversation_id
            )

        if date_from:
            count_conditions.append(message_history_table.c.timestamp >= date_from)

        if date_to:
            count_conditions.append(message_history_table.c.timestamp <= date_to)

        if not include_subconversations:
            count_conditions.append(
                message_history_table.c.subconversation_id.is_(None)
            )

        msg_count_subq = (
            select(
                message_history_table.c.conversation_id,
                func.count(message_history_table.c.internal_id).label("msg_count"),
            )
            .join(
                page_cte,
                message_history_table.c.conversation_id == page_cte.c.conversation_id,
            )
            .where(*count_conditions)
            .group_by(message_history_table.c.conversation_id)
            .subquery()
        )

        # Main query to get conversation summaries with the latest message
        # content. No LIMIT/OFFSET: ``page_cte`` already applied them, and both
        # joins below are restricted to that page.
        summaries_query = (
            select(
                message_history_table.c.conversation_id,
                message_history_table.c.content,
                message_history_table.c.timestamp,
                message_history_table.c.interface_type,  # Include interface_type in results
                msg_count_subq.c.msg_count.label("message_count"),
                conversation_summaries_table.c.summary,
            )
            .join(
                latest_id_subq,
                message_history_table.c.internal_id == latest_id_subq.c.max_id,
            )
            .join(
                msg_count_subq,
                message_history_table.c.conversation_id
                == msg_count_subq.c.conversation_id,
            )
            .outerjoin(
                conversation_summaries_table,
                message_history_table.c.conversation_id
                == conversation_summaries_table.c.conversation_id,
            )
            .where(
                message_history_table.c.content.isnot(None),
            )
            # Same key as ``page_cte``: the selected row is its conversation's
            # latest, so its timestamp is that conversation's max_timestamp.
            .order_by(
                message_history_table.c.timestamp.desc(),
                message_history_table.c.conversation_id.desc(),
            )
        )

        summaries_rows = await self._db.fetch_all(summaries_query)
        total_count = (
            await self._count_conversations(
                base_conditions,
                limit=limit,
                offset=offset,
                page_size=len(summaries_rows),
            )
            if include_count
            else None
        )

        excerpts: dict[str, str] = {}
        if search_terms and summaries_rows:
            excerpts = await self._search_match_excerpts(
                conversation_ids=[row["conversation_id"] for row in summaries_rows],
                term=max(search_terms, key=len),
                searchable_conditions=searchable_conditions,
            )

        # Process results
        summaries: list[ConversationSummaryRow] = []
        for row in summaries_rows:
            summaries.append(
                ConversationSummaryRow(
                    conversation_id=row["conversation_id"],
                    last_message=row["content"][:100] if row["content"] else "",
                    summary=row["summary"],
                    last_timestamp=row["timestamp"],
                    message_count=row["message_count"],
                    interface_type=row["interface_type"],
                    match_excerpt=excerpts.get(row["conversation_id"]),
                )
            )

        return summaries, total_count

    async def _count_conversations(
        self,
        base_conditions: list[ColumnElement[bool]],
        *,
        limit: int,
        offset: int,
        page_size: int,
    ) -> int:
        """How many conversations match ``base_conditions`` in all.

        A page shorter than ``limit`` is the last one, so the total follows
        from it without another scan -- unless it is empty past the first
        page, where the offset may overshoot the end.
        """
        if page_size < limit and (page_size > 0 or offset == 0):
            return offset + page_size
        count_subquery = (
            select(message_history_table.c.conversation_id)
            .where(*base_conditions)
            .distinct()
            .subquery()
        )
        count_row = await self._db.fetch_one(
            select(func.count().label("count")).select_from(count_subquery)
        )
        return count_row["count"] if count_row else 0

    async def _search_match_excerpts(
        self,
        *,
        conversation_ids: list[str],
        term: str,
        searchable_conditions: list[ColumnElement[bool]],
    ) -> dict[str, str]:
        """Snippet from each conversation's most recent message matching ``term``."""
        latest_match = (
            select(func.max(message_history_table.c.internal_id).label("internal_id"))
            .where(
                *searchable_conditions,
                message_history_table.c.conversation_id.in_(conversation_ids),
                self._content_matches_search_term(term),
            )
            .group_by(message_history_table.c.conversation_id)
            .subquery()
        )
        rows = await self._db.fetch_all(
            select(
                message_history_table.c.conversation_id,
                message_history_table.c.content,
            ).join(
                latest_match,
                message_history_table.c.internal_id == latest_match.c.internal_id,
            )
        )
        return {
            row["conversation_id"]: _excerpt_around(row["content"], term)
            for row in rows
        }
