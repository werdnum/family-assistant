"""Functional tests for automations CRUD API endpoints.

Tests the /api/automations/event and /api/automations/schedule endpoints
to verify create, read, update, and delete operations for both event and
schedule automations.
"""

from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine

from family_assistant.storage.database import Database

if TYPE_CHECKING:
    from family_assistant.storage.types import ActionConfig


@pytest.mark.asyncio
class TestEventAutomationsAPI:
    """Test suite for event automation API endpoints."""

    async def test_create_event_automation_with_condition_script(
        self, api_test_client: AsyncClient
    ) -> None:
        """Test creating an event automation with condition_script field."""
        automation_data = {
            "name": "Test Event Automation With Script",
            "source_id": "home_assistant",
            "action_type": "wake_llm",
            "match_conditions": {"entity_id": "sensor.test"},
            "condition_script": "return event.get('new_state', {}).get('state') == 'active'",
            "description": "Test event automation with script condition",
            "conversation_id": "test_api",
        }

        response = await api_test_client.post(
            "/api/automations/event", json=automation_data
        )

        assert response.status_code == 200
        data = response.json()

        # Verify all fields are returned including condition_script
        assert data["type"] == "event"
        assert data["name"] == automation_data["name"]
        assert data["source_id"] == automation_data["source_id"]
        assert data["action_type"] == automation_data["action_type"]
        assert data["match_conditions"] == automation_data["match_conditions"]
        assert data["condition_script"] == automation_data["condition_script"]
        assert data["description"] == automation_data["description"]
        assert data["conversation_id"] == automation_data["conversation_id"]
        assert "id" in data
        assert data["enabled"] is True

    async def test_create_event_automation_without_condition_script(
        self, api_test_client: AsyncClient
    ) -> None:
        """Test creating an event automation without condition_script field."""
        automation_data = {
            "name": "Test Event Automation Without Script",
            "source_id": "indexing",
            "action_type": "script",
            "match_conditions": {"document_type": "pdf"},
            "action_config": {"script_code": "print('processed')"},
            "description": "Test event automation with only JSON conditions",
            "conversation_id": "test_api",
        }

        response = await api_test_client.post(
            "/api/automations/event", json=automation_data
        )

        assert response.status_code == 200
        data = response.json()

        # Verify condition_script is None when not provided
        assert data["condition_script"] is None
        assert data["match_conditions"] == automation_data["match_conditions"]

    async def test_create_event_automation_rejects_invalid_inline_script(
        self, api_test_client: AsyncClient
    ) -> None:
        """An inline script with a syntax error is rejected at creation, so the
        validation/execution-profile guarantee holds for the API route too."""
        automation_data = {
            "name": "Invalid Inline Script",
            "source_id": "indexing",
            "action_type": "script",
            "match_conditions": {"document_type": "pdf"},
            "action_config": {"script_code": "def broken(:\n"},
            "conversation_id": "test_api",
        }

        response = await api_test_client.post(
            "/api/automations/event", json=automation_data
        )

        assert response.status_code == 400
        assert "validation failed" in response.json()["detail"].lower()

    async def test_create_event_automation_records_creator_provenance(
        self, api_test_client: AsyncClient, api_db_context: Database
    ) -> None:
        """Web-created automations record the acting profile and user, so their
        scripts execute under the same authority."""
        automation_data = {
            "name": "Provenance Web Event",
            "source_id": "indexing",
            "action_type": "script",
            "match_conditions": {"document_type": "pdf"},
            "action_config": {"script_code": "print('processed')"},
            "conversation_id": "test_api",
        }

        response = await api_test_client.post(
            "/api/automations/event", json=automation_data
        )

        assert response.status_code == 200
        listener_id = int(response.json()["id"])
        listener = await api_db_context.events.get_event_listener_by_id(listener_id)
        assert listener is not None
        assert listener["processing_profile_id"] == "chat_api_test_profile"
        assert listener["created_by_user_id"] == "test_user"

    async def test_create_event_automation_validates_source_id(
        self, api_test_client: AsyncClient
    ) -> None:
        """Test that invalid source_id is rejected."""
        automation_data = {
            "name": "Test Invalid Source",
            "source_id": "invalid_source",
            "action_type": "wake_llm",
            "match_conditions": {"entity_id": "sensor.test"},
            "conversation_id": "test_api",
        }

        response = await api_test_client.post(
            "/api/automations/event", json=automation_data
        )

        assert response.status_code == 400
        assert "Invalid source_id" in response.json()["detail"]

    async def test_create_event_automation_validates_action_type(
        self, api_test_client: AsyncClient
    ) -> None:
        """Test that invalid action_type is rejected."""
        automation_data = {
            "name": "Test Invalid Action",
            "source_id": "home_assistant",
            "action_type": "invalid_action",
            "match_conditions": {"entity_id": "sensor.test"},
            "conversation_id": "test_api",
        }

        response = await api_test_client.post(
            "/api/automations/event", json=automation_data
        )

        assert response.status_code == 400
        assert "Invalid action_type" in response.json()["detail"]

    async def test_create_event_automation_script_action_requires_script_code(
        self, api_test_client: AsyncClient
    ) -> None:
        """Test that script action type requires script_code or script_name."""
        automation_data = {
            "name": "Test Script Without Code",
            "source_id": "webhook",
            "action_type": "script",
            "match_conditions": {"event_type": "push"},
            "action_config": {},  # Missing script_code
            "conversation_id": "test_api",
        }

        response = await api_test_client.post(
            "/api/automations/event", json=automation_data
        )

        assert response.status_code == 400
        assert "script_code" in response.json()["detail"]

    async def test_create_event_automation_with_stored_script_name(
        self,
        api_test_client: AsyncClient,
        db_engine: AsyncEngine,
    ) -> None:
        """Test creating an event automation that references a stored script by name."""
        # First save a stored script that the automation can reference.
        # Use a fresh Database so the transaction commits before the API call.
        db = Database(engine=db_engine)
        await db.scripts.save(
            name="api_stored_script",
            description="A stored script for API testing",
            script_code='print("hello")',
        )

        automation_data = {
            "name": "Stored Script Event Automation",
            "source_id": "webhook",
            "action_type": "script",
            "match_conditions": {"event_type": "push"},
            "action_config": {"script_name": "api_stored_script"},
            "conversation_id": "test_api",
        }

        response = await api_test_client.post(
            "/api/automations/event", json=automation_data
        )

        assert response.status_code == 200, response.text
        data = response.json()
        assert data["name"] == "Stored Script Event Automation"
        assert data["action_type"] == "script"
        assert data["action_config"]["script_name"] == "api_stored_script"

    async def test_get_event_automation_includes_condition_script(
        self, api_test_client: AsyncClient
    ) -> None:
        """Test that GET endpoint returns condition_script field."""
        # First create an event automation with condition_script
        automation_data = {
            "name": "Test Get Event Automation",
            "source_id": "webhook",
            "action_type": "wake_llm",
            "match_conditions": {"event_type": "push"},
            "condition_script": "return event.get('repository', {}).get('name') == 'main-repo'",
            "conversation_id": "test_api",
        }

        create_response = await api_test_client.post(
            "/api/automations/event", json=automation_data
        )
        assert create_response.status_code == 200
        created_data = create_response.json()
        automation_id = created_data["id"]

        # Now get the automation by ID
        get_response = await api_test_client.get(
            f"/api/automations/event/{automation_id}?conversation_id=test_api"
        )
        assert get_response.status_code == 200
        data = get_response.json()

        # Verify condition_script is included and matches
        assert data["condition_script"] == automation_data["condition_script"]
        assert data["match_conditions"] == automation_data["match_conditions"]
        assert data["id"] == automation_id

    async def test_update_event_automation_condition_script(
        self, api_test_client: AsyncClient
    ) -> None:
        """Test updating an event automation's condition_script field."""
        # Create initial automation without condition_script
        initial_data = {
            "name": "Test Update Event Automation",
            "source_id": "indexing",
            "action_type": "wake_llm",
            "match_conditions": {"status": "complete"},
            "conversation_id": "test_api",
        }

        create_response = await api_test_client.post(
            "/api/automations/event", json=initial_data
        )
        assert create_response.status_code == 200
        automation_id = create_response.json()["id"]

        # Update to add condition_script
        update_data = {"condition_script": "return event.get('document_count', 0) > 5"}

        update_response = await api_test_client.patch(
            f"/api/automations/event/{automation_id}?conversation_id=test_api",
            json=update_data,
        )
        assert update_response.status_code == 200
        updated_data = update_response.json()

        # Verify condition_script was added
        assert updated_data["condition_script"] == update_data["condition_script"]
        assert (
            updated_data["match_conditions"] == initial_data["match_conditions"]
        )  # Unchanged

        # Update to clear condition_script (set to empty string)
        clear_update = {"condition_script": ""}
        clear_response = await api_test_client.patch(
            f"/api/automations/event/{automation_id}?conversation_id=test_api",
            json=clear_update,
        )
        assert clear_response.status_code == 200
        cleared_data = clear_response.json()

        # Verify condition_script was cleared
        assert not cleared_data["condition_script"]

    async def test_update_event_automation_rejects_invalid_inline_script(
        self, api_test_client: AsyncClient
    ) -> None:
        """A PATCH that swaps in an invalid inline script is rejected before it is
        persisted/re-stamped, just like the create path."""
        create_response = await api_test_client.post(
            "/api/automations/event",
            json={
                "name": "Update Invalid Script",
                "source_id": "indexing",
                "action_type": "script",
                "match_conditions": {"document_type": "pdf"},
                "action_config": {"script_code": "x = 1\n"},
                "conversation_id": "test_api",
            },
        )
        assert create_response.status_code == 200
        automation_id = create_response.json()["id"]

        update_response = await api_test_client.patch(
            f"/api/automations/event/{automation_id}?conversation_id=test_api",
            json={"action_config": {"script_code": "def broken(:\n"}},
        )
        assert update_response.status_code == 400
        assert "validation failed" in update_response.json()["detail"].lower()

    async def test_update_wake_llm_action_config_is_not_script_validated(
        self, api_test_client: AsyncClient
    ) -> None:
        """A PATCH that edits a wake_llm automation's context must not be routed
        through the script validator (which would reject it for having no
        script_code/script_name)."""
        create_response = await api_test_client.post(
            "/api/automations/event",
            json={
                "name": "Wake LLM Context Edit",
                "source_id": "indexing",
                "action_type": "wake_llm",
                "match_conditions": {"document_type": "pdf"},
                "action_config": {"context": "Original context"},
                "conversation_id": "test_api",
            },
        )
        assert create_response.status_code == 200
        automation_id = create_response.json()["id"]

        update_response = await api_test_client.patch(
            f"/api/automations/event/{automation_id}?conversation_id=test_api",
            json={"action_config": {"context": "Updated context"}},
        )
        assert update_response.status_code == 200
        assert update_response.json()["action_config"] == {"context": "Updated context"}

    async def test_delete_event_automation(self, api_test_client: AsyncClient) -> None:
        """Test deleting an event automation."""
        # Create an event automation
        automation_data = {
            "name": "Test Delete Event Automation",
            "source_id": "webhook",
            "action_type": "wake_llm",
            "match_conditions": {"event_type": "push"},
            "condition_script": "return event.get('action') == 'opened'",
            "conversation_id": "test_api",
        }

        create_response = await api_test_client.post(
            "/api/automations/event", json=automation_data
        )
        assert create_response.status_code == 200
        automation_id = create_response.json()["id"]

        # Delete the automation
        delete_response = await api_test_client.delete(
            f"/api/automations/event/{automation_id}?conversation_id=test_api"
        )
        assert delete_response.status_code == 200

        # Verify the automation no longer exists
        get_response = await api_test_client.get(
            f"/api/automations/event/{automation_id}?conversation_id=test_api"
        )
        assert get_response.status_code == 404

    async def test_enable_disable_event_automation(
        self, api_test_client: AsyncClient
    ) -> None:
        """Test enabling and disabling an event automation."""
        # Create an event automation
        automation_data = {
            "name": "Test Enable/Disable Event Automation",
            "source_id": "home_assistant",
            "action_type": "wake_llm",
            "match_conditions": {"entity_id": "light.kitchen"},
            "conversation_id": "test_api",
            "enabled": True,
        }

        create_response = await api_test_client.post(
            "/api/automations/event", json=automation_data
        )
        assert create_response.status_code == 200
        automation_id = create_response.json()["id"]
        assert create_response.json()["enabled"] is True

        # Disable the automation
        disable_response = await api_test_client.patch(
            f"/api/automations/event/{automation_id}/enabled?conversation_id=test_api&enabled=false"
        )
        assert disable_response.status_code == 200
        assert disable_response.json()["enabled"] is False

        # Enable the automation
        enable_response = await api_test_client.patch(
            f"/api/automations/event/{automation_id}/enabled?conversation_id=test_api&enabled=true"
        )
        assert enable_response.status_code == 200
        assert enable_response.json()["enabled"] is True


@pytest.mark.asyncio
class TestScheduleAutomationsAPI:
    """Test suite for schedule automation API endpoints."""

    async def test_create_schedule_automation(
        self, api_test_client: AsyncClient
    ) -> None:
        """Test creating a schedule automation."""
        automation_data = {
            "name": "Test Schedule Automation",
            "recurrence_rule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
            "action_type": "wake_llm",
            "action_config": {"message": "Good morning!"},
            "description": "Daily morning reminder",
            "conversation_id": "test_api",
        }

        response = await api_test_client.post(
            "/api/automations/schedule", json=automation_data
        )

        assert response.status_code == 200
        data = response.json()

        # Verify all fields are returned
        assert data["type"] == "schedule"
        assert data["name"] == automation_data["name"]
        assert data["recurrence_rule"] == automation_data["recurrence_rule"]
        assert data["action_type"] == automation_data["action_type"]
        assert data["action_config"] == automation_data["action_config"]
        assert data["description"] == automation_data["description"]
        assert data["conversation_id"] == automation_data["conversation_id"]
        assert "id" in data
        assert data["enabled"] is True
        assert data["next_scheduled_at"] is not None

    async def test_create_schedule_automation_validates_action_type(
        self, api_test_client: AsyncClient
    ) -> None:
        """Test that invalid action_type is rejected for schedule automations."""
        automation_data = {
            "name": "Test Invalid Schedule Action",
            "recurrence_rule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
            "action_type": "invalid_action",
            "conversation_id": "test_api",
        }

        response = await api_test_client.post(
            "/api/automations/schedule", json=automation_data
        )

        assert response.status_code == 400
        assert "Invalid action_type" in response.json()["detail"]

    async def test_create_schedule_automation_script_action_requires_script_code(
        self, api_test_client: AsyncClient
    ) -> None:
        """Test that script action type requires script_code in action_config."""
        automation_data = {
            "name": "Test Schedule Script Without Code",
            "recurrence_rule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
            "action_type": "script",
            "action_config": {},  # Missing script_code
            "conversation_id": "test_api",
        }

        response = await api_test_client.post(
            "/api/automations/schedule", json=automation_data
        )

        assert response.status_code == 400
        assert "script_code" in response.json()["detail"]

    async def test_create_schedule_automation_with_stored_script_name(
        self,
        api_test_client: AsyncClient,
        db_engine: AsyncEngine,
    ) -> None:
        """Test creating a schedule automation that references a stored script by name."""
        # Save the stored script in a fresh context so the transaction commits.
        db = Database(engine=db_engine)
        await db.scripts.save(
            name="daily_log_script",
            description="Daily logging script",
            script_code='print("daily")',
        )

        automation_data = {
            "name": "Stored Script Schedule",
            "recurrence_rule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
            "action_type": "script",
            "action_config": {"script_name": "daily_log_script"},
            "conversation_id": "test_api",
        }

        response = await api_test_client.post(
            "/api/automations/schedule", json=automation_data
        )

        assert response.status_code == 200, response.text
        data = response.json()
        assert data["name"] == "Stored Script Schedule"
        assert data["action_type"] == "script"
        assert data["action_config"]["script_name"] == "daily_log_script"

    async def test_get_schedule_automation(self, api_test_client: AsyncClient) -> None:
        """Test that GET endpoint returns schedule automation details."""
        # First create a schedule automation
        automation_data = {
            "name": "Test Get Schedule Automation",
            "recurrence_rule": "FREQ=WEEKLY;BYDAY=MO",
            "action_type": "wake_llm",
            "action_config": {"message": "Weekly report time!"},
            "conversation_id": "test_api",
        }

        create_response = await api_test_client.post(
            "/api/automations/schedule", json=automation_data
        )
        assert create_response.status_code == 200
        created_data = create_response.json()
        automation_id = created_data["id"]

        # Now get the automation by ID
        get_response = await api_test_client.get(
            f"/api/automations/schedule/{automation_id}?conversation_id=test_api"
        )
        assert get_response.status_code == 200
        data = get_response.json()

        # Verify fields match
        assert data["recurrence_rule"] == automation_data["recurrence_rule"]
        assert data["action_config"] == automation_data["action_config"]
        assert data["id"] == automation_id

    async def test_update_schedule_automation_recurrence_rule(
        self, api_test_client: AsyncClient
    ) -> None:
        """Test updating a schedule automation's recurrence_rule."""
        # Create initial automation
        initial_data = {
            "name": "Test Update Schedule Automation",
            "recurrence_rule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
            "action_type": "wake_llm",
            "action_config": {"message": "Morning!"},
            "conversation_id": "test_api",
        }

        create_response = await api_test_client.post(
            "/api/automations/schedule", json=initial_data
        )
        assert create_response.status_code == 200
        automation_id = create_response.json()["id"]

        # Update recurrence_rule
        update_data = {"recurrence_rule": "FREQ=DAILY;BYHOUR=18;BYMINUTE=0"}

        update_response = await api_test_client.patch(
            f"/api/automations/schedule/{automation_id}?conversation_id=test_api",
            json=update_data,
        )
        assert update_response.status_code == 200
        updated_data = update_response.json()

        # Verify recurrence_rule was updated
        assert updated_data["recurrence_rule"] == update_data["recurrence_rule"]

    async def test_delete_schedule_automation(
        self, api_test_client: AsyncClient
    ) -> None:
        """Test deleting a schedule automation."""
        # Create a schedule automation
        automation_data = {
            "name": "Test Delete Schedule Automation",
            "recurrence_rule": "FREQ=DAILY;BYHOUR=10;BYMINUTE=0",
            "action_type": "wake_llm",
            "action_config": {"message": "Time to delete!"},
            "conversation_id": "test_api",
        }

        create_response = await api_test_client.post(
            "/api/automations/schedule", json=automation_data
        )
        assert create_response.status_code == 200
        automation_id = create_response.json()["id"]

        # Delete the automation
        delete_response = await api_test_client.delete(
            f"/api/automations/schedule/{automation_id}?conversation_id=test_api"
        )
        assert delete_response.status_code == 200

        # Verify the automation no longer exists
        get_response = await api_test_client.get(
            f"/api/automations/schedule/{automation_id}?conversation_id=test_api"
        )
        assert get_response.status_code == 404

    async def test_enable_disable_schedule_automation(
        self, api_test_client: AsyncClient
    ) -> None:
        """Test enabling and disabling a schedule automation."""
        # Create a schedule automation
        automation_data = {
            "name": "Test Enable/Disable Schedule Automation",
            "recurrence_rule": "FREQ=DAILY;BYHOUR=12;BYMINUTE=0",
            "action_type": "wake_llm",
            "action_config": {"message": "Noon notification"},
            "conversation_id": "test_api",
            "enabled": True,
        }

        create_response = await api_test_client.post(
            "/api/automations/schedule", json=automation_data
        )
        assert create_response.status_code == 200
        automation_id = create_response.json()["id"]
        assert create_response.json()["enabled"] is True

        # Disable the automation
        disable_response = await api_test_client.patch(
            f"/api/automations/schedule/{automation_id}/enabled?conversation_id=test_api&enabled=false"
        )
        assert disable_response.status_code == 200
        assert disable_response.json()["enabled"] is False

        # Enable the automation
        enable_response = await api_test_client.patch(
            f"/api/automations/schedule/{automation_id}/enabled?conversation_id=test_api&enabled=true"
        )
        assert enable_response.status_code == 200
        assert enable_response.json()["enabled"] is True

    async def test_rejects_nested_action_type_and_supports_top_level_action_type_update(
        self, api_test_client: AsyncClient
    ) -> None:
        """API rejects action_type inside action_config and supports top-level action_type on PATCH."""
        bad_create = await api_test_client.post(
            "/api/automations/event",
            json={
                "name": "API Nested Action Type Reject",
                "source_id": "home_assistant",
                "match_conditions": {},
                "action_type": "wake_llm",
                "action_config": {"action_type": "script", "script_code": "x = 1\n"},
                "conversation_id": "test_api",
            },
        )
        assert bad_create.status_code == 400
        assert "action_type" in bad_create.json()["detail"]

        created = await api_test_client.post(
            "/api/automations/event",
            json={
                "name": "API Action Type Convert",
                "source_id": "home_assistant",
                "match_conditions": {},
                "action_type": "wake_llm",
                "action_config": {"context": "Initial wake"},
                "conversation_id": "test_api",
            },
        )
        assert created.status_code == 200
        auto_id = created.json()["id"]

        bad_patch = await api_test_client.patch(
            f"/api/automations/event/{auto_id}",
            json={
                "action_config": {"action_type": "script", "script_code": "x = 1\n"},
            },
        )
        assert bad_patch.status_code == 400

        converted = await api_test_client.patch(
            f"/api/automations/event/{auto_id}",
            json={
                "action_type": "script",
                "action_config": {"script_code": "x = 1\n"},
            },
        )
        assert converted.status_code == 200
        assert converted.json()["action_type"] == "script"
        assert converted.json()["action_config"]["script_code"] == "x = 1\n"


@pytest.mark.asyncio
class TestUpdateActionConfigProvenance:
    """PATCH changes who a script runs as only when it changes what it runs."""

    @staticmethod
    async def _create_foreign_script(db: Database, automation_type: str) -> int:
        """A script automation owned by a different profile and user than the API's."""
        action_config: ActionConfig = {
            "script_code": "x = 1\n",
            "conversation": "source",
        }
        if automation_type == "event":
            return await db.events.create_event_listener(
                name="Foreign Script",
                source_id="indexing",
                match_conditions={"document_type": "pdf"},
                conversation_id="test_api",
                interface_type="web",
                action_type="script",
                action_config=action_config,
                description="Original description",
                condition_script="return True",
                processing_profile_id="original_profile",
                created_by_user_id="original_user",
            )
        return await db.schedule_automations.create(
            name="Foreign Script",
            recurrence_rule="FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
            conversation_id="test_api",
            interface_type="web",
            action_type="script",
            action_config=action_config,
            description="Original description",
            timezone=ZoneInfo("UTC"),
            processing_profile_id="original_profile",
            created_by_user_id="original_user",
        )

    @staticmethod
    async def _stored(
        db: Database, automation_type: str, automation_id: int
    ) -> tuple[object, object, object, object]:
        row = (
            await db.events.get_event_listener_by_id(automation_id)
            if automation_type == "event"
            else await db.schedule_automations.get_by_id(automation_id)
        )
        assert row is not None
        return (
            row["action_type"],
            row["action_config"],
            row["processing_profile_id"],
            row["created_by_user_id"],
        )

    @pytest.mark.parametrize("automation_type", ["event", "schedule"])
    @pytest.mark.parametrize(
        ("body", "expected_status"),
        [
            pytest.param({"action_config": None}, 400, id="null"),
            pytest.param({"action_config": ["script_code"]}, 400, id="list"),
            pytest.param({"action_config": "x = 2"}, 400, id="string"),
            pytest.param({"action_config": {}}, 400, id="empty"),
            pytest.param(
                {"action_config": {"script_code": "def broken(:\n"}},
                400,
                id="invalid-script",
            ),
            pytest.param({"action_type": None}, 400, id="null-action-type"),
            pytest.param({"name": None}, 400, id="null-name"),
            pytest.param({"enabled": None}, 400, id="null-enabled"),
            pytest.param(
                {"action_config": {"script_code": "x = 1\n"}}, 200, id="same-script"
            ),
            pytest.param({"action_type": "script"}, 200, id="same-action-type"),
            pytest.param({"description": None}, 200, id="clear-description"),
        ],
    )
    async def test_rejected_or_no_op_edit_keeps_code_and_owner(
        self,
        api_test_client: AsyncClient,
        api_db_context: Database,
        automation_type: str,
        # ast-grep-ignore: no-dict-any - deliberately malformed request bodies
        body: dict[str, Any],
        expected_status: int,
    ) -> None:
        automation_id = await self._create_foreign_script(
            api_db_context, automation_type
        )

        response = await api_test_client.patch(
            f"/api/automations/{automation_type}/{automation_id}", json=body
        )

        assert response.status_code == expected_status, response.text
        assert await self._stored(api_db_context, automation_type, automation_id) == (
            "script",
            {"script_code": "x = 1\n", "conversation": "source"},
            "original_profile",
            "original_user",
        )
        if expected_status == 200:
            expected_description = (
                None if "description" in body else "Original description"
            )
            assert response.json()["description"] == expected_description

    @pytest.mark.parametrize("automation_type", ["event", "schedule"])
    async def test_changed_script_runs_as_the_editor(
        self,
        api_test_client: AsyncClient,
        api_db_context: Database,
        automation_type: str,
    ) -> None:
        automation_id = await self._create_foreign_script(
            api_db_context, automation_type
        )

        response = await api_test_client.patch(
            f"/api/automations/{automation_type}/{automation_id}",
            json={"action_config": {"script_code": "x = 2\n"}},
        )

        assert response.status_code == 200, response.text
        assert await self._stored(api_db_context, automation_type, automation_id) == (
            "script",
            {"script_code": "x = 2\n", "conversation": "source"},
            "chat_api_test_profile",
            "test_user",
        )

    async def test_null_clears_condition_script(
        self, api_test_client: AsyncClient, api_db_context: Database
    ) -> None:
        automation_id = await self._create_foreign_script(api_db_context, "event")

        response = await api_test_client.patch(
            f"/api/automations/event/{automation_id}", json={"condition_script": None}
        )

        assert response.status_code == 200, response.text
        assert response.json()["condition_script"] is None
