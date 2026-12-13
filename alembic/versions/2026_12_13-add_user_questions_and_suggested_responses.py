"""Add user_questions table and message_history suggested_responses/user_question_id.

Revision ID: add_user_questions_and_chips
Revises: delegation_answered_reply
Create Date: 2026-12-13
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision: str = "add_user_questions_and_chips"
down_revision: str | None = "delegation_answered_reply"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "user_questions",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column("target_user_id", sa.String(length=255), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("interface_type", sa.String(length=50), nullable=False),
        sa.Column("conversation_id", sa.String(length=255), nullable=False),
        sa.Column("subconversation_id", sa.String(length=36), nullable=True),
        sa.Column("turn_id", sa.String(length=36), nullable=True),
        sa.Column("tool_call_id", sa.String(length=255), nullable=True),
        sa.Column("processing_profile_id", sa.String(length=255), nullable=True),
        sa.Column("title", sa.String(length=255), nullable=True),
        sa.Column(
            "questions_json",
            sa.JSON().with_variant(JSONB(astext_type=sa.Text()), "postgresql"),
            nullable=False,
        ),
        sa.Column(
            "answers_json",
            sa.JSON().with_variant(JSONB(astext_type=sa.Text()), "postgresql"),
            nullable=True,
        ),
        sa.Column("answer_text", sa.Text(), nullable=True),
        sa.Column("answer_turn_id", sa.String(length=36), nullable=True),
        sa.Column("answered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("answered_by_user_id", sa.String(length=255), nullable=True),
        sa.Column("answered_via_interface", sa.String(length=50), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "sync_cursor",
            sa.BigInteger(),
            nullable=False,
            server_default="0",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'answered', 'superseded', 'cancelled')",
            name="ck_user_questions_status",
        ),
    )
    op.create_index(
        "ix_user_questions_target_user_id",
        "user_questions",
        ["target_user_id"],
    )
    op.create_index("ix_user_questions_status", "user_questions", ["status"])
    op.create_index(
        "ix_user_questions_conversation_id",
        "user_questions",
        ["conversation_id"],
    )
    op.create_index("ix_user_questions_turn_id", "user_questions", ["turn_id"])
    op.create_index(
        "ix_user_questions_tool_call_id",
        "user_questions",
        ["tool_call_id"],
    )
    op.create_index("ix_user_questions_sync_cursor", "user_questions", ["sync_cursor"])

    with op.batch_alter_table("message_history") as batch:
        batch.add_column(
            sa.Column(
                "suggested_responses",
                sa.JSON().with_variant(JSONB, "postgresql"),
                nullable=True,
            )
        )
        batch.add_column(
            sa.Column("user_question_id", sa.String(length=64), nullable=True)
        )


def downgrade() -> None:
    with op.batch_alter_table("message_history") as batch:
        batch.drop_column("user_question_id")
        batch.drop_column("suggested_responses")

    op.drop_index("ix_user_questions_sync_cursor", table_name="user_questions")
    op.drop_index("ix_user_questions_tool_call_id", table_name="user_questions")
    op.drop_index("ix_user_questions_turn_id", table_name="user_questions")
    op.drop_index("ix_user_questions_conversation_id", table_name="user_questions")
    op.drop_index("ix_user_questions_status", table_name="user_questions")
    op.drop_index("ix_user_questions_target_user_id", table_name="user_questions")
    op.drop_table("user_questions")
