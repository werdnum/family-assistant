"""Storage table and row types for durable AskUserQuestion requests and answers."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal, NotRequired, TypedDict

from sqlalchemy import (
    JSON,
    CheckConstraint,
    Column,
    DateTime,
    String,
    Table,
    Text,
)
from sqlalchemy.dialects import postgresql

from family_assistant.storage.base import metadata
from family_assistant.storage.sync_tracking import sync_cursor_column

if TYPE_CHECKING:
    from datetime import datetime

UserQuestionStatus = Literal["pending", "answered", "superseded", "cancelled"]


class UserQuestionOptionDict(TypedDict):
    """One selectable option within an AskUserQuestion item."""

    label: str
    description: NotRequired[str | None]


class UserQuestionItemDict(TypedDict):
    """One structured question inside an AskUserQuestion request."""

    id: str
    header: str
    question: str
    options: list[UserQuestionOptionDict]
    multi_select: bool
    allow_other: bool


class UserQuestionRow(TypedDict):
    """Typed representation of a durable user_questions row."""

    id: str
    target_user_id: str
    status: UserQuestionStatus
    interface_type: str
    conversation_id: str
    subconversation_id: str | None
    turn_id: str | None
    tool_call_id: str | None
    processing_profile_id: str | None
    title: str | None
    questions_json: list[UserQuestionItemDict]
    answers_json: dict[str, list[str]] | None
    answer_text: str | None
    answer_turn_id: str | None
    answered_at: datetime | None
    answered_by_user_id: str | None
    answered_via_interface: str | None
    created_at: datetime
    updated_at: datetime


user_questions_table = Table(
    "user_questions",
    metadata,
    Column("id", String(64), primary_key=True),
    Column("target_user_id", String(255), nullable=False, index=True),
    Column("status", String(32), nullable=False, index=True),
    Column("interface_type", String(50), nullable=False),
    Column("conversation_id", String(255), nullable=False, index=True),
    Column("subconversation_id", String(36), nullable=True),
    Column("turn_id", String(36), nullable=True, index=True),
    Column("tool_call_id", String(255), nullable=True, index=True),
    Column("processing_profile_id", String(255), nullable=True),
    Column("title", String(255), nullable=True),
    Column(
        "questions_json",
        JSON().with_variant(postgresql.JSONB(astext_type=Text()), "postgresql"),
        nullable=False,
    ),
    Column(
        "answers_json",
        JSON().with_variant(postgresql.JSONB(astext_type=Text()), "postgresql"),
        nullable=True,
    ),
    Column("answer_text", Text, nullable=True),
    Column("answer_turn_id", String(36), nullable=True),
    Column("answered_at", DateTime(timezone=True), nullable=True),
    Column("answered_by_user_id", String(255), nullable=True),
    Column("answered_via_interface", String(50), nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
    CheckConstraint(
        "status IN ('pending', 'answered', 'superseded', 'cancelled')",
        name="ck_user_questions_status",
    ),
    sync_cursor_column(),
)
