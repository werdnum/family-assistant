"""Integration tests for the call_home_assistant_action tool with real HA."""

import pytest

from family_assistant.plugins.home_assistant.tools import (
    call_home_assistant_action_tool,
    list_home_assistant_actions_tool,
    render_home_assistant_template_tool,
)
from family_assistant.tools.types import ToolExecutionContext


@pytest.mark.integration
@pytest.mark.vcr
async def test_call_action_turns_on_input_boolean(
    ha_exec_context: ToolExecutionContext,
) -> None:
    """Calling input_boolean.turn_on against a real HA flips the switch to 'on'."""
    try:
        # Ensure switch starts off (fixture default is "off")
        off_result = await call_home_assistant_action_tool(
            ha_exec_context,
            domain="input_boolean",
            action="turn_off",
            service_data={"entity_id": "input_boolean.test_switch"},
        )
        assert off_result.text is not None
        assert "input_boolean.turn_off" in off_result.text

        # Flip it on via the tool
        on_result = await call_home_assistant_action_tool(
            ha_exec_context,
            domain="input_boolean",
            action="turn_on",
            service_data={"entity_id": "input_boolean.test_switch"},
        )
        assert on_result.text is not None
        assert "input_boolean.turn_on" in on_result.text

        data = on_result.get_data()
        assert isinstance(data, dict)
        assert data["domain"] == "input_boolean"
        assert data["action"] == "turn_on"
        # HA returns the changed state for the switch
        states = {s["entity_id"]: s["state"] for s in data["changed_states"]}
        assert states.get("input_boolean.test_switch") == "on"

        # Confirm via a template render
        template_result = await render_home_assistant_template_tool(
            ha_exec_context,
            template="{{ states('input_boolean.test_switch') }}",
        )
        assert template_result == "on"

    finally:
        # Best-effort: leave the entity in its original off state
        await call_home_assistant_action_tool(
            ha_exec_context,
            domain="input_boolean",
            action="turn_off",
            service_data={"entity_id": "input_boolean.test_switch"},
        )


@pytest.mark.integration
@pytest.mark.vcr
async def test_list_actions_returns_live_catalog(
    ha_exec_context: ToolExecutionContext,
) -> None:
    """The discovery tool returns the actions HA actually exposes.

    This proves the discovery path is wired to ``GET /api/services`` against a
    real HA, so the LLM can rely on it to find action names that match the
    user's installation rather than guessing from training data.
    """
    result = await list_home_assistant_actions_tool(ha_exec_context)
    data = result.get_data()
    assert isinstance(data, dict)
    actions = data["actions"]

    # Catalog includes the input_boolean domain that the test fixture
    # configures, and entries carry the field schemas HA returns.
    keys = {(entry["domain"], entry["action"]) for entry in actions}
    assert ("input_boolean", "turn_on") in keys
    assert ("input_boolean", "turn_off") in keys

    input_boolean_entries = [
        entry for entry in actions if entry["domain"] == "input_boolean"
    ]
    assert input_boolean_entries
    for entry in input_boolean_entries:
        assert "fields" in entry
        assert "supports_response" in entry


@pytest.mark.integration
@pytest.mark.vcr
async def test_call_action_unknown_action_returns_error(
    ha_exec_context: ToolExecutionContext,
) -> None:
    """Calling a non-existent action returns a descriptive error."""
    result = await call_home_assistant_action_tool(
        ha_exec_context,
        domain="input_boolean",
        action="bogus_action_does_not_exist",
        service_data={"entity_id": "input_boolean.test_switch"},
    )
    assert result.text is not None
    assert "Error" in result.text
    assert "input_boolean.bogus_action_does_not_exist" in result.text
