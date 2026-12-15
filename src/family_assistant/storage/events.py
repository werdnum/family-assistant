"""
Handles storage for the event listener system.
"""

from enum import StrEnum
from typing import Final

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    Index,
    Integer,
    String,
    Table,
    Text,
    UniqueConstraint,
)
from sqlalchemy import (
    Enum as SQLEnum,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.sql import func

from family_assistant.storage.base import metadata

# Event type a spawned worker reports its own completion with, matched by the
# one-time listener spawn_worker arms for it.
WORKER_COMPLETION_EVENT_TYPE: Final = "worker_completion"


# Enum types for the event system
class EventSourceType(StrEnum):
    """Types of event sources."""

    home_assistant = "home_assistant"
    indexing = "indexing"
    mcp = "mcp"
    webhook = "webhook"


class EventActionType(StrEnum):
    """Types of actions that can be triggered by events."""

    wake_llm = "wake_llm"
    script = "script"


# Define the event listeners table
event_listeners_table = Table(
    "event_listeners",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("name", String(100), nullable=False),
    Column("description", Text, nullable=True),
    Column(
        "source_id",
        SQLEnum(EventSourceType),
        nullable=False,
        index=True,
    ),
    Column(
        "match_conditions",
        JSON().with_variant(JSONB, "postgresql"),
        nullable=False,
    ),
    Column(
        "action_type",
        SQLEnum(EventActionType),
        nullable=False,
        server_default="wake_llm",
    ),
    Column(
        "action_config",
        JSON().with_variant(JSONB, "postgresql"),
        nullable=True,
    ),
    Column("condition_script", Text, nullable=True),
    Column("conversation_id", String(255), nullable=False, index=True),
    Column(
        "interface_type",
        String(50),
        nullable=False,
        server_default="telegram",
    ),
    Column("one_time", Boolean, nullable=False, server_default="false"),
    Column("enabled", Boolean, nullable=False, server_default="true"),
    # Creator provenance: the processing profile and user that created this
    # listener. Scripts are validated and executed under this profile so that
    # validation and execution agree (see docs/design/automation_provenance.md).
    Column("processing_profile_id", String(255), nullable=True),
    Column("created_by_user_id", String(255), nullable=True),
    Column(
        "created_at",
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),  # pylint: disable=not-callable
    ),
    # Definition record: the authoring turn's taint stamp, a hash over this
    # definition's executable fields, and how the creation left its gate. A
    # firing resolves it to decide whether the definition renders as trusted
    # intent; a hash mismatch voids it and fails closed. See
    # docs/design/executable-definition-taint.md.
    Column(
        "definition_record",
        JSON().with_variant(JSONB, "postgresql"),
        nullable=True,
    ),
    # Rate limiting fields
    Column("daily_executions", Integer, nullable=False, server_default="0"),
    Column("daily_reset_at", DateTime(timezone=True), nullable=True),
    Column("last_execution_at", DateTime(timezone=True), nullable=True),
    # Constraints and indexes
    UniqueConstraint("name", "conversation_id", name="uq_name_conversation"),
    Index("idx_source_enabled", "source_id", "enabled"),
    Index("idx_conversation", "conversation_id", "enabled"),
)


# Define the recent events table for debugging
recent_events_table = Table(
    "recent_events",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("event_id", String(100), nullable=False, unique=True),
    Column(
        "source_id",
        SQLEnum(EventSourceType),
        nullable=False,
        index=True,
    ),
    Column(
        "event_data",
        JSON().with_variant(JSONB, "postgresql"),
        nullable=False,
    ),
    Column(
        "triggered_listener_ids",
        JSON().with_variant(JSONB, "postgresql"),
        nullable=True,
    ),
    Column("timestamp", DateTime(timezone=True), nullable=False, index=True),
    Column(
        "created_at",
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),  # pylint: disable=not-callable
    ),
    # Indexes for efficient querying
    Index("idx_source_time", "source_id", "timestamp"),
    Index("idx_created", "created_at"),  # For efficient cleanup
)
