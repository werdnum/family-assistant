"""Add voice_sessions

Revision ID: add_voice_sessions
Revises: move_claude_agent_conversations
Create Date: 2026-11-30 00:00:00.000000+00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "add_voice_sessions"
down_revision: str | None = "move_claude_agent_conversations"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_JSON = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")


def upgrade() -> None:
    """Record what each native voice call was set up with and how it ended."""
    op.create_table(
        "voice_sessions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("user_id", sa.String(255), nullable=False),
        sa.Column("profile_id", sa.String(255), nullable=False),
        sa.Column("model", sa.String(255), nullable=False),
        sa.Column("live_config", _JSON, nullable=False),
        sa.Column("tool_names", _JSON, nullable=False),
        sa.Column("session_time_line", sa.String(255), nullable=True),
        sa.Column("timezone", sa.String(64), nullable=False),
        sa.Column("system_instruction_sha256", sa.String(64), nullable=False),
        sa.Column("system_instruction", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("conversation_id", sa.String(255), nullable=True),
        sa.Column("gemini_session_id", sa.String(255), nullable=True),
        sa.Column("reported_model_version", sa.String(255), nullable=True),
        sa.Column("end_reason", sa.String(64), nullable=True),
        sa.Column("go_away_time_left", sa.String(64), nullable=True),
        sa.Column("interrupted_turns", _JSON, nullable=True),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_voice_sessions_user_id", "voice_sessions", ["user_id"])
    op.create_index("ix_voice_sessions_created_at", "voice_sessions", ["created_at"])
    op.create_index(
        "ix_voice_sessions_conversation_id", "voice_sessions", ["conversation_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_voice_sessions_conversation_id", table_name="voice_sessions")
    op.drop_index("ix_voice_sessions_created_at", table_name="voice_sessions")
    op.drop_index("ix_voice_sessions_user_id", table_name="voice_sessions")
    op.drop_table("voice_sessions")
