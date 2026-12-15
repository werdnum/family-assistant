"""
Handles storage schema definitions for message history.
"""

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Index,
    Integer,
    String,
    Table,
    Text,
    literal_column,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.sql import func as sql_func

from family_assistant.storage.base import metadata
from family_assistant.storage.sync_tracking import sync_cursor_column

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
