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


def render_live_date_preamble(local_now: datetime) -> str:
    """The opening line of a Live session's system instruction.

    Gemini Live appears to hand the model a UTC clock of its own, and before
    the local and UTC dates agree the model mixed the two (Monday from UTC, the
    1st from ours). So the local date is stated first, in words with its
    weekday, and the model is told to use it rather than UTC.
    """
    place = _place_name(local_now)
    hour = local_now.hour % 12 or 12
    am_pm = "am" if local_now.hour < 12 else "pm"
    spoken_date = f"{local_now:%A}, {local_now.day} {local_now:%B} {local_now.year}"
    spoken_time = f"{hour}:{local_now:%M} {am_pm}"
    return (
        f"Today is {spoken_date}. This call started at {spoken_time} {place} "
        f"time ({local_now:%Z}). Use {place} time, not UTC."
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
