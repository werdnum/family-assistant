"""Record the assistant reply a delegation run's originating request answered

Revision ID: delegation_answered_reply
Revises: add_message_history_fts_indexes
Create Date: 2026-12-11

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "delegation_answered_reply"
down_revision: str | None = "add_message_history_fts_indexes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("delegation_runs") as batch_op:
        batch_op.add_column(sa.Column("answered_reply", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("delegation_runs") as batch_op:
        batch_op.drop_column("answered_reply")
