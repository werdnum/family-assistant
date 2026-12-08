"""The document search query and the partial indexes that back it.

An index whose expression or predicate drifts from the query's is silently
ignored by the planner, and nothing else would notice: search stays correct and
just gets slower. So these tests check the plan, not only the results.
"""

import math
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from family_assistant.storage.database import Database
from family_assistant.storage.repositories.notes import NoteReadPolicy
from family_assistant.storage.vector import (
    CONTENT_FTS_INDEX_NAME,
    MESSAGE_TURN_EMBEDDING_TYPE,
    VECTOR_INDEX_NAME,
    add_document,
    add_embedding,
)
from family_assistant.storage.vector_search import (
    VectorSearchQuery,
    build_search_statement,
    query_vector_store,
)

MODEL = "gemini/gemini-embedding-001"
# Past the widest HNSW candidate list a limit-1 search asks for (see
# _hnsw_ef_search), so an index scan alone would return only hidden rows.
_HIDDEN_NEIGHBOURS = 220
# Enough rows that a rescanned candidate step would show as many loops.
_NESTED_LOOP_ROWS = 50


def _unit_vector(axis: int) -> list[float]:
    vector = [0.0] * 1536
    vector[axis] = 1.0
    return vector


@dataclass
class _Doc:
    source_type: str
    source_id: str
    title: str | None
    source_uri: str | None = None
    created_at: datetime | None = datetime(2026, 1, 1, tzinfo=UTC)
    # ast-grep-ignore: no-dict-any - document metadata is free-form JSON
    metadata: dict[str, Any] | None = None
    file_path: str | None = None
    visibility_labels: list[str] | None = None
    id: int | None = None


async def _seed(db: Database) -> None:
    passport = await add_document(db, _Doc("note", "note:passport", "Passport renewal"))
    await add_embedding(
        db,
        passport,
        0,
        "content_chunk",
        _unit_vector(0),
        MODEL,
        content="Renew the passport before the trip",
    )
    groceries = await add_document(db, _Doc("note", "note:groceries", "Groceries"))
    await add_embedding(
        db,
        groceries,
        0,
        "content_chunk",
        _unit_vector(1),
        MODEL,
        content="Milk, eggs and bread",
    )
    # A placeholder for text that could not be embedded: one dimension, so a
    # distance against a 1536-dimension query would raise if it were compared.
    await add_embedding(
        db,
        groceries,
        1,
        "content_chunk",
        [0.0],
        "text_only_too_long",
        content="Passport photos, a very long list",
    )
    chat = await add_document(
        db, _Doc("message_history", "message_turn:t1", "Chat about passports")
    )
    await add_embedding(
        db,
        chat,
        0,
        MESSAGE_TURN_EMBEDDING_TYPE,
        _unit_vector(0),
        MODEL,
        content="We talked about the passport",
    )


def _query(
    search_type: Literal["semantic", "keyword", "hybrid"] = "hybrid",
) -> VectorSearchQuery:
    return VectorSearchQuery(
        search_type=search_type,
        semantic_query="passport",
        keywords="passport",
        embedding_model=MODEL,
        limit=5,
        read_policy=NoteReadPolicy.UNRESTRICTED,
    )


async def _plan(engine: AsyncEngine, *, approximate: bool) -> str:
    statement = build_search_statement(
        _query(), _unit_vector(0), is_sqlite=False, approximate=approximate
    )
    assert statement is not None
    async with engine.connect() as conn:
        # A table this small is cheapest to scan; forbid that, so the plan
        # shows whether the indexes are usable at all.
        await conn.execute(text("SET enable_seqscan = off"))
        plan_rows = await conn.execute(
            text(f"EXPLAIN {statement.sql}"), statement.params
        )
        return "\n".join(plan_rows.scalars().all())


@pytest.mark.asyncio
@pytest.mark.postgres
async def test_document_search_plan_uses_both_indexes(
    pg_vector_db_engine: AsyncEngine,
) -> None:
    await _seed(Database(engine=pg_vector_db_engine))

    plan = await _plan(pg_vector_db_engine, approximate=True)

    assert VECTOR_INDEX_NAME in plan, plan
    assert CONTENT_FTS_INDEX_NAME in plan, plan


@pytest.mark.asyncio
@pytest.mark.postgres
async def test_each_index_scan_runs_once_even_under_a_nested_loop(
    pg_vector_db_engine: AsyncEngine,
) -> None:
    """The candidate steps are computed once, whatever join the planner picks.

    In production the planner, estimating one candidate row, put the vector
    step on the inner side of a nested loop and reran the HNSW scan for every
    embedding row, past the statement timeout. Forcing that join shape here
    shows the scans still run once.
    """
    db = Database(engine=pg_vector_db_engine)
    for index in range(_NESTED_LOOP_ROWS):
        doc_id = await add_document(db, _Doc("note", f"note:{index}", f"Note {index}"))
        await add_embedding(
            db,
            doc_id,
            0,
            "content_chunk",
            [math.cos(index), math.sin(index)] + [0.0] * 1534,
            MODEL,
            content=f"Passport note number {index}",
        )
    statement = build_search_statement(
        _query(), _unit_vector(0), is_sqlite=False, approximate=True
    )
    assert statement is not None and statement.ef_search is not None

    async with pg_vector_db_engine.connect() as conn:
        await conn.execute(text("ANALYZE document_embeddings"))
        for setting in (
            "enable_seqscan",
            "enable_hashjoin",
            "enable_mergejoin",
            "enable_material",
        ):
            await conn.execute(text(f"SET {setting} = off"))
        await conn.execute(text(f"SET hnsw.ef_search = {statement.ef_search:d}"))
        plan_rows = await conn.execute(
            text(f"EXPLAIN ANALYZE {statement.sql}"), statement.params
        )
        plan = list(plan_rows.scalars().all())

    index_scans = [
        line
        for line in plan
        if VECTOR_INDEX_NAME in line or CONTENT_FTS_INDEX_NAME in line
    ]
    assert len(index_scans) == 2, "\n".join(plan)
    assert all(line.rstrip().endswith("loops=1)") for line in index_scans), "\n".join(
        plan
    )


@pytest.mark.asyncio
@pytest.mark.postgres
async def test_exact_search_plan_stays_off_the_vector_index(
    pg_vector_db_engine: AsyncEngine,
) -> None:
    """A filtered HNSW scan can run out of candidates, so exact must not use it."""
    await _seed(Database(engine=pg_vector_db_engine))

    plan = await _plan(pg_vector_db_engine, approximate=False)

    assert VECTOR_INDEX_NAME not in plan, plan


@pytest.mark.asyncio
@pytest.mark.postgres
async def test_search_finds_visible_rows_beyond_the_index_candidate_budget(
    pg_vector_db_engine: AsyncEngine,
) -> None:
    """More near neighbours than the HNSW candidate list, none of them visible.

    On pgvector 0.5.1 (production) the index scan stops after ``ef_search``
    candidates, so without the exact fallback this returns nothing. The test
    server's pgvector may return more from the scan, so this pins the outcome
    rather than proving the truncation.
    """
    db = Database(engine=pg_vector_db_engine)
    near = [1.0] + [0.0] * 1535
    for index in range(_HIDDEN_NEIGHBOURS):
        doc_id = await add_document(
            db,
            _Doc(
                "note",
                f"note:hidden-{index}",
                f"Hidden {index}",
                visibility_labels=["private"],
            ),
        )
        await add_embedding(db, doc_id, 0, "content_chunk", near, MODEL)
    visible = await add_document(db, _Doc("note", "note:visible", "Visible"))
    await add_embedding(db, visible, 0, "content_chunk", _unit_vector(1), MODEL)
    query = VectorSearchQuery(
        search_type="semantic",
        semantic_query="anything",
        embedding_model=MODEL,
        limit=1,
        read_policy=NoteReadPolicy(grants=frozenset()),
    )

    results = await query_vector_store(db, query, near)

    assert [row["source_id"] for row in results] == ["note:visible"]


@pytest.mark.asyncio
@pytest.mark.postgres
@pytest.mark.parametrize("search_type", ["semantic", "keyword", "hybrid"])
async def test_document_search_skips_chat_turns_and_placeholders(
    pg_vector_db_engine: AsyncEngine,
    search_type: Literal["semantic", "keyword", "hybrid"],
) -> None:
    db = Database(engine=pg_vector_db_engine)
    await _seed(db)

    results = await query_vector_store(db, _query(search_type), _unit_vector(0))

    source_ids = [row["source_id"] for row in results]
    assert source_ids[0] == "note:passport"
    assert "message_turn:t1" not in source_ids
    assert all(row["embedding_type"] != MESSAGE_TURN_EMBEDDING_TYPE for row in results)


@pytest.mark.asyncio
@pytest.mark.postgres
async def test_message_history_search_still_finds_chat_turns(
    pg_vector_db_engine: AsyncEngine,
) -> None:
    db = Database(engine=pg_vector_db_engine)
    await _seed(db)
    query = VectorSearchQuery(
        search_type="hybrid",
        semantic_query="passport",
        keywords="passport",
        embedding_model=MODEL,
        source_types=["message_history"],
        source_ids=["message_turn:t1"],
        embedding_types=[MESSAGE_TURN_EMBEDDING_TYPE],
        limit=5,
        read_policy=NoteReadPolicy.UNRESTRICTED,
    )

    results = await query_vector_store(db, query, _unit_vector(0))

    assert [row["source_id"] for row in results] == ["message_turn:t1"]
