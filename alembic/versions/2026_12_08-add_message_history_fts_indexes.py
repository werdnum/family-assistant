"""Add English full-text indexes on message_history for get_message_history.

Revision ID: add_message_history_fts_indexes
Revises: add_document_search_indexes
Create Date: 2026-12-08

``get_message_history`` keyword search used ``to_tsvector('english', coalesce(content, ''))``
and unindexed casts/``LIKE`` filters on ``tool_calls`` and ``tool_name``, which
could not use the existing ``'simple'`` GIN index (used by conversation-list
prefix search). Under ``ORDER BY timestamp DESC, internal_id DESC LIMIT n``,
PostgreSQL walked ``ix_message_history_timestamp`` backwards and detoasted and
re-stemmed every row in scope, hitting the 60 s statement timeout on rare or
absent terms.

These two GIN indexes back the English full-text candidate lookups on
``content`` and ``tool_calls`` (partial on ``tool_calls IS NOT NULL``). Their
expressions and predicates must stay identical to
``MESSAGE_CONTENT_ENGLISH_TSVECTOR`` and ``MESSAGE_TOOL_CALLS_ENGLISH_TSVECTOR``
in ``storage/message_history.py``, or the planner cannot use them.

Plain ``CREATE INDEX`` (not ``CONCURRENTLY``) because startup migrations run
inside one transaction. PostgreSQL only: SQLite searches by substring and gets
no full-text indexes.
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "add_message_history_fts_indexes"
down_revision: str | None = "add_document_search_indexes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CONTENT_ENGLISH_FTS_INDEX_NAME = "ix_message_history_content_fts_english_gin"
TOOL_CALLS_ENGLISH_FTS_INDEX_NAME = "ix_message_history_tool_calls_fts_english_gin"


def upgrade() -> None:
    """Create the English full-text indexes on PostgreSQL."""
    if op.get_bind().dialect.name != "postgresql":
        return
    op.create_index(
        CONTENT_ENGLISH_FTS_INDEX_NAME,
        "message_history",
        [sa.text("to_tsvector('english'::regconfig, content)")],
        postgresql_using="gin",
        if_not_exists=True,
    )
    op.create_index(
        TOOL_CALLS_ENGLISH_FTS_INDEX_NAME,
        "message_history",
        [
            sa.text(
                "jsonb_to_tsvector('english'::regconfig, tool_calls, "
                '\'["string", "numeric"]\'::jsonb)'
            )
        ],
        postgresql_using="gin",
        postgresql_where=sa.text("tool_calls IS NOT NULL"),
        if_not_exists=True,
    )


def downgrade() -> None:
    """Drop the English full-text indexes on PostgreSQL."""
    if op.get_bind().dialect.name != "postgresql":
        return
    op.drop_index(
        TOOL_CALLS_ENGLISH_FTS_INDEX_NAME,
        table_name="message_history",
        if_exists=True,
    )
    op.drop_index(
        CONTENT_ENGLISH_FTS_INDEX_NAME,
        table_name="message_history",
        if_exists=True,
    )
