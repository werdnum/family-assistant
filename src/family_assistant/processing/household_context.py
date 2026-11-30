"""Where the context providers' output goes.

The providers left -- the household's always-loaded notes, its skills catalog,
its known users -- change only when someone writes a note or edits the config,
so their output belongs in the system prompt: it is rebuilt every request but
comes out byte-identical until one of those writes, which keeps it inside the
cached prefix and leaves earlier thinking blocks valid. Anything that changes
from one request to the next is reached through a tool instead. See
docs/design/append-only-prompt.md.

The Live API paths (voice, telephony) build one system instruction per session,
so they render the same section there, and open it with the session's date.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from datetime import datetime

HOUSEHOLD_CONTEXT_HEADING = "# Household context"

_HOUSEHOLD_CONTEXT_PREAMBLE = (
    "Loaded from the household's notes and configuration, current as of this "
    "request. It does not include calendar events, weather or home state."
)


def render_household_context_section(aggregated_context: str) -> str:
    """Render the providers' output as a system prompt section, or "" if empty."""
    body = aggregated_context.strip()
    if not body:
        return ""
    return f"{HOUSEHOLD_CONTEXT_HEADING}\n{_HOUSEHOLD_CONTEXT_PREAMBLE}\n\n{body}"


def _place_name(local_now: datetime) -> str:
    """ "Sydney" for Australia/Sydney: what a listener calls the timezone."""
    tz = local_now.tzinfo
    if isinstance(tz, ZoneInfo) and "/" in tz.key:
        return tz.key.rsplit("/", 1)[-1].replace("_", " ")
    return local_now.strftime("%Z")


def _utc_offset(local_now: datetime) -> str:
    offset = local_now.utcoffset()
    assert offset is not None, "local_now must be timezone-aware"
    minutes = int(offset.total_seconds()) // 60
    sign = "+" if minutes >= 0 else "-"
    hours, mins = divmod(abs(minutes), 60)
    return f"UTC{sign}{hours}" + (f":{mins:02d}" if mins else "")


def render_live_date_preamble(local_now: datetime) -> str:
    """The opening lines of a Live session's system instruction.

    Gemini Live appears to hand the model a UTC clock of its own, and before
    the local and UTC dates agree the model mixed the two (Monday from UTC, the
    1st from ours). So the local date is stated first, in words with its
    weekday, and the model is told which source wins and how to say it aloud.
    """
    place = _place_name(local_now)
    hour = local_now.hour % 12 or 12
    am_pm = "am" if local_now.hour < 12 else "pm"
    spoken_date = f"{local_now:%A}, {local_now.day} {local_now:%B} {local_now.year}"
    spoken_time = f"{hour}:{local_now:%M} {am_pm}"
    return (
        f"Today is {spoken_date}. This call started at {spoken_time} {place} "
        f"time ({local_now:%Z}, {_utc_offset(local_now)}; exactly "
        f"{local_now:%Y-%m-%d %H:%M:%S %Z}).\n"
        f"The user is in {place}. Always state dates and times in {place} time, "
        "never in UTC. If any other date or time source disagrees with this one, "
        "trust this one. If you are unsure of the current time, check it with a "
        "time tool such as `get_current_time` if you have one, rather than "
        "guessing. Say dates and times in words; never read out a raw timestamp."
    )


def render_live_session_context(
    *,
    local_now: datetime,
    aggregated_context: str,
    instruction: str,
) -> str:
    """A Live API session's whole system instruction.

    A Live session has no message history to stamp, so the date it started is
    stated here instead, ahead of everything else so it is read first.
    """
    sections = [render_live_date_preamble(local_now), instruction.strip()]
    household = render_household_context_section(aggregated_context)
    if household:
        sections.append(household)
    return "\n\n".join(sections)
