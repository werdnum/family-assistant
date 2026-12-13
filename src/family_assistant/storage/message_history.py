"""
Handles storage and retrieval of message history.
"""

import json  # Added json import
import logging
from datetime import UTC, datetime, timedelta
from typing import Any, cast  # Added Tuple, cast

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Index,
    Integer,  # Import Integer
    Select,  # Used in cast() for type checking
    String,
    Table,
    Text,
    insert,
    literal_column,
    select,
    text,
    update,  # Add update import
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.sql import func as sql_func

from family_assistant.storage.base import metadata
from family_assistant.storage.database import (
    DatabaseExecutor,
    sanitize_text_for_postgres,
)
from family_assistant.storage.sync_tracking import sync_cursor_column
from family_assistant.storage.types import MessageHistoryRow

logger = logging.getLogger(__name__)

# Text-search config for conversation-list search, a constant rather than a bound
# parameter so queries can match the GIN index expression. 'simple' (lowercased
# words, no stemming or stopwords) is what makes prefix matching work while a word
# is still being typed: stemmed, "shopping" is indexed as "shop", which "shopp"
# never prefixes. SQLite has no full-text search and searches by substring
# instead, so the index is PostgreSQL-only.
MESSAGE_CONTENT_SEARCH_CONFIG = literal_column("'simple'::regconfig")

# Text-search config and index names for get_message_history keyword search.
# Constants (not bound parameters) so queries match the GIN index expressions
# identically and PostgreSQL can use them.
MESSAGE_HISTORY_FTS_SEARCH_CONFIG = literal_column("'english'::regconfig")
MESSAGE_HISTORY_CONTENT_ENGLISH_FTS_INDEX_NAME = (
    "ix_message_history_content_fts_english_gin"
)
MESSAGE_HISTORY_TOOL_CALLS_FTS_INDEX_NAME = (
    "ix_message_history_tool_calls_fts_english_gin"
)
MESSAGE_HISTORY_TOOL_CALLS_TSVECTOR_FILTER = literal_column(
    '\'["string", "numeric"]\'::jsonb'
)

MESSAGE_HISTORY_SOURCE_TYPE = "message_history"
"""The ``documents.source_type`` of a message-history turn's search index record."""

# Define the message history table
message_history_table = Table(
    "message_history",
    metadata,
    Column(
        "internal_id", Integer, primary_key=True, autoincrement=True
    ),  # Changed to Integer for SQLite compatibility
    Column(
        "interface_type", String(50), nullable=False, index=True
    ),  # e.g., 'telegram', 'web', 'email'
    Column(
        "conversation_id", String(255), nullable=False, index=True
    ),  # e.g., Telegram chat ID string, web session UUID
    Column(
        "interface_message_id", String(255), nullable=True, index=True
    ),  # e.g., Telegram message ID string
    Column(
        "turn_id", String(36), nullable=True, index=True
    ),  # UUID linking messages within a turn
    Column(
        "thread_root_id", BigInteger, nullable=True, index=True
    ),  # internal_id of the first message in the conversation thread
    Column("timestamp", DateTime(timezone=True), nullable=False, index=True),
    Column(
        "role", String, nullable=False
    ),  # 'user', 'assistant', 'system', 'tool', 'error'
    Column(
        "content", Text, nullable=True
    ),  # Allow null content for tool/error messages potentially
    Column("tool_calls", JSON().with_variant(JSONB, "postgresql"), nullable=True),
    Column(
        "reasoning_info", JSON().with_variant(JSONB, "postgresql"), nullable=True
    ),  # For assistant messages, LLM reasoning/usage
    Column(
        "tool_call_id", String, nullable=True, index=True
    ),  # For tool role messages, linking to assistant request
    Column(
        "error_traceback", Text, nullable=True
    ),  # For error messages or messages causing errors
    Column(
        "processing_profile_id", String(255), nullable=True, index=True
    ),  # ID of the processing profile used
    Column(
        "subconversation_id", String(36), nullable=True, index=True
    ),  # UUID for delegated subconversations, NULL for main conversation
    Column("user_id", String(255), nullable=True, index=True),
    Column(
        "attachments", JSON().with_variant(JSONB, "postgresql"), nullable=True
    ),  # Attachment metadata for files associated with this message
    Column(
        "tool_name", String(255), nullable=True, index=True
    ),  # Function/tool name for tool messages (OpenAI API compatibility)
    Column(
        "provider_metadata", JSON().with_variant(JSONB, "postgresql"), nullable=True
    ),  # Provider-specific metadata for round-trip (e.g., thought signatures)
    Column(
        "activated_tools", JSON().with_variant(JSONB, "postgresql"), nullable=True
    ),  # On-demand tools a tool result activated for the rest of the conversation
    Column(
        "taint_metadata_json", JSON().with_variant(JSONB, "postgresql"), nullable=True
    ),
    Column("taint_metadata_version", String(64), nullable=True),
    Column(
        "is_internal", Boolean, nullable=False, default=False, server_default="false"
    ),
    # On a Home row that echoes a finished thread's final message: the thread
    # it was copied from, so clients render it attributed to that thread.
    Column("echoed_from_conversation_id", String(255), nullable=True),
    # On a Home row marking where a turn the user moved went: the thread it
    # was moved into. The turn itself is no longer in Home.
    Column("moved_to_conversation_id", String(255), nullable=True),
    # On a Home row marking a thread the user started: that thread, so clients
    # draw its card where it was started.
    Column("started_thread_conversation_id", String(255), nullable=True),
    # On a row telling the user script review refused to run an automation:
    # the artifacts to review (``ReviewRejectionNotice``), drawn as a card.
    Column("review_rejection", JSON().with_variant(JSONB, "postgresql"), nullable=True),
    # Identifies the refused content, so an unchanged automation refused on
    # every firing posts one card rather than one per firing.
    Column("review_rejection_key", String(64), nullable=True),
    # Suggested quick-reply chips attached to an assistant message via suggest_responses.
    Column(
        "suggested_responses",
        JSON().with_variant(JSONB, "postgresql"),
        nullable=True,
    ),
    # Durable user_questions.id for a terminal assistant row generated by ask_user_question.
    Column("user_question_id", String(64), nullable=True),
    # Backs the sole-owner predicate behind the conversation list, which asks
    # "does this conversation carry a user message owned by anyone other than
    # the caller?" as a correlated NOT EXISTS. Without it PostgreSQL answers
    # from ix_message_history_user_id and discards every non-user row it reads.
    # Partial on the rows the predicate can match, which keeps it a fraction of
    # the size of the equivalent full index on a table this write-heavy.
    Index(
        "ix_message_history_conversation_owner",
        "conversation_id",
        "user_id",
        sqlite_where=text("role = 'user' AND user_id IS NOT NULL"),
        postgresql_where=text("role = 'user' AND user_id IS NOT NULL"),
    ),
    # Backs conversation-list search; see MESSAGE_CONTENT_TSVECTOR below.
    Index(
        "ix_message_history_content_fts_gin",
        sql_func.to_tsvector(MESSAGE_CONTENT_SEARCH_CONFIG, literal_column("content")),
        postgresql_using="gin",
    ).ddl_if(dialect="postgresql"),
    # Backs get_message_history keyword search with English stemming; see
    # MESSAGE_CONTENT_ENGLISH_TSVECTOR below.
    Index(
        MESSAGE_HISTORY_CONTENT_ENGLISH_FTS_INDEX_NAME,
        sql_func.to_tsvector(
            MESSAGE_HISTORY_FTS_SEARCH_CONFIG, literal_column("content")
        ),
        postgresql_using="gin",
    ).ddl_if(dialect="postgresql"),
    # Backs get_message_history keyword search over assistant tool_calls JSONB
    # strings and numbers; see MESSAGE_TOOL_CALLS_ENGLISH_TSVECTOR below.
    # Partial because only assistant rows that invoke tools populate tool_calls.
    Index(
        MESSAGE_HISTORY_TOOL_CALLS_FTS_INDEX_NAME,
        sql_func.jsonb_to_tsvector(
            MESSAGE_HISTORY_FTS_SEARCH_CONFIG,
            literal_column("tool_calls"),
            MESSAGE_HISTORY_TOOL_CALLS_TSVECTOR_FILTER,
        ),
        postgresql_using="gin",
        postgresql_where=text("tool_calls IS NOT NULL"),
    ).ddl_if(dialect="postgresql"),
    sync_cursor_column(),
)

# The conversation-list search predicate uses this expression, and it must match
# the GIN index above exactly, or PostgreSQL cannot use the index.
MESSAGE_CONTENT_TSVECTOR = sql_func.to_tsvector(
    MESSAGE_CONTENT_SEARCH_CONFIG, message_history_table.c.content
)

# The get_message_history keyword search predicates use these expressions, and
# they must match the English GIN indexes above exactly, or PostgreSQL cannot
# use the indexes.
MESSAGE_CONTENT_ENGLISH_TSVECTOR = sql_func.to_tsvector(
    MESSAGE_HISTORY_FTS_SEARCH_CONFIG, message_history_table.c.content
)
MESSAGE_TOOL_CALLS_ENGLISH_TSVECTOR = sql_func.jsonb_to_tsvector(
    MESSAGE_HISTORY_FTS_SEARCH_CONFIG,
    message_history_table.c.tool_calls,
    MESSAGE_HISTORY_TOOL_CALLS_TSVECTOR_FILTER,
)


async def add_message_to_history(
    db_context: DatabaseExecutor,  # Added context
    # --- New/Renamed Parameters ---
    interface_type: str,
    conversation_id: str,
    interface_message_id: str | None,  # Can be None for agent-generated messages
    turn_id: str | None,
    thread_root_id: int | None,  # Added thread_root_id
    timestamp: datetime,
    role: str,  # 'user', 'assistant', 'system', 'tool', 'error'
    content: str | None,  # Content can be optional now
    # --- Renamed/Added Fields ---
    # ast-grep-ignore: no-dict-any - Serialized JSON for database storage, not deserialized typed objects
    tool_calls: list[dict[str, Any]] | None = None,
    # ast-grep-ignore: no-dict-any - Serialized JSON for database storage, not deserialized typed objects
    reasoning_info: dict[str, Any] | None = None,
    # Note: `tool_call_id` is now a separate parameter below for 'tool' role messages
    error_traceback: str | None = None,  # Added
    tool_call_id: (
        str | None
    ) = None,  # Added: ID linking tool response to assistant request
    processing_profile_id: str | None = None,  # Added: Profile ID
    subconversation_id: str | None = None,  # Added: Subconversation ID for delegation
    # ast-grep-ignore: no-dict-any - Serialized JSON for database storage, not deserialized typed objects
    attachments: list[dict[str, Any]] | None = None,
    # ast-grep-ignore: no-dict-any - Runtime taint metadata is persisted as compact JSON
    taint_metadata_json: dict[str, Any] | None = None,
    taint_metadata_version: str | None = None,
) -> int | None:
    """Adds a message to the history table, including optional fields."""
    # Returns the internal_id of the inserted message, or None on error

    # Sanitize text fields for PostgreSQL (removes null bytes, etc.)
    content = sanitize_text_for_postgres(content)
    error_traceback = sanitize_text_for_postgres(error_traceback)

    # Pre-serialization check for JSON fields
    json_fields_to_check = {
        "tool_calls": tool_calls,
        "reasoning_info": reasoning_info,
        "attachments": attachments,
        "taint_metadata_json": taint_metadata_json,
    }
    for field_name, field_value in json_fields_to_check.items():
        if field_value is not None:
            try:
                json.dumps(field_value)
            except TypeError as te:
                error_message = (
                    f"Data for field '{field_name}' in add_message_to_history is not JSON serializable. "
                    f"Value type: {type(field_value)}. Value snippet (first 200 chars): {str(field_value)[:200]}. "
                    f"Original error: {te}"
                )
                logger.exception(error_message)
                # Raise a new TypeError with detailed info, making it easier to catch upstream if needed,
                # or to provide a clearer error log.
                raise TypeError(error_message) from te

    try:
        stmt = (  # Start statement assignment
            insert(message_history_table)  # Call insert
            .values(  # Specify values to insert
                interface_type=interface_type,  # Added missing interface_type
                conversation_id=conversation_id,
                interface_message_id=interface_message_id,
                turn_id=turn_id,
                thread_root_id=thread_root_id,
                timestamp=timestamp,
                role=role,
                content=content,
                # Renamed tool_calls_info to tool_calls
                tool_calls=tool_calls,
                reasoning_info=reasoning_info,
                error_traceback=error_traceback,
                tool_call_id=tool_call_id,
                processing_profile_id=processing_profile_id,  # Store profile ID
                subconversation_id=subconversation_id,  # Store subconversation ID
                attachments=attachments,  # Store attachment metadata
                taint_metadata_json=taint_metadata_json,
                taint_metadata_version=taint_metadata_version,
            )  # Close .values()
            .returning(message_history_table.c.internal_id)  # Specify returning clause
        )  # Close statement assignment parenthesis
        # Use execute_with_retry as commit is handled by context manager
        result = await db_context.execute(stmt)
        internal_id = result.scalar_one_or_none()
        return internal_id
    except SQLAlchemyError as e:
        logger.exception(
            f"Database error in add_message_to_history for conv {interface_type}:{conversation_id}: {e}"
        )
        raise


async def update_message_interface_id(
    db_context: DatabaseExecutor, internal_id: int, interface_message_id: str
) -> bool:
    """Updates the interface_message_id for a message identified by its internal_id."""
    try:
        stmt = (
            update(message_history_table)
            .where(message_history_table.c.internal_id == internal_id)
            .values(interface_message_id=interface_message_id)
        )
        result = await db_context.execute(stmt)
        return result.rowcount > 0
    except SQLAlchemyError as e:
        logger.exception(
            f"Database error in update_message_interface_id(internal_id={internal_id}): {e}"
        )
        raise


async def update_message_error_traceback(
    db_context: DatabaseExecutor, internal_id: int, error_traceback: str
) -> bool:
    """
    Updates the error_traceback field for a specific message by its internal ID.

    Args:
        db_context: The database context.
        internal_id: The internal_id of the message to update.
        error_traceback: The error traceback string to store.

    Returns:
        True if the update was successful, False otherwise.
    """
    stmt = (
        update(message_history_table)
        .where(message_history_table.c.internal_id == internal_id)
        .values(error_traceback=error_traceback)
    )
    result = await db_context.execute(stmt)
    return result.rowcount > 0 if result else False


async def get_recent_history(
    db_context: DatabaseExecutor,  # Added context
    # --- New Parameters ---
    interface_type: str,
    conversation_id: str,
    limit: int,
    max_age: timedelta,
    processing_profile_id: str | None = None,
    subconversation_id: str | None = None,
) -> list[MessageHistoryRow]:
    """Retrieves recent messages for a conversation, including tool call info.
    If a message included by limit/max_age belongs to a turn, all other messages
    from that turn for the same conversation are also included, even if they
    would otherwise be outside the limit/max_age.
    """
    try:
        return await _get_recent_history(
            db_context,
            interface_type,
            conversation_id,
            limit,
            max_age,
            processing_profile_id,
            subconversation_id,
        )
    except SQLAlchemyError as e:
        logger.exception(
            f"Database error in get_recent_history({interface_type}, {conversation_id}): {e}"
        )
        raise


async def _get_recent_history(
    db_context: DatabaseExecutor,
    interface_type: str,
    conversation_id: str,
    limit: int,
    max_age: timedelta,
    processing_profile_id: str | None,
    subconversation_id: str | None,
) -> list[MessageHistoryRow]:
    cutoff_time = datetime.now(UTC) - max_age
    selected_columns = [
        message_history_table.c.internal_id,
        message_history_table.c.interface_type,
        message_history_table.c.conversation_id,
        message_history_table.c.interface_message_id,
        message_history_table.c.turn_id,
        message_history_table.c.thread_root_id,
        message_history_table.c.timestamp,
        message_history_table.c.role,
        message_history_table.c.content,
        message_history_table.c.tool_calls,
        message_history_table.c.reasoning_info,
        message_history_table.c.error_traceback,
        message_history_table.c.tool_call_id,
        message_history_table.c.processing_profile_id,
        message_history_table.c.taint_metadata_json,
        message_history_table.c.taint_metadata_version,
    ]
    stmt_candidates = (
        select(*selected_columns)
        .where(message_history_table.c.interface_type == interface_type)
        .where(message_history_table.c.conversation_id == conversation_id)
        .where(message_history_table.c.timestamp >= cutoff_time)
    )
    if processing_profile_id:
        stmt_candidates = stmt_candidates.where(
            message_history_table.c.processing_profile_id == processing_profile_id
        )
    if subconversation_id is None:
        stmt_candidates = stmt_candidates.where(
            message_history_table.c.subconversation_id.is_(None)
        )
    else:
        stmt_candidates = stmt_candidates.where(
            message_history_table.c.subconversation_id == subconversation_id
        )
    stmt_candidates = stmt_candidates.order_by(
        message_history_table.c.timestamp.desc(),
        message_history_table.c.internal_id.desc(),
    ).limit(limit)
    candidate_rows_result = await db_context.fetch_all(
        cast("Select[Any]", stmt_candidates)
    )
    all_messages_dict: dict[int, MessageHistoryRow] = {
        row_mapping["internal_id"]: cast("MessageHistoryRow", dict(row_mapping))
        for row_mapping in candidate_rows_result
    }
    turn_ids_to_expand = {
        msg["turn_id"] for msg in all_messages_dict.values() if msg.get("turn_id")
    }
    if turn_ids_to_expand:
        logger.debug(f"Expanding history for turn_ids: {turn_ids_to_expand}")
        stmt_expand_turns = (
            select(*selected_columns)
            .where(message_history_table.c.interface_type == interface_type)
            .where(message_history_table.c.conversation_id == conversation_id)
            .where(message_history_table.c.turn_id.in_(turn_ids_to_expand))
        )
        if processing_profile_id:
            stmt_expand_turns = stmt_expand_turns.where(
                message_history_table.c.processing_profile_id == processing_profile_id
            )
        if subconversation_id is None:
            stmt_expand_turns = stmt_expand_turns.where(
                message_history_table.c.subconversation_id.is_(None)
            )
        else:
            stmt_expand_turns = stmt_expand_turns.where(
                message_history_table.c.subconversation_id == subconversation_id
            )
        expanded_turn_rows_result = await db_context.fetch_all(
            cast("Select[Any]", stmt_expand_turns)
        )
        for row_mapping in expanded_turn_rows_result:
            msg_dict = cast("MessageHistoryRow", dict(row_mapping))
            all_messages_dict[msg_dict["internal_id"]] = msg_dict

    final_message_list = list(all_messages_dict.values())
    final_message_list.sort(key=lambda x: (x["timestamp"], x["internal_id"]))
    return final_message_list


# --- New Functions ---


async def get_message_by_interface_id(
    db_context: DatabaseExecutor,  # Added context
    # --- New Parameters ---
    interface_type: str,
    conversation_id: str,
    interface_message_id: str,
) -> MessageHistoryRow | None:
    """Retrieves a specific message by its chat and message ID, including all fields."""
    try:
        # Select all columns explicitly to include the new one if table object isn't updated dynamically in all contexts
        selected_columns = [col for col in message_history_table.c]
        stmt = (
            select(*selected_columns)  # Select all columns
            # Filter by new identifiers
            .where(message_history_table.c.interface_type == interface_type)
            .where(message_history_table.c.conversation_id == conversation_id)
            .where(message_history_table.c.interface_message_id == interface_message_id)
        )
        row = await db_context.fetch_one(
            cast("Select[Any]", stmt)
        )  # Cast for type checker
        return cast("MessageHistoryRow", dict(row)) if row else None
    except SQLAlchemyError as e:
        logger.exception(
            f"Database error in get_message_by_interface_id({interface_type}, {conversation_id}, {interface_message_id}): {e}"
        )
        raise


# --- New Functions ---
async def get_messages_by_turn_id(
    db_context: DatabaseExecutor,
    turn_id: str,
) -> list[MessageHistoryRow]:
    """Retrieves all messages associated with a specific turn ID."""
    try:
        selected_columns = [col for col in message_history_table.c]
        stmt = (
            select(*selected_columns)  # Select all columns
            .where(message_history_table.c.turn_id == turn_id)
            .order_by(
                message_history_table.c.internal_id
            )  # Order by insertion sequence first
        )  # Close the statement parenthesis
        rows = await db_context.fetch_all(
            cast("Select[Any]", stmt)
        )  # Cast for type checker
        return [cast("MessageHistoryRow", dict(row)) for row in rows]
    except SQLAlchemyError as e:
        logger.exception(
            f"Database error in get_messages_by_turn_id(turn_id={turn_id}): {e}"
        )
        raise


async def get_messages_by_thread_id(
    db_context: DatabaseExecutor,
    thread_root_id: int,
    processing_profile_id: str | None = None,  # Added for filtering
    subconversation_id: str | None = None,
) -> list[MessageHistoryRow]:
    """Retrieves all messages belonging to a specific conversation thread."""
    # A thread is defined by the `internal_id` of its first message.
    # Messages in the thread either have `thread_root_id` pointing to that first message,
    # or *are* the first message (where `internal_id == thread_root_id` would be true,
    try:
        return await _get_messages_by_thread_id(
            db_context,
            thread_root_id,
            processing_profile_id,
            subconversation_id,
        )
    except SQLAlchemyError as e:
        logger.exception(
            f"Database error in get_messages_by_thread_id(thread_root_id={thread_root_id}): {e}"
        )
        raise


async def _get_messages_by_thread_id(
    db_context: DatabaseExecutor,
    thread_root_id: int,
    processing_profile_id: str | None,
    subconversation_id: str | None,
) -> list[MessageHistoryRow]:
    selected_columns = [col for col in message_history_table.c]
    stmt = select(*selected_columns).where(
        (message_history_table.c.thread_root_id == thread_root_id)
        | (message_history_table.c.internal_id == thread_root_id)
    )
    if processing_profile_id:
        stmt = stmt.where(
            message_history_table.c.processing_profile_id == processing_profile_id
        )
    if subconversation_id is None:
        stmt = stmt.where(message_history_table.c.subconversation_id.is_(None))
    else:
        stmt = stmt.where(
            message_history_table.c.subconversation_id == subconversation_id
        )
    stmt = stmt.order_by(message_history_table.c.internal_id)
    rows = await db_context.fetch_all(cast("Select[Any]", stmt))
    return [cast("MessageHistoryRow", dict(row)) for row in rows]


async def get_grouped_message_history(
    db_context: DatabaseExecutor,
) -> dict[tuple[str, str], list[MessageHistoryRow]]:
    """Retrieves all message history, grouped by (interface_type, conversation_id) and ordered by timestamp."""
    try:
        return await _get_grouped_message_history(db_context)
    except SQLAlchemyError as e:
        logger.exception(f"Database error in get_grouped_message_history: {e}")
        raise


async def _get_grouped_message_history(
    db_context: DatabaseExecutor,
) -> dict[tuple[str, str], list[MessageHistoryRow]]:
    selected_columns = [col for col in message_history_table.c]
    stmt = select(*selected_columns).order_by(
        message_history_table.c.interface_type,
        message_history_table.c.conversation_id,
        message_history_table.c.timestamp,
        message_history_table.c.internal_id,
    )
    rows = await db_context.fetch_all(cast("Select[Any]", stmt))
    dict_rows = [cast("MessageHistoryRow", dict(row)) for row in rows]
    grouped_history: dict[tuple[str, str], list[MessageHistoryRow]] = {}
    for row_dict in dict_rows:
        group_key = (row_dict["interface_type"], row_dict["conversation_id"])
        if group_key not in grouped_history:
            grouped_history[group_key] = []
        grouped_history[group_key].append(row_dict)
    return grouped_history
