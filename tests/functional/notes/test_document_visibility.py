"""Tests for document-level visibility label filtering.

Verifies that visibility_labels propagated to the documents table are respected
by vector search queries and get_full_document_content_tool.
"""

from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from family_assistant.embeddings import MockEmbeddingGenerator
from family_assistant.memory.invariants import MEMORY_LABEL
from family_assistant.storage.database import Database
from family_assistant.storage.repositories.notes import NoteReadPolicy
from family_assistant.storage.vector import (
    add_document,
    add_embedding,
    get_document_by_id,
)
from family_assistant.storage.vector_search import VectorSearchQuery, query_vector_store
from family_assistant.tools.documents import get_full_document_content_tool
from family_assistant.tools.types import ToolExecutionContext

TEST_EMBEDDING_DIMENSION = 1536


class MockDoc:
    """Minimal Document protocol implementation for tests."""

    def __init__(
        self,
        source_type: str,
        source_id: str,
        title: str,
        visibility_labels: list[str] | None = None,
        # ast-grep-ignore: no-dict-any - mock document metadata has dynamic third-party fields
        metadata: dict[str, Any] | None = None,
    ) -> None:
        self._source_type = source_type
        self._source_id = source_id
        self._title = title
        self._visibility_labels = visibility_labels
        self._metadata = metadata

    @property
    def id(self) -> int | None:
        return None

    @property
    def source_type(self) -> str:
        return self._source_type

    @property
    def source_id(self) -> str:
        return self._source_id

    @property
    def source_uri(self) -> str | None:
        return None

    @property
    def title(self) -> str | None:
        return self._title

    @property
    def created_at(self) -> datetime | None:
        return datetime.now(UTC)

    @property
    # ast-grep-ignore: no-dict-any - mock document metadata has dynamic third-party fields
    def metadata(self) -> dict[str, Any] | None:
        return self._metadata

    @property
    def file_path(self) -> str | None:
        return None

    @property
    def visibility_labels(self) -> list[str] | None:
        return self._visibility_labels


@pytest.fixture
def embedder() -> MockEmbeddingGenerator:
    return MockEmbeddingGenerator(
        model_name="mock-embedding-model",
        dimensions=TEST_EMBEDDING_DIMENSION,
        embedding_map={
            "public": np.random
            .default_rng(1)
            .random(TEST_EMBEDDING_DIMENSION)
            .tolist(),
            "sensitive": np.random
            .default_rng(2)
            .random(TEST_EMBEDDING_DIMENSION)
            .tolist(),
            "private": np.random
            .default_rng(3)
            .random(TEST_EMBEDDING_DIMENSION)
            .tolist(),
            "query": np.random.default_rng(4).random(TEST_EMBEDDING_DIMENSION).tolist(),
        },
    )


async def _add_doc_with_embedding(
    db: Database,
    doc: MockDoc,
    embedder: MockEmbeddingGenerator,
    embed_key: str,
    content: str,
) -> int:
    """Helper to add a document and its embedding."""
    doc_id = await add_document(db, doc)
    await add_embedding(
        db,
        document_id=doc_id,
        chunk_index=0,
        embedding_type="content_chunk",
        embedding=embedder.embedding_map[embed_key],
        embedding_model=embedder.model_name,
        content=content,
    )
    return doc_id


@pytest.mark.asyncio
@pytest.mark.postgres
async def test_search_filters_by_visibility_grants(
    pg_vector_db_engine: AsyncEngine,
    embedder: MockEmbeddingGenerator,
) -> None:
    """Search with visibility_grants excludes documents with insufficient labels."""
    db = Database(engine=pg_vector_db_engine)
    public_id = await _add_doc_with_embedding(
        db,
        MockDoc("note", "pub_1", "Public Note", visibility_labels=[]),
        embedder,
        "public",
        "Public content visible to all",
    )
    sensitive_id = await _add_doc_with_embedding(
        db,
        MockDoc("note", "sens_1", "Sensitive Note", visibility_labels=["sensitive"]),
        embedder,
        "sensitive",
        "Sensitive information",
    )

    query_emb = embedder.embedding_map["query"]

    # With "sensitive" grant: should see both
    results = await query_vector_store(
        db,
        VectorSearchQuery(
            search_type="hybrid",
            semantic_query="content",
            keywords="content",
            embedding_model=embedder.model_name,
            read_policy=NoteReadPolicy(grants=frozenset({"sensitive"})),
        ),
        query_embedding=query_emb,
    )
    doc_ids = {r["document_id"] for r in results}
    assert public_id in doc_ids
    assert sensitive_id in doc_ids

    # With empty grants: should only see public
    results = await query_vector_store(
        db,
        VectorSearchQuery(
            search_type="hybrid",
            semantic_query="content",
            keywords="content",
            embedding_model=embedder.model_name,
            read_policy=NoteReadPolicy(grants=frozenset()),
        ),
        query_embedding=query_emb,
    )
    doc_ids = {r["document_id"] for r in results}
    assert public_id in doc_ids
    assert sensitive_id not in doc_ids


@pytest.mark.asyncio
@pytest.mark.postgres
async def test_search_no_grants_returns_all(
    pg_vector_db_engine: AsyncEngine,
    embedder: MockEmbeddingGenerator,
) -> None:
    """Search with visibility_grants=None returns all documents (no filtering)."""
    db = Database(engine=pg_vector_db_engine)
    public_id = await _add_doc_with_embedding(
        db,
        MockDoc("note", "pub_2", "Public Note 2", visibility_labels=[]),
        embedder,
        "public",
        "Public content",
    )
    sensitive_id = await _add_doc_with_embedding(
        db,
        MockDoc("note", "sens_2", "Sensitive Note 2", visibility_labels=["sensitive"]),
        embedder,
        "sensitive",
        "Sensitive content",
    )

    query_emb = embedder.embedding_map["query"]

    results = await query_vector_store(
        db,
        VectorSearchQuery(
            search_type="hybrid",
            semantic_query="content",
            keywords="content",
            embedding_model=embedder.model_name,
            read_policy=NoteReadPolicy(grants=None),
        ),
        query_embedding=query_emb,
    )
    doc_ids = {r["document_id"] for r in results}
    assert public_id in doc_ids
    assert sensitive_id in doc_ids


@pytest.mark.asyncio
@pytest.mark.postgres
async def test_search_subset_semantics(
    pg_vector_db_engine: AsyncEngine,
    embedder: MockEmbeddingGenerator,
) -> None:
    """Document with multiple labels requires ALL labels in grants."""
    db = Database(engine=pg_vector_db_engine)
    multi_id = await _add_doc_with_embedding(
        db,
        MockDoc(
            "note",
            "multi_1",
            "Multi Label",
            visibility_labels=["sensitive", "private"],
        ),
        embedder,
        "private",
        "Multi-label content",
    )

    query_emb = embedder.embedding_map["query"]

    # One grant is not enough
    results = await query_vector_store(
        db,
        VectorSearchQuery(
            search_type="hybrid",
            semantic_query="content",
            keywords="content",
            embedding_model=embedder.model_name,
            read_policy=NoteReadPolicy(grants=frozenset({"sensitive"})),
        ),
        query_embedding=query_emb,
    )
    doc_ids = {r["document_id"] for r in results}
    assert multi_id not in doc_ids

    # Both grants needed
    results = await query_vector_store(
        db,
        VectorSearchQuery(
            search_type="hybrid",
            semantic_query="content",
            keywords="content",
            embedding_model=embedder.model_name,
            read_policy=NoteReadPolicy(grants=frozenset({"sensitive", "private"})),
        ),
        query_embedding=query_emb,
    )
    doc_ids = {r["document_id"] for r in results}
    assert multi_id in doc_ids


@pytest.mark.asyncio
@pytest.mark.postgres
async def test_get_full_document_content_respects_visibility(
    pg_vector_db_engine: AsyncEngine,
    embedder: MockEmbeddingGenerator,
) -> None:
    """get_full_document_content_tool returns not-found for inaccessible documents."""
    db = Database(engine=pg_vector_db_engine)
    doc_id = await _add_doc_with_embedding(
        db,
        MockDoc("note", "secret_1", "Secret Doc", visibility_labels=["top-secret"]),
        embedder,
        "sensitive",
        "Top secret content",
    )

    # With insufficient grants
    db = Database(engine=pg_vector_db_engine)
    ctx = ToolExecutionContext(
        interface_type="test",
        conversation_id="test",
        user_name="tester",
        turn_id=None,
        db_context=db,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        visibility_grants={"default"},
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )
    result = await get_full_document_content_tool(ctx, doc_id)
    assert isinstance(result, str)
    assert "not found" in result

    # With sufficient grants
    db = Database(engine=pg_vector_db_engine)
    ctx = ToolExecutionContext(
        interface_type="test",
        conversation_id="test",
        user_name="tester",
        turn_id=None,
        db_context=db,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        visibility_grants={"top-secret"},
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )
    result = await get_full_document_content_tool(ctx, doc_id)
    assert result == "Top secret content"


@pytest.mark.asyncio
@pytest.mark.postgres
async def test_get_full_document_content_no_grants_allows_all(
    pg_vector_db_engine: AsyncEngine,
    embedder: MockEmbeddingGenerator,
) -> None:
    """get_full_document_content_tool with visibility_grants=None skips filtering."""
    db = Database(engine=pg_vector_db_engine)
    doc_id = await _add_doc_with_embedding(
        db,
        MockDoc("note", "labeled_1", "Labeled Doc", visibility_labels=["admin"]),
        embedder,
        "sensitive",
        "Admin-only content",
    )

    db = Database(engine=pg_vector_db_engine)
    ctx = ToolExecutionContext(
        interface_type="test",
        conversation_id="test",
        user_name="tester",
        turn_id=None,
        db_context=db,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        visibility_grants=None,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )
    result = await get_full_document_content_tool(ctx, doc_id)
    assert result == "Admin-only content"


async def _can_read(db: Database, doc_id: int, grants: set[str]) -> bool:
    result = await get_full_document_content_tool(
        _profile_context(db, grants=grants, memory_read=False), doc_id
    )
    return result == "Bank details"


@pytest.mark.asyncio
async def test_reindexing_without_labels_keeps_a_document_restricted(
    db_engine: AsyncEngine,
    embedder: MockEmbeddingGenerator,
) -> None:
    """Omitting labels says nothing about access; the rest of the record updates."""
    db = Database(engine=db_engine)
    doc_id = await _add_doc_with_embedding(
        db,
        MockDoc("pdf", "statement", "Statement", visibility_labels=["finance"]),
        embedder,
        "sensitive",
        "Bank details",
    )

    reindexed_id = await add_document(
        db, MockDoc("pdf", "statement", "March statement", visibility_labels=None)
    )

    assert reindexed_id == doc_id
    record = await get_document_by_id(db, doc_id)
    assert record is not None
    assert record.title == "March statement"
    assert await _can_read(db, doc_id, {"finance"})
    assert not await _can_read(db, doc_id, {"other"})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("new_labels", "finance_reads", "other_reads"),
    [([], True, True), (["other"], False, True)],
)
async def test_reindexing_with_explicit_labels_replaces_them(
    db_engine: AsyncEngine,
    embedder: MockEmbeddingGenerator,
    new_labels: list[str],
    finance_reads: bool,
    other_reads: bool,
) -> None:
    db = Database(engine=db_engine)
    doc_id = await _add_doc_with_embedding(
        db,
        MockDoc("pdf", "statement", "Statement", visibility_labels=["finance"]),
        embedder,
        "sensitive",
        "Bank details",
    )

    await add_document(
        db, MockDoc("pdf", "statement", "Statement", visibility_labels=new_labels)
    )

    assert await _can_read(db, doc_id, {"finance"}) is finance_reads
    assert await _can_read(db, doc_id, {"other"}) is other_reads


@pytest.mark.asyncio
@pytest.mark.postgres
async def test_search_still_hides_a_document_reindexed_without_labels(
    pg_vector_db_engine: AsyncEngine,
    embedder: MockEmbeddingGenerator,
) -> None:
    db = Database(engine=pg_vector_db_engine)
    doc_id = await _add_doc_with_embedding(
        db,
        MockDoc("pdf", "statement", "Statement", visibility_labels=["finance"]),
        embedder,
        "sensitive",
        "Bank details",
    )
    await add_document(
        db, MockDoc("pdf", "statement", "Statement", visibility_labels=None)
    )

    async def found(grants: set[str]) -> set[int]:
        results = await query_vector_store(
            db,
            VectorSearchQuery(
                search_type="hybrid",
                semantic_query="bank",
                keywords="bank",
                embedding_model=embedder.model_name,
                read_policy=NoteReadPolicy(grants=frozenset(grants)),
            ),
            query_embedding=embedder.embedding_map["query"],
        )
        return {r["document_id"] for r in results}

    assert doc_id in await found({"finance"})
    assert doc_id not in await found({"other"})


# ---------------------------------------------------------------------------
# Memory notes: reachable through the index only to profiles that read memory
# ---------------------------------------------------------------------------


def _profile_context(
    db: Database, *, grants: set[str] | None, memory_read: bool
) -> ToolExecutionContext:
    """A context confined the way a profile's own configuration confines it."""
    return ToolExecutionContext(
        interface_type="test",
        conversation_id="test",
        user_name="tester",
        turn_id=None,
        db_context=db,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        visibility_grants=grants,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
        memory_read=memory_read,
    )


@pytest.mark.asyncio
@pytest.mark.postgres
async def test_search_hides_memory_notes_from_a_profile_that_cannot_read_memory(
    pg_vector_db_engine: AsyncEngine,
    embedder: MockEmbeddingGenerator,
) -> None:
    """Grants alone never hide a memory note, whether unrestricted or explicit.

    An unrestricted reader is subject to no subset check at all, and a reader
    explicitly granted ``memory`` passes it. Only the denied-label ceiling that
    ``memory_read: false`` becomes keeps either one out of the household's
    memory, and it has to reach the document index as well as the notes table.
    """
    db = Database(engine=pg_vector_db_engine)
    memory_id = await _add_doc_with_embedding(
        db,
        MockDoc("note", "mem_1", "Sam", visibility_labels=[MEMORY_LABEL]),
        embedder,
        "sensitive",
        "Sam content worth remembering",
    )
    ordinary_id = await _add_doc_with_embedding(
        db,
        MockDoc("note", "ord_1", "Shopping", visibility_labels=[]),
        embedder,
        "public",
        "Ordinary content",
    )
    query_emb = embedder.embedding_map["query"]

    for grants in (None, {MEMORY_LABEL}):
        results = await query_vector_store(
            db,
            VectorSearchQuery(
                search_type="hybrid",
                semantic_query="content",
                keywords="content",
                embedding_model=embedder.model_name,
                read_policy=_profile_context(
                    db, grants=grants, memory_read=False
                ).note_read_policy(),
            ),
            query_embedding=query_emb,
        )
        doc_ids = {r["document_id"] for r in results}
        assert memory_id not in doc_ids, f"memory note reachable with grants={grants}"
        assert ordinary_id in doc_ids, "ordinary documents must be unaffected"


@pytest.mark.asyncio
@pytest.mark.postgres
async def test_search_finds_a_memory_note_for_a_profile_that_reads_memory(
    pg_vector_db_engine: AsyncEngine,
    embedder: MockEmbeddingGenerator,
) -> None:
    """The other half: a topic note is meant to be reachable by search."""
    db = Database(engine=pg_vector_db_engine)
    memory_id = await _add_doc_with_embedding(
        db,
        MockDoc("note", "mem_2", "Sam", visibility_labels=[MEMORY_LABEL]),
        embedder,
        "sensitive",
        "Sam content worth remembering",
    )
    query_emb = embedder.embedding_map["query"]

    results = await query_vector_store(
        db,
        VectorSearchQuery(
            search_type="hybrid",
            semantic_query="content",
            keywords="content",
            embedding_model=embedder.model_name,
            read_policy=_profile_context(
                db, grants=None, memory_read=True
            ).note_read_policy(),
        ),
        query_embedding=query_emb,
    )
    assert memory_id in {r["document_id"] for r in results}


@pytest.mark.asyncio
async def test_full_content_refuses_a_memory_note_to_a_non_reading_profile(
    db_engine: AsyncEngine,
) -> None:
    """A document id is not a way around the ceiling either."""
    db = Database(engine=db_engine)
    doc_id = await add_document(
        db, MockDoc("note", "mem_3", "Sam", visibility_labels=[MEMORY_LABEL])
    )

    result = await get_full_document_content_tool(
        _profile_context(db, grants=None, memory_read=False), doc_id
    )

    assert isinstance(result, str)
    assert "not found" in result


@pytest.mark.asyncio
async def test_full_content_allows_a_memory_note_to_a_reading_profile(
    db_engine: AsyncEngine,
    embedder: MockEmbeddingGenerator,
) -> None:
    db = Database(engine=db_engine)
    doc_id = await _add_doc_with_embedding(
        db,
        MockDoc("note", "mem_4", "Sam", visibility_labels=[MEMORY_LABEL]),
        embedder,
        "sensitive",
        "Sam content worth remembering",
    )

    result = await get_full_document_content_tool(
        _profile_context(db, grants=None, memory_read=True), doc_id
    )

    assert result == "Sam content worth remembering"


@pytest.mark.asyncio
async def test_full_content_leaves_ordinary_documents_reachable(
    db_engine: AsyncEngine,
    embedder: MockEmbeddingGenerator,
) -> None:
    """The ceiling is one label, not a new floor under every read.

    The document is added with no labels at all, so this also covers an
    unlabelled document being stored in a form the visibility check admits.
    """
    db = Database(engine=db_engine)
    doc_id = await _add_doc_with_embedding(
        db,
        MockDoc("email", "ord_2", "Receipt", visibility_labels=None),
        embedder,
        "public",
        "Receipt for the plumber",
    )

    result = await get_full_document_content_tool(
        _profile_context(db, grants=None, memory_read=False), doc_id
    )

    assert result == "Receipt for the plumber"
