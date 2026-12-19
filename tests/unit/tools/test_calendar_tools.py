"""Unit tests for calendar tools."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from zoneinfo import ZoneInfo

import httpx
import pytest
from caldav.calendarobjectresource import Event
from caldav.davclient import DAVClient

from family_assistant.caldav_sync import sync_result
from family_assistant.config_models import DecisionFilterConfig, DecisionModelConfig
from family_assistant.llm.decision_factory import DecisionModels
from family_assistant.llm.decisions import (
    ChoiceQuestion,
    DecisionAnswers,
    NoulQuestion,
)
from family_assistant.security.taint import (
    InMemoryTurnTaintTracker,
    SourceTrustTier,
    derive_tool_result_taint_source,
)
from family_assistant.storage.database import Database
from family_assistant.tools.calendar import (
    CALENDAR_TOOLS_DEFINITION,
    add_calendar_event_tool,
    check_for_duplicate_events,
    delete_calendar_event_tool,
    list_calendars_tool,
    modify_calendar_event_tool,
    resolve_target_caldav_url,
    search_calendar_events_tool,
)
from family_assistant.tools.catalog import (
    AVAILABLE_FUNCTIONS,
    LOCAL_TOOL_DESCRIPTORS,
    LOCAL_TOOL_METADATA_BY_NAME,
)
from family_assistant.tools.confirmation import (
    render_add_calendar_event_confirmation,
    render_delete_calendar_event_confirmation,
    render_modify_calendar_event_confirmation,
)
from family_assistant.tools.infrastructure import LocalToolsProvider
from family_assistant.tools.metadata import ToolTag
from family_assistant.tools.types import (
    CalendarConfig,
    CalendarEvent,
    ToolExecutionContext,
)
from family_assistant.utils.clock import MockClock
from tests.mocks.fake_decision_model import FakeDecisionModelClient

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine

    from family_assistant.processing.service import ProcessingService


async def _get_radicale_event_by_summary(
    radicale_server: tuple[str, str, str, str], summary: str
) -> Event | None:
    """Fetches an event by its summary from the fixture's calendar on Radicale."""
    base_url, user, passwd, calendar_url = radicale_server
    client = DAVClient(url=base_url, username=user, password=passwd, timeout=30)
    target_calendar = await asyncio.to_thread(client.calendar, url=calendar_url)
    events = sync_result(await asyncio.to_thread(target_calendar.get_events))
    for event in events:
        vevent = event.vobject_instance.vevent
        if vevent.summary.value == summary:
            return event
    return None


def _create_context(db_engine: AsyncEngine) -> ToolExecutionContext:
    db = Database(db_engine)
    return ToolExecutionContext(
        interface_type="test",
        conversation_id="test_conv",
        user_name="TestUser",
        turn_id="test_turn",
        db_context=db,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        chat_interface=None,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )


@pytest.mark.asyncio
async def test_list_calendars_empty_config(db_engine: AsyncEngine) -> None:
    ctx = _create_context(db_engine)
    config: CalendarConfig = {}
    result = await list_calendars_tool(ctx, config)
    assert result == "No calendars configured."


@pytest.mark.asyncio
async def test_list_calendars_mixed_sources(db_engine: AsyncEngine) -> None:
    ctx = _create_context(db_engine)
    config: CalendarConfig = {
        "caldav": {
            "username": "user",
            "password": "pass",
            "calendar_urls": [
                {
                    "id": "family",
                    "name": "Family Calendar",
                    "url": "https://caldav.example.com/family",
                },
                "https://caldav.example.com/work",
            ],
        },
        "ical": {
            "urls": [
                {
                    "id": "tripit",
                    "name": "TripIt Trips",
                    "url": "https://tripit.example.com/feed.ics?token=secret123",
                },
                "https://school.edu/calendar.ics",
            ]
        },
    }

    result = await list_calendars_tool(ctx, config)

    assert "Available calendars:" in result
    assert (
        "- family: Family Calendar (CalDAV, writable) [default for new events]"
        in result
    )
    assert "- work: Work (CalDAV, writable)" in result
    assert "- tripit: TripIt Trips (iCal feed, read-only)" in result
    assert "- calendar: Calendar (iCal feed, read-only)" in result

    # Security check: Secret token / URLs must NEVER leak
    assert "secret123" not in result
    assert "https://" not in result


def test_list_calendars_registration() -> None:
    assert "list_calendars" in AVAILABLE_FUNCTIONS
    assert AVAILABLE_FUNCTIONS["list_calendars"] is list_calendars_tool

    metadata = LOCAL_TOOL_METADATA_BY_NAME["list_calendars"]
    assert ToolTag.READ_ONLY in metadata.tags
    assert ToolTag.SENSITIVE_DATA in metadata.tags
    assert ToolTag.CALENDAR in metadata.tags
    assert ToolTag.OUTPUT_TRUSTED in metadata.tags
    assert ToolTag.STATE_CHANGING not in metadata.tags
    assert ToolTag.DESTRUCTIVE not in metadata.tags

    def_names = [d["function"]["name"] for d in CALENDAR_TOOLS_DEFINITION]
    assert "list_calendars" in def_names


@pytest.mark.asyncio
async def test_list_calendars_via_local_tools_provider(db_engine: AsyncEngine) -> None:
    calendar_config: CalendarConfig = {
        "caldav": {
            "username": "u",
            "password": "p",
            "calendar_urls": ["https://caldav.example.com/cal"],
        }
    }
    provider = LocalToolsProvider(
        definitions=CALENDAR_TOOLS_DEFINITION,
        implementations={"list_calendars": list_calendars_tool},
    )
    ctx = _create_context(db_engine)
    ctx.calendar_config = calendar_config

    result = await provider.execute_tool("list_calendars", {}, context=ctx)
    assert isinstance(result, str)
    assert "Available calendars:" in result
    assert "- cal: Cal (CalDAV, writable) [default for new events]" in result


@pytest.mark.asyncio
async def test_search_calendar_events_empty_config(db_engine: AsyncEngine) -> None:
    ctx = _create_context(db_engine)
    config: CalendarConfig = {}
    result = await search_calendar_events_tool(ctx, config, search_text="meeting")
    assert result == "Error: No calendars configured. Cannot search calendar events."


@pytest.mark.asyncio
async def test_search_calendar_events_with_ical_feed(
    monkeypatch: pytest.MonkeyPatch,
    db_engine: AsyncEngine,
) -> None:
    ctx = _create_context(db_engine)
    now = datetime(2026, 4, 1, 10, 0, 0, tzinfo=UTC)
    clock = MockClock(now)
    ctx = ToolExecutionContext(
        interface_type=ctx.interface_type,
        conversation_id=ctx.conversation_id,
        user_name=ctx.user_name,
        turn_id=ctx.turn_id,
        db_context=ctx.db_context,
        processing_service=ctx.processing_service,
        clock=clock,
        plugins=ctx.plugins,
        event_sources=ctx.event_sources,
        attachment_registry=ctx.attachment_registry,
        chat_interface=ctx.chat_interface,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=ctx.credential_resolvers,
        api_backend=ctx.api_backend,
    )

    ics_content = "\r\n".join([
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "X-WR-CALNAME:TripIt Itineraries",
        "PRODID:-//FamilyAssistant Test//EN",
        "BEGIN:VEVENT",
        "UID:flight-syd-mel-123",
        "DTSTART:20260405T090000Z",
        "DTEND:20260405T103000Z",
        "SUMMARY:Flight to Melbourne",
        "END:VEVENT",
        "END:VCALENDAR",
        "",
    ])

    async def fake_get(
        self: httpx.AsyncClient, url: str, **kwargs: object
    ) -> httpx.Response:
        return httpx.Response(200, text=ics_content)

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)

    config: CalendarConfig = {
        "ical": {
            "urls": [
                {
                    "id": "tripit",
                    "name": "TripIt Trips",
                    "url": "https://tripit.example.com/feed.ics?token=private_bearer_token",
                }
            ]
        }
    }

    result = await search_calendar_events_tool(ctx, config, search_text="flight")

    assert "Found 1 event(s):" in result
    assert "Flight to Melbourne" in result
    assert "UID: flight-syd-mel-123" in result
    assert "Calendar: TripIt Trips (read-only)" in result
    assert "Source ID: tripit" in result
    # Bearer token must NEVER appear in output
    assert "private_bearer_token" not in result
    assert "https://" not in result


@pytest.mark.asyncio
async def test_search_calendar_events_source_ids_filtering(
    monkeypatch: pytest.MonkeyPatch,
    db_engine: AsyncEngine,
) -> None:
    ctx = _create_context(db_engine)
    now = datetime(2026, 4, 1, 10, 0, 0, tzinfo=UTC)
    clock = MockClock(now)
    ctx = ToolExecutionContext(
        interface_type=ctx.interface_type,
        conversation_id=ctx.conversation_id,
        user_name=ctx.user_name,
        turn_id=ctx.turn_id,
        db_context=ctx.db_context,
        processing_service=ctx.processing_service,
        clock=clock,
        plugins=ctx.plugins,
        event_sources=ctx.event_sources,
        attachment_registry=ctx.attachment_registry,
        chat_interface=ctx.chat_interface,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=ctx.credential_resolvers,
        api_backend=ctx.api_backend,
    )

    feed_responses = {
        "https://tripit.example.com/feed.ics": "\r\n".join([
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "PRODID:-//Test//EN",
            "BEGIN:VEVENT",
            "UID:trip-1",
            "DTSTART:20260405T090000Z",
            "DTEND:20260405T103000Z",
            "SUMMARY:Flight to Melbourne",
            "END:VEVENT",
            "END:VCALENDAR",
            "",
        ]),
        "https://school.example.com/feed.ics": "\r\n".join([
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "PRODID:-//Test//EN",
            "BEGIN:VEVENT",
            "UID:school-1",
            "DTSTART:20260406T090000Z",
            "DTEND:20260406T150000Z",
            "SUMMARY:School Sports Carnival",
            "END:VEVENT",
            "END:VCALENDAR",
            "",
        ]),
    }

    async def fake_get(
        self: httpx.AsyncClient, url: str, **kwargs: object
    ) -> httpx.Response:
        content = feed_responses.get(url, "")
        return httpx.Response(200, text=content)

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)

    config: CalendarConfig = {
        "ical": {
            "urls": [
                {
                    "id": "tripit",
                    "name": "TripIt Trips",
                    "url": "https://tripit.example.com/feed.ics",
                },
                {
                    "id": "school",
                    "name": "School Calendar",
                    "url": "https://school.example.com/feed.ics",
                },
            ]
        }
    }

    # Filter by source_ids: school only
    result_school = await search_calendar_events_tool(
        ctx, config, source_ids=["school"]
    )
    assert "School Sports Carnival" in result_school
    assert "Flight to Melbourne" not in result_school

    # Filter by source_ids: tripit only
    result_tripit = await search_calendar_events_tool(
        ctx, config, source_ids=["tripit"]
    )
    assert "Flight to Melbourne" in result_tripit
    assert "School Sports Carnival" not in result_tripit

    # Unknown source_id returns helpful error listing available sources
    result_unknown = await search_calendar_events_tool(
        ctx, config, source_ids=["nonexistent"]
    )
    assert (
        "Error: None of the requested calendar source IDs (nonexistent) were found."
        in result_unknown
    )
    assert "tripit" in result_unknown
    assert "school" in result_unknown


@pytest.mark.asyncio
async def test_duplicate_detection_checks_ical_feeds(
    monkeypatch: pytest.MonkeyPatch,
    db_engine: AsyncEngine,
) -> None:
    ctx = _create_context(db_engine)
    ctx.taint_tracker = InMemoryTurnTaintTracker()
    event_start = "2026-04-10T14:00:00Z"
    event_end = "2026-04-10T15:00:00Z"

    ics_content = "\r\n".join([
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Test//EN",
        "BEGIN:VEVENT",
        "UID:flight-conflicting-1",
        "DTSTART:20260410T143000Z",
        "DTEND:20260410T160000Z",
        "SUMMARY:Flight to Melbourne QF445",
        "END:VEVENT",
        "END:VCALENDAR",
        "",
    ])

    async def fake_get(
        self: httpx.AsyncClient, url: str, **kwargs: object
    ) -> httpx.Response:
        return httpx.Response(200, text=ics_content)

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)

    config: CalendarConfig = {
        "ical": {
            "urls": [
                {
                    "id": "tripit",
                    "name": "TripIt Trips",
                    "url": "https://tripit.example.com/feed.ics",
                }
            ]
        },
        "duplicate_detection": {
            "similarity_strategy": "fuzzy",
            "similarity_threshold": 0.3,
            "time_window_hours": 2,
        },
    }

    warning = await check_for_duplicate_events(
        exec_context=ctx,
        calendar_config=config,
        summary="Flight to Melbourne",
        start_time=event_start,
        end_time=event_end,
        all_day=False,
    )

    assert warning is not None
    assert "Cannot create event 'Flight to Melbourne'" in warning
    assert "Flight to Melbourne QF445" in warning
    assert "UID: flight-conflicting-1" in warning
    assert "bypass_duplicate_check=true" in warning
    assert ctx.taint_tracker.snapshot().max_tier == SourceTrustTier.UNKNOWN_EXTERNAL


@pytest.mark.asyncio
async def test_add_calendar_event_targeting_and_read_only(
    db_engine: AsyncEngine,
) -> None:
    config: CalendarConfig = {
        "caldav": {
            "username": "user",
            "password": "pwd",
            "base_url": "https://caldav.example.com",
            "calendar_urls": [
                {
                    "id": "personal",
                    "name": "Personal",
                    "url": "https://caldav.example.com/personal",
                },
                {
                    "id": "work",
                    "name": "Work",
                    "url": "https://caldav.example.com/work",
                },
            ],
        },
        "ical": {
            "urls": [
                {
                    "id": "tripit",
                    "name": "TripIt Trips",
                    "url": "https://tripit.example.com/feed.ics",
                }
            ]
        },
    }
    ctx = _create_context(db_engine)

    # 1. Reject read-only iCal source
    ro_result = await add_calendar_event_tool(
        exec_context=ctx,
        calendar_config=config,
        summary="Test Event",
        start_time="2026-05-01T10:00:00Z",
        end_time="2026-05-01T11:00:00Z",
        calendar_id="tripit",
    )
    assert (
        "Error: Calendar 'TripIt Trips' (tripit) is read-only (iCal subscription). Events cannot be added to it."
        in ro_result
    )

    # 2. Unknown calendar_id
    unknown_result = await add_calendar_event_tool(
        exec_context=ctx,
        calendar_config=config,
        summary="Test Event",
        start_time="2026-05-01T10:00:00Z",
        end_time="2026-05-01T11:00:00Z",
        calendar_id="school",
    )
    assert "Error: Calendar 'school' not found." in unknown_result
    assert "personal" in unknown_result
    assert "work" in unknown_result


@pytest.mark.asyncio
async def test_add_calendar_event_targeting_succeeds_on_named_calendar(
    radicale_server: tuple[str, str, str, str],
    db_engine: AsyncEngine,
) -> None:
    base_url, user, passwd, calendar_url = radicale_server
    config: CalendarConfig = {
        "caldav": {
            "username": user,
            "password": passwd,
            "base_url": base_url,
            "calendar_urls": [
                {
                    "id": "personal",
                    "name": "Personal",
                    "url": f"{base_url}/missing-personal/",
                },
                {"id": "work", "name": "Work", "url": calendar_url},
            ],
        },
    }
    ctx = _create_context(db_engine)
    summary = f"Work Meeting {uuid.uuid4()}"

    success_result = await add_calendar_event_tool(
        exec_context=ctx,
        calendar_config=config,
        summary=summary,
        start_time="2026-05-01T10:00:00Z",
        end_time="2026-05-01T11:00:00Z",
        calendar_id="work",
        bypass_duplicate_check=True,
    )
    assert summary in success_result
    assert "added to the calendar" in success_result

    radicale_event = await _get_radicale_event_by_summary(radicale_server, summary)
    assert radicale_event is not None, (
        f"Event '{summary}' not found in the targeted Radicale calendar after add_calendar_event_tool."
    )


@pytest.mark.asyncio
async def test_add_calendar_event_creates_with_one_conditional_put(
    radicale_server: tuple[str, str, str, str],
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Creating an event sends no pre-save UID search, which iCloud refuses with 412."""
    base_url, user, passwd, calendar_url = radicale_server
    config: CalendarConfig = {
        "caldav": {
            "username": user,
            "password": passwd,
            "base_url": base_url,
            "calendar_urls": [calendar_url],
        },
    }
    sent: list[tuple[str, dict[str, str]]] = []
    original_request = DAVClient.request

    def recording_request(
        self: DAVClient,
        url: str,
        method: str = "GET",
        body: str = "",
        headers: Mapping[str, str] | None = None,
        **kwargs: object,
    ) -> object:
        sent.append((method, {k.lower(): v for k, v in (headers or {}).items()}))
        return original_request(self, url, method, body, headers, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(DAVClient, "request", recording_request)
    summary = f"Created Once {uuid.uuid4()}"

    result = await add_calendar_event_tool(
        exec_context=_create_context(db_engine),
        calendar_config=config,
        summary=summary,
        start_time="2026-05-01T10:00:00Z",
        end_time="2026-05-01T11:00:00Z",
        bypass_duplicate_check=True,
    )

    assert "added to the calendar" in result
    assert [method for method, _ in sent] == ["PUT"]
    assert sent[0][1].get("if-none-match") == "*"


@pytest.mark.asyncio
async def test_modify_calendar_event_targeting_and_read_only(
    db_engine: AsyncEngine,
) -> None:
    ctx = _create_context(db_engine)
    config: CalendarConfig = {
        "caldav": {
            "username": "user",
            "password": "pwd",
            "base_url": "https://caldav.example.com",
            "calendar_urls": [
                {
                    "id": "work",
                    "name": "Work",
                    "url": "https://caldav.example.com/work",
                }
            ],
        },
        "ical": {
            "urls": [
                {
                    "id": "tripit",
                    "name": "TripIt Trips",
                    "url": "https://tripit.example.com/feed.ics",
                }
            ]
        },
    }

    # 1. Neither calendar_id nor calendar_url provided
    err_neither = await modify_calendar_event_tool(
        exec_context=ctx,
        calendar_config=config,
        uid="evt-1",
        new_summary="Updated",
    )
    assert (
        "Error: Either calendar_id or calendar_url must be provided to modify an event."
        in err_neither
    )

    # 2. Reject read-only iCal by calendar_id
    err_ical_id = await modify_calendar_event_tool(
        exec_context=ctx,
        calendar_config=config,
        uid="evt-1",
        calendar_id="tripit",
        new_summary="Updated",
    )
    assert (
        "Error: Calendar 'TripIt Trips' (tripit) is a read-only subscription. Events cannot be modified."
        in err_ical_id
    )

    # 3. Reject read-only iCal by calendar_url
    err_ical_url = await modify_calendar_event_tool(
        exec_context=ctx,
        calendar_config=config,
        uid="evt-1",
        calendar_url="https://tripit.example.com/feed.ics",
        new_summary="Updated",
    )
    assert (
        "Error: Calendar 'TripIt Trips' is a read-only subscription. Events cannot be modified."
        in err_ical_url
    )

    # 4. Unknown calendar_id
    err_unknown = await modify_calendar_event_tool(
        exec_context=ctx,
        calendar_config=config,
        uid="evt-1",
        calendar_id="missing",
        new_summary="Updated",
    )
    assert "Error: Calendar 'missing' not found." in err_unknown


@pytest.mark.asyncio
async def test_modify_calendar_event_targeting_succeeds_on_named_calendar(
    radicale_server: tuple[str, str, str, str],
    db_engine: AsyncEngine,
) -> None:
    base_url, user, passwd, calendar_url = radicale_server
    config: CalendarConfig = {
        "caldav": {
            "username": user,
            "password": passwd,
            "base_url": base_url,
            "calendar_urls": [
                {
                    "id": "personal",
                    "name": "Personal",
                    "url": f"{base_url}/missing-personal/",
                },
                {"id": "work", "name": "Work", "url": calendar_url},
            ],
        },
    }
    ctx = _create_context(db_engine)
    original_summary = f"Old {uuid.uuid4()}"
    new_summary = f"New Work Title {uuid.uuid4()}"

    add_result = await add_calendar_event_tool(
        exec_context=ctx,
        calendar_config=config,
        summary=original_summary,
        start_time="2026-05-01T10:00:00Z",
        end_time="2026-05-01T11:00:00Z",
        calendar_id="work",
        bypass_duplicate_check=True,
    )
    assert "added to the calendar" in add_result
    radicale_event = await _get_radicale_event_by_summary(
        radicale_server, original_summary
    )
    assert radicale_event is not None
    event_uid = str(radicale_event.vobject_instance.vevent.uid.value)

    ok_res = await modify_calendar_event_tool(
        exec_context=ctx,
        calendar_config=config,
        uid=event_uid,
        calendar_id="work",
        new_summary=new_summary,
    )
    assert (
        f"OK. Event '{original_summary}' updated: title to '{new_summary}'." in ok_res
    )

    renamed_event = await _get_radicale_event_by_summary(radicale_server, new_summary)
    assert renamed_event is not None, (
        f"Event was not retitled to '{new_summary}' in the targeted Radicale calendar."
    )
    stale_event = await _get_radicale_event_by_summary(
        radicale_server, original_summary
    )
    assert stale_event is None


@pytest.mark.asyncio
async def test_delete_calendar_event_targeting_and_read_only(
    db_engine: AsyncEngine,
) -> None:
    ctx = _create_context(db_engine)
    config: CalendarConfig = {
        "caldav": {
            "username": "user",
            "password": "pwd",
            "base_url": "https://caldav.example.com",
            "calendar_urls": [
                {
                    "id": "work",
                    "name": "Work",
                    "url": "https://caldav.example.com/work",
                }
            ],
        },
        "ical": {
            "urls": [
                {
                    "id": "tripit",
                    "name": "TripIt Trips",
                    "url": "https://tripit.example.com/feed.ics",
                }
            ]
        },
    }

    # 1. Neither provided
    err_neither = await delete_calendar_event_tool(
        exec_context=ctx,
        calendar_config=config,
        uid="evt-1",
    )
    assert (
        "Error: Either calendar_id or calendar_url must be provided to delete an event."
        in err_neither
    )

    # 2. Reject read-only iCal by calendar_id
    err_ro_id = await delete_calendar_event_tool(
        exec_context=ctx,
        calendar_config=config,
        uid="evt-1",
        calendar_id="tripit",
    )
    assert (
        "Error: Calendar 'TripIt Trips' (tripit) is a read-only subscription. Events cannot be deleted."
        in err_ro_id
    )

    # 3. Reject read-only iCal by calendar_url
    err_ro_url = await delete_calendar_event_tool(
        exec_context=ctx,
        calendar_config=config,
        uid="evt-1",
        calendar_url="https://tripit.example.com/feed.ics",
    )
    assert (
        "Error: Calendar 'TripIt Trips' is a read-only subscription. Events cannot be deleted."
        in err_ro_url
    )

    # 4. Unknown calendar_id
    err_unknown = await delete_calendar_event_tool(
        exec_context=ctx,
        calendar_config=config,
        uid="evt-1",
        calendar_id="missing",
    )
    assert "Error: Calendar 'missing' not found." in err_unknown


@pytest.mark.asyncio
async def test_delete_calendar_event_targeting_succeeds_on_named_calendar(
    radicale_server: tuple[str, str, str, str],
    db_engine: AsyncEngine,
) -> None:
    base_url, user, passwd, calendar_url = radicale_server
    config: CalendarConfig = {
        "caldav": {
            "username": user,
            "password": passwd,
            "base_url": base_url,
            "calendar_urls": [
                {
                    "id": "personal",
                    "name": "Personal",
                    "url": f"{base_url}/missing-personal/",
                },
                {"id": "work", "name": "Work", "url": calendar_url},
            ],
        },
    }
    ctx = _create_context(db_engine)
    summary = f"Meeting {uuid.uuid4()}"

    add_result = await add_calendar_event_tool(
        exec_context=ctx,
        calendar_config=config,
        summary=summary,
        start_time="2026-05-01T10:00:00Z",
        end_time="2026-05-01T11:00:00Z",
        calendar_id="work",
        bypass_duplicate_check=True,
    )
    assert "added to the calendar" in add_result
    radicale_event = await _get_radicale_event_by_summary(radicale_server, summary)
    assert radicale_event is not None
    event_uid = str(radicale_event.vobject_instance.vevent.uid.value)

    ok_res = await delete_calendar_event_tool(
        exec_context=ctx,
        calendar_config=config,
        uid=event_uid,
        calendar_id="work",
    )
    assert f"OK. Event '{summary}' deleted from calendar." in ok_res

    deleted_event = await _get_radicale_event_by_summary(radicale_server, summary)
    assert deleted_event is None, (
        f"Event '{summary}' still present in the targeted Radicale calendar after delete_calendar_event_tool."
    )


@pytest.mark.asyncio
async def test_confirmation_renderers_resolve_calendar_id(
    monkeypatch: pytest.MonkeyPatch,
    db_engine: AsyncEngine,
) -> None:
    ctx = _create_context(db_engine)
    config: CalendarConfig = {
        "caldav": {
            "username": "user",
            "password": "pwd",
            "calendar_urls": [
                {
                    "id": "personal",
                    "name": "Personal",
                    "url": "https://caldav.example.com/personal",
                    "default": True,
                },
                {
                    "id": "work",
                    "name": "Work",
                    "url": "https://caldav.example.com/work",
                },
            ],
        }
    }
    ctx.calendar_config = config

    async def fake_fetch_details(
        uid: str, calendar_url: str, **kwargs: object
    ) -> CalendarEvent | None:
        assert calendar_url == "https://caldav.example.com/work"
        assert uid == "evt-123"
        return CalendarEvent(
            uid=uid,
            summary="Important Sync",
            start=datetime(2026, 5, 1, 10, 0, tzinfo=UTC),
            end=datetime(2026, 5, 1, 11, 0, tzinfo=UTC),
            all_day=False,
            calendar_url=calendar_url,
            similarity=None,
        )

    monkeypatch.setattr(
        "family_assistant.calendar_integration.fetch_event_details_for_confirmation",
        fake_fetch_details,
    )

    del_prompt = await render_delete_calendar_event_confirmation(
        args={"uid": "evt-123", "calendar_id": "work"},
        context=ctx,
    )
    assert "Important Sync" in del_prompt
    assert "Please confirm you want to *delete* the event:" in del_prompt

    mod_prompt = await render_modify_calendar_event_confirmation(
        args={
            "uid": "evt-123",
            "calendar_id": "work",
            "new_summary": "Renamed Sync",
        },
        context=ctx,
    )
    assert "Important Sync" in mod_prompt
    assert "Set summary to:" in mod_prompt
    assert "Renamed Sync" in mod_prompt

    # Add event confirmation shows the selected calendar
    add_prompt = await render_add_calendar_event_confirmation(
        args={
            "summary": "Team Offsite",
            "start_time": "2026-05-01T09:00:00Z",
            "end_time": "2026-05-01T17:00:00Z",
            "calendar_id": "work",
        },
        context=ctx,
    )
    assert "Team Offsite" in add_prompt
    assert "Work (work)" in add_prompt

    # Add event confirmation falls back to default calendar if calendar_id is omitted
    add_default_prompt = await render_add_calendar_event_confirmation(
        args={
            "summary": "Doctor Appointment",
            "start_time": "2026-05-01T09:00:00Z",
            "end_time": "2026-05-01T10:00:00Z",
        },
        context=ctx,
    )
    assert "Doctor Appointment" in add_default_prompt
    assert "Personal (personal)" in add_default_prompt


def test_search_calendar_events_uses_dynamic_event_taint() -> None:
    descriptor = next(
        d for d in LOCAL_TOOL_DESCRIPTORS if d.name == "search_calendar_events"
    )
    assert ToolTag.OUTPUT_TRUSTED in descriptor.tags
    assert ToolTag.OUTPUT_UNTRUSTED not in descriptor.tags

    taint_source = derive_tool_result_taint_source(
        descriptor=descriptor, call_id="call_test"
    )
    assert taint_source is None


async def test_resolve_target_caldav_url_conflict_rejection(
    db_engine: AsyncEngine,
) -> None:
    config: CalendarConfig = {
        "caldav": {
            "username": "user",
            "password": "pwd",
            "calendar_urls": [
                {
                    "url": "https://caldav.example.com/cal_a",
                    "id": "cal_a",
                    "name": "Cal A",
                },
                {
                    "url": "https://caldav.example.com/cal_b",
                    "id": "cal_b",
                    "name": "Cal B",
                },
            ],
        }
    }

    # Matching selectors: ok
    url, err = resolve_target_caldav_url(
        config,
        calendar_url="https://caldav.example.com/cal_a",
        calendar_id="cal_a",
    )
    assert err is None
    assert url == "https://caldav.example.com/cal_a"

    # Conflicting selectors: rejected
    url, err = resolve_target_caldav_url(
        config,
        calendar_url="https://caldav.example.com/cal_b",
        calendar_id="cal_a",
    )
    assert url is None
    assert err is not None
    assert "Conflicting calendar targets" in err

    ctx = _create_context(db_engine)
    # Modify tool execution also rejects conflict
    mod_result = await modify_calendar_event_tool(
        exec_context=ctx,
        calendar_config=config,
        uid="evt-1",
        calendar_id="cal_a",
        calendar_url="https://caldav.example.com/cal_b",
        new_summary="Changed",
    )
    assert "Conflicting calendar targets" in mod_result

    # Delete tool execution also rejects conflict
    del_result = await delete_calendar_event_tool(
        exec_context=ctx,
        calendar_config=config,
        uid="evt-1",
        calendar_id="cal_a",
        calendar_url="https://caldav.example.com/cal_b",
    )
    assert "Conflicting calendar targets" in del_result


async def test_search_calendar_events_chronological_sorting(
    monkeypatch: pytest.MonkeyPatch,
    radicale_server: tuple[str, str, str, str],
    db_engine: AsyncEngine,
) -> None:
    ctx = _create_context(db_engine)
    base_url, user, passwd, calendar_url = radicale_server
    config: CalendarConfig = {
        "caldav": {
            "username": user,
            "password": passwd,
            "base_url": base_url,
            "calendar_urls": [{"id": "work", "name": "Work", "url": calendar_url}],
        },
        "ical": {
            "urls": [
                {
                    "id": "later-feed",
                    "name": "Later Feed",
                    "url": "https://example.com/later.ics",
                },
                {
                    "id": "earlier-feed",
                    "name": "Earlier Feed",
                    "url": "https://example.com/earlier.ics",
                },
            ],
        },
    }
    added = await add_calendar_event_tool(
        exec_context=ctx,
        calendar_config=config,
        summary="Latest CalDAV Event",
        start_time="2026-05-01T16:00:00Z",
        end_time="2026-05-01T17:00:00Z",
        calendar_id="work",
        bypass_duplicate_check=True,
    )
    assert "added to the calendar" in added

    # Feeds are registered later-first, but their events must still come out
    # sorted chronologically by start time, not by feed registration order.
    feed_responses = {
        "https://example.com/later.ics": "\r\n".join([
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "PRODID:-//Test//EN",
            "BEGIN:VEVENT",
            "UID:uid-later",
            "DTSTART:20260501T140000Z",
            "DTEND:20260501T150000Z",
            "SUMMARY:Later Feed Event",
            "END:VEVENT",
            "END:VCALENDAR",
            "",
        ]),
        "https://example.com/earlier.ics": "\r\n".join([
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "PRODID:-//Test//EN",
            "BEGIN:VEVENT",
            "UID:uid-earlier",
            "DTSTART:20260501T100000Z",
            "DTEND:20260501T110000Z",
            "SUMMARY:Earlier Feed Event",
            "END:VEVENT",
            "END:VCALENDAR",
            "",
        ]),
    }

    async def fake_get(
        self: httpx.AsyncClient, url: str, **kwargs: object
    ) -> httpx.Response:
        return httpx.Response(200, text=feed_responses[url])

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)

    result = await search_calendar_events_tool(
        exec_context=ctx,
        calendar_config=config,
        start_date="2026-05-01",
        end_date="2026-05-02",
    )

    # When search_text is not provided, results are sorted chronologically
    # across feeds, not by feed registration order.
    pos_earlier = result.find("Earlier Feed Event")
    pos_later = result.find("Later Feed Event")
    pos_caldav = result.find("Latest CalDAV Event")
    assert pos_earlier != -1
    assert pos_later != -1
    assert pos_caldav != -1
    assert pos_earlier < pos_later < pos_caldav


def _decision_context(
    db_engine: AsyncEngine,
    respond: dict[str, float],
    *,
    calendar_duplicates: DecisionFilterConfig | None = None,
    calendar_search: DecisionFilterConfig | None = None,
) -> ToolExecutionContext:
    """A context whose deployment runs a decision model, answering by candidate summary."""

    def answer(
        state: str | Mapping[str, object],
        questions: Mapping[str, NoulQuestion | ChoiceQuestion],
    ) -> DecisionAnswers:
        assert isinstance(state, Mapping)
        candidates = state["candidates"]
        assert isinstance(candidates, Mapping)
        nouls = {}
        for label in questions:
            candidate = candidates[label]
            assert isinstance(candidate, Mapping)
            nouls[label] = respond.get(str(candidate["summary"]), 0.0)
        return DecisionAnswers("jev-test", nouls, {}, 10)

    ctx = _create_context(db_engine)
    ctx.taint_tracker = InMemoryTurnTaintTracker()
    ctx.processing_service = cast(
        "ProcessingService",
        SimpleNamespace(
            decision_models=DecisionModels.single(
                FakeDecisionModelClient(respond=answer)
            ),
            app_config=SimpleNamespace(
                decision_model=DecisionModelConfig(
                    calendar_duplicates=calendar_duplicates or DecisionFilterConfig(),
                    calendar_search=calendar_search or DecisionFilterConfig(),
                )
            ),
        ),
    )
    return ctx


def _serve_ics(monkeypatch: pytest.MonkeyPatch, *events: tuple[str, str, str]) -> None:
    """Serve one iCal feed holding (uid, start, summary) hour-long events."""
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Test//EN"]
    for uid, start, summary in events:
        lines += [
            "BEGIN:VEVENT",
            f"UID:{uid}",
            f"DTSTART:{start}",
            f"DTEND:{start[:9]}{int(start[9:11]) + 1:02d}{start[11:]}",
            f"SUMMARY:{summary}",
            "END:VEVENT",
        ]
    ics_content = "\r\n".join([*lines, "END:VCALENDAR", ""])

    async def fake_get(
        self: httpx.AsyncClient, url: str, **kwargs: object
    ) -> httpx.Response:
        return httpx.Response(200, text=ics_content)

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)


_FUZZY_FEED_CONFIG: CalendarConfig = {
    "ical": {
        "urls": [{"id": "family", "name": "Family", "url": "https://x.example/f.ics"}]
    },
    "duplicate_detection": {
        "similarity_strategy": "fuzzy",
        "similarity_threshold": 0.5,
        "time_window_hours": 2,
    },
}


@pytest.mark.asyncio
async def test_active_jev_duplicate_check_catches_differently_worded_event(
    monkeypatch: pytest.MonkeyPatch,
    db_engine: AsyncEngine,
) -> None:
    _serve_ics(monkeypatch, ("dentist-1", "20260410T143000Z", "Dr Lee checkup"))
    ctx = _decision_context(
        db_engine,
        {"Dr Lee checkup": 0.9},
        calendar_duplicates=DecisionFilterConfig(mode="active", threshold=0.6),
    )

    warning = await check_for_duplicate_events(
        exec_context=ctx,
        calendar_config=_FUZZY_FEED_CONFIG,
        summary="Dentist",
        start_time="2026-04-10T14:00:00Z",
        end_time="2026-04-10T15:00:00Z",
        all_day=False,
    )

    assert warning is not None
    assert "'Dr Lee checkup' at" in warning
    assert "(match: 0.90)" in warning


@pytest.mark.asyncio
async def test_active_jev_duplicate_check_clears_similar_but_different_event(
    monkeypatch: pytest.MonkeyPatch,
    db_engine: AsyncEngine,
) -> None:
    _serve_ics(monkeypatch, ("swim-1", "20260410T140000Z", "Swimming - Mia"))
    ctx = _decision_context(
        db_engine,
        {"Swimming - Mia": 0.1},
        calendar_duplicates=DecisionFilterConfig(mode="active", threshold=0.6),
    )

    warning = await check_for_duplicate_events(
        exec_context=ctx,
        calendar_config=_FUZZY_FEED_CONFIG,
        summary="Swimming - Leo",
        start_time="2026-04-10T14:00:00Z",
        end_time="2026-04-10T15:00:00Z",
        all_day=False,
    )

    assert warning is None


@pytest.mark.asyncio
async def test_shadow_jev_duplicate_check_keeps_title_similarity(
    monkeypatch: pytest.MonkeyPatch,
    db_engine: AsyncEngine,
) -> None:
    _serve_ics(monkeypatch, ("swim-1", "20260410T140000Z", "Swimming - Mia"))
    ctx = _decision_context(
        db_engine,
        {"Swimming - Mia": 0.1},
        calendar_duplicates=DecisionFilterConfig(mode="shadow"),
    )

    warning = await check_for_duplicate_events(
        exec_context=ctx,
        calendar_config=_FUZZY_FEED_CONFIG,
        summary="Swimming - Leo",
        start_time="2026-04-10T14:00:00Z",
        end_time="2026-04-10T15:00:00Z",
        all_day=False,
    )

    assert warning is not None
    assert "(similarity:" in warning


@pytest.mark.asyncio
async def test_active_jev_calendar_search_returns_jev_matches(
    monkeypatch: pytest.MonkeyPatch,
    db_engine: AsyncEngine,
) -> None:
    _serve_ics(
        monkeypatch,
        ("gp-1", "20260410T090000Z", "Dr Smith checkup"),
        ("swim-1", "20260411T090000Z", "Swimming"),
    )
    ctx = _decision_context(
        db_engine,
        {"Dr Smith checkup": 0.85, "Swimming": 0.05},
        calendar_search=DecisionFilterConfig(mode="active"),
    )

    result = await search_calendar_events_tool(
        ctx,
        _FUZZY_FEED_CONFIG,
        search_text="doctor",
        start_date="2026-04-09",
        end_date="2026-04-12",
    )

    assert "Found 1 event(s):" in result
    assert "Dr Smith checkup (match: 0.85)" in result
    assert "Swimming" not in result


@pytest.mark.asyncio
async def test_calendar_search_lists_literal_matches_first(
    monkeypatch: pytest.MonkeyPatch,
    db_engine: AsyncEngine,
) -> None:
    _serve_ics(
        monkeypatch,
        ("near-1", "20260410T090000Z", "Birthdate check"),
        ("party-1", "20260411T090000Z", "Mia's birthday party"),
    )

    result = await search_calendar_events_tool(
        _create_context(db_engine),
        _FUZZY_FEED_CONFIG,
        search_text="birthday",
        start_date="2026-04-09",
        end_date="2026-04-12",
    )

    assert result.index("Mia's birthday party") < result.index("Birthdate check")


_AFTERNOON_EVENT_ICS = "\r\n".join([
    "BEGIN:VCALENDAR",
    "VERSION:2.0",
    "PRODID:-//FamilyAssistant Test//EN",
    "BEGIN:VEVENT",
    "UID:afternoon-meeting-1",
    "DTSTART:20261130T130000Z",
    "DTEND:20261130T170000Z",
    "SUMMARY:Afternoon meeting",
    "END:VEVENT",
    "END:VCALENDAR",
    "",
])


async def _search_afternoon_event(
    monkeypatch: pytest.MonkeyPatch,
    db_engine: AsyncEngine,
    *,
    start_date: str,
    end_date: str,
) -> str:
    async def fake_get(
        self: httpx.AsyncClient, url: str, **kwargs: object
    ) -> httpx.Response:
        return httpx.Response(200, text=_AFTERNOON_EVENT_ICS)

    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    config: CalendarConfig = {
        "ical": {
            "urls": [{"id": "feed", "name": "Feed", "url": "https://example.com/f.ics"}]
        }
    }
    return await search_calendar_events_tool(
        _create_context(db_engine),
        config,
        start_date=start_date,
        end_date=end_date,
    )


@pytest.mark.asyncio
async def test_search_calendar_events_same_day_date_range_covers_the_day(
    monkeypatch: pytest.MonkeyPatch, db_engine: AsyncEngine
) -> None:
    result = await _search_afternoon_event(
        monkeypatch, db_engine, start_date="2026-11-30", end_date="2026-11-30"
    )

    assert "Afternoon meeting" in result


@pytest.mark.asyncio
async def test_search_calendar_events_includes_events_on_date_only_end_date(
    monkeypatch: pytest.MonkeyPatch, db_engine: AsyncEngine
) -> None:
    result = await _search_afternoon_event(
        monkeypatch, db_engine, start_date="2026-11-29", end_date="2026-11-30"
    )

    assert "Afternoon meeting" in result


@pytest.mark.asyncio
async def test_search_calendar_events_keeps_explicit_end_time(
    monkeypatch: pytest.MonkeyPatch, db_engine: AsyncEngine
) -> None:
    result = await _search_afternoon_event(
        monkeypatch,
        db_engine,
        start_date="2026-11-29",
        end_date="2026-11-30T12:00:00",
    )

    assert "Afternoon meeting" not in result
