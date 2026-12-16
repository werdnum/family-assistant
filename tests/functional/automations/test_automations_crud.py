"""CRUD operations for automations (create, list, get, update, delete)."""

from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast
from zoneinfo import ZoneInfo

import pytest
from pydantic import SecretStr
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncEngine

from family_assistant.config_models import AppConfig, KeychuteConfig, ToolsConfig
from family_assistant.delegation_security import DelegationSecurityLevel
from family_assistant.processing import ProcessingService, ProcessingServiceConfig
from family_assistant.storage.database import Database
from family_assistant.storage.events import event_listeners_table
from family_assistant.storage.tasks import tasks_table
from family_assistant.tools.automations import (
    create_automation_tool,
    delete_automation_tool,
    disable_automation_tool,
    enable_automation_tool,
    get_automation_tool,
    list_automations_tool,
    update_automation_tool,
)
from family_assistant.tools.infrastructure import CompositeToolsProvider
from family_assistant.tools.types import ToolExecutionContext
from tests.mocks.idle_processing_service import IdleLLMClient

if TYPE_CHECKING:
    from family_assistant.storage.types import ActionConfig


@pytest.mark.asyncio
async def test_create_event_automation_basic(db_engine: AsyncEngine) -> None:
    """Test creating a basic event automation with wake_llm action."""
    db_ctx = Database(engine=db_engine)
    exec_context = ToolExecutionContext(
        interface_type="web",
        conversation_id="test_conv",
        user_name="test_user",
        turn_id="test_turn",
        db_context=db_ctx,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )

    # Act
    result = await create_automation_tool(
        exec_context=exec_context,
        name="Motion Detector",
        automation_type="event",
        trigger_config={
            "event_source": "home_assistant",
            "event_filter": {
                "entity_id": "sensor.hallway_motion",
                "new_state.state": "on",
            },
        },
        action_type="wake_llm",
        action_config={"context": "Motion detected in hallway"},
    )

    # Assert
    assert "Created event automation 'Motion Detector'" in result.get_text()
    assert "ID:" in result.get_text()
    assert "home_assistant" in result.get_text()


@pytest.mark.asyncio
async def test_create_schedule_automation_basic(db_engine: AsyncEngine) -> None:
    """Test creating a basic schedule automation."""
    db_ctx = Database(engine=db_engine)
    exec_context = ToolExecutionContext(
        interface_type="web",
        conversation_id="test_conv",
        user_name="test_user",
        turn_id="test_turn",
        db_context=db_ctx,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )

    # Act - create daily 7am reminder
    result = await create_automation_tool(
        exec_context=exec_context,
        name="Morning Reminder",
        automation_type="schedule",
        trigger_config={
            "recurrence_rule": "FREQ=DAILY;BYHOUR=7;BYMINUTE=0",
        },
        action_type="wake_llm",
        action_config={"context": "Time for morning review"},
        description="Daily morning reminder",
    )

    # Assert
    assert "Created schedule automation 'Morning Reminder'" in result.get_text()
    assert "ID:" in result.get_text()
    assert "Next run:" in result.get_text()


def _exec_context_with_profile(
    db_ctx: Database,
    *,
    conversation_id: str,
    processing_profile_id: str | None,
    user_id: str | None,
) -> ToolExecutionContext:
    return ToolExecutionContext(
        interface_type="web",
        conversation_id=conversation_id,
        user_name="test_user",
        turn_id="test_turn",
        db_context=db_ctx,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        timezone=ZoneInfo("UTC"),
        processing_profile_id=processing_profile_id,
        user_id=user_id,
        credential_resolvers=None,
        api_backend=None,
    )


@pytest.mark.asyncio
async def test_create_event_automation_records_creator_provenance(
    db_engine: AsyncEngine,
) -> None:
    """Creating an event automation records the creating profile and user."""
    db_ctx = Database(engine=db_engine)
    exec_context = _exec_context_with_profile(
        db_ctx,
        conversation_id="prov_event_conv",
        processing_profile_id="complex_tasks",
        user_id="user-123",
    )
    result = await create_automation_tool(
        exec_context=exec_context,
        name="Provenance Event",
        automation_type="event",
        trigger_config={"event_source": "home_assistant", "event_filter": {}},
        action_type="script",
        action_config={"script_code": "x = 1\n"},
    )
    created_data = result.get_data()
    assert isinstance(created_data, dict)
    listener_id = int(created_data["id"])

    listener = await db_ctx.events.get_event_listener_by_id(listener_id)
    assert listener is not None
    assert listener["processing_profile_id"] == "complex_tasks"
    assert listener["created_by_user_id"] == "user-123"


@pytest.mark.asyncio
async def test_create_schedule_automation_records_creator_provenance(
    db_engine: AsyncEngine,
) -> None:
    """Creating a schedule automation records the creating profile and user."""
    db_ctx = Database(engine=db_engine)
    exec_context = _exec_context_with_profile(
        db_ctx,
        conversation_id="prov_sched_conv",
        processing_profile_id="complex_tasks",
        user_id="user-456",
    )
    result = await create_automation_tool(
        exec_context=exec_context,
        name="Provenance Schedule",
        automation_type="schedule",
        trigger_config={"recurrence_rule": "FREQ=DAILY;BYHOUR=7;BYMINUTE=0"},
        action_type="script",
        action_config={"script_code": "x = 1\n"},
    )
    created_data = result.get_data()
    assert isinstance(created_data, dict)
    automation_id = int(created_data["id"])

    automation = await db_ctx.schedule_automations.get_by_id(automation_id)
    assert automation is not None
    assert automation["processing_profile_id"] == "complex_tasks"
    assert automation["created_by_user_id"] == "user-456"


@pytest.mark.asyncio
async def test_update_automation_revalidates_script(db_engine: AsyncEngine) -> None:
    """Updating an automation re-validates the new inline script."""
    db_ctx = Database(engine=db_engine)
    exec_context = _exec_context_with_profile(
        db_ctx,
        conversation_id="revalidate_conv",
        processing_profile_id="complex_tasks",
        user_id="user-789",
    )
    created = await create_automation_tool(
        exec_context=exec_context,
        name="Revalidate Script",
        automation_type="event",
        trigger_config={"event_source": "home_assistant", "event_filter": {}},
        action_type="script",
        action_config={"script_code": "x = 1\n"},
    )
    created_data = created.get_data()
    assert isinstance(created_data, dict)
    automation_id = int(created_data["id"])

    # Updating with a syntactically invalid script is rejected by validation.
    result = await update_automation_tool(
        exec_context=exec_context,
        automation_id=automation_id,
        automation_type="event",
        action_config={"script_code": "def broken(:\n"},
    )

    data = result.get_data()
    assert isinstance(data, dict)
    assert "error" in data
    assert "validation failed" in data["error"].lower()


@pytest.mark.asyncio
async def test_update_automation_rejects_missing_stored_script(
    db_engine: AsyncEngine,
) -> None:
    """Updating a script automation to reference a nonexistent stored script is
    rejected at the boundary instead of failing later at execution time."""
    db_ctx = Database(engine=db_engine)
    exec_context = _exec_context_with_profile(
        db_ctx,
        conversation_id="stored_script_conv",
        processing_profile_id="complex_tasks",
        user_id="user-789",
    )
    created = await create_automation_tool(
        exec_context=exec_context,
        name="Stored Script Update",
        automation_type="event",
        trigger_config={"event_source": "home_assistant", "event_filter": {}},
        action_type="script",
        action_config={"script_code": "x = 1\n"},
    )
    created_data = created.get_data()
    assert isinstance(created_data, dict)
    automation_id = int(created_data["id"])

    result = await update_automation_tool(
        exec_context=exec_context,
        automation_id=automation_id,
        automation_type="event",
        action_config={"script_name": "does-not-exist"},
    )

    data = result.get_data()
    assert isinstance(data, dict)
    assert "error" in data
    assert "does-not-exist" in data["error"]


@pytest.mark.asyncio
async def test_create_automation_cross_type_name_uniqueness(
    db_engine: AsyncEngine,
) -> None:
    """Test that automation names must be unique across both event and schedule types."""
    db_ctx = Database(engine=db_engine)
    exec_context = ToolExecutionContext(
        interface_type="web",
        conversation_id="test_conv",
        user_name="test_user",
        turn_id="test_turn",
        db_context=db_ctx,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )

    # Create event automation
    await create_automation_tool(
        exec_context=exec_context,
        name="Duplicate Name Test",
        automation_type="event",
        trigger_config={
            "event_source": "home_assistant",
            "event_filter": {"entity_id": "light.test"},
        },
        action_type="wake_llm",
        action_config={"context": "Event triggered"},
    )

    # Try to create schedule automation with same name in new context
    db_ctx = Database(engine=db_engine)
    exec_context = ToolExecutionContext(
        interface_type="web",
        conversation_id="test_conv",
        user_name="test_user",
        turn_id="test_turn",
        db_context=db_ctx,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )

    result = await create_automation_tool(
        exec_context=exec_context,
        name="Duplicate Name Test",
        automation_type="schedule",
        trigger_config={"recurrence_rule": "FREQ=DAILY"},
        action_type="wake_llm",
        action_config={"context": "Schedule triggered"},
    )

    # Assert - should fail with error
    assert "Error:" in result.get_text()
    assert "already exists" in result.get_text().lower()


@pytest.mark.asyncio
async def test_create_automation_with_script_action(db_engine: AsyncEngine) -> None:
    """Test creating an automation with script action type."""
    db_ctx = Database(engine=db_engine)
    exec_context = ToolExecutionContext(
        interface_type="web",
        conversation_id="test_conv",
        user_name="test_user",
        turn_id="test_turn",
        db_context=db_ctx,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )

    script_code = """
def log_event():
    return "Event logged"

log_event()
"""

    result = await create_automation_tool(
        exec_context=exec_context,
        name="Script Automation",
        automation_type="event",
        trigger_config={
            "event_source": "indexing",
            "event_filter": {"document_type": "pdf"},
        },
        action_type="script",
        action_config={"script_code": script_code, "task_name": "Log Event"},
    )

    assert "Created event automation 'Script Automation'" in result.get_text()


@pytest.mark.asyncio
async def test_create_automation_with_stored_script_name(
    db_engine: AsyncEngine,
) -> None:
    """Test creating an automation that references a stored script by name."""
    db_ctx = Database(engine=db_engine)
    # First save a stored script to reference
    await db_ctx.scripts.save(
        name="log_event",
        description="Log an event",
        script_code='print("event")',
    )

    exec_context = ToolExecutionContext(
        interface_type="web",
        conversation_id="test_conv",
        user_name="test_user",
        turn_id="test_turn",
        db_context=db_ctx,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )

    result = await create_automation_tool(
        exec_context=exec_context,
        name="Stored Script Automation",
        automation_type="event",
        trigger_config={
            "event_source": "indexing",
            "event_filter": {"document_type": "pdf"},
        },
        action_type="script",
        action_config={"script_name": "log_event"},
    )

    assert "Created event automation 'Stored Script Automation'" in result.get_text()


@pytest.mark.asyncio
async def test_create_automation_accepts_configured_keychute_api(
    db_engine: AsyncEngine,
) -> None:
    """Scheduled-script validation uses the configured runtime API namespace."""
    db_ctx = Database(engine=db_engine)
    processing_service = ProcessingService(
        llm_client=IdleLLMClient(),
        tools_provider=CompositeToolsProvider(providers=[]),
        service_config=ProcessingServiceConfig(
            id="default_assistant",
            prompts={"system_prompt": "Test profile"},
            timezone=ZoneInfo("UTC"),
            history_compact_at_tokens=0,
            history_min_turns=0,
            history_max_age_hours=1,
            tools_config=ToolsConfig(),
            delegation_security_level=DelegationSecurityLevel.BLOCKED,
        ),
        app_config=AppConfig(
            keychute_config=KeychuteConfig(
                enabled=True,
                url="https://keychute.test",
                token=SecretStr("client-token"),
            )
        ),
        context_providers=[],
        server_url=None,
    )
    exec_context = ToolExecutionContext(
        interface_type="web",
        conversation_id="test_conv_keychute",
        user_name="test_user",
        turn_id="test_turn",
        db_context=db_ctx,
        processing_service=processing_service,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )

    result = await create_automation_tool(
        exec_context=exec_context,
        name="Brokered Request Automation",
        automation_type="schedule",
        trigger_config={"recurrence_rule": "FREQ=DAILY"},
        action_type="script",
        action_config={
            "script_code": ('keychute_http_request("weather", "https://example.test")')
        },
    )

    assert (
        "Created schedule automation 'Brokered Request Automation'" in result.get_text()
    )


@pytest.mark.asyncio
async def test_create_automation_invalid_type(db_engine: AsyncEngine) -> None:
    """Test that creating automation with invalid type fails."""
    db_ctx = Database(engine=db_engine)
    exec_context = ToolExecutionContext(
        interface_type="web",
        conversation_id="test_conv",
        user_name="test_user",
        turn_id="test_turn",
        db_context=db_ctx,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )

    result = await create_automation_tool(
        exec_context=exec_context,
        name="Invalid Type Test",
        automation_type="invalid_type",  # type: ignore
        trigger_config={"test": "value"},
        action_type="wake_llm",
        action_config={"context": "Test"},
    )

    assert "Error:" in result.get_text()
    assert "Invalid automation_type" in result.get_text()


@pytest.mark.asyncio
async def test_create_automation_missing_trigger_config(db_engine: AsyncEngine) -> None:
    """Test that missing required trigger config fields fails gracefully."""
    db_ctx = Database(engine=db_engine)
    exec_context = ToolExecutionContext(
        interface_type="web",
        conversation_id="test_conv",
        user_name="test_user",
        turn_id="test_turn",
        db_context=db_ctx,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )

    # Event automation missing event_source
    result = await create_automation_tool(
        exec_context=exec_context,
        name="Missing Event Source",
        automation_type="event",
        trigger_config={"event_filter": {}},  # Missing event_source
        action_type="wake_llm",
        action_config={"context": "Test"},
    )

    assert "Error:" in result.get_text()
    assert "event_source" in result.get_text().lower()


@pytest.mark.asyncio
async def test_create_automation_missing_recurrence_rule(
    db_engine: AsyncEngine,
) -> None:
    """Test that schedule automation without recurrence_rule fails."""
    db_ctx = Database(engine=db_engine)
    exec_context = ToolExecutionContext(
        interface_type="web",
        conversation_id="test_conv",
        user_name="test_user",
        turn_id="test_turn",
        db_context=db_ctx,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )

    result = await create_automation_tool(
        exec_context=exec_context,
        name="Missing RRULE",
        automation_type="schedule",
        trigger_config={},  # Missing recurrence_rule
        action_type="wake_llm",
        action_config={"context": "Test"},
    )

    assert "Error:" in result.get_text()
    assert "recurrence_rule" in result.get_text().lower()


@pytest.mark.asyncio
async def test_list_automations_empty(db_engine: AsyncEngine) -> None:
    """Test listing automations when none exist."""
    db_ctx = Database(engine=db_engine)
    exec_context = ToolExecutionContext(
        interface_type="web",
        conversation_id="empty_conv",
        user_name="test_user",
        turn_id="test_turn",
        db_context=db_ctx,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )

    result = await list_automations_tool(exec_context=exec_context)

    assert "No automations found" in result.get_text()


@pytest.mark.asyncio
async def test_list_automations_with_both_types(db_engine: AsyncEngine) -> None:
    """Test listing automations shows both event and schedule types."""
    db_ctx = Database(engine=db_engine)
    exec_context = ToolExecutionContext(
        interface_type="web",
        conversation_id="list_test_conv",
        user_name="test_user",
        turn_id="test_turn",
        db_context=db_ctx,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )

    # Create event automation
    await create_automation_tool(
        exec_context=exec_context,
        name="Event Auto",
        automation_type="event",
        trigger_config={
            "event_source": "home_assistant",
            "event_filter": {},
        },
        action_type="wake_llm",
        action_config={"context": "Event"},
    )

    # Create schedule automation
    await create_automation_tool(
        exec_context=exec_context,
        name="Schedule Auto",
        automation_type="schedule",
        trigger_config={"recurrence_rule": "FREQ=DAILY"},
        action_type="wake_llm",
        action_config={"context": "Schedule"},
    )

    # List all
    db_ctx = Database(engine=db_engine)
    exec_context.db_context = db_ctx
    result = await list_automations_tool(exec_context=exec_context)

    assert "Found 2 automation(s)" in result.get_text()
    assert "Event Auto" in result.get_text()
    assert "Schedule Auto" in result.get_text()
    assert "(event)" in result.get_text()
    assert "(schedule)" in result.get_text()


@pytest.mark.asyncio
async def test_list_automations_filter_by_type(db_engine: AsyncEngine) -> None:
    """Test filtering automations by type."""
    db_ctx = Database(engine=db_engine)
    exec_context = ToolExecutionContext(
        interface_type="web",
        conversation_id="filter_test_conv",
        user_name="test_user",
        turn_id="test_turn",
        db_context=db_ctx,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )

    # Create multiple automations
    await create_automation_tool(
        exec_context=exec_context,
        name="Event 1",
        automation_type="event",
        trigger_config={"event_source": "home_assistant", "event_filter": {}},
        action_type="wake_llm",
        action_config={"context": "E1"},
    )

    await create_automation_tool(
        exec_context=exec_context,
        name="Schedule 1",
        automation_type="schedule",
        trigger_config={"recurrence_rule": "FREQ=DAILY"},
        action_type="wake_llm",
        action_config={"context": "S1"},
    )

    # Filter by event type
    db_ctx = Database(engine=db_engine)
    exec_context.db_context = db_ctx
    result = await list_automations_tool(
        exec_context=exec_context, automation_type="event"
    )

    assert "Found 1 automation(s)" in result.get_text()
    assert "Event 1" in result.get_text()
    assert "Schedule 1" not in result.get_text()

    # Filter by schedule type
    db_ctx = Database(engine=db_engine)
    exec_context.db_context = db_ctx
    result = await list_automations_tool(
        exec_context=exec_context, automation_type="schedule"
    )

    assert "Found 1 automation(s)" in result.get_text()
    assert "Schedule 1" in result.get_text()
    assert "Event 1" not in result.get_text()


@pytest.mark.asyncio
async def test_list_automations_filter_enabled_only(db_engine: AsyncEngine) -> None:
    """Test filtering automations by enabled status."""
    db_ctx = Database(engine=db_engine)
    exec_context = ToolExecutionContext(
        interface_type="web",
        conversation_id="enabled_filter_conv",
        user_name="test_user",
        turn_id="test_turn",
        db_context=db_ctx,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )

    # Create automations
    await create_automation_tool(
        exec_context=exec_context,
        name="Enabled Auto",
        automation_type="event",
        trigger_config={"event_source": "home_assistant", "event_filter": {}},
        action_type="wake_llm",
        action_config={"context": "Test"},
    )

    result2 = await create_automation_tool(
        exec_context=exec_context,
        name="To Be Disabled",
        automation_type="schedule",
        trigger_config={"recurrence_rule": "FREQ=DAILY"},
        action_type="wake_llm",
        action_config={"context": "Test"},
    )

    # Extract ID from result
    data = result2.get_data()
    assert isinstance(data, dict), "Expected structured data"
    assert "id" in data, "Missing id in result data"
    auto_id = int(data["id"])

    # Disable one automation
    await disable_automation_tool(
        exec_context=exec_context,
        automation_id=auto_id,
        automation_type="schedule",
    )

    # List only enabled
    db_ctx = Database(engine=db_engine)
    exec_context.db_context = db_ctx
    result = await list_automations_tool(exec_context=exec_context, enabled_only=True)

    assert "Found 1 automation(s)" in result.get_text()
    assert "Enabled Auto" in result.get_text()
    assert "To Be Disabled" not in result.get_text()


@pytest.mark.asyncio
async def test_get_automation_event_type(db_engine: AsyncEngine) -> None:
    """Test getting details of an event automation."""
    db_ctx = Database(engine=db_engine)
    exec_context = ToolExecutionContext(
        interface_type="web",
        conversation_id="get_test_conv",
        user_name="test_user",
        turn_id="test_turn",
        db_context=db_ctx,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )

    # Create automation
    result = await create_automation_tool(
        exec_context=exec_context,
        name="Get Test Auto",
        automation_type="event",
        trigger_config={
            "event_source": "home_assistant",
            "event_filter": {"entity_id": "light.test"},
        },
        action_type="wake_llm",
        action_config={"context": "Light changed"},
        description="Test automation for get",
    )

    # Extract ID
    data = result.get_data()
    assert isinstance(data, dict), "Expected structured data"
    assert "id" in data, "Missing id in result data"
    auto_id = int(data["id"])

    # Get automation details
    db_ctx = Database(engine=db_engine)
    exec_context.db_context = db_ctx
    result = await get_automation_tool(
        exec_context=exec_context,
        automation_id=auto_id,
        automation_type="event",
    )

    assert "Get Test Auto" in result.get_text()
    assert "Type: event" in result.get_text()
    assert "Status: enabled" in result.get_text()
    # Event source may be shown as "Event source: home_assistant" or similar
    # The key thing is the automation is retrieved successfully
    assert "Test automation for get" in result.get_text()


@pytest.mark.asyncio
async def test_get_automation_schedule_type(db_engine: AsyncEngine) -> None:
    """Test getting details of a schedule automation."""
    db_ctx = Database(engine=db_engine)
    exec_context = ToolExecutionContext(
        interface_type="web",
        conversation_id="get_sched_conv",
        user_name="test_user",
        turn_id="test_turn",
        db_context=db_ctx,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )

    result = await create_automation_tool(
        exec_context=exec_context,
        name="Schedule Get Test",
        automation_type="schedule",
        trigger_config={"recurrence_rule": "FREQ=DAILY;BYHOUR=8"},
        action_type="wake_llm",
        action_config={"context": "Morning check"},
        description="Daily morning automation",
    )

    data = result.get_data()
    assert isinstance(data, dict), "Expected structured data"
    assert "id" in data, "Missing id in result data"
    auto_id = int(data["id"])

    db_ctx = Database(engine=db_engine)
    exec_context.db_context = db_ctx
    result = await get_automation_tool(
        exec_context=exec_context,
        automation_id=auto_id,
        automation_type="schedule",
    )

    assert "Schedule Get Test" in result.get_text()
    assert "Type: schedule" in result.get_text()
    assert "FREQ=DAILY;BYHOUR=8" in result.get_text()
    assert "Next run:" in result.get_text()


@pytest.mark.asyncio
async def test_get_automation_not_found(db_engine: AsyncEngine) -> None:
    """Test getting a non-existent automation returns error."""
    db_ctx = Database(engine=db_engine)
    exec_context = ToolExecutionContext(
        interface_type="web",
        conversation_id="get_fail_conv",
        user_name="test_user",
        turn_id="test_turn",
        db_context=db_ctx,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )

    result = await get_automation_tool(
        exec_context=exec_context,
        automation_id=99999,
        automation_type="event",
    )

    assert "Error:" in result.get_text()
    assert "not found" in result.get_text().lower()


@pytest.mark.asyncio
async def test_update_automation_action_config(db_engine: AsyncEngine) -> None:
    """Updating a wake_llm automation's action_config persists the new config.

    wake_llm configs are not routed through the script validator, which would
    reject them for having no script fields."""
    db_ctx = Database(engine=db_engine)
    exec_context = _exec_context_with_profile(
        db_ctx,
        conversation_id="update_test_conv",
        processing_profile_id="complex_tasks",
        user_id="user-789",
    )

    # Create automation
    result = await create_automation_tool(
        exec_context=exec_context,
        name="Update Test",
        automation_type="event",
        trigger_config={"event_source": "home_assistant", "event_filter": {}},
        action_type="wake_llm",
        action_config={"context": "Original context"},
    )

    data = result.get_data()
    assert isinstance(data, dict), "Expected structured data"
    assert "id" in data, "Missing id in result data"
    auto_id = int(data["id"])

    # Update action config
    result = await update_automation_tool(
        exec_context=exec_context,
        automation_id=auto_id,
        automation_type="event",
        action_config={"context": "Updated context"},
    )

    data = result.get_data()
    assert isinstance(data, dict), "Expected structured data"
    assert data.get("success") is True, "Update should succeed"

    # Verify update
    db_ctx = Database(engine=db_engine)
    exec_context.db_context = db_ctx
    result = await get_automation_tool(
        exec_context=exec_context,
        automation_id=auto_id,
        automation_type="event",
    )

    assert "Updated context" in result.get_text()
    fetched = result.get_data()
    assert isinstance(fetched, dict)
    assert fetched["action_config"] == {"context": "Updated context"}


@pytest.mark.asyncio
async def test_update_automation_description(db_engine: AsyncEngine) -> None:
    """Test updating an automation's description."""
    db_ctx = Database(engine=db_engine)
    exec_context = ToolExecutionContext(
        interface_type="web",
        conversation_id="update_desc_conv",
        user_name="test_user",
        turn_id="test_turn",
        db_context=db_ctx,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )

    result = await create_automation_tool(
        exec_context=exec_context,
        name="Desc Test",
        automation_type="schedule",
        trigger_config={"recurrence_rule": "FREQ=DAILY"},
        action_type="wake_llm",
        action_config={"context": "Test"},
        description="Original description",
    )

    data = result.get_data()
    assert isinstance(data, dict), "Expected structured data"
    assert "id" in data, "Missing id in result data"
    auto_id = int(data["id"])

    result = await update_automation_tool(
        exec_context=exec_context,
        automation_id=auto_id,
        automation_type="schedule",
        description="Updated description",
    )

    data = result.get_data()
    assert isinstance(data, dict), "Expected structured data"
    assert data.get("success") is True, "Update should succeed"

    db_ctx = Database(engine=db_engine)
    exec_context.db_context = db_ctx
    result = await get_automation_tool(
        exec_context=exec_context,
        automation_id=auto_id,
        automation_type="schedule",
    )

    assert "Updated description" in result.get_text()


@pytest.mark.asyncio
async def test_update_automation_trigger_config_schedule(
    db_engine: AsyncEngine,
) -> None:
    """Test updating a schedule automation's recurrence rule."""
    db_ctx = Database(engine=db_engine)
    exec_context = ToolExecutionContext(
        interface_type="web",
        conversation_id="update_rrule_conv",
        user_name="test_user",
        turn_id="test_turn",
        db_context=db_ctx,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )

    result = await create_automation_tool(
        exec_context=exec_context,
        name="RRULE Test",
        automation_type="schedule",
        trigger_config={"recurrence_rule": "FREQ=DAILY"},
        action_type="wake_llm",
        action_config={"context": "Test"},
    )

    data = result.get_data()
    assert isinstance(data, dict), "Expected structured data"
    assert "id" in data, "Missing id in result data"
    auto_id = int(data["id"])

    result = await update_automation_tool(
        exec_context=exec_context,
        automation_id=auto_id,
        automation_type="schedule",
        trigger_config={"recurrence_rule": "FREQ=WEEKLY;BYDAY=MO"},
    )

    data = result.get_data()
    assert isinstance(data, dict), "Expected structured data"
    assert data.get("success") is True, "Update should succeed"

    db_ctx = Database(engine=db_engine)
    exec_context.db_context = db_ctx
    result = await get_automation_tool(
        exec_context=exec_context,
        automation_id=auto_id,
        automation_type="schedule",
    )

    assert "FREQ=WEEKLY;BYDAY=MO" in result.get_text()


@pytest.mark.asyncio
async def test_update_automation_not_found(db_engine: AsyncEngine) -> None:
    """Test updating a non-existent automation returns error."""
    db_ctx = Database(engine=db_engine)
    exec_context = ToolExecutionContext(
        interface_type="web",
        conversation_id="update_fail_conv",
        user_name="test_user",
        turn_id="test_turn",
        db_context=db_ctx,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )

    result = await update_automation_tool(
        exec_context=exec_context,
        automation_id=99999,
        automation_type="event",
        description="New description",
    )

    assert "Error:" in result.get_text()
    assert "not found" in result.get_text().lower()


@pytest.mark.asyncio
async def test_enable_disable_automation(db_engine: AsyncEngine) -> None:
    """Test enabling and disabling an automation."""
    db_ctx = Database(engine=db_engine)
    exec_context = ToolExecutionContext(
        interface_type="web",
        conversation_id="toggle_conv",
        user_name="test_user",
        turn_id="test_turn",
        db_context=db_ctx,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )

    result = await create_automation_tool(
        exec_context=exec_context,
        name="Toggle Test",
        automation_type="event",
        trigger_config={"event_source": "home_assistant", "event_filter": {}},
        action_type="wake_llm",
        action_config={"context": "Test"},
    )

    data = result.get_data()
    assert isinstance(data, dict), "Expected structured data"
    assert "id" in data, "Missing id in result data"
    auto_id = int(data["id"])

    # Disable
    result = await disable_automation_tool(
        exec_context=exec_context,
        automation_id=auto_id,
        automation_type="event",
    )

    data = result.get_data()
    assert isinstance(data, dict), "Expected structured data"
    assert data.get("enabled") is False, "Automation should be disabled"

    # Verify disabled
    db_ctx = Database(engine=db_engine)
    exec_context.db_context = db_ctx
    result = await get_automation_tool(
        exec_context=exec_context,
        automation_id=auto_id,
        automation_type="event",
    )

    assert "Status: disabled" in result.get_text()

    # Enable
    db_ctx = Database(engine=db_engine)
    exec_context.db_context = db_ctx
    result = await enable_automation_tool(
        exec_context=exec_context,
        automation_id=auto_id,
        automation_type="event",
    )

    data = result.get_data()
    assert isinstance(data, dict), "Expected structured data"
    assert data.get("enabled") is True, "Automation should be enabled"

    # Verify enabled
    db_ctx = Database(engine=db_engine)
    exec_context.db_context = db_ctx
    result = await get_automation_tool(
        exec_context=exec_context,
        automation_id=auto_id,
        automation_type="event",
    )

    assert "Status: enabled" in result.get_text()


@pytest.mark.asyncio
async def test_delete_automation(db_engine: AsyncEngine) -> None:
    """Test deleting an automation."""
    db_ctx = Database(engine=db_engine)
    exec_context = ToolExecutionContext(
        interface_type="web",
        conversation_id="delete_conv",
        user_name="test_user",
        turn_id="test_turn",
        db_context=db_ctx,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )

    result = await create_automation_tool(
        exec_context=exec_context,
        name="Delete Test",
        automation_type="event",
        trigger_config={"event_source": "home_assistant", "event_filter": {}},
        action_type="wake_llm",
        action_config={"context": "Test"},
    )

    data = result.get_data()
    assert isinstance(data, dict), "Expected structured data"
    assert "id" in data, "Missing id in result data"
    auto_id = int(data["id"])

    # Delete
    result = await delete_automation_tool(
        exec_context=exec_context,
        automation_id=auto_id,
        automation_type="event",
    )

    data = result.get_data()
    assert isinstance(data, dict), "Expected structured data"
    assert data.get("deleted") is True, "Automation should be deleted"

    # Verify deleted
    db_ctx = Database(engine=db_engine)
    exec_context.db_context = db_ctx
    result = await get_automation_tool(
        exec_context=exec_context,
        automation_id=auto_id,
        automation_type="event",
    )

    assert "Error:" in result.get_text()
    assert "not found" in result.get_text().lower()


@pytest.mark.asyncio
async def test_delete_automation_not_found(db_engine: AsyncEngine) -> None:
    """Test deleting a non-existent automation returns error."""
    db_ctx = Database(engine=db_engine)
    exec_context = ToolExecutionContext(
        interface_type="web",
        conversation_id="delete_fail_conv",
        user_name="test_user",
        turn_id="test_turn",
        db_context=db_ctx,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )

    result = await delete_automation_tool(
        exec_context=exec_context,
        automation_id=99999,
        automation_type="schedule",
    )

    assert "Error:" in result.get_text()
    assert "not found" in result.get_text().lower()


@pytest.mark.asyncio
async def test_create_event_automation_with_condition_script(
    db_engine: AsyncEngine,
) -> None:
    """Test creating an event automation with a condition_script in trigger_config."""
    db_ctx = Database(engine=db_engine)
    exec_context = ToolExecutionContext(
        interface_type="web",
        conversation_id="cond_script_create_conv",
        user_name="test_user",
        turn_id="test_turn",
        db_context=db_ctx,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )

    result = await create_automation_tool(
        exec_context=exec_context,
        name="Condition Script Create Test",
        automation_type="event",
        trigger_config={
            "event_source": "home_assistant",
            "event_filter": {"entity_id": "person.test"},
            "condition_script": "event.get('new_state', {}).get('state') == 'home'",
        },
        action_type="wake_llm",
        action_config={"context": "Person arrived home"},
    )

    data = result.get_data()
    assert isinstance(data, dict)
    auto_id = int(data["id"])

    db_ctx = Database(engine=db_engine)
    exec_context.db_context = db_ctx
    result = await get_automation_tool(
        exec_context=exec_context,
        automation_id=auto_id,
        automation_type="event",
    )

    result_data = result.get_data()
    assert isinstance(result_data, dict)
    assert (
        result_data["condition_script"]
        == "event.get('new_state', {}).get('state') == 'home'"
    )


@pytest.mark.asyncio
async def test_update_event_automation_condition_script(
    db_engine: AsyncEngine,
) -> None:
    """Test updating an event automation to add a condition_script via trigger_config."""
    db_ctx = Database(engine=db_engine)
    exec_context = ToolExecutionContext(
        interface_type="web",
        conversation_id="cond_script_update_conv",
        user_name="test_user",
        turn_id="test_turn",
        db_context=db_ctx,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )

    # Create without condition_script
    result = await create_automation_tool(
        exec_context=exec_context,
        name="Condition Script Update Test",
        automation_type="event",
        trigger_config={
            "event_source": "home_assistant",
            "event_filter": {"entity_id": "person.test"},
        },
        action_type="wake_llm",
        action_config={"context": "Test"},
    )

    data = result.get_data()
    assert isinstance(data, dict)
    auto_id = int(data["id"])

    # Update to add condition_script
    result = await update_automation_tool(
        exec_context=exec_context,
        automation_id=auto_id,
        automation_type="event",
        trigger_config={
            "condition_script": "int(render_home_assistant_template(template='{{ now().hour }}')) >= 12",
        },
    )

    data = result.get_data()
    assert isinstance(data, dict)
    assert data.get("success") is True

    # Verify the condition_script was persisted
    db_ctx = Database(engine=db_engine)
    exec_context.db_context = db_ctx
    result = await get_automation_tool(
        exec_context=exec_context,
        automation_id=auto_id,
        automation_type="event",
    )

    result_data = result.get_data()
    assert isinstance(result_data, dict)
    assert (
        result_data["condition_script"]
        == "int(render_home_assistant_template(template='{{ now().hour }}')) >= 12"
    )


@pytest.mark.asyncio
async def test_update_event_automation_preserves_condition_script(
    db_engine: AsyncEngine,
) -> None:
    """Test that updating other fields preserves an existing condition_script."""
    db_ctx = Database(engine=db_engine)
    exec_context = ToolExecutionContext(
        interface_type="web",
        conversation_id="cond_script_preserve_conv",
        user_name="test_user",
        turn_id="test_turn",
        db_context=db_ctx,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )

    # Create with condition_script
    result = await create_automation_tool(
        exec_context=exec_context,
        name="Preserve Condition Script Test",
        automation_type="event",
        trigger_config={
            "event_source": "home_assistant",
            "event_filter": {"entity_id": "person.test"},
            "condition_script": "event.get('old_state') != event.get('new_state')",
        },
        action_type="wake_llm",
        action_config={"context": "Test"},
    )

    data = result.get_data()
    assert isinstance(data, dict)
    auto_id = int(data["id"])

    # Update description only (no trigger_config)
    result = await update_automation_tool(
        exec_context=exec_context,
        automation_id=auto_id,
        automation_type="event",
        description="Updated description",
    )

    data = result.get_data()
    assert isinstance(data, dict)
    assert data.get("success") is True

    # Verify condition_script is preserved
    db_ctx = Database(engine=db_engine)
    exec_context.db_context = db_ctx
    result = await get_automation_tool(
        exec_context=exec_context,
        automation_id=auto_id,
        automation_type="event",
    )

    result_data = result.get_data()
    assert isinstance(result_data, dict)
    assert (
        result_data["condition_script"]
        == "event.get('old_state') != event.get('new_state')"
    )
    assert result_data["description"] == "Updated description"


@pytest.mark.asyncio
async def test_schedule_provenance_change_rebuilds_pending_task(
    db_engine: AsyncEngine,
) -> None:
    """Re-stamping a schedule automation's provenance (even with an unchanged
    action_config) rebuilds the pending task so the next run uses the new
    profile, not the stale one."""
    action_config = cast("ActionConfig", {"script_code": "x = 1\n"})
    db_ctx = Database(engine=db_engine)
    automation_id = await db_ctx.schedule_automations.create(
        name="Provenance Resync",
        recurrence_rule="FREQ=DAILY;BYHOUR=7;BYMINUTE=0",
        action_type="script",
        action_config=action_config,
        conversation_id="resync_conv",
        timezone=ZoneInfo("UTC"),
        processing_profile_id="profile_a",
        created_by_user_id="user-a",
    )

    # Update with the identical action_config but a new owning profile/user.
    updated = await db_ctx.schedule_automations.update(
        automation_id=automation_id,
        conversation_id="resync_conv",
        action_config=cast("ActionConfig", dict(action_config)),
        timezone=ZoneInfo("UTC"),
        processing_profile_id="profile_b",
        created_by_user_id="user-b",
    )
    assert updated is True

    rows = await db_ctx.fetch_all(
        select(tasks_table).where(
            (tasks_table.c.task_type == "script_execution")
            & (tasks_table.c.status == "pending")
            & (tasks_table.c.task_id.like(f"sched_auto_{automation_id}_%"))
        )
    )
    assert len(rows) == 1
    payload = rows[0]["payload"]
    assert payload["processing_profile_id"] == "profile_b"
    assert payload["created_by_user_id"] == "user-b"


@pytest.mark.asyncio
async def test_get_automation_script_inline_code(db_engine: AsyncEngine) -> None:
    """get_automation displays Action: script and inline script_code."""
    db_ctx = Database(engine=db_engine)
    exec_context = _exec_context_with_profile(
        db_ctx,
        conversation_id="get_script_inline_conv",
        processing_profile_id="default_assistant",
        user_id="user-1",
    )
    created = await create_automation_tool(
        exec_context=exec_context,
        name="Inline Script Event",
        automation_type="event",
        trigger_config={"event_source": "home_assistant", "event_filter": {}},
        action_type="script",
        action_config={"script_code": "print('hello')\n"},
    )
    created_data = created.get_data()
    assert isinstance(created_data, dict)
    auto_id = int(created_data["id"])

    exec_context.db_context = Database(engine=db_engine)
    result = await get_automation_tool(
        exec_context=exec_context,
        automation_id=auto_id,
        automation_type="event",
    )

    text = result.get_text()
    assert "Action: script" in text
    assert "Script:\nprint('hello')\n" in text
    data = result.get_data()
    assert isinstance(data, dict)
    assert data["action_type"] == "script"
    assert "stored_action_type" not in data


@pytest.mark.asyncio
async def test_get_automation_script_stored_name_and_parameters(
    db_engine: AsyncEngine,
) -> None:
    """get_automation displays stored script_name and parameters for script automations."""
    db_ctx = Database(engine=db_engine)
    await db_ctx.scripts.save(
        name="stored_guard_script",
        description="A stored script",
        script_code="x = who\n",
        parameters_schema={
            "type": "object",
            "properties": {"who": {"type": "string"}},
        },
    )
    exec_context = _exec_context_with_profile(
        db_ctx,
        conversation_id="get_script_stored_conv",
        processing_profile_id="default_assistant",
        user_id="user-1",
    )
    created = await create_automation_tool(
        exec_context=exec_context,
        name="Stored Script Event",
        automation_type="event",
        trigger_config={"event_source": "home_assistant", "event_filter": {}},
        action_type="script",
        action_config={
            "script_name": "stored_guard_script",
            "parameters": {"who": "world"},
        },
    )
    created_data = created.get_data()
    assert isinstance(created_data, dict)
    auto_id = int(created_data["id"])

    exec_context.db_context = Database(engine=db_engine)
    result = await get_automation_tool(
        exec_context=exec_context,
        automation_id=auto_id,
        automation_type="event",
    )

    text = result.get_text()
    assert "Action: script" in text
    assert "Script: stored_guard_script (stored)" in text
    assert "Parameters: {'who': 'world'}" in text
    data = result.get_data()
    assert isinstance(data, dict)
    assert data["action_type"] == "script"


@pytest.mark.asyncio
async def test_get_automation_reports_nested_action_type_script_and_script_code(
    db_engine: AsyncEngine,
) -> None:
    """Regression: get_automation must not report Action: wake_llm or omit script_code
    when a legacy row has action_config holding action_type='script' and script_code
    while the top-level column is 'wake_llm'."""
    db_ctx = Database(engine=db_engine)
    script_code = "if event.get('state') == 'on':\n    pass\n"
    stmt = (
        insert(event_listeners_table)
        .values(
            name="Guardrailed Script Listener",
            source_id="home_assistant",
            match_conditions={"entity_id": "light.kitchen"},
            conversation_id="nested_action_type_conv",
            action_type="wake_llm",
            action_config={
                "action_type": "script",
                "script_code": script_code,
            },
            created_at=datetime.now(UTC),
            daily_executions=0,
        )
        .returning(event_listeners_table.c.id)
    )
    listener_id = (await db_ctx.execute(stmt)).scalar_one()
    exec_context = _exec_context_with_profile(
        db_ctx,
        conversation_id="nested_action_type_conv",
        processing_profile_id="default_assistant",
        user_id="user-1",
    )

    result = await get_automation_tool(
        exec_context=exec_context,
        automation_id=listener_id,
        automation_type="event",
    )

    text = result.get_text()
    assert "Action: script" in text.splitlines()
    assert "Action: wake_llm" not in text.splitlines()
    assert script_code in text
    assert "top-level action_type is 'wake_llm'" in text
    data = result.get_data()
    assert isinstance(data, dict)
    assert data["action_type"] == "script"
    assert data["stored_action_type"] == "wake_llm"
    assert data["action_config"] == {
        "action_type": "script",
        "script_code": script_code,
    }


@pytest.mark.asyncio
async def test_get_automation_reports_nested_action_type_script_name_and_parameters(
    db_engine: AsyncEngine,
) -> None:
    """get_automation displays script_name and parameters when legacy action_config carries action_type='script'."""
    db_ctx = Database(engine=db_engine)
    stmt = (
        insert(event_listeners_table)
        .values(
            name="Nested Stored Script Listener",
            source_id="home_assistant",
            match_conditions={"entity_id": "sensor.temp"},
            conversation_id="nested_stored_script_conv",
            action_type="wake_llm",
            action_config={
                "action_type": "script",
                "script_name": "guardrailed_script",
                "parameters": {"threshold": 5},
            },
            created_at=datetime.now(UTC),
            daily_executions=0,
        )
        .returning(event_listeners_table.c.id)
    )
    listener_id = (await db_ctx.execute(stmt)).scalar_one()
    exec_context = _exec_context_with_profile(
        db_ctx,
        conversation_id="nested_stored_script_conv",
        processing_profile_id="default_assistant",
        user_id="user-1",
    )

    result = await get_automation_tool(
        exec_context=exec_context,
        automation_id=listener_id,
        automation_type="event",
    )

    text = result.get_text()
    assert "Action: script" in text.splitlines()
    assert "Script: guardrailed_script (stored)" in text
    assert "Parameters: {'threshold': 5}" in text
    assert "top-level action_type is 'wake_llm'" in text
    data = result.get_data()
    assert isinstance(data, dict)
    assert data["action_type"] == "script"
    assert data["stored_action_type"] == "wake_llm"


@pytest.mark.asyncio
async def test_get_automation_displays_script_code_without_nested_action_type(
    db_engine: AsyncEngine,
) -> None:
    """get_automation still displays script_code even if top-level is wake_llm and action_config has no action_type."""
    db_ctx = Database(engine=db_engine)
    stmt = (
        insert(event_listeners_table)
        .values(
            name="Script Code Without Nested Type",
            source_id="home_assistant",
            match_conditions={"entity_id": "sensor.door"},
            conversation_id="script_code_no_nested_conv",
            action_type="wake_llm",
            action_config={"script_code": "x = 42\n"},
            created_at=datetime.now(UTC),
            daily_executions=0,
        )
        .returning(event_listeners_table.c.id)
    )
    listener_id = (await db_ctx.execute(stmt)).scalar_one()
    exec_context = _exec_context_with_profile(
        db_ctx,
        conversation_id="script_code_no_nested_conv",
        processing_profile_id="default_assistant",
        user_id="user-1",
    )

    result = await get_automation_tool(
        exec_context=exec_context,
        automation_id=listener_id,
        automation_type="event",
    )

    text = result.get_text()
    assert "Action: wake_llm" in text.splitlines()
    assert "Script:\nx = 42\n" in text
    assert "action_config contains script fields" in text


@pytest.mark.asyncio
async def test_create_and_update_reject_action_type_inside_action_config(
    db_engine: AsyncEngine,
) -> None:
    """Creating or updating an automation with action_type inside action_config is rejected."""
    db_ctx = Database(engine=db_engine)
    exec_context = _exec_context_with_profile(
        db_ctx,
        conversation_id="reject_nested_type_conv",
        processing_profile_id="default_assistant",
        user_id="user-1",
    )

    create_bad = await create_automation_tool(
        exec_context=exec_context,
        name="Bad Nested Create",
        automation_type="event",
        trigger_config={"event_source": "home_assistant", "event_filter": {}},
        action_type="wake_llm",
        action_config={"action_type": "script", "script_code": "x = 1\n"},
    )
    assert "Error:" in create_bad.get_text()
    assert "must not contain 'action_type'" in create_bad.get_text()

    create_wake_script = await create_automation_tool(
        exec_context=exec_context,
        name="Bad Wake With Script",
        automation_type="event",
        trigger_config={"event_source": "home_assistant", "event_filter": {}},
        action_type="wake_llm",
        action_config={"script_code": "x = 1\n"},
    )
    assert "Error:" in create_wake_script.get_text()
    assert "cannot contain 'script_code'" in create_wake_script.get_text()

    created = await create_automation_tool(
        exec_context=exec_context,
        name="Valid Wake Auto",
        automation_type="event",
        trigger_config={"event_source": "home_assistant", "event_filter": {}},
        action_type="wake_llm",
        action_config={"context": "Check door"},
    )
    created_data = created.get_data()
    assert isinstance(created_data, dict)
    auto_id = int(created_data["id"])

    update_bad = await update_automation_tool(
        exec_context=exec_context,
        automation_id=auto_id,
        automation_type="event",
        action_config={"action_type": "script", "script_code": "x = 1\n"},
    )
    assert "Error:" in update_bad.get_text()
    assert "must not contain 'action_type'" in update_bad.get_text()

    update_wake_script = await update_automation_tool(
        exec_context=exec_context,
        automation_id=auto_id,
        automation_type="event",
        action_config={"script_code": "x = 1\n"},
    )
    assert "Error:" in update_wake_script.get_text()
    assert "cannot contain 'script_code'" in update_wake_script.get_text()


@pytest.mark.asyncio
async def test_update_automation_converts_action_type_with_validation(
    db_engine: AsyncEngine,
) -> None:
    """update_automation supports top-level action_type changes for event and schedule automations."""
    db_ctx = Database(engine=db_engine)
    exec_context = _exec_context_with_profile(
        db_ctx,
        conversation_id="convert_action_type_conv",
        processing_profile_id="default_assistant",
        user_id="user-1",
    )

    created_event = await create_automation_tool(
        exec_context=exec_context,
        name="Convert Event Auto",
        automation_type="event",
        trigger_config={"event_source": "home_assistant", "event_filter": {}},
        action_type="wake_llm",
        action_config={"context": "Door opened"},
    )
    event_data = created_event.get_data()
    assert isinstance(event_data, dict)
    event_id = int(event_data["id"])

    # Converting wake_llm -> script rejects invalid script syntax
    bad_script = await update_automation_tool(
        exec_context=exec_context,
        automation_id=event_id,
        automation_type="event",
        action_type="script",
        action_config={"script_code": "def broken(:\n"},
    )
    assert "Error:" in bad_script.get_text()

    # Converting wake_llm -> script succeeds with valid script_code
    good_script = await update_automation_tool(
        exec_context=exec_context,
        automation_id=event_id,
        automation_type="event",
        action_type="script",
        action_config={"script_code": "x = 1\n"},
    )
    good_data = good_script.get_data()
    assert isinstance(good_data, dict)
    assert good_data.get("success") is True

    fetched = await get_automation_tool(
        exec_context=exec_context,
        automation_id=event_id,
        automation_type="event",
    )
    assert "Action: script" in fetched.get_text()
    assert "Script:\nx = 1\n" in fetched.get_text()
    assert "Warning:" not in fetched.get_text()

    # Converting schedule wake_llm -> script also rebuilds its pending task
    created_sched = await create_automation_tool(
        exec_context=exec_context,
        name="Convert Schedule Auto",
        automation_type="schedule",
        trigger_config={"recurrence_rule": "FREQ=DAILY;BYHOUR=7;BYMINUTE=0"},
        action_type="wake_llm",
        action_config={"context": "Morning check"},
    )
    sched_data = created_sched.get_data()
    assert isinstance(sched_data, dict)
    sched_id = int(sched_data["id"])

    converted_sched = await update_automation_tool(
        exec_context=exec_context,
        automation_id=sched_id,
        automation_type="schedule",
        action_type="script",
        action_config={"script_code": "y = 2\n"},
    )
    converted_data = converted_sched.get_data()
    assert isinstance(converted_data, dict)
    assert converted_data.get("success") is True

    rows = await db_ctx.fetch_all(
        select(tasks_table).where(
            (tasks_table.c.status == "pending")
            & (tasks_table.c.task_id.like(f"sched_auto_{sched_id}_%"))
        )
    )
    assert len(rows) == 1
    assert rows[0]["task_type"] == "script_execution"
    assert rows[0]["payload"]["script_code"] == "y = 2\n"

    # Confined profile (allow_wake_llm=False) cannot convert script -> wake_llm
    confined_ctx = ToolExecutionContext(
        interface_type="web",
        conversation_id="convert_action_type_conv",
        user_name="test_user",
        turn_id="test_turn",
        db_context=db_ctx,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        timezone=ZoneInfo("UTC"),
        processing_profile_id="default_assistant",
        user_id="user-1",
        allow_wake_llm=False,
        credential_resolvers=None,
        api_backend=None,
    )
    denied = await update_automation_tool(
        exec_context=confined_ctx,
        automation_id=event_id,
        automation_type="event",
        action_type="wake_llm",
        action_config={"context": "Try to escape"},
    )
    assert "Error:" in denied.get_text()
    assert "allow_wake_llm" in denied.get_text()
