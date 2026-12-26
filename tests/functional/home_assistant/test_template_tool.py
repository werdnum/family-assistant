"""Test Home Assistant template rendering tool."""

import json
import logging
import uuid

import pytest
from homeassistant_api.errors import HomeassistantAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from family_assistant.llm import LLMInterface, ToolCallFunction, ToolCallItem
from family_assistant.plugins.home_assistant.instance import HomeAssistantInstance
from family_assistant.plugins.runtime import ProfilePlugins
from family_assistant.storage.database import Database
from tests.functional.home_assistant.helpers import (
    create_home_assistant_processing_service,
)
from tests.mocks.home_assistant_client import make_home_assistant_client
from tests.mocks.mock_llm import (
    LLMOutput as MockLLMOutput,
)
from tests.mocks.mock_llm import (
    MatcherArgs,
    RuleBasedMockLLMClient,
    get_last_message_text,
)
from tests.mocks.recording_chat_interface import RecordingChatInterface

logger = logging.getLogger(__name__)

TEST_CHAT_ID = "ha_template_test_123"
TEST_USER_NAME = "HATemplateTestUser"


@pytest.mark.asyncio
async def test_render_home_assistant_template_success(
    db_engine: AsyncEngine,
) -> None:
    """
    Test successful rendering of a Home Assistant template.
    1. User asks for current temperature from a sensor
    2. LLM decides to use render_home_assistant_template tool
    3. Tool executes with mocked HA client
    4. LLM receives result and responds to user
    """
    logger.info("\n--- Test: Render Home Assistant Template Success ---")

    template_str = (
        "{%- set temp = states('sensor.living_room_temperature') | float -%}\n"
        "Temperature: {{ temp }}°C\n"
        "Status: {% if temp > 25 %}Hot{% else %}Comfortable{% endif %}\n"
    )
    rendered_by_home_assistant = "\n  Temperature: 22.5°C\nStatus: Comfortable\n\n"
    expected_result = "Temperature: 22.5°C\nStatus: Comfortable"

    home_assistant = make_home_assistant_client()
    home_assistant.api.get_rendered_template.return_value = rendered_by_home_assistant

    tool_call_id = f"call_ha_template_{uuid.uuid4()}"

    # --- LLM Rules ---
    def render_template_matcher(kwargs: MatcherArgs) -> bool:
        last_text = get_last_message_text(kwargs.get("messages", [])).lower()
        return (
            "temperature" in last_text
            and "living room" in last_text
            and kwargs.get("tools") is not None
        )

    render_template_response = MockLLMOutput(
        content="I'll check the living room temperature for you.",
        tool_calls=[
            ToolCallItem(
                id=tool_call_id,
                type="function",
                function=ToolCallFunction(
                    name="render_home_assistant_template",
                    arguments=json.dumps({"template": template_str}),
                ),
            )
        ],
    )

    def final_response_matcher(kwargs: MatcherArgs) -> bool:
        messages = kwargs.get("messages", [])
        if len(messages) < 2:
            return False
        last_message = messages[-1]
        return (
            last_message.role == "tool"
            and last_message.tool_call_id == tool_call_id
            and last_message.content == expected_result
        )

    final_llm_response = MockLLMOutput(
        content="The living room is 22.5°C and comfortable.", tool_calls=None
    )

    llm_client = RuleBasedMockLLMClient(
        rules=[
            (render_template_matcher, render_template_response),
            (final_response_matcher, final_llm_response),
        ]
    )

    # --- Setup ProcessingService ---
    processing_service = await create_home_assistant_processing_service(
        llm_client, "test_ha_template_profile", "render_home_assistant_template"
    )

    processing_service.plugins = ProfilePlugins((
        HomeAssistantInstance(home_assistant.wrapper),
    ))

    # --- Simulate User Interaction ---
    user_message = "What's the current temperature in the living room?"
    db_context = Database(engine=db_engine)
    result = await processing_service.handle_chat_interaction(
        db_context=db_context,
        chat_interface=RecordingChatInterface(),
        interface_type="test",
        conversation_id=TEST_CHAT_ID,
        trigger_content_parts=[{"type": "text", "text": user_message}],
        trigger_interface_message_id="msg_ha_template_test",
        user_name=TEST_USER_NAME,
    )
    final_reply = result.text_reply
    error = result.error_traceback

    assert error is None, f"Error during interaction: {error}"
    home_assistant.api.get_rendered_template.assert_awaited_once_with(
        template=template_str
    )
    tool_messages = [
        message
        for call in llm_client.get_calls()
        for message in call["kwargs"]["messages"]
        if message.role == "tool" and message.tool_call_id == tool_call_id
    ]
    assert tool_messages, "The rendered template never reached the LLM"
    assert tool_messages[-1].content == expected_result
    assert final_reply == "The living room is 22.5°C and comfortable."

    logger.info("Test Render Home Assistant Template Success PASSED.")


@pytest.mark.asyncio
async def test_render_home_assistant_template_no_client(
    db_engine: AsyncEngine,
) -> None:
    """
    Test error handling when Home Assistant client is not available.
    """
    logger.info("\n--- Test: Render Home Assistant Template No Client ---")

    tool_call_id = f"call_ha_no_client_{uuid.uuid4()}"

    # --- LLM Rules ---
    def check_sensor_matcher(kwargs: MatcherArgs) -> bool:
        last_text = get_last_message_text(kwargs.get("messages", [])).lower()
        return "sensor status" in last_text and kwargs.get("tools") is not None

    check_sensor_response = MockLLMOutput(
        content="I'll check the sensor status.",
        tool_calls=[
            ToolCallItem(
                id=tool_call_id,
                type="function",
                function=ToolCallFunction(
                    name="render_home_assistant_template",
                    arguments=json.dumps({"template": "{{ states('sensor.test') }}"}),
                ),
            )
        ],
    )

    def error_response_matcher(kwargs: MatcherArgs) -> bool:
        messages = kwargs.get("messages", [])
        if len(messages) < 2:
            return False
        last_message = messages[-1]
        return (
            last_message.role == "tool"
            and last_message.tool_call_id == tool_call_id
            and "Error:" in (last_message.content or "")
            and "not configured" in (last_message.content or "")
        )

    error_llm_response = MockLLMOutput(
        content="I'm sorry, but Home Assistant integration is not currently available.",
        tool_calls=None,
    )

    llm_client: LLMInterface = RuleBasedMockLLMClient(
        rules=[
            (check_sensor_matcher, check_sensor_response),
            (error_response_matcher, error_llm_response),
        ]
    )

    # --- Setup ProcessingService without HA client ---
    processing_service = await create_home_assistant_processing_service(
        llm_client, "test_ha_no_client_profile", "render_home_assistant_template"
    )

    # No plugins set, so no Home Assistant instance

    # --- Simulate User Interaction ---
    user_message = "Check the sensor status"
    db_context = Database(engine=db_engine)
    result = await processing_service.handle_chat_interaction(
        db_context=db_context,
        chat_interface=RecordingChatInterface(),
        interface_type="test",
        conversation_id=TEST_CHAT_ID,
        trigger_content_parts=[{"type": "text", "text": user_message}],
        trigger_interface_message_id="msg_ha_no_client_test",
        user_name=TEST_USER_NAME,
    )
    final_reply = result.text_reply
    error = result.error_traceback

    assert error is None, f"Error during interaction: {error}"
    assert final_reply and "not currently available" in final_reply, (
        f"Expected error message not in reply: '{final_reply}'"
    )

    logger.info("Test Render Home Assistant Template No Client PASSED.")


@pytest.mark.asyncio
async def test_render_home_assistant_template_api_error(
    db_engine: AsyncEngine,
) -> None:
    """
    Test handling of Home Assistant API errors.
    """
    logger.info("\n--- Test: Render Home Assistant Template API Error ---")

    # Import the error type

    # Create mock Home Assistant client that raises an error
    home_assistant = make_home_assistant_client()
    home_assistant.api.get_rendered_template.side_effect = HomeassistantAPIError(
        "Connection timeout"
    )

    tool_call_id = f"call_ha_error_{uuid.uuid4()}"

    # --- LLM Rules ---
    def check_state_matcher(kwargs: MatcherArgs) -> bool:
        last_text = get_last_message_text(kwargs.get("messages", [])).lower()
        return "alarm status" in last_text and kwargs.get("tools") is not None

    check_state_response = MockLLMOutput(
        content="I'll check the alarm status for you.",
        tool_calls=[
            ToolCallItem(
                id=tool_call_id,
                type="function",
                function=ToolCallFunction(
                    name="render_home_assistant_template",
                    arguments=json.dumps({
                        "template": "{{ states('alarm_control_panel.home') }}"
                    }),
                ),
            )
        ],
    )

    def api_error_matcher(kwargs: MatcherArgs) -> bool:
        messages = kwargs.get("messages", [])
        if len(messages) < 2:
            return False
        last_message = messages[-1]
        return (
            last_message.role == "tool"
            and last_message.tool_call_id == tool_call_id
            and "Error:" in (last_message.content or "")
            and "Connection timeout" in (last_message.content or "")
        )

    api_error_response = MockLLMOutput(
        content="I'm having trouble connecting to Home Assistant right now. "
        "There seems to be a connection timeout. Please try again later.",
        tool_calls=None,
    )

    llm_client: LLMInterface = RuleBasedMockLLMClient(
        rules=[
            (check_state_matcher, check_state_response),
            (api_error_matcher, api_error_response),
        ]
    )

    # --- Setup ProcessingService ---
    processing_service = await create_home_assistant_processing_service(
        llm_client, "test_ha_api_error_profile", "render_home_assistant_template"
    )

    processing_service.plugins = ProfilePlugins((
        HomeAssistantInstance(home_assistant.wrapper),
    ))

    # --- Simulate User Interaction ---
    user_message = "What's the alarm status?"
    db_context = Database(engine=db_engine)
    result = await processing_service.handle_chat_interaction(
        db_context=db_context,
        chat_interface=RecordingChatInterface(),
        interface_type="test",
        conversation_id=TEST_CHAT_ID,
        trigger_content_parts=[{"type": "text", "text": user_message}],
        trigger_interface_message_id="msg_ha_api_error_test",
        user_name=TEST_USER_NAME,
    )
    final_reply = result.text_reply
    error = result.error_traceback

    assert error is None, f"Error during interaction: {error}"
    assert final_reply and "connection timeout" in final_reply.lower(), (
        f"Expected timeout error message not in reply: '{final_reply}'"
    )

    logger.info("Test Render Home Assistant Template API Error PASSED.")
