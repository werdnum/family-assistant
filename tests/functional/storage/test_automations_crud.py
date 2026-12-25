"""Functional tests for schedule automations repository CRUD operations."""

import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine

from family_assistant.storage.database import Database, DatabaseTransaction
from family_assistant.storage.datetime_utils import normalize_datetime
from family_assistant.storage.repositories.schedule_automations import (
    ScheduleAutomationsRepository,
)
from family_assistant.storage.schedule_automations import schedule_automations_table
from family_assistant.storage.tasks import TaskPriority, tasks_table
from family_assistant.storage.types import ActionConfig
from family_assistant.task_worker import (
    SCHEDULE_AUTOMATION_ADVANCE_OUTBOX_KEY,
    SCHEDULE_AUTOMATION_ADVANCE_TASK_TYPE,
)


@pytest_asyncio.fixture(scope="function")
async def db_context(db_engine: AsyncEngine) -> AsyncGenerator[Database]:
    """
    Provides an entered Database for repository tests.

    Uses the standard db_engine fixture from conftest.py which automatically:
    - Creates a unique database for each test
    - Supports both SQLite and PostgreSQL via --postgres flag
    - Ensures complete test isolation
    """
    db_ctx = Database(engine=db_engine)
    yield db_ctx


class TestScheduleAutomationsRepository:
    """Tests for ScheduleAutomationsRepository CRUD operations."""

    @pytest.mark.asyncio
    async def test_create_schedule_automation(self, db_context: Database) -> None:
        """Test creating a schedule automation."""
        conversation_id = str(uuid.uuid4())

        automation_id = await db_context.schedule_automations.create(
            name="Daily Summary",
            recurrence_rule="FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
            action_type="wake_llm",
            action_config={"context": "Please send daily summary"},
            conversation_id=conversation_id,
            interface_type="telegram",
            description="Daily morning summary",
            timezone=ZoneInfo("UTC"),
        )

        assert automation_id > 0

        # Verify automation was created
        automation = await db_context.schedule_automations.get_by_id(automation_id)
        assert automation is not None
        assert automation["name"] == "Daily Summary"
        assert automation["recurrence_rule"] == "FREQ=DAILY;BYHOUR=9;BYMINUTE=0"
        assert automation["action_type"] == "wake_llm"
        assert automation["action_config"].get("context") == "Please send daily summary"
        assert automation["conversation_id"] == conversation_id
        assert automation["description"] == "Daily morning summary"
        assert automation["enabled"] is True
        assert automation["execution_count"] == 0
        assert automation["next_scheduled_at"] is not None

    @pytest.mark.asyncio
    async def test_create_schedule_automation_with_script(
        self, db_context: Database
    ) -> None:
        """Test creating a schedule automation with script action."""
        conversation_id = str(uuid.uuid4())

        automation_id = await db_context.schedule_automations.create(
            name="Weekly Report",
            recurrence_rule="FREQ=WEEKLY;BYDAY=MO;BYHOUR=10",
            action_type="script",
            action_config={
                "script_code": "print('Weekly report')",
                "task_name": "Weekly Report",
            },
            conversation_id=conversation_id,
            interface_type="telegram",
            timezone=ZoneInfo("UTC"),
        )

        assert automation_id > 0

        # Verify automation was created
        automation = await db_context.schedule_automations.get_by_id(automation_id)
        assert automation is not None
        assert automation["action_type"] == "script"
        assert (
            automation["action_config"].get("script_code") == "print('Weekly report')"
        )

    @pytest.mark.asyncio
    async def test_create_with_invalid_rrule(self, db_context: Database) -> None:
        """Test creating automation with invalid RRULE raises ValueError."""
        conversation_id = str(uuid.uuid4())

        with pytest.raises(ValueError, match="Invalid RRULE"):
            await db_context.schedule_automations.create(
                name="Bad Rule",
                recurrence_rule="INVALID_RRULE",
                action_type="wake_llm",
                action_config={"context": "test"},
                conversation_id=conversation_id,
                timezone=ZoneInfo("UTC"),
            )

    @pytest.mark.asyncio
    async def test_create_with_invalid_action_type(self, db_context: Database) -> None:
        """Test creating automation with invalid action_type raises ValueError."""
        conversation_id = str(uuid.uuid4())

        with pytest.raises(ValueError, match="Invalid action_type"):
            await db_context.schedule_automations.create(
                name="Bad Action",
                recurrence_rule="FREQ=DAILY;BYHOUR=9",
                action_type="invalid_action",
                action_config={"context": "test"},
                conversation_id=conversation_id,
                timezone=ZoneInfo("UTC"),
            )

    @pytest.mark.asyncio
    async def test_create_duplicate_name_in_conversation(
        self, db_context: Database
    ) -> None:
        """Test creating automation with duplicate name in same conversation fails."""
        conversation_id = str(uuid.uuid4())

        # Create first automation
        await db_context.schedule_automations.create(
            name="Unique Name",
            recurrence_rule="FREQ=DAILY;BYHOUR=9",
            action_type="wake_llm",
            action_config={"context": "test"},
            conversation_id=conversation_id,
            timezone=ZoneInfo("UTC"),
        )

        # Try to create second with same name
        with pytest.raises(
            ValueError,
            match="A schedule automation named 'Unique Name' already exists",
        ):
            await db_context.schedule_automations.create(
                name="Unique Name",
                recurrence_rule="FREQ=DAILY;BYHOUR=10",
                action_type="wake_llm",
                action_config={"context": "test2"},
                conversation_id=conversation_id,
                timezone=ZoneInfo("UTC"),
            )

    @pytest.mark.asyncio
    async def test_create_same_name_different_conversations(
        self, db_context: Database
    ) -> None:
        """Test creating automation with same name in different conversations succeeds."""
        conv1 = str(uuid.uuid4())
        conv2 = str(uuid.uuid4())

        # Create in first conversation
        id1 = await db_context.schedule_automations.create(
            name="Same Name",
            recurrence_rule="FREQ=DAILY;BYHOUR=9",
            action_type="wake_llm",
            action_config={"context": "test1"},
            conversation_id=conv1,
            timezone=ZoneInfo("UTC"),
        )

        # Create in second conversation - should succeed
        id2 = await db_context.schedule_automations.create(
            name="Same Name",
            recurrence_rule="FREQ=DAILY;BYHOUR=10",
            action_type="wake_llm",
            action_config={"context": "test2"},
            conversation_id=conv2,
            timezone=ZoneInfo("UTC"),
        )

        assert id1 != id2

    @pytest.mark.asyncio
    async def test_get_by_id(self, db_context: Database) -> None:
        """Test retrieving automation by ID."""
        conversation_id = str(uuid.uuid4())

        automation_id = await db_context.schedule_automations.create(
            name="Test Auto",
            recurrence_rule="FREQ=DAILY;BYHOUR=9",
            action_type="wake_llm",
            action_config={"context": "test"},
            conversation_id=conversation_id,
            timezone=ZoneInfo("UTC"),
        )

        # Get without conversation filter
        automation = await db_context.schedule_automations.get_by_id(automation_id)
        assert automation is not None
        assert automation["id"] == automation_id
        assert automation["name"] == "Test Auto"

        # Get with conversation filter
        automation = await db_context.schedule_automations.get_by_id(
            automation_id, conversation_id
        )
        assert automation is not None

        # Get with wrong conversation
        automation = await db_context.schedule_automations.get_by_id(
            automation_id, "wrong_conversation"
        )
        assert automation is None

    @pytest.mark.asyncio
    async def test_get_by_name(self, db_context: Database) -> None:
        """Test retrieving automation by name."""
        conversation_id = str(uuid.uuid4())

        await db_context.schedule_automations.create(
            name="Named Auto",
            recurrence_rule="FREQ=DAILY;BYHOUR=9",
            action_type="wake_llm",
            action_config={"context": "test"},
            conversation_id=conversation_id,
            timezone=ZoneInfo("UTC"),
        )

        # Get by name
        automation = await db_context.schedule_automations.get_by_name(
            "Named Auto", conversation_id
        )
        assert automation is not None
        assert automation["name"] == "Named Auto"

        # Get with wrong conversation
        automation = await db_context.schedule_automations.get_by_name(
            "Named Auto", "wrong_conversation"
        )
        assert automation is None

        # Get nonexistent name
        automation = await db_context.schedule_automations.get_by_name(
            "Nonexistent", conversation_id
        )
        assert automation is None

    @pytest.mark.asyncio
    async def test_list_all(self, db_context: Database) -> None:
        """Test listing all automations for a conversation."""
        conv1 = str(uuid.uuid4())
        conv2 = str(uuid.uuid4())

        # Create automations in conv1
        await db_context.schedule_automations.create(
            name="Auto 1",
            recurrence_rule="FREQ=DAILY;BYHOUR=9",
            action_type="wake_llm",
            action_config={"context": "test1"},
            conversation_id=conv1,
            timezone=ZoneInfo("UTC"),
        )
        await db_context.schedule_automations.create(
            name="Auto 2",
            recurrence_rule="FREQ=DAILY;BYHOUR=10",
            action_type="wake_llm",
            action_config={"context": "test2"},
            conversation_id=conv1,
            timezone=ZoneInfo("UTC"),
        )

        # Create automation in conv2
        await db_context.schedule_automations.create(
            name="Auto 3",
            recurrence_rule="FREQ=DAILY;BYHOUR=11",
            action_type="wake_llm",
            action_config={"context": "test3"},
            conversation_id=conv2,
            timezone=ZoneInfo("UTC"),
        )

        # List conv1 automations
        automations = await db_context.schedule_automations.list_all(conv1)
        assert len(automations) == 2
        assert all(a["conversation_id"] == conv1 for a in automations)

        # List conv2 automations
        automations = await db_context.schedule_automations.list_all(conv2)
        assert len(automations) == 1
        assert automations[0]["name"] == "Auto 3"

    @pytest.mark.asyncio
    async def test_list_all_enabled_only(self, db_context: Database) -> None:
        """Test listing only enabled automations."""
        conversation_id = str(uuid.uuid4())

        # Create enabled automation
        await db_context.schedule_automations.create(
            name="Enabled Auto",
            recurrence_rule="FREQ=DAILY;BYHOUR=9",
            action_type="wake_llm",
            action_config={"context": "test1"},
            conversation_id=conversation_id,
            enabled=True,
            timezone=ZoneInfo("UTC"),
        )

        # Create disabled automation
        id2 = await db_context.schedule_automations.create(
            name="Disabled Auto",
            recurrence_rule="FREQ=DAILY;BYHOUR=10",
            action_type="wake_llm",
            action_config={"context": "test2"},
            conversation_id=conversation_id,
            enabled=True,
            timezone=ZoneInfo("UTC"),
        )
        # Disable it
        await db_context.schedule_automations.update_enabled(
            id2,
            conversation_id,
            enabled=False,
            timezone=ZoneInfo("UTC"),
        )

        # List all
        automations = await db_context.schedule_automations.list_all(conversation_id)
        assert len(automations) == 2

        # List enabled only
        automations = await db_context.schedule_automations.list_all(
            conversation_id, enabled_only=True
        )
        assert len(automations) == 1
        assert automations[0]["name"] == "Enabled Auto"

    @pytest.mark.asyncio
    async def test_update_enabled(self, db_context: Database) -> None:
        """Test enabling/disabling automation."""
        conversation_id = str(uuid.uuid4())

        automation_id = await db_context.schedule_automations.create(
            name="Toggle Auto",
            recurrence_rule="FREQ=DAILY;BYHOUR=9",
            action_type="wake_llm",
            action_config={"context": "test"},
            conversation_id=conversation_id,
            enabled=True,
            timezone=ZoneInfo("UTC"),
        )

        # Verify initially enabled
        automation = await db_context.schedule_automations.get_by_id(automation_id)
        assert automation is not None
        assert automation["enabled"] is True

        # Disable
        result = await db_context.schedule_automations.update_enabled(
            automation_id,
            conversation_id,
            enabled=False,
            timezone=ZoneInfo("UTC"),
        )
        assert result is True

        automation = await db_context.schedule_automations.get_by_id(automation_id)
        assert automation is not None
        assert automation["enabled"] is False

        # Re-enable
        result = await db_context.schedule_automations.update_enabled(
            automation_id,
            conversation_id,
            enabled=True,
            timezone=ZoneInfo("UTC"),
        )
        assert result is True

        automation = await db_context.schedule_automations.get_by_id(automation_id)
        assert automation is not None
        assert automation["enabled"] is True

    @pytest.mark.asyncio
    async def test_update_enabled_wrong_conversation(
        self, db_context: Database
    ) -> None:
        """Test updating enabled status with wrong conversation returns False."""
        conversation_id = str(uuid.uuid4())

        automation_id = await db_context.schedule_automations.create(
            name="Test Auto",
            recurrence_rule="FREQ=DAILY;BYHOUR=9",
            action_type="wake_llm",
            action_config={"context": "test"},
            conversation_id=conversation_id,
            timezone=ZoneInfo("UTC"),
        )

        # Try to update with wrong conversation
        result = await db_context.schedule_automations.update_enabled(
            automation_id,
            "wrong_conversation",
            enabled=False,
            timezone=ZoneInfo("UTC"),
        )
        assert result is False

    @pytest.mark.asyncio
    async def test_update_name(self, db_context: Database) -> None:
        """Test updating automation name."""
        conversation_id = str(uuid.uuid4())

        automation_id = await db_context.schedule_automations.create(
            name="Original Name",
            recurrence_rule="FREQ=DAILY;BYHOUR=9",
            action_type="wake_llm",
            action_config={"context": "test"},
            conversation_id=conversation_id,
            timezone=ZoneInfo("UTC"),
        )

        # Update name
        result = await db_context.schedule_automations.update(
            automation_id,
            conversation_id,
            name="New Name",
            timezone=ZoneInfo("UTC"),
        )
        assert result is True

        automation = await db_context.schedule_automations.get_by_id(automation_id)
        assert automation is not None
        assert automation["name"] == "New Name"

    @pytest.mark.asyncio
    async def test_update_description(self, db_context: Database) -> None:
        """Test updating automation description."""
        conversation_id = str(uuid.uuid4())

        automation_id = await db_context.schedule_automations.create(
            name="Test Auto",
            recurrence_rule="FREQ=DAILY;BYHOUR=9",
            action_type="wake_llm",
            action_config={"context": "test"},
            conversation_id=conversation_id,
            description="Old description",
            timezone=ZoneInfo("UTC"),
        )

        # Update description
        result = await db_context.schedule_automations.update(
            automation_id,
            conversation_id,
            description="New description",
            timezone=ZoneInfo("UTC"),
        )
        assert result is True

        automation = await db_context.schedule_automations.get_by_id(automation_id)
        assert automation is not None
        assert automation["description"] == "New description"

        # Clear description (set to None)
        result = await db_context.schedule_automations.update(
            automation_id,
            conversation_id,
            description=None,
            timezone=ZoneInfo("UTC"),
        )
        assert result is True

        automation = await db_context.schedule_automations.get_by_id(automation_id)
        assert automation is not None
        assert automation["description"] is None

    @pytest.mark.asyncio
    async def test_update_action_config(self, db_context: Database) -> None:
        """Test updating automation action configuration."""
        conversation_id = str(uuid.uuid4())

        automation_id = await db_context.schedule_automations.create(
            name="Test Auto",
            recurrence_rule="FREQ=DAILY;BYHOUR=9",
            action_type="wake_llm",
            action_config={"context": "old context"},
            conversation_id=conversation_id,
            timezone=ZoneInfo("UTC"),
        )

        # Update action config
        new_config = {"context": "new context"}
        result = await db_context.schedule_automations.update(
            automation_id,
            conversation_id,
            action_config=new_config,
            timezone=ZoneInfo("UTC"),
        )
        assert result is True

        automation = await db_context.schedule_automations.get_by_id(automation_id)
        assert automation is not None
        assert automation["action_config"].get("context") == "new context"

    @pytest.mark.asyncio
    async def test_update_recurrence_rule(self, db_context: Database) -> None:
        """Test updating recurrence rule recalculates next_scheduled_at."""
        conversation_id = str(uuid.uuid4())

        automation_id = await db_context.schedule_automations.create(
            name="Test Auto",
            recurrence_rule="FREQ=DAILY;BYHOUR=9",
            action_type="wake_llm",
            action_config={"context": "test"},
            conversation_id=conversation_id,
            timezone=ZoneInfo("UTC"),
        )

        before_update = datetime.now(UTC)
        result = await db_context.schedule_automations.update(
            automation_id,
            conversation_id,
            recurrence_rule="FREQ=DAILY;BYHOUR=15",
            timezone=ZoneInfo("UTC"),
        )
        assert result is True

        automation = await db_context.schedule_automations.get_by_id(automation_id)
        assert automation is not None
        assert automation["recurrence_rule"] == "FREQ=DAILY;BYHOUR=15"
        next_at = automation["next_scheduled_at"]
        assert next_at is not None
        assert next_at.astimezone(UTC).hour == 15
        assert before_update < next_at <= datetime.now(UTC) + timedelta(days=1)

    @pytest.mark.asyncio
    async def test_update_recurrence_rule_invalid(self, db_context: Database) -> None:
        """Test updating with invalid RRULE raises ValueError."""
        conversation_id = str(uuid.uuid4())

        automation_id = await db_context.schedule_automations.create(
            name="Test Auto",
            recurrence_rule="FREQ=DAILY;BYHOUR=9",
            action_type="wake_llm",
            action_config={"context": "test"},
            conversation_id=conversation_id,
            timezone=ZoneInfo("UTC"),
        )

        # Try to update with invalid RRULE
        with pytest.raises(ValueError, match="Invalid RRULE"):
            await db_context.schedule_automations.update(
                automation_id,
                conversation_id,
                recurrence_rule="INVALID",
                timezone=ZoneInfo("UTC"),
            )

    @pytest.mark.asyncio
    async def test_update_name_collision(self, db_context: Database) -> None:
        """Test updating automation name to an existing name fails."""
        conversation_id = str(uuid.uuid4())

        # Create first automation
        await db_context.schedule_automations.create(
            name="First Auto",
            recurrence_rule="FREQ=DAILY;BYHOUR=9",
            action_type="wake_llm",
            action_config={"context": "test1"},
            conversation_id=conversation_id,
            timezone=ZoneInfo("UTC"),
        )

        # Create second automation
        auto2_id = await db_context.schedule_automations.create(
            name="Second Auto",
            recurrence_rule="FREQ=DAILY;BYHOUR=10",
            action_type="wake_llm",
            action_config={"context": "test2"},
            conversation_id=conversation_id,
            timezone=ZoneInfo("UTC"),
        )

        # Try to rename second automation to first automation's name
        # This should fail due to unique constraint
        with pytest.raises((ValueError, IntegrityError)):
            await db_context.schedule_automations.update(
                auto2_id,
                conversation_id,
                name="First Auto",
                timezone=ZoneInfo("UTC"),
            )

    @pytest.mark.asyncio
    async def test_update_wrong_conversation(self, db_context: Database) -> None:
        """Test updating with wrong conversation returns False."""
        conversation_id = str(uuid.uuid4())

        automation_id = await db_context.schedule_automations.create(
            name="Test Auto",
            recurrence_rule="FREQ=DAILY;BYHOUR=9",
            action_type="wake_llm",
            action_config={"context": "test"},
            conversation_id=conversation_id,
            timezone=ZoneInfo("UTC"),
        )

        # Try to update with wrong conversation
        result = await db_context.schedule_automations.update(
            automation_id,
            "wrong_conversation",
            name="New Name",
            timezone=ZoneInfo("UTC"),
        )
        assert result is False

    @pytest.mark.asyncio
    async def test_delete(self, db_context: Database) -> None:
        """Test deleting automation."""
        conversation_id = str(uuid.uuid4())

        automation_id = await db_context.schedule_automations.create(
            name="Test Auto",
            recurrence_rule="FREQ=DAILY;BYHOUR=9",
            action_type="wake_llm",
            action_config={"context": "test"},
            conversation_id=conversation_id,
            timezone=ZoneInfo("UTC"),
        )

        # Verify exists
        automation = await db_context.schedule_automations.get_by_id(automation_id)
        assert automation is not None

        # Delete
        result = await db_context.schedule_automations.delete(
            automation_id, conversation_id
        )
        assert result is True

        # Verify deleted
        automation = await db_context.schedule_automations.get_by_id(automation_id)
        assert automation is None

    @pytest.mark.asyncio
    async def test_delete_failure_leaves_the_queued_task_alive(
        self,
        db_context: Database,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A delete that fails after cancelling tasks undoes the cancellation.

        Otherwise the automation survives with every queued task cancelled:
        present in the listing, and permanently dead.
        """
        conversation_id = str(uuid.uuid4())

        automation_id = await db_context.schedule_automations.create(
            name="Test Auto",
            recurrence_rule="FREQ=DAILY;BYHOUR=9",
            action_type="wake_llm",
            action_config={"context": "test"},
            conversation_id=conversation_id,
            timezone=ZoneInfo("UTC"),
        )

        real_cancel = ScheduleAutomationsRepository._cancel_pending_tasks

        async def cancel_then_fail(
            self: ScheduleAutomationsRepository,
            automation_id: int,
            db: DatabaseTransaction,
        ) -> int:
            await real_cancel(self, automation_id, db)
            raise RuntimeError("delete interrupted")

        monkeypatch.setattr(
            ScheduleAutomationsRepository, "_cancel_pending_tasks", cancel_then_fail
        )

        with pytest.raises(RuntimeError, match="delete interrupted"):
            await db_context.schedule_automations.delete(automation_id, conversation_id)

        monkeypatch.undo()

        automation = await db_context.schedule_automations.get_by_id(automation_id)
        assert automation is not None
        rows = await db_context.fetch_all(
            select(tasks_table).where(
                tasks_table.c.payload["automation_id"].as_string() == str(automation_id)
            )
        )
        assert rows, "the automation's task should still be queued"
        assert all(row["status"] == "pending" for row in rows)

    @pytest.mark.asyncio
    async def test_rejected_update_leaves_the_original_task_queued(
        self,
        db_context: Database,
    ) -> None:
        """An edit the database rejects undoes the queue re-sync it did first.

        The name collision is real, not injected: the re-sync (cancel the old
        task, enqueue one built from the new config) runs before the UPDATE
        that the unique constraint refuses. Without a shared transaction the
        automation keeps its old configuration while the queue holds a task
        built from the rejected one.
        """
        conversation_id = str(uuid.uuid4())

        await db_context.schedule_automations.create(
            name="First Auto",
            recurrence_rule="FREQ=DAILY;BYHOUR=9",
            action_type="wake_llm",
            action_config={"context": "first"},
            conversation_id=conversation_id,
            timezone=ZoneInfo("UTC"),
        )
        automation_id = await db_context.schedule_automations.create(
            name="Second Auto",
            recurrence_rule="FREQ=DAILY;BYHOUR=10",
            action_type="wake_llm",
            action_config={"context": "original"},
            conversation_id=conversation_id,
            timezone=ZoneInfo("UTC"),
        )
        original_tasks = await self._automation_tasks(db_context, automation_id)
        assert original_tasks, "creating the automation should queue a task"

        # Changing action_config forces the queue re-sync; the colliding name
        # is what makes the UPDATE that follows it fail.
        with pytest.raises((ValueError, IntegrityError)):
            await db_context.schedule_automations.update(
                automation_id,
                conversation_id,
                name="First Auto",
                action_config={"context": "rewritten"},
                timezone=ZoneInfo("UTC"),
            )

        automation = await db_context.schedule_automations.get_by_id(automation_id)
        assert automation is not None
        assert automation["name"] == "Second Auto"
        assert automation["action_config"].get("context") == "original"
        assert await self._automation_tasks(db_context, automation_id) == original_tasks

    @staticmethod
    async def _automation_tasks(
        db_context: Database, automation_id: int
    ) -> list[tuple[str, str]]:
        """The (task_id, status) pairs queued for an automation."""
        rows = await db_context.fetch_all(
            select(tasks_table)
            .where(
                tasks_table.c.payload["automation_id"].as_string() == str(automation_id)
            )
            .order_by(tasks_table.c.task_id)
        )
        return [(row["task_id"], row["status"]) for row in rows]

    @pytest.mark.asyncio
    async def test_delete_wrong_conversation(self, db_context: Database) -> None:
        """Test deleting with wrong conversation returns False."""
        conversation_id = str(uuid.uuid4())

        automation_id = await db_context.schedule_automations.create(
            name="Test Auto",
            recurrence_rule="FREQ=DAILY;BYHOUR=9",
            action_type="wake_llm",
            action_config={"context": "test"},
            conversation_id=conversation_id,
            timezone=ZoneInfo("UTC"),
        )

        # Try to delete with wrong conversation
        result = await db_context.schedule_automations.delete(
            automation_id, "wrong_conversation"
        )
        assert result is False

        # Verify still exists
        automation = await db_context.schedule_automations.get_by_id(automation_id)
        assert automation is not None

    @pytest.mark.asyncio
    async def test_get_execution_stats(self, db_context: Database) -> None:
        """Test getting execution statistics."""
        conversation_id = str(uuid.uuid4())

        automation_id = await db_context.schedule_automations.create(
            name="Test Auto",
            recurrence_rule="FREQ=DAILY;BYHOUR=9",
            action_type="wake_llm",
            action_config={"context": "test"},
            conversation_id=conversation_id,
            timezone=ZoneInfo("UTC"),
        )

        # Get stats for new automation
        stats = await db_context.schedule_automations.get_execution_stats(automation_id)
        assert stats is not None
        assert stats["total_executions"] == 0
        assert stats["last_execution_at"] is None
        assert stats["next_scheduled_at"] is not None
        assert stats["recent_executions"] == []

    @pytest.mark.asyncio
    async def test_after_task_execution_updates_stats(
        self, db_context: Database
    ) -> None:
        """Test after_task_execution updates execution count and timestamp."""
        conversation_id = str(uuid.uuid4())

        automation_id = await db_context.schedule_automations.create(
            name="Test Auto",
            recurrence_rule="FREQ=DAILY;BYHOUR=9",
            action_type="wake_llm",
            action_config={"context": "test"},
            conversation_id=conversation_id,
            timezone=ZoneInfo("UTC"),
        )

        # Get initial state
        automation = await db_context.schedule_automations.get_by_id(automation_id)
        assert automation is not None
        assert automation["execution_count"] == 0
        assert automation["last_execution_at"] is None

        # Simulate task execution
        execution_time = datetime.now(UTC)
        await db_context.schedule_automations.after_task_execution(
            automation_id,
            execution_time,
            timezone=ZoneInfo("UTC"),
        )

        # Verify stats were updated
        automation = await db_context.schedule_automations.get_by_id(automation_id)
        assert automation is not None
        assert automation["execution_count"] == 1
        assert automation["last_execution_at"] is not None
        # Check that last_execution_at is close to execution_time (within 1 second)
        last_exec = automation["last_execution_at"]
        time_diff = abs((last_exec - execution_time).total_seconds())
        assert time_diff < 1

    @pytest.mark.asyncio
    async def test_after_task_execution_schedules_next(
        self, db_context: Database
    ) -> None:
        """A finished run advances to the next slot and queues a task for it."""
        conversation_id = str(uuid.uuid4())

        automation_id = await db_context.schedule_automations.create(
            name="Test Auto",
            recurrence_rule="FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
            action_type="wake_llm",
            action_config={"context": "test"},
            conversation_id=conversation_id,
            timezone=ZoneInfo("UTC"),
        )
        automation = await db_context.schedule_automations.get_by_id(automation_id)
        assert automation is not None
        first = automation["next_scheduled_at"]
        assert first is not None

        await db_context.schedule_automations.after_task_execution(
            automation_id,
            first + timedelta(minutes=5),
            timezone=ZoneInfo("UTC"),
        )

        automation = await db_context.schedule_automations.get_by_id(automation_id)
        assert automation is not None
        new_next = automation["next_scheduled_at"]
        assert new_next == first + timedelta(days=1)
        pending = await _get_pending_tasks_for_automation(db_context, automation_id)
        pending_times = [normalize_datetime(task["scheduled_at"]) for task in pending]
        assert set(pending_times) <= {first, new_next}
        assert pending_times.count(first) <= 1
        queued_for_next = [
            task
            for task in pending
            if normalize_datetime(task["scheduled_at"]) == new_next
        ]
        assert len(queued_for_next) == 1
        assert queued_for_next[0]["task_type"] == "llm_callback"

    @pytest.mark.asyncio
    async def test_after_task_execution_stops_at_count(
        self, db_context: Database
    ) -> None:
        """A COUNT-bounded automation fires exactly COUNT times, then stops."""
        automation_id = await db_context.schedule_automations.create(
            name="Three Times",
            recurrence_rule="FREQ=DAILY;BYHOUR=9;BYMINUTE=0;COUNT=3",
            action_type="wake_llm",
            action_config={"context": "test"},
            conversation_id=str(uuid.uuid4()),
            timezone=ZoneInfo("UTC"),
        )

        firings: list[datetime] = []
        for _ in range(5):
            automation = await db_context.schedule_automations.get_by_id(automation_id)
            assert automation is not None
            slot = automation["next_scheduled_at"]
            assert slot is not None
            if firings and slot == firings[-1]:
                break
            firings.append(slot)
            await db_context.schedule_automations.after_task_execution(
                automation_id, slot + timedelta(seconds=7), timezone=ZoneInfo("UTC")
            )

        assert len(firings) == 3
        assert [f - firings[0] for f in firings] == [
            timedelta(days=0),
            timedelta(days=1),
            timedelta(days=2),
        ]
        rows = await db_context.fetch_all(
            select(tasks_table.c.task_id)
            .where(tasks_table.c.status == "pending")
            .where(
                tasks_table.c.payload["automation_id"].as_string() == str(automation_id)
            )
        )
        # One task per firing, and none after the last.
        assert len(rows) == 3

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "recurrence_rule",
        [
            "FREQ=MINUTELY;COUNT=525600",
            "FREQ=MINUTELY;COUNT=+525600",
            "FREQ=MINUTELY;COUNT=525_600",
        ],
    )
    async def test_create_rejects_count_too_large_to_evaluate(
        self, db_context: Database, recurrence_rule: str
    ) -> None:
        """Each advance walks a COUNT series from its start, so COUNT is capped."""
        with pytest.raises(ValueError, match="COUNT above"):
            await db_context.schedule_automations.create(
                name="Every Minute For A Year",
                recurrence_rule=recurrence_rule,
                action_type="wake_llm",
                action_config={"context": "test"},
                conversation_id=str(uuid.uuid4()),
                timezone=ZoneInfo("UTC"),
            )

    @pytest.mark.asyncio
    async def test_create_rejects_recurrence_set(self, db_context: Database) -> None:
        """A set hides its rule's COUNT, so only a single RRULE is accepted."""
        with pytest.raises(ValueError, match="single RRULE"):
            await db_context.schedule_automations.create(
                name="With Extra Date",
                recurrence_rule=(
                    "RRULE:FREQ=DAILY;BYHOUR=9;BYMINUTE=0;COUNT=3\n"
                    "RDATE:20361225T090000"
                ),
                action_type="wake_llm",
                action_config={"context": "test"},
                conversation_id=str(uuid.uuid4()),
                timezone=ZoneInfo("UTC"),
            )

    @pytest.mark.asyncio
    async def test_after_task_execution_does_not_drift_with_run_time(
        self, db_context: Database
    ) -> None:
        """A rule with no fixed clock time keeps its slots however long runs take."""
        automation_id = await db_context.schedule_automations.create(
            name="Every Two Hours",
            recurrence_rule="FREQ=HOURLY;INTERVAL=2",
            action_type="wake_llm",
            action_config={"context": "test"},
            conversation_id=str(uuid.uuid4()),
            timezone=ZoneInfo("UTC"),
        )
        automation = await db_context.schedule_automations.get_by_id(automation_id)
        assert automation is not None
        first = automation["next_scheduled_at"]
        assert first is not None
        assert (first.second, first.microsecond) == (0, 0)

        slot = first
        for _ in range(3):
            await db_context.schedule_automations.after_task_execution(
                automation_id,
                slot + timedelta(minutes=3, seconds=11),
                timezone=ZoneInfo("UTC"),
            )
            automation = await db_context.schedule_automations.get_by_id(automation_id)
            assert automation is not None
            next_slot = automation["next_scheduled_at"]
            assert next_slot is not None
            slot = next_slot

        assert slot == first + timedelta(hours=6)

    @pytest.mark.asyncio
    async def test_changing_the_rule_restarts_its_count(
        self, db_context: Database
    ) -> None:
        """An edited rule is a new series, so its COUNT runs from the edit."""
        conversation_id = str(uuid.uuid4())
        automation_id = await db_context.schedule_automations.create(
            name="Recounted",
            recurrence_rule="FREQ=DAILY;BYHOUR=9;BYMINUTE=0;COUNT=2",
            action_type="wake_llm",
            action_config={"context": "test"},
            conversation_id=conversation_id,
            timezone=ZoneInfo("UTC"),
        )
        for _ in range(2):
            automation = await db_context.schedule_automations.get_by_id(automation_id)
            assert automation is not None
            slot = automation["next_scheduled_at"]
            assert slot is not None
            await db_context.schedule_automations.after_task_execution(
                automation_id, slot + timedelta(seconds=7), timezone=ZoneInfo("UTC")
            )

        await db_context.schedule_automations.update(
            automation_id,
            conversation_id,
            recurrence_rule="FREQ=DAILY;BYHOUR=10;BYMINUTE=0;COUNT=2",
            timezone=ZoneInfo("UTC"),
        )

        automation = await db_context.schedule_automations.get_by_id(automation_id)
        assert automation is not None
        restarted = automation["next_scheduled_at"]
        assert restarted is not None
        assert automation["recurrence_anchor"] == restarted
        assert restarted.hour == 10

    @pytest.mark.asyncio
    async def test_after_task_execution_disabled_automation(
        self, db_context: Database
    ) -> None:
        """Test after_task_execution updates stats but doesn't schedule next task for disabled automation."""
        conversation_id = str(uuid.uuid4())

        automation_id = await db_context.schedule_automations.create(
            name="Test Auto",
            recurrence_rule="FREQ=DAILY;BYHOUR=9",
            action_type="wake_llm",
            action_config={"context": "test"},
            conversation_id=conversation_id,
            enabled=True,
            timezone=ZoneInfo("UTC"),
        )

        await db_context.schedule_automations.update_enabled(
            automation_id,
            conversation_id,
            enabled=False,
            timezone=ZoneInfo("UTC"),
        )

        automation = await db_context.schedule_automations.get_by_id(automation_id)
        assert automation is not None
        assert automation["execution_count"] == 0
        slot = automation["next_scheduled_at"]
        assert slot is not None

        execution_time = slot + timedelta(minutes=5)
        await db_context.schedule_automations.after_task_execution(
            automation_id,
            execution_time,
            timezone=ZoneInfo("UTC"),
        )

        automation = await db_context.schedule_automations.get_by_id(automation_id)
        assert automation is not None
        assert automation["execution_count"] == 1
        assert automation["last_execution_at"] == execution_time
        assert automation["next_scheduled_at"] == slot
        assert await _get_pending_tasks_for_automation(db_context, automation_id) == []

    @pytest.mark.asyncio
    async def test_create_with_timezone_interprets_rrule_in_local_time(
        self, db_context: Database
    ) -> None:
        """RRULE BYHOUR is read in the timezone passed in, whichever zone that is."""
        conversation_id = str(uuid.uuid4())
        sydney_tz = ZoneInfo("Australia/Sydney")

        sydney_id = await db_context.schedule_automations.create(
            name="Sydney Morning",
            recurrence_rule="FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
            action_type="wake_llm",
            action_config={"context": "Good morning Sydney"},
            conversation_id=conversation_id,
            timezone=sydney_tz,
        )
        utc_id = await db_context.schedule_automations.create(
            name="UTC Morning",
            recurrence_rule="FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
            action_type="wake_llm",
            action_config={"context": "Good morning UTC"},
            conversation_id=conversation_id,
            timezone=ZoneInfo("UTC"),
        )

        sydney_auto = await db_context.schedule_automations.get_by_id(sydney_id)
        utc_auto = await db_context.schedule_automations.get_by_id(utc_id)
        assert sydney_auto is not None
        assert utc_auto is not None
        sydney_next = sydney_auto["next_scheduled_at"]
        utc_next = utc_auto["next_scheduled_at"]
        assert sydney_next is not None
        assert utc_next is not None

        next_sydney = sydney_next.astimezone(sydney_tz)
        assert (next_sydney.hour, next_sydney.minute) == (9, 0)
        next_utc = utc_next.astimezone(UTC)
        assert (next_utc.hour, next_utc.minute) == (9, 0)

    @pytest.mark.asyncio
    async def test_after_task_execution_with_timezone(
        self, db_context: Database
    ) -> None:
        """Test that after_task_execution schedules next occurrence in the correct timezone."""
        conversation_id = str(uuid.uuid4())
        sydney_tz = ZoneInfo("Australia/Sydney")

        automation_id = await db_context.schedule_automations.create(
            name="Sydney Recurring",
            recurrence_rule="FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
            action_type="wake_llm",
            action_config={"context": "test"},
            conversation_id=conversation_id,
            timezone=sydney_tz,
        )

        automation = await db_context.schedule_automations.get_by_id(automation_id)
        assert automation is not None
        first_at = automation["next_scheduled_at"]
        assert first_at is not None

        # The run finishes five minutes after its 09:00 Sydney slot.
        await db_context.schedule_automations.after_task_execution(
            automation_id, first_at + timedelta(minutes=5), timezone=sydney_tz
        )

        automation = await db_context.schedule_automations.get_by_id(automation_id)
        assert automation is not None
        next_at = automation["next_scheduled_at"]
        assert next_at is not None

        first_sydney = first_at.astimezone(sydney_tz)
        next_sydney = next_at.astimezone(sydney_tz)
        assert (next_sydney.hour, next_sydney.minute, next_sydney.second) == (9, 0, 0)
        assert next_sydney.date() == first_sydney.date() + timedelta(days=1)

    @pytest.mark.asyncio
    async def test_parse_rrule_naive_after_treated_as_utc(
        self, db_context: Database
    ) -> None:
        """Naive ``after`` datetime should be assumed UTC before timezone conversion."""
        conversation_id = str(uuid.uuid4())
        sydney_tz = ZoneInfo("Australia/Sydney")

        automation_id = await db_context.schedule_automations.create(
            name="Naive After",
            recurrence_rule="FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
            action_type="wake_llm",
            action_config={"context": "test"},
            conversation_id=conversation_id,
            timezone=sydney_tz,
        )
        automation = await db_context.schedule_automations.get_by_id(automation_id)
        assert automation is not None
        anchor = automation["next_scheduled_at"]
        assert anchor is not None

        # Read as UTC this is 18:00 Sydney on the anchor's day, after its slot;
        # read as Sydney wall-clock time it would be before 09:00 that morning.
        naive_execution = (anchor + timedelta(hours=9)).replace(tzinfo=None)
        await db_context.schedule_automations.after_task_execution(
            automation_id, naive_execution, timezone=sydney_tz
        )

        automation = await db_context.schedule_automations.get_by_id(automation_id)
        assert automation is not None
        next_at = automation["next_scheduled_at"]
        assert next_at is not None
        next_sydney = next_at.astimezone(sydney_tz)
        assert (next_sydney.hour, next_sydney.minute) == (9, 0)
        assert next_sydney.date() == anchor.astimezone(sydney_tz).date() + timedelta(
            days=1
        )

    @pytest.mark.asyncio
    async def test_re_enable_recalculates_next_scheduled_at(
        self, db_context: Database
    ) -> None:
        """Re-enabling after a long disable schedules the next slot after now."""
        conversation_id = str(uuid.uuid4())
        sydney_tz = ZoneInfo("Australia/Sydney")

        automation_id = await db_context.schedule_automations.create(
            name="Re-enable Test",
            recurrence_rule="FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
            action_type="wake_llm",
            action_config={"context": "test"},
            conversation_id=conversation_id,
            timezone=sydney_tz,
        )
        automation = await db_context.schedule_automations.get_by_id(automation_id)
        assert automation is not None
        created_next = automation["next_scheduled_at"]
        assert created_next is not None

        result = await db_context.schedule_automations.update_enabled(
            automation_id,
            conversation_id,
            enabled=False,
            timezone=ZoneInfo("UTC"),
        )
        assert result is True

        # The disable lasted a month: the stored slot is long past.
        stale_slot = (
            created_next.astimezone(sydney_tz) - timedelta(days=30)
        ).astimezone(UTC)
        await db_context.execute(
            update(schedule_automations_table)
            .where(schedule_automations_table.c.id == automation_id)
            .values(next_scheduled_at=stale_slot, recurrence_anchor=stale_slot)
        )

        before_enable = datetime.now(UTC)
        result = await db_context.schedule_automations.update_enabled(
            automation_id, conversation_id, enabled=True, timezone=sydney_tz
        )
        assert result is True
        after_enable = datetime.now(UTC)

        automation = await db_context.schedule_automations.get_by_id(automation_id)
        assert automation is not None
        assert automation["enabled"] is True
        new_next = automation["next_scheduled_at"]
        assert new_next in {
            _first_local_time_after(before_enable, sydney_tz, hour=9),
            _first_local_time_after(after_enable, sydney_tz, hour=9),
        }
        pending = await _get_pending_tasks_for_automation(db_context, automation_id)
        assert [normalize_datetime(task["scheduled_at"]) for task in pending] == [
            new_next
        ]


def _first_local_time_after(moment: datetime, tz: ZoneInfo, *, hour: int) -> datetime:
    """The first ``hour``:00 wall-clock time in ``tz`` strictly after ``moment``, in UTC."""
    local = moment.astimezone(tz)
    slot = local.replace(hour=hour, minute=0, second=0, microsecond=0)
    if slot <= local:
        slot = (local + timedelta(days=1)).replace(
            hour=hour, minute=0, second=0, microsecond=0
        )
    return slot.astimezone(UTC)


async def _get_pending_tasks_for_automation(
    db_context: Database, automation_id: int
) -> list[dict]:
    """The automation's queued runs that are still pending."""
    return [
        task
        for task in await _get_all_tasks_for_automation(db_context, automation_id)
        if task["status"] == "pending"
    ]


async def _get_all_tasks_for_automation(
    db_context: Database, automation_id: int
) -> list[dict]:
    """The automation's runs in any status, excluding stats-advance bookkeeping."""
    stmt = select(tasks_table).where(
        tasks_table.c.payload["automation_id"].as_string() == str(automation_id),
        tasks_table.c.task_type != SCHEDULE_AUTOMATION_ADVANCE_TASK_TYPE,
    )
    rows = await db_context.fetch_all(stmt)
    return [dict(row) for row in rows]


async def _get_task_by_id(db_context: Database, task_id: str) -> dict | None:
    """Helper to query a task by ID."""
    stmt = select(tasks_table).where(tasks_table.c.task_id == task_id)
    row = await db_context.fetch_one(stmt)
    return dict(row) if row is not None else None


class TestTaskQueueSync:
    """Tests for task queue synchronization when automations are modified."""

    @pytest.mark.asyncio
    async def test_disable_cancels_pending_tasks(self, db_context: Database) -> None:
        """Disabling an automation cancels its pending task queue items."""
        conversation_id = str(uuid.uuid4())

        automation_id = await db_context.schedule_automations.create(
            name="Daily Task",
            recurrence_rule="FREQ=DAILY;BYHOUR=9",
            action_type="wake_llm",
            action_config={"context": "daily check"},
            conversation_id=conversation_id,
            timezone=ZoneInfo("UTC"),
        )

        # Verify a pending task was created
        pending = await _get_pending_tasks_for_automation(db_context, automation_id)
        assert len(pending) == 1

        # Disable the automation
        await db_context.schedule_automations.update_enabled(
            automation_id,
            conversation_id,
            enabled=False,
            timezone=ZoneInfo("UTC"),
        )

        # Verify pending task was cancelled
        pending = await _get_pending_tasks_for_automation(db_context, automation_id)
        assert len(pending) == 0

        all_tasks = await _get_all_tasks_for_automation(db_context, automation_id)
        assert len(all_tasks) == 1
        assert all_tasks[0]["status"] == "cancelled"

    @pytest.mark.asyncio
    async def test_disable_preserves_pending_schedule_advance_task(
        self, db_context: Database
    ) -> None:
        """Disabling cancels future runs without losing terminal stats advancement."""
        conversation_id = str(uuid.uuid4())

        automation_id = await db_context.schedule_automations.create(
            name="Daily Task",
            recurrence_rule="FREQ=DAILY;BYHOUR=9",
            action_type="wake_llm",
            action_config={"context": "daily check"},
            conversation_id=conversation_id,
            timezone=ZoneInfo("UTC"),
        )

        pending = await _get_pending_tasks_for_automation(db_context, automation_id)
        assert len(pending) == 1
        scheduled_task_id = pending[0]["task_id"]
        advance_task_id = f"sched_auto_advance_{automation_id}_test"
        source_outbox_task_id = f"sched_auto_source_{automation_id}_test"
        source_outbox_payload = {
            "automation_id": str(automation_id),
            "automation_type": "schedule",
            SCHEDULE_AUTOMATION_ADVANCE_OUTBOX_KEY: {
                "automation_id": str(automation_id),
                "source_task_id": source_outbox_task_id,
                "execution_time": datetime(2026, 6, 22, 4, 29, tzinfo=UTC).isoformat(),
                "schedule_next": True,
            },
        }
        await db_context.tasks.enqueue(
            task_id=advance_task_id,
            task_type=SCHEDULE_AUTOMATION_ADVANCE_TASK_TYPE,
            payload={
                "automation_id": str(automation_id),
                "source_task_id": scheduled_task_id,
                "execution_time": datetime(2026, 6, 22, 4, 28, tzinfo=UTC).isoformat(),
            },
            priority=TaskPriority.INTERACTIVE,
        )
        await db_context.tasks.enqueue(
            task_id=source_outbox_task_id,
            task_type="script_execution",
            payload=source_outbox_payload,
            priority=TaskPriority.INTERACTIVE,
        )
        await db_context.tasks.update_status(
            source_outbox_task_id,
            "done",
            payload=source_outbox_payload,
        )

        await db_context.schedule_automations.update_enabled(
            automation_id,
            conversation_id,
            enabled=False,
            timezone=ZoneInfo("UTC"),
        )

        scheduled_task = await _get_task_by_id(db_context, scheduled_task_id)
        advance_task = await _get_task_by_id(db_context, advance_task_id)
        source_outbox_task = await _get_task_by_id(db_context, source_outbox_task_id)
        assert scheduled_task is not None
        assert advance_task is not None
        assert source_outbox_task is not None
        assert scheduled_task["status"] == "cancelled"
        assert advance_task["status"] == "pending"
        advance_payload = advance_task["payload"]
        assert advance_payload is not None
        assert advance_payload["schedule_next"] is False
        source_payload = source_outbox_task["payload"]
        assert source_payload is not None
        source_outbox = source_payload[SCHEDULE_AUTOMATION_ADVANCE_OUTBOX_KEY]
        assert source_outbox["schedule_next"] is False

        await db_context.schedule_automations.update_enabled(
            automation_id,
            conversation_id,
            enabled=True,
            timezone=ZoneInfo("UTC"),
        )
        pending = await _get_pending_tasks_for_automation(db_context, automation_id)
        assert len(pending) == 1

        await db_context.schedule_automations.after_task_execution(
            automation_id,
            datetime.fromisoformat(advance_payload["execution_time"]),
            timezone=ZoneInfo("UTC"),
            schedule_next=advance_payload["schedule_next"],
        )

        pending = await _get_pending_tasks_for_automation(db_context, automation_id)
        assert len(pending) == 1
        automation = await db_context.schedule_automations.get_by_id(automation_id)
        assert automation is not None
        assert automation["execution_count"] == 1

        await db_context.schedule_automations.after_task_execution(
            automation_id,
            datetime.fromisoformat(source_outbox["execution_time"]),
            timezone=ZoneInfo("UTC"),
            schedule_next=source_outbox["schedule_next"],
        )

        pending = await _get_pending_tasks_for_automation(db_context, automation_id)
        assert len(pending) == 1
        automation = await db_context.schedule_automations.get_by_id(automation_id)
        assert automation is not None
        assert automation["execution_count"] == 2

    @pytest.mark.asyncio
    async def test_stats_only_advance_does_not_rewind_last_execution_at(
        self, db_context: Database
    ) -> None:
        """A delayed stats-only advance should not move last_execution_at backward."""
        conversation_id = str(uuid.uuid4())

        automation_id = await db_context.schedule_automations.create(
            name="Hourly Task",
            recurrence_rule="FREQ=HOURLY",
            action_type="wake_llm",
            action_config={"context": "hourly check"},
            conversation_id=conversation_id,
            timezone=ZoneInfo("UTC"),
        )

        newer_execution_time = datetime(2026, 6, 23, 5, 0, tzinfo=UTC)
        older_execution_time = datetime(2026, 6, 23, 4, 0)
        await db_context.schedule_automations.after_task_execution(
            automation_id,
            newer_execution_time,
            timezone=ZoneInfo("UTC"),
            schedule_next=False,
        )
        await db_context.schedule_automations.after_task_execution(
            automation_id,
            older_execution_time,
            timezone=ZoneInfo("UTC"),
            schedule_next=False,
        )

        automation = await db_context.schedule_automations.get_by_id(automation_id)
        assert automation is not None
        assert automation["last_execution_at"] == newer_execution_time
        assert automation["execution_count"] == 2

    @pytest.mark.asyncio
    async def test_enable_schedules_new_task(self, db_context: Database) -> None:
        """Re-enabling an automation schedules a new task."""
        conversation_id = str(uuid.uuid4())

        automation_id = await db_context.schedule_automations.create(
            name="Daily Task",
            recurrence_rule="FREQ=DAILY;BYHOUR=9",
            action_type="wake_llm",
            action_config={"context": "daily check"},
            conversation_id=conversation_id,
            timezone=ZoneInfo("UTC"),
        )

        # Disable (cancels pending tasks)
        await db_context.schedule_automations.update_enabled(
            automation_id,
            conversation_id,
            enabled=False,
            timezone=ZoneInfo("UTC"),
        )
        pending = await _get_pending_tasks_for_automation(db_context, automation_id)
        assert len(pending) == 0

        # Re-enable (should schedule a new task)
        await db_context.schedule_automations.update_enabled(
            automation_id,
            conversation_id,
            enabled=True,
            timezone=ZoneInfo("UTC"),
        )
        pending = await _get_pending_tasks_for_automation(db_context, automation_id)
        assert len(pending) == 1

    @pytest.mark.asyncio
    async def test_update_action_config_reschedules_task(
        self, db_context: Database
    ) -> None:
        """Updating action_config cancels old task and creates new one with updated payload."""
        conversation_id = str(uuid.uuid4())

        automation_id = await db_context.schedule_automations.create(
            name="Daily Task",
            recurrence_rule="FREQ=DAILY;BYHOUR=9",
            action_type="wake_llm",
            action_config={"context": "old context"},
            conversation_id=conversation_id,
            timezone=ZoneInfo("UTC"),
        )

        # Verify initial task has old context
        pending = await _get_pending_tasks_for_automation(db_context, automation_id)
        assert len(pending) == 1
        assert pending[0]["payload"]["callback_context"] == "old context"
        assert pending[0]["payload"]["tool_call_review_trigger_type"] == "schedule"
        assert (
            pending[0]["payload"]["tool_call_review_trigger_definition"]
            == "old context"
        )
        assert (
            pending[0]["payload"]["tool_call_review_trigger_payload_present"] is False
        )

        # Update action_config
        await db_context.schedule_automations.update(
            automation_id,
            conversation_id,
            action_config={"context": "new context"},
            timezone=ZoneInfo("UTC"),
        )

        # Verify old task was cancelled and new one created with new context
        pending = await _get_pending_tasks_for_automation(db_context, automation_id)
        assert len(pending) == 1
        assert pending[0]["payload"]["callback_context"] == "new context"
        assert (
            pending[0]["payload"]["tool_call_review_trigger_definition"]
            == "new context"
        )

    @pytest.mark.asyncio
    async def test_update_action_config_script_reschedules_task(
        self, db_context: Database
    ) -> None:
        """Updating script action_config creates new task with updated script code."""
        conversation_id = str(uuid.uuid4())

        automation_id = await db_context.schedule_automations.create(
            name="Script Task",
            recurrence_rule="FREQ=DAILY;BYHOUR=9",
            action_type="script",
            action_config={"script_code": "print('old')", "task_name": "Old Script"},
            conversation_id=conversation_id,
            timezone=ZoneInfo("UTC"),
        )

        # Verify initial task
        pending = await _get_pending_tasks_for_automation(db_context, automation_id)
        assert len(pending) == 1
        assert pending[0]["payload"]["script_code"] == "print('old')"

        # Update action_config
        await db_context.schedule_automations.update(
            automation_id,
            conversation_id,
            action_config={"script_code": "print('new')", "task_name": "New Script"},
            timezone=ZoneInfo("UTC"),
        )

        # Verify new task has updated payload
        pending = await _get_pending_tasks_for_automation(db_context, automation_id)
        assert len(pending) == 1
        assert pending[0]["payload"]["script_code"] == "print('new')"
        assert pending[0]["payload"]["task_name"] == "New Script"

    @pytest.mark.asyncio
    async def test_update_enabled_false_via_update_cancels_tasks(
        self, db_context: Database
    ) -> None:
        """Setting enabled=False via update() cancels pending tasks."""
        conversation_id = str(uuid.uuid4())

        automation_id = await db_context.schedule_automations.create(
            name="Daily Task",
            recurrence_rule="FREQ=DAILY;BYHOUR=9",
            action_type="wake_llm",
            action_config={"context": "test"},
            conversation_id=conversation_id,
            timezone=ZoneInfo("UTC"),
        )

        # Verify pending task exists
        pending = await _get_pending_tasks_for_automation(db_context, automation_id)
        assert len(pending) == 1

        # Disable via update method
        await db_context.schedule_automations.update(
            automation_id,
            conversation_id,
            enabled=False,
            timezone=ZoneInfo("UTC"),
        )

        # Verify pending task was cancelled
        pending = await _get_pending_tasks_for_automation(db_context, automation_id)
        assert len(pending) == 0

    @pytest.mark.asyncio
    async def test_update_enabled_true_via_update_schedules_task(
        self, db_context: Database
    ) -> None:
        """Setting enabled=True via update() on a disabled automation schedules a new task."""
        conversation_id = str(uuid.uuid4())

        automation_id = await db_context.schedule_automations.create(
            name="Daily Task",
            recurrence_rule="FREQ=DAILY;BYHOUR=9",
            action_type="wake_llm",
            action_config={"context": "test"},
            conversation_id=conversation_id,
            timezone=ZoneInfo("UTC"),
        )

        # Disable first
        await db_context.schedule_automations.update_enabled(
            automation_id,
            conversation_id,
            enabled=False,
            timezone=ZoneInfo("UTC"),
        )
        pending = await _get_pending_tasks_for_automation(db_context, automation_id)
        assert len(pending) == 0

        # Re-enable via update method
        await db_context.schedule_automations.update(
            automation_id,
            conversation_id,
            enabled=True,
            timezone=ZoneInfo("UTC"),
        )

        # Verify new task was scheduled
        pending = await _get_pending_tasks_for_automation(db_context, automation_id)
        assert len(pending) == 1

    @pytest.mark.asyncio
    async def test_delete_cancels_pending_tasks(self, db_context: Database) -> None:
        """Deleting an automation cancels its pending task queue items."""
        conversation_id = str(uuid.uuid4())

        automation_id = await db_context.schedule_automations.create(
            name="Daily Task",
            recurrence_rule="FREQ=DAILY;BYHOUR=9",
            action_type="wake_llm",
            action_config={"context": "test"},
            conversation_id=conversation_id,
            timezone=ZoneInfo("UTC"),
        )

        # Verify pending task exists
        pending = await _get_pending_tasks_for_automation(db_context, automation_id)
        assert len(pending) == 1

        # Delete the automation
        await db_context.schedule_automations.delete(automation_id, conversation_id)

        all_tasks = await _get_all_tasks_for_automation(db_context, automation_id)
        assert [t["status"] for t in all_tasks] == ["cancelled"]

    @pytest.mark.asyncio
    async def test_update_recurrence_rule_reschedules_task(
        self, db_context: Database
    ) -> None:
        """Updating recurrence_rule leaves one queued run, at the new rule's time."""
        conversation_id = str(uuid.uuid4())

        automation_id = await db_context.schedule_automations.create(
            name="Daily Task",
            recurrence_rule="FREQ=DAILY;BYHOUR=9",
            action_type="wake_llm",
            action_config={"context": "test"},
            conversation_id=conversation_id,
            timezone=ZoneInfo("UTC"),
        )
        pending_before = await _get_pending_tasks_for_automation(
            db_context, automation_id
        )
        assert len(pending_before) == 1

        await db_context.schedule_automations.update(
            automation_id,
            conversation_id,
            recurrence_rule="FREQ=DAILY;BYHOUR=15",
            timezone=ZoneInfo("UTC"),
        )

        automation = await db_context.schedule_automations.get_by_id(automation_id)
        assert automation is not None
        next_at = automation["next_scheduled_at"]
        assert next_at is not None
        assert next_at.astimezone(UTC).hour == 15
        pending_after = await _get_pending_tasks_for_automation(
            db_context, automation_id
        )
        assert [normalize_datetime(t["scheduled_at"]) for t in pending_after] == [
            next_at
        ]

    @pytest.mark.asyncio
    async def test_enable_already_enabled_reschedules(
        self, db_context: Database
    ) -> None:
        """Enabling an already-enabled automation leaves one run, at the next slot."""
        conversation_id = str(uuid.uuid4())

        automation_id = await db_context.schedule_automations.create(
            name="Daily Task",
            recurrence_rule="FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
            action_type="wake_llm",
            action_config={"context": "test"},
            conversation_id=conversation_id,
            timezone=ZoneInfo("UTC"),
        )
        pending = await _get_pending_tasks_for_automation(db_context, automation_id)
        assert len(pending) == 1

        before_enable = datetime.now(UTC)
        await db_context.schedule_automations.update_enabled(
            automation_id,
            conversation_id,
            enabled=True,
            timezone=ZoneInfo("UTC"),
        )
        after_enable = datetime.now(UTC)

        automation = await db_context.schedule_automations.get_by_id(automation_id)
        assert automation is not None
        next_at = automation["next_scheduled_at"]
        assert next_at in {
            _first_local_time_after(before_enable, ZoneInfo("UTC"), hour=9),
            _first_local_time_after(after_enable, ZoneInfo("UTC"), hour=9),
        }
        pending = await _get_pending_tasks_for_automation(db_context, automation_id)
        assert [normalize_datetime(t["scheduled_at"]) for t in pending] == [next_at]

    @pytest.mark.asyncio
    async def test_update_description_no_task_sync(self, db_context: Database) -> None:
        """Updating non-task-affecting fields doesn't cancel/reschedule tasks."""
        conversation_id = str(uuid.uuid4())

        automation_id = await db_context.schedule_automations.create(
            name="Daily Task",
            recurrence_rule="FREQ=DAILY;BYHOUR=9",
            action_type="wake_llm",
            action_config={"context": "test"},
            conversation_id=conversation_id,
            timezone=ZoneInfo("UTC"),
        )

        # Get initial task ID
        pending = await _get_pending_tasks_for_automation(db_context, automation_id)
        assert len(pending) == 1
        original_task_id = pending[0]["task_id"]

        # Update description only
        await db_context.schedule_automations.update(
            automation_id,
            conversation_id,
            description="Updated description",
            timezone=ZoneInfo("UTC"),
        )

        # Verify same task still exists
        pending = await _get_pending_tasks_for_automation(db_context, automation_id)
        assert len(pending) == 1
        assert pending[0]["task_id"] == original_task_id

    @pytest.mark.asyncio
    async def test_enable_updates_next_scheduled_at_in_db(
        self, db_context: Database
    ) -> None:
        """Re-enabling via update_enabled persists next_scheduled_at to the automation record."""
        conversation_id = str(uuid.uuid4())

        automation_id = await db_context.schedule_automations.create(
            name="Daily Task",
            recurrence_rule="FREQ=DAILY;BYHOUR=9",
            action_type="wake_llm",
            action_config={"context": "test"},
            conversation_id=conversation_id,
            timezone=ZoneInfo("UTC"),
        )

        # Disable
        await db_context.schedule_automations.update_enabled(
            automation_id,
            conversation_id,
            enabled=False,
            timezone=ZoneInfo("UTC"),
        )

        # Re-enable
        await db_context.schedule_automations.update_enabled(
            automation_id,
            conversation_id,
            enabled=True,
            timezone=ZoneInfo("UTC"),
        )

        # Verify next_scheduled_at matches the newly scheduled task
        automation = await db_context.schedule_automations.get_by_id(
            automation_id, conversation_id
        )
        assert automation is not None

        pending = await _get_pending_tasks_for_automation(db_context, automation_id)
        assert len(pending) == 1
        # Compare without tzinfo since SQLite returns naive datetimes
        assert automation["next_scheduled_at"] is not None
        auto_dt = automation["next_scheduled_at"].replace(tzinfo=None)
        task_dt = pending[0]["scheduled_at"]
        if task_dt.tzinfo is not None:
            task_dt = task_dt.replace(tzinfo=None)
        assert auto_dt == task_dt

    @pytest.mark.asyncio
    async def test_update_name_reschedules_script_task(
        self, db_context: Database
    ) -> None:
        """Updating name on a script automation (without explicit task_name) reschedules task."""
        conversation_id = str(uuid.uuid4())

        automation_id = await db_context.schedule_automations.create(
            name="Old Script Name",
            recurrence_rule="FREQ=DAILY;BYHOUR=9",
            action_type="script",
            action_config={"script_code": "print('hello')"},
            conversation_id=conversation_id,
            timezone=ZoneInfo("UTC"),
        )

        # Verify initial task uses automation name as task_name
        pending = await _get_pending_tasks_for_automation(db_context, automation_id)
        assert len(pending) == 1
        assert pending[0]["payload"]["task_name"] == "Old Script Name"

        await db_context.schedule_automations.update(
            automation_id,
            conversation_id,
            name="New Script Name",
            timezone=ZoneInfo("UTC"),
        )

        pending = await _get_pending_tasks_for_automation(db_context, automation_id)
        assert len(pending) == 1
        assert pending[0]["payload"]["task_name"] == "New Script Name"

    @pytest.mark.asyncio
    async def test_update_name_no_resched_when_task_name_in_action_config(
        self, db_context: Database
    ) -> None:
        """Updating name on a script automation with explicit task_name doesn't reschedule."""
        conversation_id = str(uuid.uuid4())

        automation_id = await db_context.schedule_automations.create(
            name="Automation Name",
            recurrence_rule="FREQ=DAILY;BYHOUR=9",
            action_type="script",
            action_config={
                "script_code": "print('hello')",
                "task_name": "Explicit Name",
            },
            conversation_id=conversation_id,
            timezone=ZoneInfo("UTC"),
        )

        pending = await _get_pending_tasks_for_automation(db_context, automation_id)
        assert len(pending) == 1
        original_task_id = pending[0]["task_id"]

        # Update name only - should NOT trigger resched since task_name is in action_config
        await db_context.schedule_automations.update(
            automation_id,
            conversation_id,
            name="New Automation Name",
            timezone=ZoneInfo("UTC"),
        )

        pending = await _get_pending_tasks_for_automation(db_context, automation_id)
        assert len(pending) == 1
        assert pending[0]["task_id"] == original_task_id

    @pytest.mark.asyncio
    async def test_update_name_no_resched_for_wake_llm(
        self, db_context: Database
    ) -> None:
        """Updating name on a wake_llm automation doesn't reschedule (name not in payload)."""
        conversation_id = str(uuid.uuid4())

        automation_id = await db_context.schedule_automations.create(
            name="Daily Summary",
            recurrence_rule="FREQ=DAILY;BYHOUR=9",
            action_type="wake_llm",
            action_config={"context": "test"},
            conversation_id=conversation_id,
            timezone=ZoneInfo("UTC"),
        )

        pending = await _get_pending_tasks_for_automation(db_context, automation_id)
        assert len(pending) == 1
        original_task_id = pending[0]["task_id"]

        # Update name only - should NOT trigger resched for wake_llm
        await db_context.schedule_automations.update(
            automation_id,
            conversation_id,
            name="Updated Summary",
            timezone=ZoneInfo("UTC"),
        )

        pending = await _get_pending_tasks_for_automation(db_context, automation_id)
        assert len(pending) == 1
        assert pending[0]["task_id"] == original_task_id


async def _queue_snapshot(db_context: Database) -> list[dict]:
    """Every queued row, payloads included, for before/after comparison."""
    return await db_context.fetch_all(select(tasks_table).order_by(tasks_table.c.id))


async def _create_with_advance_bookkeeping(
    db_context: Database,
    *,
    conversation_id: str,
    action_type: str,
    action_config: ActionConfig,
) -> int:
    """An enabled automation with all three kinds of queue state a disable touches.

    A pending run, a pending advancement task, and a finished run whose payload
    still carries an advancement outbox.
    """
    automation_id = await db_context.schedule_automations.create(
        name="Daily Task",
        recurrence_rule="FREQ=DAILY;BYHOUR=9",
        action_type=action_type,
        action_config=action_config,
        conversation_id=conversation_id,
        timezone=ZoneInfo("UTC"),
    )
    source_task_id = f"source_{automation_id}"
    advance = {
        "automation_id": str(automation_id),
        "source_task_id": source_task_id,
        "execution_time": datetime(2026, 6, 22, 4, 29, tzinfo=UTC).isoformat(),
        "schedule_next": True,
    }
    source_payload = {
        "automation_id": str(automation_id),
        "automation_type": "schedule",
        SCHEDULE_AUTOMATION_ADVANCE_OUTBOX_KEY: advance,
    }
    await db_context.tasks.enqueue(
        task_id=f"advance_{automation_id}",
        task_type=SCHEDULE_AUTOMATION_ADVANCE_TASK_TYPE,
        payload=advance,
        priority=TaskPriority.INTERACTIVE,
    )
    await db_context.tasks.enqueue(
        task_id=source_task_id,
        task_type="llm_callback" if action_type == "wake_llm" else "script_execution",
        payload=source_payload,
        priority=TaskPriority.INTERACTIVE,
    )
    await db_context.tasks.update_status(source_task_id, "done", payload=source_payload)
    return automation_id


@pytest.mark.parametrize(
    ("action_type", "action_config"),
    [
        pytest.param("wake_llm", {"context": "daily check"}, id="wake"),
        pytest.param("script", {"script_code": "print('daily')"}, id="script"),
    ],
)
class TestStateAndQueueStayConsistent:
    """The automation row and its queued jobs change together or not at all."""

    @pytest.mark.asyncio
    async def test_disable_from_another_conversation_changes_nothing(
        self,
        db_context: Database,
        action_type: str,
        action_config: ActionConfig,
    ) -> None:
        """A disable scoped to the wrong conversation leaves both queues alone."""
        owner, other = str(uuid.uuid4()), str(uuid.uuid4())
        automation_ids = [
            await _create_with_advance_bookkeeping(
                db_context,
                conversation_id=conversation_id,
                action_type=action_type,
                action_config=action_config,
            )
            for conversation_id in (owner, other)
        ]
        repo = db_context.schedule_automations
        queue_before = await _queue_snapshot(db_context)
        rows_before = [await repo.get_by_id(id_) for id_ in automation_ids]

        assert not await repo.update_enabled(
            automation_ids[0], other, enabled=False, timezone=ZoneInfo("UTC")
        )

        assert await _queue_snapshot(db_context) == queue_before
        assert [await repo.get_by_id(id_) for id_ in automation_ids] == rows_before

        assert await repo.update_enabled(
            automation_ids[0], owner, enabled=False, timezone=ZoneInfo("UTC")
        )

        def belongs_to_other(task: dict) -> bool:
            return task["payload"]["automation_id"] == str(automation_ids[1])

        queue_after = await _queue_snapshot(db_context)
        assert not await _get_pending_tasks_for_automation(
            db_context, automation_ids[0]
        )
        assert list(filter(belongs_to_other, queue_after)) == list(
            filter(belongs_to_other, queue_before)
        )

    @pytest.mark.asyncio
    async def test_disabled_creation_queues_nothing_until_enabled(
        self,
        db_context: Database,
        action_type: str,
        action_config: ActionConfig,
    ) -> None:
        """An automation created disabled gets its one job when it is enabled."""
        conversation_id = str(uuid.uuid4())
        repo = db_context.schedule_automations
        automation_id = await repo.create(
            name="Created disabled",
            recurrence_rule="FREQ=DAILY;BYHOUR=9",
            action_type=action_type,
            action_config=action_config,
            conversation_id=conversation_id,
            enabled=False,
            timezone=ZoneInfo("UTC"),
        )
        automation = await repo.get_by_id(automation_id)
        assert automation is not None
        assert automation["enabled"] is False
        assert await _queue_snapshot(db_context) == []

        assert await repo.update_enabled(
            automation_id, conversation_id, enabled=True, timezone=ZoneInfo("UTC")
        )

        tasks = await _queue_snapshot(db_context)
        assert [task["status"] for task in tasks] == ["pending"]
        automation = await repo.get_by_id(automation_id)
        assert automation is not None
        assert automation["enabled"] is True
        assert (
            normalize_datetime(tasks[0]["scheduled_at"])
            == automation["next_scheduled_at"]
        )

    @pytest.mark.parametrize("operation", ["disable", "enable", "update", "delete"])
    @pytest.mark.asyncio
    async def test_cancellation_failure_rolls_everything_back(
        self,
        db_context: Database,
        monkeypatch: pytest.MonkeyPatch,
        action_type: str,
        action_config: ActionConfig,
        operation: str,
    ) -> None:
        """A database error while cancelling surfaces and undoes the whole change.

        The error is raised at the last cancellation step, after the
        advancement bookkeeping has already been rewritten in the transaction.
        """
        conversation_id = str(uuid.uuid4())
        utc = ZoneInfo("UTC")
        automation_id = await _create_with_advance_bookkeeping(
            db_context,
            conversation_id=conversation_id,
            action_type=action_type,
            action_config=action_config,
        )
        repo = db_context.schedule_automations
        queue_before = await _queue_snapshot(db_context)
        row_before = await repo.get_by_id(automation_id)

        async def fail(
            self: ScheduleAutomationsRepository,
            automation_id: int,
            db: DatabaseTransaction,
        ) -> int:
            raise OperationalError("UPDATE tasks", {}, Exception("injected"))

        monkeypatch.setattr(
            ScheduleAutomationsRepository, "_cancel_non_advance_tasks", fail
        )

        with pytest.raises(OperationalError, match="injected"):
            if operation == "delete":
                await repo.delete(automation_id, conversation_id)
            elif operation == "update":
                await repo.update(
                    automation_id,
                    conversation_id,
                    recurrence_rule="FREQ=DAILY;BYHOUR=17",
                    timezone=utc,
                )
            else:
                await repo.update_enabled(
                    automation_id,
                    conversation_id,
                    enabled=operation == "enable",
                    timezone=utc,
                )

        assert await _queue_snapshot(db_context) == queue_before
        assert await repo.get_by_id(automation_id) == row_before
