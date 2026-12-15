"""
End-to-end functional tests for notes indexing search and re-indexing.
Tests for vector search, graceful degradation, and note updates.
"""

import asyncio
import logging
import uuid
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pytest
import pytest_asyncio
from sqlalchemy import Text, delete, select
from sqlalchemy.ext.asyncio import AsyncEngine

from family_assistant.embeddings import MockEmbeddingGenerator
from family_assistant.indexing.notes_indexer import NotesIndexer
from family_assistant.indexing.pipeline import ContentProcessor, IndexingPipeline
from family_assistant.indexing.processors import EmbeddingDispatchProcessor
from family_assistant.indexing.tasks import handle_embed_and_store_batch
from family_assistant.security.note_provenance import NoteProvenanceStamp
from family_assistant.storage.database import Database
from family_assistant.storage.notes import notes_table
from family_assistant.storage.repositories.notes import NoteReadPolicy, NoteWritePolicy
from family_assistant.storage.tasks import tasks_table
from family_assistant.storage.vector import DocumentEmbeddingRecord, DocumentRecord
from family_assistant.storage.vector_search import (
    VectorSearchQuery,
    query_vector_store,
)
from family_assistant.task_worker import TaskWorker
from family_assistant.tools.types import ToolExecutionContext
from tests.conftest import cleanup_task_worker
from tests.helpers import wait_for_tasks_to_complete
from tests.mocks.idle_processing_service import make_idle_processing_service
from tests.mocks.recording_chat_interface import RecordingChatInterface

logger = logging.getLogger(__name__)

# --- Test Configuration ---
TEST_EMBEDDING_MODEL = "mock-notes-model"
TEST_EMBEDDING_DIMENSION = 128
TEST_NOTE_TITLE = "Test Quantum Computing Research"
TEST_NOTE_CONTENT = """
Quantum computing leverages quantum mechanical phenomena such as superposition and entanglement to process information.

Key concepts include:
- Qubits: The basic unit of quantum information
- Superposition: Qubits can exist in multiple states simultaneously
- Entanglement: Quantum particles become correlated in ways that classical physics cannot explain

Applications in cryptography and optimization are particularly promising for the next decade.
"""

TEST_QUERY_SEMANTIC = "quantum entanglement applications"
TEST_QUERY_KEYWORD = "superposition qubits"


@pytest_asyncio.fixture(scope="function")
async def mock_embedding_generator_notes() -> MockEmbeddingGenerator:
    """Provides a mock embedding generator configured for notes testing."""
    # Use a fixed seed for reproducible embeddings
    np.random.seed(42)

    # Create deterministic embeddings for the note content
    note_title_embedding = (
        np.random.rand(TEST_EMBEDDING_DIMENSION).astype(np.float32) * 0.1
    ).tolist()
    note_content_embedding = (
        np.random.rand(TEST_EMBEDDING_DIMENSION).astype(np.float32) * 0.2
    ).tolist()

    # Create query embeddings close to content for semantic matching
    semantic_query_embedding = (
        np.array(note_content_embedding)
        + np.random.rand(TEST_EMBEDDING_DIMENSION).astype(np.float32) * 0.01
    ).tolist()
    keyword_query_embedding = (
        np.array(note_content_embedding)
        + np.random.rand(TEST_EMBEDDING_DIMENSION).astype(np.float32) * 0.02
    ).tolist()

    # The note indexer combines title and content, so we need embedding for that
    # We'll use a function to generate embeddings for unknown texts
    def generate_embedding_for_text(text: str) -> list[float]:
        if TEST_NOTE_TITLE in text and TEST_NOTE_CONTENT in text:
            # This is the combined note text
            return note_content_embedding
        return np.zeros(TEST_EMBEDDING_DIMENSION).tolist()

    embedding_map = {
        TEST_NOTE_TITLE: note_title_embedding,
        TEST_NOTE_CONTENT: note_content_embedding,
        TEST_QUERY_SEMANTIC: semantic_query_embedding,
        TEST_QUERY_KEYWORD: keyword_query_embedding,
    }

    generator = MockEmbeddingGenerator(
        embedding_map=embedding_map,
        model_name=TEST_EMBEDDING_MODEL,
        dimensions=TEST_EMBEDDING_DIMENSION,
        default_embedding_behavior="generate",  # Generate embeddings for unknown texts
    )

    # Store query embeddings for later use
    generator.embedding_map["__semantic_query_embedding__"] = semantic_query_embedding
    generator.embedding_map["__keyword_query_embedding__"] = keyword_query_embedding

    return generator


async def _helper_handle_embed_and_store_batch_notes(
    # ast-grep-ignore: no-dict-any - task handler context has dynamic external dependency fields
    exec_context: ToolExecutionContext,
    # ast-grep-ignore: no-dict-any - task payload has dynamic mixed-type fields
    payload: dict[str, Any],
) -> None:
    """Helper task handler for embedding and storing batches during notes testing."""
    logger.info(
        f"Notes test task handler 'handle_embed_and_store_batch' received payload: {payload}"
    )
    db_context = exec_context.db_context
    embedding_generator = exec_context.embedding_generator
    assert embedding_generator is not None, (
        "Embedding generator not found in exec_context"
    )

    document_id = payload["document_id"]
    texts_to_embed: list[str] = payload["texts_to_embed"]
    # ast-grep-ignore: no-dict-any - embedding metadata has dynamic mixed-type fields per chunk
    embedding_metadata_list: list[dict[str, Any]] = payload["embedding_metadata_list"]

    if not texts_to_embed:
        logger.warning(
            f"No texts to embed for document {document_id} in 'embed_and_store_batch'."
        )
        return

    embedding_result = await embedding_generator.generate_embeddings(texts_to_embed)

    for i, vector in enumerate(embedding_result.embeddings):
        meta = embedding_metadata_list[i]
        await db_context.vector.add_embedding(
            document_id=document_id,
            chunk_index=meta.get("chunk_index", 0),
            embedding_type=meta["embedding_type"],
            embedding=vector,
            embedding_model=embedding_result.model_name,
            content=texts_to_embed[i],
            embedding_doc_metadata=meta.get("original_content_metadata"),
        )
    logger.info(
        f"Stored {len(texts_to_embed)} embeddings for note document {document_id}."
    )


@pytest.mark.asyncio
@pytest.mark.postgres
async def test_note_update_reindexing_e2e(
    pg_vector_db_engine: AsyncEngine,
    mock_embedding_generator_notes: MockEmbeddingGenerator,
) -> None:
    """
    Test that updating a note triggers re-indexing and old embeddings are replaced.

    1. Create initial note and wait for indexing
    2. Update note content and wait for re-indexing
    3. Verify old embeddings are deleted and new ones created
    4. Verify updated content is searchable
    """
    logger.info("\n--- Running Note Update Re-indexing E2E Test ---")

    unique_note_title = f"Update Test Note {uuid.uuid4()}"
    initial_content = "Initial content about classical computing systems."
    updated_content = (
        "Updated content about quantum computing and entanglement phenomena."
    )

    # Set up embeddings for initial and updated content
    combined_initial_text = f"{unique_note_title}\n\n{initial_content}"
    initial_embedding = (
        np.random.rand(TEST_EMBEDDING_DIMENSION).astype(np.float32) * 0.15
    ).tolist()

    combined_updated_text = f"{unique_note_title}\n\n{updated_content}"
    updated_embedding = (
        np.random.rand(TEST_EMBEDDING_DIMENSION).astype(np.float32) * 0.3
    ).tolist()

    # Add embeddings to the mock
    mock_embedding_generator_notes.embedding_map[initial_content] = initial_embedding
    mock_embedding_generator_notes.embedding_map[combined_initial_text] = (
        initial_embedding
    )
    mock_embedding_generator_notes.embedding_map[updated_content] = updated_embedding
    mock_embedding_generator_notes.embedding_map[combined_updated_text] = (
        updated_embedding
    )

    # Setup same infrastructure as main test
    # Create pipeline with processors

    processors: list[ContentProcessor] = [
        EmbeddingDispatchProcessor(
            embedding_types_to_dispatch=["raw_note_text"],
        )
    ]

    pipeline = IndexingPipeline(
        processors=processors,
        config={},  # Empty config for test
    )
    notes_indexer = NotesIndexer(pipeline=pipeline)

    mock_chat_interface = RecordingChatInterface()

    worker = TaskWorker(
        processing_service=make_idle_processing_service(),
        chat_interface=mock_chat_interface,
        calendar_config={},
        timezone=ZoneInfo("UTC"),
        embedding_generator=mock_embedding_generator_notes,
        engine=pg_vector_db_engine,  # Pass the database engine
    )

    worker.register_task_handler("index_note", notes_indexer.handle_index_note)
    worker.register_task_handler("embed_and_store_batch", handle_embed_and_store_batch)

    test_new_task_event = asyncio.Event()
    worker_task = asyncio.create_task(worker.run(test_new_task_event))

    note_id = None
    document_db_id = None
    initial_task_id = None

    try:
        # --- Step 1: Create Initial Note ---
        db_context = Database(engine=pg_vector_db_engine)
        result = await db_context.notes.add_or_update(
            title=unique_note_title,
            content=initial_content,
            write_policy=NoteWritePolicy.UNCONSTRAINED,
            provenance=NoteProvenanceStamp.internal(),
        )
        assert result.tier_lowered is None

        note_stmt = select(notes_table.c.id).where(
            notes_table.c.title == unique_note_title
        )
        note_row = await db_context.fetch_one(note_stmt)
        assert note_row is not None, "Note not found after creation"
        note_id = note_row["id"]
        logger.info(f"Created initial note with ID: {note_id}")

        # Wait for initial indexing task
        test_new_task_event.set()

        # The index_note task is enqueued in the same transaction as the note.
        db = Database(engine=pg_vector_db_engine)
        select_task_stmt = (
            select(tasks_table.c.task_id)
            .where(
                tasks_table.c.task_type == "index_note",
                tasks_table.c.payload.cast(Text).like(f'%"note_id": {note_id}%'),
            )
            .order_by(tasks_table.c.created_at.desc())
            .limit(1)
        )
        task_info = await db.fetch_one(select_task_stmt)
        assert task_info is not None, (
            f"Could not find initial indexing task for note ID {note_id}"
        )
        initial_task_id = task_info["task_id"]
        logger.info(f"Found initial indexing task ID: {initial_task_id}")

        # Wait for initial indexing to complete
        await wait_for_tasks_to_complete(
            pg_vector_db_engine,
            task_ids={initial_task_id},
            timeout_seconds=10.0,
        )
        logger.info("Initial indexing completed")

        # Also wait for embedding tasks to complete
        await wait_for_tasks_to_complete(
            pg_vector_db_engine,
            task_types={"embed_and_store_batch"},
            timeout_seconds=10.0,
        )
        logger.info("Embedding tasks completed")

        # Get document ID and count embeddings
        db = Database(engine=pg_vector_db_engine)
        doc_row = await db.fetch_one(
            select(DocumentRecord.id).where(
                DocumentRecord.source_id == unique_note_title
            )
        )
        assert doc_row is not None
        document_db_id = int(doc_row["id"])

        initial_embeddings_stmt = select(DocumentEmbeddingRecord.content).where(
            DocumentEmbeddingRecord.document_id == document_db_id
        )
        initial_contents = [
            row["content"] or "" for row in await db.fetch_all(initial_embeddings_stmt)
        ]
        initial_count = len(initial_contents)
        logger.info(f"Initial embeddings count: {initial_count}")
        assert any(initial_content in content for content in initial_contents), (
            f"No embedding for the initial content: {initial_contents}"
        )

        # --- Step 2: Update Note Content ---
        db_context = Database(engine=pg_vector_db_engine)
        result = await db_context.notes.add_or_update(
            title=unique_note_title,
            content=updated_content,
            write_policy=NoteWritePolicy.UNCONSTRAINED,
            provenance=NoteProvenanceStamp.internal(),
        )
        assert result.tier_lowered is None
        logger.info("Updated note content")

        # Wait for re-indexing task
        test_new_task_event.set()

        db = Database(engine=pg_vector_db_engine)
        select_update_task_stmt = (
            select(tasks_table.c.task_id)
            .where(
                tasks_table.c.task_type == "index_note",
                tasks_table.c.payload.cast(Text).like(f'%"note_id": {note_id}%'),
                tasks_table.c.task_id != initial_task_id,  # Exclude the initial task
            )
            .order_by(tasks_table.c.created_at.desc())
            .limit(1)
        )
        update_task_info = await db.fetch_one(select_update_task_stmt)
        assert update_task_info is not None, (
            f"Could not find re-indexing task for note ID {note_id}"
        )
        update_task_id = update_task_info["task_id"]
        logger.info(f"Found re-indexing task ID: {update_task_id}")

        # Wait for re-indexing to complete
        await wait_for_tasks_to_complete(
            pg_vector_db_engine,
            task_ids={update_task_id},
            timeout_seconds=10.0,
        )
        logger.info("Re-indexing completed")

        # Also wait for embedding tasks to complete
        await wait_for_tasks_to_complete(
            pg_vector_db_engine,
            task_types={"embed_and_store_batch"},
            timeout_seconds=10.0,
        )
        logger.info("Re-indexing embedding tasks completed")

        # --- Step 3: Verify Re-indexing Occurred ---
        db = Database(engine=pg_vector_db_engine)
        final_embeddings_stmt = select(DocumentEmbeddingRecord.content).where(
            DocumentEmbeddingRecord.document_id == document_db_id
        )
        final_contents = [
            row["content"] or "" for row in await db.fetch_all(final_embeddings_stmt)
        ]
        logger.info(f"Final embeddings count: {len(final_contents)}")

        assert len(final_contents) == initial_count, (
            f"Re-indexing should replace the {initial_count} embedding(s), "
            f"found {len(final_contents)}: {final_contents}"
        )
        assert not any(initial_content in content for content in final_contents), (
            f"Stale embedding for the initial content survived re-indexing: {final_contents}"
        )
        assert any(updated_content in content for content in final_contents), (
            f"No embedding for the updated content after re-indexing: {final_contents}"
        )

        # --- Step 4: Verify Updated Content is Searchable ---
        # Use a query that would match the updated content better
        query_embedding = mock_embedding_generator_notes.embedding_map.get(
            "__semantic_query_embedding__"
        )
        assert query_embedding is not None, "Query embedding not found"

        db = Database(engine=pg_vector_db_engine)
        search_results = await query_vector_store(
            db,
            VectorSearchQuery(
                search_type="hybrid",
                semantic_query="quantum entanglement",
                keywords="quantum entanglement",
                embedding_model=TEST_EMBEDDING_MODEL,
                limit=5,
                source_ids=[unique_note_title],
                read_policy=NoteReadPolicy.UNRESTRICTED,
            ),
            query_embedding=query_embedding,
        )

        assert len(search_results) > 0, "Updated note not found in search"
        result = search_results[0]

        # Verify the content contains the updated text
        embedding_content = result.get("embedding_source_content", "")
        assert (
            "Updated content" in embedding_content
            or "quantum computing" in embedding_content
        )
        logger.info("Verified updated content is searchable")

        logger.info("--- Note Update Re-indexing E2E Test Passed ---")

    finally:
        await cleanup_task_worker(
            worker_task,
            worker.shutdown_event,
            test_new_task_event,
            test_name="note_update_reindexing",
        )

        if document_db_id:
            try:
                db_cleanup = Database(engine=pg_vector_db_engine)
                await db_cleanup.execute(
                    delete(DocumentRecord).where(DocumentRecord.id == document_db_id)
                )
            except Exception as e:
                logger.warning(f"Cleanup error: {e}")

        if note_id:
            try:
                db_cleanup = Database(engine=pg_vector_db_engine)
                await db_cleanup.notes.delete(unique_note_title)
            except Exception as e:
                logger.warning(f"Note cleanup error: {e}")


@pytest.mark.asyncio
@pytest.mark.postgres
async def test_notes_indexing_graceful_degradation(
    pg_vector_db_engine: AsyncEngine,
    mock_embedding_generator_notes: MockEmbeddingGenerator,
) -> None:
    """
    Test that note text over the embedding size limit is stored without being
    embedded (graceful degradation), rather than failing the indexing task.
    """
    logger.info("\n--- Running Notes Indexing Graceful Degradation Test ---")

    # Create very large content that exceeds embedding limit
    LARGE_CONTENT = "This is a very large note. " * 2000  # ~30K chars
    unique_note_title = f"Large Note Test {uuid.uuid4()}"

    # Setup pipeline and indexer (same as main test)

    processors: list[ContentProcessor] = [
        EmbeddingDispatchProcessor(
            embedding_types_to_dispatch=["raw_note_text"],
        )
    ]

    pipeline = IndexingPipeline(
        processors=processors,
        config={},
    )
    notes_indexer = NotesIndexer(pipeline=pipeline)

    # Setup TaskWorker
    mock_chat_interface = RecordingChatInterface()

    worker = TaskWorker(
        processing_service=make_idle_processing_service(),
        chat_interface=mock_chat_interface,
        calendar_config={},
        timezone=ZoneInfo("UTC"),
        embedding_generator=mock_embedding_generator_notes,
        engine=pg_vector_db_engine,  # Pass the database engine
    )

    worker.register_task_handler("index_note", notes_indexer.handle_index_note)
    worker.register_task_handler("embed_and_store_batch", handle_embed_and_store_batch)

    test_new_task_event = asyncio.Event()
    worker_task = asyncio.create_task(worker.run(test_new_task_event))

    note_id = None
    document_db_id = None
    indexing_task_id = None

    try:
        # Create large note
        db_context = Database(engine=pg_vector_db_engine)
        result = await db_context.notes.add_or_update(
            title=unique_note_title,
            content=LARGE_CONTENT,
            write_policy=NoteWritePolicy.UNCONSTRAINED,
            provenance=NoteProvenanceStamp.internal(),
        )
        assert result.tier_lowered is None

        note_stmt = select(notes_table.c.id).where(
            notes_table.c.title == unique_note_title
        )
        note_row = await db_context.fetch_one(note_stmt)
        assert note_row is not None, "Note not found after creation"
        note_id = note_row["id"]
        logger.info(f"Created large note with ID: {note_id}")

        # The index_note task is enqueued in the same transaction as the note.
        db = Database(engine=pg_vector_db_engine)
        select_task_stmt = (
            select(tasks_table.c.task_id)
            .where(
                tasks_table.c.task_type == "index_note",
                tasks_table.c.payload.cast(Text).like(f'%"note_id": {note_id}%'),
            )
            .order_by(tasks_table.c.created_at.desc())
            .limit(1)
        )
        task_info = await db.fetch_one(select_task_stmt)
        assert task_info is not None, (
            f"Could not find indexing task for note ID {note_id}"
        )
        indexing_task_id = task_info["task_id"]
        logger.info(f"Found indexing task ID: {indexing_task_id}")

        # Wait for indexing task to complete
        test_new_task_event.set()
        await wait_for_tasks_to_complete(
            pg_vector_db_engine,
            task_ids={indexing_task_id},
            timeout_seconds=20.0,
        )
        logger.info(f"Indexing task {indexing_task_id} completed.")

        # The index_note handler enqueues its embed task before it completes.
        await wait_for_tasks_to_complete(
            pg_vector_db_engine,
            task_types={"embed_and_store_batch"},
            timeout_seconds=20.0,
        )

        # Verify document and embeddings
        db = Database(engine=pg_vector_db_engine)
        doc_row = await db.fetch_one(
            select(DocumentRecord.id).where(
                DocumentRecord.source_id == unique_note_title
            )
        )
        assert doc_row is not None
        document_db_id = int(doc_row["id"])

        # Check embeddings

        embeddings_stmt = select(
            DocumentEmbeddingRecord.embedding_type,
            DocumentEmbeddingRecord.embedding_model,
            DocumentEmbeddingRecord.content,
        ).where(DocumentEmbeddingRecord.document_id == document_db_id)
        embeddings = await db.fetch_all(embeddings_stmt)

        # Should have at least one embedding record
        assert len(embeddings) > 0

        # Find the raw_note_text embedding
        raw_note_embedding = None
        for emb in embeddings:
            if emb["embedding_type"] == "raw_note_text":
                raw_note_embedding = emb
                break

        assert raw_note_embedding is not None, "raw_note_text embedding not found"

        # Oversize text must be skipped before the embedder is called; the
        # text_only_error / text_only_empty_result labels would mean the
        # embedder was called and failed.
        assert raw_note_embedding["embedding_model"] == "text_only_too_long", (
            f"Expected oversize text to be stored without embedding, got model: "
            f"{raw_note_embedding['embedding_model']}"
        )

        stored_content = raw_note_embedding["content"]
        assert stored_content is not None
        assert unique_note_title in stored_content
        assert LARGE_CONTENT.strip() in stored_content

        logger.info("--- Notes Indexing Graceful Degradation Test Passed ---")

    finally:
        await cleanup_task_worker(
            worker_task,
            worker.shutdown_event,
            test_new_task_event,
            test_name="notes_indexing_graceful_degradation",
        )

        if document_db_id:
            try:
                db_cleanup = Database(engine=pg_vector_db_engine)
                await db_cleanup.execute(
                    delete(DocumentRecord).where(DocumentRecord.id == document_db_id)
                )
            except Exception as e:
                logger.warning(f"Document cleanup error: {e}")

        if note_id:
            try:
                db_cleanup = Database(engine=pg_vector_db_engine)
                await db_cleanup.notes.delete(unique_note_title)
            except Exception as e:
                logger.warning(f"Note cleanup error: {e}")

        if indexing_task_id:
            try:
                db_cleanup = Database(engine=pg_vector_db_engine)
                delete_stmt = tasks_table.delete().where(
                    tasks_table.c.task_id == indexing_task_id
                )
                await db_cleanup.execute(delete_stmt)
                logger.info(f"Cleaned up test task ID {indexing_task_id}")
            except Exception as cleanup_err:
                logger.warning(f"Error during task cleanup: {cleanup_err}")

        # Also clean up any embed_and_store_batch tasks
        if document_db_id:
            try:
                db_cleanup = Database(engine=pg_vector_db_engine)
                delete_embed_stmt = tasks_table.delete().where(
                    tasks_table.c.task_type == "embed_and_store_batch",
                    tasks_table.c.payload.cast(Text).like(
                        f'%"document_id": {document_db_id}%'
                    ),
                )
                result = await db_cleanup.execute(delete_embed_stmt)
                if result.rowcount > 0:
                    logger.info(
                        f"Cleaned up {result.rowcount} embed_and_store_batch tasks"
                    )
            except Exception as cleanup_err:
                logger.warning(f"Error during embed task cleanup: {cleanup_err}")
