"""Unit tests for message history live updates functionality."""

from collections.abc import AsyncGenerator
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncEngine

from family_assistant.llm.messages import UserMessage
from family_assistant.storage.base import (
    create_engine_with_sqlite_optimizations,
    metadata,
)
from family_assistant.storage.database import Database
from tests.conftest import check_db_engine_invariants

# Use an in-memory SQLite database for unit tests
TEST_DATABASE_URL = "sqlite+aiosqlite:///:memory:"


@pytest_asyncio.fixture(scope="function")
async def db_engine() -> AsyncGenerator[AsyncEngine]:
    """Creates an in-memory SQLite engine and sets up the schema for each test function."""
    engine = create_engine_with_sqlite_optimizations(TEST_DATABASE_URL, instrument=True)
    # ast-grep-ignore: no-raw-transaction-management - test fixture setup, outside the application transaction model
    async with engine.begin() as conn:
        await conn.run_sync(metadata.create_all)

    yield engine

    await check_db_engine_invariants(
        engine, "test_message_history_live_updates db_engine"
    )
    await engine.dispose()


@pytest.fixture
def db_context(db_engine: AsyncEngine) -> Database:
    """Provides an *entered* Database instance for interacting with the test database."""
    return Database(engine=db_engine, base_delay=0.01)


@pytest.mark.asyncio
async def test_persisted_user_message_requires_authorship_stamp(
    db_context: Database,
) -> None:
    with pytest.raises(ValueError, match="requires authorship_taint_metadata"):
        await db_context.message_history.add_message(
            UserMessage(content="hello"),
            interface_type="web",
            conversation_id="conv-1",
            timestamp=datetime.now(UTC),
            user_id="alice",
        )
