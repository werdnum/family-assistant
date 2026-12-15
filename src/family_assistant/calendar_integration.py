import asyncio  # Import asyncio for run_in_executor
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta  # Added time
from typing import TYPE_CHECKING, Any, Literal, cast
from zoneinfo import ZoneInfo  # Import ZoneInfo

import httpx  # Import httpx
import recurring_ical_events
import vobject
from caldav.collection import Calendar
from caldav.davclient import DAVClient
from caldav.lib.error import (  # Reverted to original-like import path
    DAVError,
    NotFoundError,
)
from icalendar import Calendar as ICalendar

from family_assistant.caldav_sync import sync_result
from family_assistant.utils.clock import Clock, SystemClock

if TYPE_CHECKING:
    from family_assistant.tools.types import CalendarConfig, CalendarEvent

logger = logging.getLogger(__name__)


# --- Configuration (Now passed via function arguments) ---
# Environment variables are still read here for the standalone test section (__main__)

# --- Calendar Sources ---


@dataclass(frozen=True)
class CalendarSource:
    """A resolved calendar source: CalDAV collection, iCal feed, or Google calendar.

    CalDAV and iCal sources come from deployment config. Google sources belong to
    the acting user's connected account and are resolved per turn; their ``url``
    is empty and ``google_calendar_id`` names the calendar instead.
    """

    source_id: str
    name: str
    kind: Literal["caldav", "ical", "google"]
    url: str
    writable: bool
    is_default: bool = False
    google_calendar_id: str | None = None
    # Whether a search that names no calendars includes this one. Google
    # calendars the user has hidden or deselected in Google Calendar are left
    # out, like they are in Google's own UI.
    searched_by_default: bool = True
    # Whether the source's owner is the user (or the deployment). A calendar
    # someone else shares carries names and events they authored.
    owned: bool = True


def _derive_slug_from_url(url: str) -> str | None:
    """Extract a sanitized identifier slug from the terminal segment of a calendar URL."""
    try:
        parsed = httpx.URL(url)
    except Exception:
        return None
    path = parsed.path.rstrip("/")
    if not path:
        return None
    last_segment = path.split("/")[-1]
    if last_segment.lower().endswith(".ics"):
        last_segment = last_segment[:-4]
    cleaned = re.sub(r"[^a-zA-Z0-9_-]", "_", last_segment).strip("_")
    return cleaned.lower() if cleaned else None


def _format_slug_as_name(slug: str) -> str:
    """Convert an identifier slug into a title-cased display name."""
    words = slug.replace("-", "_").split("_")
    capitalized_words: list[str] = []
    for word in words:
        if not word:
            continue
        # Preserve acronyms like NSW, UK, US if uppercase in slug, else capitalize
        if word.isupper() and len(word) <= 4:
            capitalized_words.append(word)
        else:
            capitalized_words.append(word.capitalize())
    return " ".join(capitalized_words) if capitalized_words else "Calendar"


def resolve_calendar_sources(
    calendar_config: "CalendarConfig | None",
) -> list[CalendarSource]:
    """Resolve configured CalDAV collections and iCal feeds into CalendarSource instances.

    Generates stable, unique source_id slugs and friendly names if not explicitly configured.
    Identifies the default writable CalDAV calendar collection for new events.
    """
    if not calendar_config:
        return []

    sources: list[CalendarSource] = []
    seen_ids: set[str] = set()

    def _unique_id(base_id: str) -> str:
        clean = re.sub(r"[^a-zA-Z0-9_-]", "_", base_id).strip("_").lower()
        if not clean:
            clean = "calendar"
        candidate = clean
        counter = 2
        while candidate in seen_ids:
            candidate = f"{clean}_{counter}"
            counter += 1
        seen_ids.add(candidate)
        return candidate

    # 1. CalDAV sources
    caldav_config = calendar_config.get("caldav")
    if caldav_config:
        calendar_urls = caldav_config.get("calendar_urls", [])
        explicit_default_idx: int | None = None
        for i, entry in enumerate(calendar_urls):
            if isinstance(entry, dict) and entry.get("default") is True:
                explicit_default_idx = i
                break

        for idx, entry in enumerate(calendar_urls):
            entry_url: str
            explicit_id: str | None = None
            explicit_name: str | None = None
            if isinstance(entry, dict):
                entry_url = entry.get("url", "")
                explicit_id = entry.get("id")
                explicit_name = entry.get("name")
            else:
                entry_url = str(entry)

            if not entry_url:
                continue

            if explicit_id:
                source_id = _unique_id(explicit_id)
            else:
                slug = _derive_slug_from_url(entry_url) or f"caldav_{idx + 1}"
                source_id = _unique_id(slug)

            source_name = explicit_name or _format_slug_as_name(source_id)
            if explicit_default_idx is not None:
                is_default = idx == explicit_default_idx
            else:
                is_default = (
                    len(sources) == 0
                )  # First CalDAV source is default by default

            sources.append(
                CalendarSource(
                    source_id=source_id,
                    name=source_name,
                    kind="caldav",
                    url=entry_url,
                    writable=True,
                    is_default=is_default,
                )
            )

    # 2. iCal sources
    ical_config = calendar_config.get("ical")
    if ical_config:
        urls = ical_config.get("urls", [])
        for idx, entry in enumerate(urls):
            ical_url: str
            ical_explicit_id: str | None = None
            ical_explicit_name: str | None = None
            if isinstance(entry, dict):
                ical_url = entry.get("url", "")
                ical_explicit_id = entry.get("id")
                ical_explicit_name = entry.get("name")
            else:
                ical_url = str(entry)

            if not ical_url:
                continue

            if ical_explicit_id:
                source_id = _unique_id(ical_explicit_id)
            else:
                slug = _derive_slug_from_url(ical_url) or f"ical_{idx + 1}"
                source_id = _unique_id(slug)

            source_name = ical_explicit_name or _format_slug_as_name(source_id)

            sources.append(
                CalendarSource(
                    source_id=source_id,
                    name=source_name,
                    kind="ical",
                    url=ical_url,
                    writable=False,
                    is_default=False,
                )
            )

    return sources


# --- Helper Functions ---


def format_datetime_or_date(
    dt_obj: datetime | date,
    timezone: ZoneInfo,
    is_end: bool = False,
    clock: Clock | None = None,
) -> str:
    """Formats datetime or date object into a user-friendly string, relative to the specified timezone."""
    if clock is None:
        clock = SystemClock()
    local_tz = timezone

    now_local = clock.now().astimezone(local_tz)
    today_local = now_local.date()
    tomorrow_local = today_local + timedelta(days=1)

    if isinstance(dt_obj, datetime):
        # Check if the datetime is at midnight UTC, which indicates an all-day event
        if (
            dt_obj.time() == time(0, 0)
            and dt_obj.tzinfo
            and dt_obj.tzinfo.utcoffset(dt_obj) == timedelta(0)
        ):
            display_date = dt_obj.date()
            if is_end:
                display_date -= timedelta(days=1)

            date_str = display_date.strftime("%b %d")
            if display_date == today_local:
                return f"Today ({date_str})"
            if display_date == tomorrow_local:
                return f"Tomorrow ({date_str})"
            return date_str

        # Convert event time to local timezone for comparison and display
        dt_local = dt_obj.astimezone(local_tz)
        # Example: "Today (Apr 21) 14:30", "Tomorrow (Apr 22) 09:00", "Apr 23 10:00"

        date_str = dt_local.strftime("%b %d")
        if dt_local.date() == today_local:
            day_str = f"Today ({date_str})"
        elif dt_local.date() == tomorrow_local:
            day_str = f"Tomorrow ({date_str})"
        else:
            day_str = date_str  # e.g., Apr 21

        return f"{day_str} {dt_local.strftime('%H:%M')}"

    # dt_obj is a date: adjust end date for display since CalDAV stores end date as the day after.
    display_date = dt_obj - timedelta(days=1) if is_end else dt_obj

    date_str = display_date.strftime("%b %d")
    if display_date == today_local:
        return f"Today ({date_str})"
    if display_date == tomorrow_local:
        return f"Tomorrow ({date_str})"
    return date_str  # e.g., Apr 21


def parse_event(
    event_data: str,
    timezone: ZoneInfo | None = None,
) -> "CalendarEvent | None":
    """
    Parses VCALENDAR data into a dictionary, including the UID.
    If timezone is provided, naive datetimes will be localized to that timezone.
    """
    try:
        return _parse_event(event_data, timezone)
    except StopIteration:
        logger.error(
            f"Failed to find VEVENT component in VCALENDAR data: {event_data[:200]}..."
        )
        return None
    except Exception as e:
        logger.exception(
            f"Failed to parse VCALENDAR data: {e}\nData: {event_data[:200]}..."
        )
        return None


def _parse_event(
    event_data: str,
    timezone: ZoneInfo | None,
) -> "CalendarEvent | None":
    components = vobject.readComponents(event_data)
    ical_component = next(components)
    vevent = (
        ical_component
        if getattr(ical_component, "name", "").upper() == "VEVENT"
        else ical_component.vevent
    )
    summary = vevent.summary.value if hasattr(vevent, "summary") else "No Title"  # type: ignore[union-attr]
    dtstart = vevent.dtstart.value if hasattr(vevent, "dtstart") else None  # type: ignore[union-attr]
    dtend = vevent.dtend.value if hasattr(vevent, "dtend") else None  # type: ignore[union-attr]
    uid = vevent.uid.value if hasattr(vevent, "uid") else None  # type: ignore[union-attr]
    if not summary or not dtstart or not uid:
        logger.warning(
            f"Parsed event missing essential fields (summary, dtstart, or uid). Summary='{summary}', Start='{dtstart}', UID='{uid}'"
        )
        return None

    is_all_day = not isinstance(dtstart, datetime)
    if timezone:
        if isinstance(dtstart, datetime):
            if dtstart.tzinfo is None:
                dtstart = dtstart.replace(tzinfo=timezone)
                logger.debug(f"Applied local timezone {timezone} to naive dtstart")
            else:
                dtstart = dtstart.astimezone(timezone)
                logger.debug(f"Converted aware dtstart to target timezone {timezone}")
        if isinstance(dtend, datetime):
            if dtend.tzinfo is None:
                dtend = dtend.replace(tzinfo=timezone)
                logger.debug(f"Applied local timezone {timezone} to naive dtend")
            else:
                dtend = dtend.astimezone(timezone)
                logger.debug(f"Converted aware dtend to target timezone {timezone}")
    if dtend is None:
        dtend = dtstart + timedelta(
            days=1 if is_all_day else 0,
            hours=0 if is_all_day else 1,
        )
    return cast(
        "CalendarEvent",
        {
            "uid": uid,
            "summary": summary,
            "start": dtstart,
            "end": dtend,
            "all_day": is_all_day,
            "calendar_url": None,
            "similarity": None,
        },
    )


def _parse_icalendar_event_component(
    event_component: object,
    timezone: ZoneInfo,
) -> "CalendarEvent | None":
    raw_event = cast("Any", event_component)
    summary_prop = raw_event.get("SUMMARY")
    summary = str(summary_prop) if summary_prop is not None else "No Title"
    uid_prop = raw_event.get("UID")
    uid = str(uid_prop) if uid_prop is not None else None

    if uid is None:
        logger.warning("Skipping iCal event without UID.")
        return None

    dtstart = raw_event.decoded("DTSTART", None)
    dtend = raw_event.decoded("DTEND", None)

    if dtstart is None:
        logger.warning("Skipping iCal event without DTSTART. UID='%s'", uid)
        return None

    is_all_day = not isinstance(dtstart, datetime)

    if isinstance(dtstart, datetime):
        if dtstart.tzinfo is None:
            dtstart = dtstart.replace(tzinfo=timezone)
        else:
            dtstart = dtstart.astimezone(timezone)

    if isinstance(dtend, datetime):
        if dtend.tzinfo is None:
            dtend = dtend.replace(tzinfo=timezone)
        else:
            dtend = dtend.astimezone(timezone)

    if dtend is None:
        if is_all_day:
            dtend = dtstart + timedelta(days=1)
        else:
            dtend = dtstart + timedelta(hours=1)

    return cast(
        "CalendarEvent",
        {
            "uid": uid,
            "summary": summary,
            "start": dtstart,
            "end": dtend,
            "all_day": is_all_day,
            "calendar_url": None,
            "similarity": None,
        },
    )


# --- Core Fetching Functions ---


async def fetch_ical_events_async(
    ical_sources: Sequence[CalendarSource | str],
    timezone: ZoneInfo,
    clock: Clock | None = None,
    start_date: datetime | date | None = None,
    end_date: datetime | date | None = None,
) -> list["CalendarEvent"]:
    """Asynchronously fetches and parses events from a list of iCal sources or URLs."""
    if not ical_sources:
        return []

    if clock is None:
        clock = SystemClock()

    normalized_sources: list[CalendarSource] = []
    for item in ical_sources:
        if isinstance(item, CalendarSource):
            normalized_sources.append(item)
        else:
            url_str = str(item)
            slug = _derive_slug_from_url(url_str) or "ical"
            normalized_sources.append(
                CalendarSource(
                    source_id=slug,
                    name=_format_slug_as_name(slug),
                    kind="ical",
                    url=url_str,
                    writable=False,
                )
            )

    all_events: list[CalendarEvent] = []
    async with httpx.AsyncClient(timeout=30.0) as client:
        fetch_tasks: list[asyncio.Task[httpx.Response]] = []
        for src in normalized_sources:
            logger.info(f"Fetching iCal data from: {src.url}")
            fetch_tasks.append(
                asyncio.create_task(client.get(src.url, follow_redirects=True))
            )

        results: list[httpx.Response | BaseException] = await asyncio.gather(
            *fetch_tasks, return_exceptions=True
        )

        for i, result in enumerate(results):
            src = normalized_sources[i]
            if isinstance(result, httpx.Response):
                if result.status_code != 200:
                    logger.error(
                        f"Failed to fetch iCal URL {src.url}: Status {result.status_code}"
                    )
                    continue
                try:
                    all_events.extend(
                        _parse_ical_response(
                            result.text,
                            src.url,
                            timezone,
                            clock,
                            source=src,
                            start_date=start_date,
                            end_date=end_date,
                        )
                    )
                except Exception as e:
                    logger.exception(f"Error parsing iCal data from {src.url}: {e}")
            elif isinstance(result, Exception):
                logger.error(
                    f"Error fetching iCal URL {src.url}: {result}", exc_info=result
                )
            else:
                logger.error(
                    f"Unexpected type in results for {src.url}: {type(result)}. Skipping."
                )

    logger.info(
        f"Fetched and parsed {len(all_events)} total events from {len(normalized_sources)} iCal source(s)."
    )
    return all_events


def _parse_ical_response(
    ical_data: str,
    url: str,
    timezone: ZoneInfo,
    clock: Clock,
    source: CalendarSource | None = None,
    start_date: datetime | date | None = None,
    end_date: datetime | date | None = None,
) -> list["CalendarEvent"]:
    logger.debug(
        f"Parsing iCal data from {url} (first 500 chars):\n{ical_data[:500]}..."
    )
    calendar = ICalendar.from_ical(ical_data)

    source_name = source.name if source else "Calendar"
    if source and source.name == _format_slug_as_name(source.source_id):
        raw_calname = calendar.get("X-WR-CALNAME")
        if raw_calname:
            source_name = str(raw_calname).strip()

    search_start = (
        start_date if start_date is not None else clock.now().astimezone(timezone)
    )
    search_end = end_date if end_date is not None else search_start + timedelta(days=16)

    if isinstance(search_start, datetime) and search_start.tzinfo is None:
        search_start = search_start.replace(tzinfo=timezone)
    if isinstance(search_end, datetime) and search_end.tzinfo is None:
        search_end = search_end.replace(tzinfo=timezone)

    expanded_events = recurring_ical_events.of(calendar).between(
        search_start,
        search_end,
    )
    parsed_events: list[CalendarEvent] = []
    for event_component in expanded_events:
        try:
            parsed = _parse_icalendar_event_component(
                event_component,
                timezone=timezone,
            )
        except Exception as event_parse_error:
            logger.exception(
                "Failed to parse individual event in iCal URL %s: %s",
                url,
                event_parse_error,
            )
            continue
        if parsed:
            parsed["calendar_url"] = None  # Withhold iCal URL to protect bearer tokens
            if source:
                parsed["source_id"] = source.source_id
                parsed["source_name"] = source_name
                parsed["source_kind"] = "ical"
                parsed["writable"] = False
            parsed_events.append(parsed)
    logger.info(f"Parsed {len(parsed_events)} events from iCal URL: {url}")
    return parsed_events


# --- Event Detail Fetching for Confirmations ---


async def fetch_event_details_for_confirmation(
    uid: str,
    calendar_url: str,
    calendar_config: "CalendarConfig",
    timezone: ZoneInfo,
) -> "CalendarEvent | None":
    """Fetches calendar event details by UID for use in confirmation prompts.

    Args:
        uid: The UID of the calendar event to fetch
        calendar_url: The full URL of the calendar collection
        calendar_config: Calendar configuration containing CalDAV settings
        timezone: The user's configured timezone. Naive datetimes in the
            iCalendar data (e.g. floating all-day events) are localised to
            this zone so the confirmation prompt shown to the user never
            displays UTC wall-clock times.

    Returns:
        Dict containing event details (summary, start, end, all_day, uid) or None if not found
    """
    logger.info(
        f"Fetching event details for confirmation: UID={uid}, calendar={calendar_url}"
    )

    caldav_config = calendar_config.get("caldav")
    if not caldav_config:
        logger.error("CalDAV configuration not found for event details fetch")
        return None

    username = caldav_config.get("username")
    password = caldav_config.get("password")
    base_url = caldav_config.get("base_url")

    if not username or not password:
        logger.error("CalDAV credentials missing for event details fetch")
        return None

    # Determine client URL
    client_url_to_use = base_url
    if not client_url_to_use:
        try:
            parsed_cal_url = httpx.URL(calendar_url)
            client_url_to_use = (
                f"{parsed_cal_url.scheme}://{parsed_cal_url.host}:{parsed_cal_url.port}"
            )
            if parsed_cal_url.port is None:
                client_url_to_use = f"{parsed_cal_url.scheme}://{parsed_cal_url.host}"
            logger.warning(
                f"CalDAV base_url not provided for fetch_event_details_for_confirmation, inferred '{client_url_to_use}'"
            )
        except Exception as e:
            logger.error(
                f"Could not infer CalDAV base_url for event details fetch: {e}"
            )
            return None

    if not client_url_to_use:
        logger.error(
            "CalDAV client URL could not be determined for event details fetch"
        )
        return None

    def fetch_sync_unchecked() -> "CalendarEvent | None":
        with DAVClient(
            url=client_url_to_use,
            username=username,
            password=password,
            timeout=30,
        ) as client:
            target_calendar_obj: Calendar = client.calendar(url=calendar_url)
            logger.debug(
                f"Fetching event with UID {uid} from {target_calendar_obj.url}"
            )
            event_resource = sync_result(target_calendar_obj.get_event_by_uid(uid))
            event_data_str: str = event_resource.data
            parsed_event = parse_event(event_data_str, timezone=timezone)
            if parsed_event:
                logger.info(
                    f"Successfully fetched event details for UID {uid}: {parsed_event.get('summary', 'No Title')}"
                )
                return parsed_event
            logger.warning(f"Failed to parse event data for UID {uid}")
            return None

    # Synchronous fetch function
    def fetch_sync() -> "CalendarEvent | None":
        try:
            return fetch_sync_unchecked()
        except NotFoundError:
            logger.warning(f"Event with UID {uid} not found in calendar {calendar_url}")
            return None
        except (DAVError, ConnectionError, Exception) as e:
            logger.exception(f"Error fetching event details for UID {uid}: {e}")
            return None

    # Execute in thread pool
    try:
        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(None, fetch_sync)
        return result
    except Exception as e:
        logger.exception(
            f"Unexpected error in fetch_event_details_for_confirmation: {e}"
        )
        return None
