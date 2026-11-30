"""Retention of voice call setup records."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from family_assistant.storage.database import Database


async def _create(db: Database, session_id: str, created_at: datetime) -> None:
    await db.voice_sessions.create(
        session_id=session_id,
        user_id="test_user",
        profile_id="default_assistant",
        model="gemini-3.8-live",
        live_config={},
        tool_names=[],
        session_time_line=None,
        timezone="UTC",
        system_instruction="instruction",
        created_at=created_at,
    )


@pytest.mark.asyncio
async def test_expire_old_clears_instructions_then_deletes_records(
    db_engine: AsyncEngine,
) -> None:
    db = Database(db_engine)
    now = datetime.now(UTC)
    await _create(db, "recent", now - timedelta(days=1))
    await _create(db, "week_old", now - timedelta(days=8))
    await _create(db, "ancient", now - timedelta(days=100))

    cleared, deleted = await db.voice_sessions.expire_old(
        instruction_cutoff=now - timedelta(days=7),
        record_cutoff=now - timedelta(days=90),
    )

    recent = await db.voice_sessions.get("recent")
    week_old = await db.voice_sessions.get("week_old")
    assert (cleared, deleted) == (2, 1)
    assert recent is not None and recent.system_instruction == "instruction"
    assert week_old is not None and week_old.system_instruction is None
    assert week_old.system_instruction_sha256 == recent.system_instruction_sha256
    assert await db.voice_sessions.get("ancient") is None
