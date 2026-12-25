"""Integration tests for Home Assistant tools with real Home Assistant."""

import json

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from family_assistant.plugins.home_assistant.tools import (
    download_state_history_tool,
    get_camera_snapshot_tool,
    render_home_assistant_template_tool,
)
from family_assistant.tools.types import ToolExecutionContext


@pytest.mark.integration
@pytest.mark.vcr
async def test_render_template_tool(
    ha_exec_context: ToolExecutionContext,
) -> None:
    """Test rendering a Home Assistant template through our tool with real HA."""
    # Test rendering a simple template
    result = await render_home_assistant_template_tool(
        ha_exec_context, template="{{ states('input_boolean.test_switch') }}"
    )

    # Verify we got a result (should be 'on' or 'off')
    assert isinstance(result, str)
    assert result in {"on", "off"}


@pytest.mark.integration
@pytest.mark.vcr
async def test_camera_snapshot_tool_list_cameras(
    ha_exec_context: ToolExecutionContext,
) -> None:
    """Test listing available cameras through our tool with real HA."""
    # Test listing cameras (no entity_id provided)
    result = await get_camera_snapshot_tool(ha_exec_context, camera_entity_id=None)

    # Verify we got a list of cameras
    result_text = result.get_text()
    assert "camera.demo_camera" in result_text.lower()


@pytest.mark.integration
@pytest.mark.vcr
async def test_camera_snapshot_tool_get_snapshot(
    ha_exec_context: ToolExecutionContext,
) -> None:
    """Test retrieving camera snapshot through our tool with real HA."""
    # Test getting snapshot from demo camera
    result = await get_camera_snapshot_tool(
        ha_exec_context, camera_entity_id="camera.demo_camera"
    )

    # Verify we got a ToolResult with attachment
    result_text = result.get_text()
    assert "camera.demo_camera" in result_text.lower()
    assert result.attachments is not None
    assert len(result.attachments) == 1

    # Verify attachment is an image
    attachment = result.attachments[0]
    assert attachment.mime_type.startswith("image/")
    assert attachment.content is not None
    assert len(attachment.content) > 0

    # Verify it looks like an image (check magic bytes)
    assert (
        attachment.content[:2] in {b"\xff\xd8", b"\x89P"}
        or attachment.content[:3] == b"GIF"
    )


@pytest.mark.integration
@pytest.mark.vcr
async def test_history_tool_with_entities(
    ha_exec_context: ToolExecutionContext,
    db_engine: AsyncEngine,
) -> None:
    """Test downloading state history for specific entities through our tool with real HA."""
    # Test downloading history for test entities
    result = await download_state_history_tool(
        ha_exec_context,
        entity_ids=["input_boolean.test_switch", "input_text.test_sensor"],
        start_time=None,  # Will default to 24 hours ago
        end_time=None,  # Will default to now
        significant_changes_only=False,
    )

    # The checked-in SQLite recording has no history, while the PostgreSQL
    # recording contains both requested entities.
    if db_engine.dialect.name == "sqlite":
        assert (
            result.get_text() == "No history data found for the specified parameters."
        )
        assert not result.attachments
    else:
        assert "State history for 2 entities" in result.get_text()
        assert result.attachments is not None
        assert len(result.attachments) == 1
        attachment = result.attachments[0]
        assert attachment.mime_type == "application/json"
        assert attachment.content is not None

        json_data = json.loads(attachment.content.decode("utf-8"))
        assert json_data["significant_changes_only"] is False
        assert json_data["start_time"] < json_data["end_time"]
        states_by_entity = {
            entity["entity_id"]: [state["state"] for state in entity["states"]]
            for entity in json_data["entities"]
        }
        assert states_by_entity == {
            "input_boolean.test_switch": ["off"],
            "input_text.test_sensor": ["test_value"],
        }
