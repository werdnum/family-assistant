"""Index document embeddings for vector and full-text search.

Revision ID: add_document_search_indexes
Revises: add_voice_sessions
Create Date: 2026-12-08

``document_embeddings`` had no vector or full-text index: the HNSW index from
May 2025 named a model no row carried and was lost in the August 2025 squash,
and the full-text index in ``docs/design/vector_search.md`` was never created.
Every ``search_documents`` call compared the query against every vector and
re-parsed every row's text.

Both indexes are partial on ``embedding_type <> 'message_turn'``: chat turns
are most of the table, document search never returns them, and message-history
search narrows to a few thousand source ids before it reaches this table. The
expressions and predicates must stay identical to the ones declared beside
``DocumentEmbeddingRecord`` in ``storage/vector.py``, which ``query_vector_store``
repeats, or the planner cannot use them.

A plain ``CREATE INDEX`` (not ``CONCURRENTLY``) because startup migrations run
inside one transaction. It blocks writes to the table, not reads, for as long as
the build takes, and the partial predicate keeps that to the non-chat rows.
PostgreSQL only.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "add_document_search_indexes"
down_revision: str | None = "add_voice_sessions"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PREDICATE = "embedding_type <> 'message_turn'"


def upgrade() -> None:
    """Create the HNSW and full-text indexes on PostgreSQL."""
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_doc_embeddings_hnsw_cosine_1536 "
        "ON document_embeddings "
        "USING hnsw ((CAST(embedding AS vector(1536))) vector_cosine_ops) "
        f"WHERE {_PREDICATE} AND vector_dims(embedding) = 1536"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_doc_embeddings_content_fts_gin "
        "ON document_embeddings "
        "USING gin (to_tsvector('english', content)) "
        f"WHERE {_PREDICATE}"
    )


def downgrade() -> None:
    """Drop both indexes on PostgreSQL."""
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute("DROP INDEX IF EXISTS idx_doc_embeddings_content_fts_gin")
    op.execute("DROP INDEX IF EXISTS idx_doc_embeddings_hnsw_cosine_1536")
