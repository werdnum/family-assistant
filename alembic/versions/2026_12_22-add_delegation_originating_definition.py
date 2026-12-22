"""Record the stored definition a delegation run's chain descends from

Revision ID: delegation_originating_def
Revises: normalize_nested_action_type
Create Date: 2026-12-22

"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "delegation_originating_def"
down_revision: str | None = "normalize_nested_action_type"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("delegation_runs") as batch_op:
        batch_op.add_column(
            sa.Column(
                "originating_definition_json",
                sa.JSON().with_variant(postgresql.JSONB(), "postgresql"),
                nullable=True,
            )
        )


def downgrade() -> None:
    with op.batch_alter_table("delegation_runs") as batch_op:
        batch_op.drop_column("originating_definition_json")
