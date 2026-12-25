"""Tests for calendar event confirmation rendering with event detail fetching.

This test ensures that when calendar events are modified or deleted with confirmation,
the confirmation prompt properly displays the event details fetched from the calendar.
"""

import logging
import re
import uuid
from datetime import datetime, timedelta
from typing import Any, cast
from zoneinfo import ZoneInfo

import pytest
import telegramify_markdown
from sqlalchemy.ext.asyncio import AsyncEngine

from family_assistant.calendar_integration import (
    fetch_event_details_for_confirmation,
)
from family_assistant.storage.database import Database
from family_assistant.tools.calendar import (
    add_calendar_event_tool,
    search_calendar_events_tool,
)
from family_assistant.tools.catalog import (
    LOCAL_TOOL_REGISTRATIONS as local_tool_registrations,
)
from family_assistant.tools.confirmation import (
    TOOL_CONFIRMATION_RENDERERS,
    render_add_calendar_event_confirmation,
    render_delete_calendar_event_confirmation,
    render_modify_calendar_event_confirmation,
)
from family_assistant.tools.infrastructure import (
    CompositeToolsProvider,
    LocalToolsProvider,
    PolicyEnforcingToolsProvider,
    TaintTrackingToolsProvider,
)
from family_assistant.tools.policy import (
    PolicyEngine,
    PolicyRule,
    ToolMatcher,
    ToolPolicyConfig,
    ToolPolicyDecision,
)
from family_assistant.tools.types import (
    CalendarConfig,
    ConfirmationOutcome,
    ToolExecutionContext,
    ToolResult,
)

logger = logging.getLogger(__name__)

TEST_TIMEZONE_STR = "Australia/Sydney"


def create_test_execution_context(
    db_context: Database,
    calendar_config: CalendarConfig | None = None,
) -> ToolExecutionContext:
    """Helper to create a ToolExecutionContext for tests with minimal boilerplate."""
    return ToolExecutionContext(
        interface_type="test",
        conversation_id="test-conv",
        user_name="TestUser",
        turn_id="test-turn",
        db_context=db_context,
        timezone=ZoneInfo(TEST_TIMEZONE_STR),
        calendar_config=calendar_config,
        processing_service=None,
        clock=None,
        event_sources=None,
        plugins=None,
        attachment_registry=None,
        chat_interface=None,
        request_confirmation_callback=None,
        credential_resolvers=None,
        api_backend=None,
    )


async def create_test_event_in_radicale(
    radicale_server_details: tuple[str, str, str, str],
    event_summary: str,
    start_dt: datetime,
    end_dt: datetime,
    engine: AsyncEngine,
) -> str:
    """Helper to create an event in Radicale using the actual calendar tool and return its UID."""
    base_url, user, passwd, calendar_url = radicale_server_details

    # Use the actual add_calendar_event_tool to create the event

    calendar_config = cast(
        "CalendarConfig",
        {
            "caldav": {
                "username": user,
                "password": passwd,
                "base_url": base_url,
                "calendar_urls": [calendar_url],
            }
        },
    )

    # Create a minimal database context for the test
    db_ctx = Database(engine=engine)
    exec_context = ToolExecutionContext(
        interface_type="test",
        conversation_id="test-create",
        user_name="TestUser",
        turn_id="test-turn-create",
        db_context=db_ctx,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        chat_interface=None,
        timezone=ZoneInfo(TEST_TIMEZONE_STR),
        request_confirmation_callback=None,
        credential_resolvers=None,
        api_backend=None,
    )

    result = await add_calendar_event_tool(
        exec_context=exec_context,
        calendar_config=calendar_config,
        summary=event_summary,
        start_time=start_dt.isoformat(),
        end_time=end_dt.isoformat(),
        all_day=False,
    )

    logger.info(f"Event creation result: {result}")

    # Now search for the event to get its UID

    search_result = await search_calendar_events_tool(
        exec_context=exec_context,
        calendar_config=calendar_config,
        search_text=event_summary,
    )

    # Extract UID from search result

    uid_match = re.search(r"UID: ([^\n]+)", search_result)
    if uid_match:
        uid = uid_match.group(1).strip()
        logger.info(f"Found event UID: {uid}")
        return uid
    else:
        raise ValueError(f"Could not find UID in search result: {search_result}")


@pytest.mark.asyncio
@pytest.mark.postgres
async def test_modify_calendar_event_confirmation_shows_event_details(
    pg_vector_db_engine: AsyncEngine,
    radicale_server: tuple[str, str, str, str],
) -> None:
    """Test that modify_calendar_event confirmation properly fetches and displays real event details."""

    print("\n\n=== TEST STARTING ===\n\n")

    radicale_base_url, r_user, r_pass, test_calendar_url = radicale_server

    # Create a real event in Radicale
    local_tz = ZoneInfo(TEST_TIMEZONE_STR)
    event_summary = f"Team Meeting {uuid.uuid4()}"
    start_dt = datetime.now(local_tz).replace(
        hour=14, minute=0, second=0, microsecond=0
    ) + timedelta(days=1)
    end_dt = start_dt + timedelta(hours=1)

    event_uid = await create_test_event_in_radicale(
        radicale_server, event_summary, start_dt, end_dt, pg_vector_db_engine
    )

    # Setup calendar config
    test_calendar_config = cast(
        "CalendarConfig",
        {
            "caldav": {
                "username": r_user,
                "password": r_pass,
                "base_url": radicale_base_url,
                "calendar_urls": [test_calendar_url],
            }
        },
    )

    # Test fetching event details directly
    fetched_details = await fetch_event_details_for_confirmation(
        uid=event_uid,
        calendar_url=test_calendar_url,
        calendar_config=test_calendar_config,
        timezone=ZoneInfo("UTC"),
    )

    # Verify we can fetch the event
    assert fetched_details is not None, "Failed to fetch event details from calendar"
    assert fetched_details["uid"] == event_uid
    assert fetched_details["summary"] == event_summary

    # Test the confirmation renderer - async renderers fetch their own data
    # Create a mock ToolExecutionContext with tools_provider

    # Create LocalToolsProvider with calendar config so renderer can fetch event details

    db_ctx = Database(engine=pg_vector_db_engine)
    mock_context = create_test_execution_context(
        db_context=db_ctx, calendar_config=test_calendar_config
    )

    test_args = {
        "uid": event_uid,
        "calendar_url": test_calendar_url,
        "new_summary": "Education Open Day",
        "new_start_time": start_dt.replace(hour=9).isoformat(),
        "new_end_time": start_dt.replace(hour=12).isoformat(),
    }

    confirmation_prompt = await render_modify_calendar_event_confirmation(
        test_args, mock_context
    )

    # Debug: print the confirmation prompt
    print(f"\n\nDEBUG: Confirmation prompt:\n{confirmation_prompt}\n\n")
    print(f"DEBUG: Looking for event_summary: {event_summary}")
    print(f"DEBUG: Event details: {fetched_details}")

    # Also check for escaped version of the summary since confirmation uses telegramify_markdown

    escaped_summary = telegramify_markdown.escape_markdown(event_summary)
    print(f"DEBUG: Escaped event_summary: {escaped_summary}")

    # Verify the confirmation prompt contains both original and new details
    # Check for either escaped or unescaped version
    assert (
        event_summary in confirmation_prompt or escaped_summary in confirmation_prompt
    ), (
        f"Original event summary not in confirmation. Looking for '{event_summary}' or '{escaped_summary}'"
    )
    assert "Education Open Day" in confirmation_prompt, (
        "New summary not in confirmation"
    )
    assert "Event details not found" not in confirmation_prompt, (
        "Should not show error message"
    )

    event_section, separator, _ = confirmation_prompt.partition(
        "With the following changes"
    )
    assert separator, (
        f"Changes section missing from confirmation: {confirmation_prompt}"
    )
    assert re.search(r"14:00 - .*15:00", event_section), (
        f"Original event start/end times not shown in the event section: {event_section}"
    )


@pytest.mark.asyncio
@pytest.mark.postgres
async def test_delete_calendar_event_confirmation_shows_event_details(
    pg_vector_db_engine: AsyncEngine,
    radicale_server: tuple[str, str, str, str],
) -> None:
    """Test that delete_calendar_event confirmation properly fetches and displays real event details."""

    radicale_base_url, r_user, r_pass, test_calendar_url = radicale_server

    # Create a real event in Radicale
    local_tz = ZoneInfo(TEST_TIMEZONE_STR)
    event_summary = f"Doctor Appointment {uuid.uuid4()}"
    start_dt = datetime.now(local_tz).replace(
        hour=15, minute=30, second=0, microsecond=0
    ) + timedelta(days=2)
    end_dt = start_dt + timedelta(hours=1)

    event_uid = await create_test_event_in_radicale(
        radicale_server, event_summary, start_dt, end_dt, pg_vector_db_engine
    )

    # Setup calendar config
    test_calendar_config = cast(
        "CalendarConfig",
        {
            "caldav": {
                "username": r_user,
                "password": r_pass,
                "base_url": radicale_base_url,
                "calendar_urls": [test_calendar_url],
            }
        },
    )

    # Test fetching event details
    fetched_details = await fetch_event_details_for_confirmation(
        uid=event_uid,
        calendar_url=test_calendar_url,
        calendar_config=test_calendar_config,
        timezone=ZoneInfo("UTC"),
    )

    assert fetched_details is not None

    # Test the delete confirmation renderer - async renderers fetch their own data
    # Create LocalToolsProvider with calendar config so renderer can fetch event details

    db_ctx = Database(engine=pg_vector_db_engine)
    mock_context = create_test_execution_context(
        db_context=db_ctx, calendar_config=test_calendar_config
    )

    test_args = {
        "uid": event_uid,
        "calendar_url": test_calendar_url,
    }

    confirmation_prompt = await render_delete_calendar_event_confirmation(
        args=test_args, context=mock_context
    )

    # Verify the confirmation prompt
    # The confirmation uses telegramify_markdown which escapes special characters

    escaped_summary = telegramify_markdown.escape_markdown(event_summary)

    assert (
        event_summary in confirmation_prompt or escaped_summary in confirmation_prompt
    ), (
        f"Event summary '{event_summary}' (or escaped '{escaped_summary}') not in delete confirmation"
    )
    assert "delete" in confirmation_prompt.lower(), "Delete action not mentioned"
    assert "Event details not found" not in confirmation_prompt


@pytest.mark.asyncio
@pytest.mark.postgres
async def test_confirming_tools_provider_with_calendar_events(
    pg_vector_db_engine: AsyncEngine,
    radicale_server: tuple[str, str, str, str],
) -> None:
    """Test the full PolicyEnforcingToolsProvider flow with real calendar events."""

    radicale_base_url, r_user, r_pass, test_calendar_url = radicale_server

    # Create a real event
    local_tz = ZoneInfo(TEST_TIMEZONE_STR)
    event_summary = f"Project Review {uuid.uuid4()}"
    start_dt = datetime.now(local_tz).replace(
        hour=10, minute=0, second=0, microsecond=0
    ) + timedelta(days=3)
    end_dt = start_dt + timedelta(hours=2)

    event_uid = await create_test_event_in_radicale(
        radicale_server, event_summary, start_dt, end_dt, pg_vector_db_engine
    )

    # Debug logging
    logger.info(f"Created event with UID: {event_uid}")
    logger.info(f"Using calendar URL: {test_calendar_url}")

    # Setup providers with real calendar config
    test_calendar_config = cast(
        "CalendarConfig",
        {
            "caldav": {
                "username": r_user,
                "password": r_pass,
                "base_url": radicale_base_url,
                "calendar_urls": [test_calendar_url],
            }
        },
    )

    local_provider = LocalToolsProvider(registrations=local_tool_registrations)

    # Track confirmation prompts
    confirmation_prompts_shown = []

    async def capture_confirmation_callback(
        interface_type: str,
        conversation_id: str,
        turn_id: str | None,
        tool_name: str,
        call_id: str,
        # ast-grep-ignore: no-dict-any - tool args from external LLM tool call have dynamic fields
        tool_args: dict[str, Any],
        timeout_seconds: float,
        context: ToolExecutionContext,
    ) -> ConfirmationOutcome:
        """Capture the confirmation prompt and accept it."""
        # For testing, we just capture that the callback was called with the right tool
        # We don't need to render the actual prompt here
        confirmation_prompts_shown.append(f"{tool_name} called with args: {tool_args}")
        return ConfirmationOutcome(kind="approved")

    confirming_provider = PolicyEnforcingToolsProvider(
        wrapped_provider=local_provider,
        policy_engine=PolicyEngine.from_policy_config(
            ToolPolicyConfig(
                default_decision=ToolPolicyDecision.ALLOW,
                rules=[
                    PolicyRule(
                        match=ToolMatcher(names=["modify_calendar_event"]),
                        decision=ToolPolicyDecision.CONFIRM,
                    )
                ],
            )
        ),
        confirmation_timeout=10.0,  # Short timeout for tests (10s instead of default 1hr)
    )

    # Create execution context
    db_ctx = Database(engine=pg_vector_db_engine)
    exec_context = ToolExecutionContext(
        interface_type="test",
        conversation_id="test-conv-confirm",
        user_name="TestUser",
        turn_id="test-turn-1",
        db_context=db_ctx,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        chat_interface=None,
        timezone=ZoneInfo(TEST_TIMEZONE_STR),
        request_confirmation_callback=capture_confirmation_callback,
        calendar_config=test_calendar_config,
        credential_resolvers=None,
        api_backend=None,
    )

    # Execute modify with confirmation
    test_args = {
        "uid": event_uid,
        "calendar_url": test_calendar_url,
        "new_summary": "Quarterly Business Review",
    }

    result = await confirming_provider.execute_tool(
        name="modify_calendar_event",
        arguments=test_args,
        context=exec_context,
    )

    # Verify confirmation was requested
    assert len(confirmation_prompts_shown) == 1, (
        f"Should have shown exactly one confirmation, but got {len(confirmation_prompts_shown)}: {confirmation_prompts_shown}"
    )
    confirmation_info = confirmation_prompts_shown[0]

    # Check that the right tool was called with the right arguments
    assert "modify_calendar_event called with args:" in confirmation_info, (
        f"Expected confirmation for modify_calendar_event, got: {confirmation_info}"
    )
    assert event_uid in confirmation_info, (
        f"Event UID '{event_uid}' not in confirmation info: {confirmation_info}"
    )
    assert "Quarterly Business Review" in confirmation_info, (
        f"New summary not in confirmation info: {confirmation_info}"
    )

    result_text = result.get_text() if isinstance(result, ToolResult) else str(result)
    assert result_text.startswith("OK."), f"Tool execution failed: {result}"

    stored_event = await fetch_event_details_for_confirmation(
        uid=event_uid,
        calendar_url=test_calendar_url,
        calendar_config=test_calendar_config,
        timezone=ZoneInfo("UTC"),
    )
    assert stored_event is not None, "Modified event missing from the calendar"
    assert stored_event["summary"] == "Quarterly Business Review"


@pytest.mark.asyncio
@pytest.mark.postgres
async def test_policy_confirmation_renders_event_details(
    pg_vector_db_engine: AsyncEngine,
    radicale_server: tuple[str, str, str, str],
) -> None:
    """A policy-gated modify renders its prompt from the context's calendar config."""
    radicale_base_url, r_user, r_pass, test_calendar_url = radicale_server

    local_tz = ZoneInfo(TEST_TIMEZONE_STR)
    event_summary = f"Renderer Integration {uuid.uuid4()}"
    start_dt = datetime.now(local_tz).replace(
        hour=11, minute=0, second=0, microsecond=0
    ) + timedelta(days=2)
    end_dt = start_dt + timedelta(hours=1)

    event_uid = await create_test_event_in_radicale(
        radicale_server, event_summary, start_dt, end_dt, pg_vector_db_engine
    )

    test_calendar_config = cast(
        "CalendarConfig",
        {
            "caldav": {
                "username": r_user,
                "password": r_pass,
                "base_url": radicale_base_url,
                "calendar_urls": [test_calendar_url],
            }
        },
    )

    local_provider = LocalToolsProvider(registrations=local_tool_registrations)

    rendered_prompts: list[str] = []

    async def rendering_confirmation_callback(
        interface_type: str,
        conversation_id: str,
        turn_id: str | None,
        tool_name: str,
        call_id: str,
        # ast-grep-ignore: no-dict-any - tool args from external LLM tool call have dynamic fields
        tool_args: dict[str, Any],
        timeout_seconds: float,
        context: ToolExecutionContext,
    ) -> ConfirmationOutcome:
        """Callback that uses the actual confirmation renderer, like production."""
        renderer = TOOL_CONFIRMATION_RENDERERS.get(tool_name)
        if renderer:
            prompt_text = await renderer(tool_args, context)
            rendered_prompts.append(prompt_text)
        return ConfirmationOutcome(kind="approved")

    confirming_provider = PolicyEnforcingToolsProvider(
        wrapped_provider=local_provider,
        policy_engine=PolicyEngine.from_policy_config(
            ToolPolicyConfig(
                default_decision=ToolPolicyDecision.ALLOW,
                rules=[
                    PolicyRule(
                        match=ToolMatcher(names=["modify_calendar_event"]),
                        decision=ToolPolicyDecision.CONFIRM,
                    )
                ],
            )
        ),
        confirmation_timeout=10.0,
    )

    db_ctx = Database(engine=pg_vector_db_engine)
    exec_context = ToolExecutionContext(
        interface_type="test",
        conversation_id="test-conv-renderer",
        user_name="TestUser",
        turn_id="test-turn-renderer",
        db_context=db_ctx,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        chat_interface=None,
        timezone=ZoneInfo(TEST_TIMEZONE_STR),
        request_confirmation_callback=rendering_confirmation_callback,
        calendar_config=test_calendar_config,
        credential_resolvers=None,
        api_backend=None,
    )

    test_args = {
        "uid": event_uid,
        "calendar_url": test_calendar_url,
        "new_summary": "Updated Summary",
    }

    await confirming_provider.execute_tool(
        name="modify_calendar_event",
        arguments=test_args,
        context=exec_context,
    )

    assert len(rendered_prompts) == 1
    prompt = rendered_prompts[0]

    escaped_summary = telegramify_markdown.escape_markdown(event_summary)
    assert event_summary in prompt or escaped_summary in prompt, (
        f"Original event summary not in rendered prompt: {prompt}"
    )
    assert "Event details not found" not in prompt, (
        f"Event details should have been fetched but got: {prompt}"
    )
    assert "Updated Summary" in prompt


@pytest.mark.asyncio
@pytest.mark.postgres
async def test_delete_confirmation_through_production_provider_chain(
    pg_vector_db_engine: AsyncEngine,
    radicale_server: tuple[str, str, str, str],
) -> None:
    """A delete through the production provider chain shows the event.

    Production nests taint tracking around policy enforcement around a
    composite; the prompt must show the event regardless. Also checks that one
    call asks once and that approving it deletes the event.
    """
    radicale_base_url, r_user, r_pass, test_calendar_url = radicale_server

    local_tz = ZoneInfo(TEST_TIMEZONE_STR)
    event_summary = f"Ballet {uuid.uuid4()}"
    start_dt = datetime.now(local_tz).replace(
        hour=9, minute=0, second=0, microsecond=0
    ) + timedelta(days=3)
    end_dt = start_dt + timedelta(hours=1)
    event_uid = await create_test_event_in_radicale(
        radicale_server, event_summary, start_dt, end_dt, pg_vector_db_engine
    )

    test_calendar_config = cast(
        "CalendarConfig",
        {
            "caldav": {
                "username": r_user,
                "password": r_pass,
                "base_url": radicale_base_url,
                "calendar_urls": [test_calendar_url],
            }
        },
    )
    local_provider = LocalToolsProvider(registrations=local_tool_registrations)
    policy_provider = PolicyEnforcingToolsProvider(
        wrapped_provider=CompositeToolsProvider(providers=[local_provider]),
        policy_engine=PolicyEngine.from_policy_config(
            ToolPolicyConfig(
                default_decision=ToolPolicyDecision.ALLOW,
                rules=[
                    PolicyRule(
                        match=ToolMatcher(names=["delete_calendar_event"]),
                        decision=ToolPolicyDecision.CONFIRM,
                    )
                ],
            )
        ),
        confirmation_timeout=10.0,
    )
    chain = TaintTrackingToolsProvider(policy_provider, confirmation_timeout=10.0)

    rendered_prompts: list[str] = []

    async def rendering_confirmation_callback(
        interface_type: str,
        conversation_id: str,
        turn_id: str | None,
        tool_name: str,
        call_id: str,
        # ast-grep-ignore: no-dict-any - tool args from external LLM tool call have dynamic fields
        tool_args: dict[str, Any],
        timeout_seconds: float,
        context: ToolExecutionContext,
    ) -> ConfirmationOutcome:
        renderer = TOOL_CONFIRMATION_RENDERERS[tool_name]
        rendered_prompts.append(await renderer(tool_args, context))
        return ConfirmationOutcome(kind="approved")

    db_ctx = Database(engine=pg_vector_db_engine)
    exec_context = ToolExecutionContext(
        interface_type="test",
        conversation_id="test-conv-delete-chain",
        user_name="TestUser",
        turn_id="test-turn-delete-chain",
        db_context=db_ctx,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        chat_interface=None,
        timezone=local_tz,
        request_confirmation_callback=rendering_confirmation_callback,
        calendar_config=test_calendar_config,
        credential_resolvers=None,
        api_backend=None,
    )

    result = await chain.execute_tool(
        name="delete_calendar_event",
        arguments={"uid": event_uid, "calendar_url": test_calendar_url},
        context=exec_context,
    )

    assert len(rendered_prompts) == 1
    prompt = rendered_prompts[0]
    assert "Event details not found" not in prompt, prompt
    assert event_summary in prompt
    result_text = result.get_text() if isinstance(result, ToolResult) else result
    assert "deleted" in result_text, result_text
    assert (
        await fetch_event_details_for_confirmation(
            uid=event_uid,
            calendar_url=test_calendar_url,
            calendar_config=test_calendar_config,
            timezone=local_tz,
        )
        is None
    )


@pytest.mark.asyncio
async def test_confirmation_when_event_not_found(
    db_engine: AsyncEngine,
) -> None:
    """Test that confirmation handles gracefully when event doesn't exist."""

    # Test with non-existent event - async renderer will try to fetch and fail gracefully
    # Create LocalToolsProvider with empty calendar config (no valid caldav server)

    db_ctx = Database(engine=db_engine)
    mock_context = create_test_execution_context(
        db_context=db_ctx, calendar_config=cast("CalendarConfig", {})
    )

    test_args = {
        "uid": "non-existent-event@example.com",
        "calendar_url": "https://example.com/calendar/",
        "new_summary": "This will fail",
    }

    # Render confirmation - will try to fetch event and fail gracefully
    confirmation_prompt = await render_modify_calendar_event_confirmation(
        args=test_args, context=mock_context
    )

    # Should show error message but still show the changes
    assert "Event details not found" in confirmation_prompt
    assert "This will fail" in confirmation_prompt


@pytest.mark.asyncio
async def test_modify_calendar_confirmation_shows_empty_string_changes(
    db_engine: AsyncEngine,
) -> None:
    """Empty string updates must be visible before the user approves them."""

    db_ctx = Database(engine=db_engine)
    mock_context = create_test_execution_context(
        db_context=db_ctx, calendar_config=cast("CalendarConfig", {})
    )

    confirmation_prompt = await render_modify_calendar_event_confirmation(
        args={
            "uid": "event@example.com",
            "calendar_url": "https://example.com/calendar/",
            "new_summary": "",
            "new_description": "",
        },
        context=mock_context,
    )

    assert "Set summary" in confirmation_prompt
    assert "Set description" in confirmation_prompt


@pytest.mark.asyncio
async def test_modify_calendar_confirmation_escapes_and_omits_unsupported_changes(
    db_engine: AsyncEngine,
) -> None:
    """A recurrence value stays inert, and only supported changes are shown."""
    rule = "FREQ=DAILY\n```\n*approved*"
    prompt = await render_modify_calendar_event_confirmation(
        args={
            "uid": "event@example.com",
            "recurrence_rule": rule,
            "new_description": "",
            "new_all_day": True,
        },
        context=create_test_execution_context(Database(engine=db_engine)),
    )

    assert f"- Set recurrence rule to:\n````\n{rule}\n````" in prompt
    assert "- Set description to empty (removes any description)" in prompt
    assert "all-day" not in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("bypass_args", "enabled", "expected"),
    [
        ({}, True, "On: does not create the event if a similar one is found"),
        (
            {"bypass_duplicate_check": False},
            True,
            "On: does not create the event if a similar one is found",
        ),
        (
            {"bypass_duplicate_check": True},
            True,
            "BYPASSED: creates the event even if a similar one already exists",
        ),
        (
            {"bypass_duplicate_check": True},
            False,
            "Off (disabled in the calendar settings)",
        ),
    ],
)
async def test_add_calendar_confirmation_shows_duplicate_check(
    db_engine: AsyncEngine,
    bypass_args: dict[str, bool],
    enabled: bool,
    expected: str,
) -> None:
    """An approver can tell a bypassed duplicate check from the default."""
    prompt = await render_add_calendar_event_confirmation(
        args={
            "summary": "Dentist",
            "start_time": "2026-05-01T09:00:00Z",
            "end_time": "2026-05-01T10:00:00Z",
            **bypass_args,
        },
        context=create_test_execution_context(
            Database(engine=db_engine),
            calendar_config=cast(
                "CalendarConfig", {"duplicate_detection": {"enabled": enabled}}
            ),
        ),
    )

    assert f"- Duplicate check:\n```\n{expected}\n```" in prompt
