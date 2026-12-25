"""Tests for the worker task cleanup handler."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import update

from family_assistant.plugins.ai_workers.tasks import handle_worker_task_cleanup
from family_assistant.storage.database import Database
from family_assistant.storage.repositories.worker_tasks import worker_tasks_table

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Sequence
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncEngine

    from family_assistant.storage.repositories.worker_tasks import QuietTime


@dataclass
class MinimalContext:
    """Minimal context for testing cleanup handler.

    Only includes the fields actually used by handle_worker_task_cleanup.
    """

    interface_type: str
    conversation_id: str
    user_name: str
    db_context: Database


@pytest.fixture
async def db_context(db_engine: AsyncEngine) -> AsyncGenerator[Database]:
    """Create a database context for testing."""
    context = Database(engine=db_engine)
    yield context


@pytest.fixture
def exec_context(db_context: Database) -> MinimalContext:
    """Create a minimal execution context for testing."""
    return MinimalContext(
        interface_type="test",
        conversation_id="test-conv-123",
        user_name="test_user",
        db_context=db_context,
    )


async def _backdate_task(db_context: Database, task_id: str, age: timedelta) -> None:
    """Set a task's created_at to (now - age)."""
    old_time = datetime.now(UTC) - age
    stmt = (
        update(worker_tasks_table)
        .where(worker_tasks_table.c.task_id == task_id)
        .values(created_at=old_time)
    )
    await db_context.execute(stmt)


def _make_task_directory(workspace: Path, task_id: str, *, age: timedelta) -> Path:
    """Lay out a task directory as spawn_worker does, then write a fresh output.

    The write lands inside ``output/``, so the task directory's own mtime stays
    ``age`` old however recently the worker wrote. Returns the output file.
    """
    task_dir = workspace / "tasks" / task_id
    output_file = task_dir / "output" / "nested" / "report.md"
    output_file.parent.mkdir(parents=True)
    output_file.write_text("still being written")
    old_time = (datetime.now(UTC) - age).timestamp()
    os.utime(task_dir, (old_time, old_time))
    return output_file


class TestWorkerTaskCleanup:
    """Tests for handle_worker_task_cleanup."""

    @pytest.mark.asyncio
    async def test_cleanup_database_records(
        self, exec_context: MinimalContext, db_context: Database
    ) -> None:
        """Test that cleanup deletes old terminal task records but keeps recent ones."""
        await db_context.worker_tasks.create_task(
            task_id="old-task-1",
            conversation_id="conv-1",
            interface_type="test",
            user_name="test_user",
            model="claude-3",
            task_description="Old task 1",
        )
        await db_context.worker_tasks.update_task_status(
            task_id="old-task-1", status="success"
        )
        await _backdate_task(db_context, "old-task-1", timedelta(hours=72))

        await db_context.worker_tasks.create_task(
            task_id="recent-task-1",
            conversation_id="conv-1",
            interface_type="test",
            user_name="test_user",
            model="claude-3",
            task_description="Recent task 1",
        )
        await db_context.worker_tasks.update_task_status(
            task_id="recent-task-1", status="success"
        )

        # MinimalContext is duck-type compatible with ToolExecutionContext for cleanup
        await handle_worker_task_cleanup(exec_context, {"retention_hours": 24})  # type: ignore[arg-type]  # MinimalContext duck-types ToolExecutionContext

        assert await db_context.worker_tasks.get_task("old-task-1") is None
        assert await db_context.worker_tasks.get_task("recent-task-1") is not None

    @pytest.mark.asyncio
    async def test_cleanup_uses_default_retention(
        self, exec_context: MinimalContext, db_context: Database
    ) -> None:
        """Test that cleanup with no explicit retention falls back to 48 hours."""
        await db_context.worker_tasks.create_task(
            task_id="task-36h",
            conversation_id="conv-1",
            interface_type="test",
            task_description="Task within default retention",
        )
        await db_context.worker_tasks.update_task_status(
            task_id="task-36h", status="success"
        )
        await _backdate_task(db_context, "task-36h", timedelta(hours=36))

        await db_context.worker_tasks.create_task(
            task_id="task-60h",
            conversation_id="conv-1",
            interface_type="test",
            task_description="Task past default retention",
        )
        await db_context.worker_tasks.update_task_status(
            task_id="task-60h", status="success"
        )
        await _backdate_task(db_context, "task-60h", timedelta(hours=60))

        # No retention_hours, no workspace_path, no processing_service:
        # exercises the DB-only path with the 48h default.
        await handle_worker_task_cleanup(exec_context, {})  # type: ignore[arg-type]  # MinimalContext duck-types ToolExecutionContext

        assert await db_context.worker_tasks.get_task("task-36h") is not None
        assert await db_context.worker_tasks.get_task("task-60h") is None

    @pytest.mark.asyncio
    async def test_cleanup_task_directories(
        self, exec_context: MinimalContext, tmp_path: Path
    ) -> None:
        """Test that cleanup removes old task directories."""
        # Create a mock tasks directory with old and new task dirs
        tasks_dir = tmp_path / "tasks"
        tasks_dir.mkdir()

        # Create an old task directory (set mtime to past)
        old_task_dir = tasks_dir / "worker-old-task"
        old_task_dir.mkdir()
        (old_task_dir / "prompt.md").write_text("old prompt")

        # Create a new task directory
        new_task_dir = tasks_dir / "worker-new-task"
        new_task_dir.mkdir()
        (new_task_dir / "prompt.md").write_text("new prompt")

        # Override workspace path in payload
        payload = {"retention_hours": 24, "workspace_path": str(tmp_path)}

        # Mock the old directory to have an old mtime
        old_time = (datetime.now(UTC) - timedelta(hours=48)).timestamp()
        os.utime(old_task_dir, (old_time, old_time))

        await handle_worker_task_cleanup(exec_context, payload)  # type: ignore[arg-type]  # MinimalContext duck-types ToolExecutionContext

        # Old task directory should be removed
        assert not old_task_dir.exists()

        # New task directory should still exist
        assert new_task_dir.exists()

    @pytest.mark.asyncio
    async def test_cleanup_handles_missing_tasks_dir(
        self, exec_context: MinimalContext, tmp_path: Path
    ) -> None:
        """Test that cleanup handles missing tasks directory gracefully."""
        # Workspace exists but tasks/ does not
        payload = {"workspace_path": str(tmp_path)}

        # Should not raise
        await handle_worker_task_cleanup(exec_context, payload)  # type: ignore[arg-type]  # MinimalContext duck-types ToolExecutionContext

    @pytest.mark.asyncio
    async def test_cleanup_leaves_the_workspace_alone_unless_named(
        self, exec_context: MinimalContext, tmp_path: Path
    ) -> None:
        """Only a payload the plugin seeded names the workspace to sweep.

        A cleanup task queued before the plugin was removed still runs, and
        must not sweep a shared workspace that no worker writes to any more.
        """
        old_task_dir = tmp_path / "tasks" / "not-a-worker"
        old_task_dir.mkdir(parents=True)
        old_time = (datetime.now(UTC) - timedelta(hours=96)).timestamp()
        os.utime(old_task_dir, (old_time, old_time))

        await handle_worker_task_cleanup(exec_context, {"retention_hours": 24})  # type: ignore[arg-type]  # MinimalContext duck-types ToolExecutionContext

        assert old_task_dir.exists()

    @pytest.mark.asyncio
    async def test_running_task_keeps_its_directory(
        self,
        exec_context: MinimalContext,
        db_context: Database,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A worker inside its timeout keeps its files past a short retention."""
        age = timedelta(minutes=90)
        for task_id, status in (("running", "running"), ("finished", "success")):
            await db_context.worker_tasks.create_task(
                task_id=task_id,
                conversation_id="conv-1",
                interface_type="test",
                task_description="Write a report",
                timeout_minutes=120,
            )
            await db_context.worker_tasks.update_task_status(
                task_id=task_id, status=status
            )
            await _backdate_task(db_context, task_id, age)
        running, finished, unrecorded = (
            _make_task_directory(tmp_path, name, age=age)
            for name in ("running", "finished", "unrecorded")
        )

        with caplog.at_level("INFO"):
            await handle_worker_task_cleanup(
                exec_context,  # type: ignore[arg-type]  # MinimalContext duck-types ToolExecutionContext
                {"retention_hours": 1, "workspace_path": str(tmp_path)},
            )

        assert await db_context.worker_tasks.get_task("running") is not None
        assert running.exists()
        assert not finished.exists()
        assert not unrecorded.exists()
        assert "deleted 1 database records, 2 task directories" in caplog.text

    @pytest.mark.asyncio
    async def test_failed_ownership_check_deletes_no_directory(
        self,
        exec_context: MinimalContext,
        db_context: Database,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Without the records there is no telling which directories are live."""
        output = _make_task_directory(tmp_path, "unknown", age=timedelta(hours=72))

        async def fail(task_ids: Sequence[str]) -> dict[str, QuietTime]:
            raise RuntimeError("database unavailable")

        repository = db_context.worker_tasks
        monkeypatch.setattr(repository, "get_quiet_times", fail)
        monkeypatch.setattr(
            type(db_context), "worker_tasks", property(lambda _self: repository)
        )

        with pytest.raises(RuntimeError, match="database unavailable"):
            await handle_worker_task_cleanup(
                exec_context,  # type: ignore[arg-type]  # MinimalContext duck-types ToolExecutionContext
                {"retention_hours": 48, "workspace_path": str(tmp_path)},
            )

        assert output.exists()
