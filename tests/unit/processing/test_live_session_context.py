"""The date a Live API session's system instruction opens with."""

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from family_assistant.processing.household_context import (
    render_live_date_preamble,
    render_live_session_context,
)

SYDNEY = ZoneInfo("Australia/Sydney")


def test_preamble_states_sydney_date_in_words_before_utc_date_catches_up() -> None:
    # 23:15 UTC on Monday 30 November is 10:15 on Tuesday 1 December in Sydney.
    local_now = datetime(2026, 11, 30, 23, 15, 16, tzinfo=UTC).astimezone(SYDNEY)

    preamble = render_live_date_preamble(local_now)

    assert preamble.splitlines()[0] == (
        "Today is Tuesday, 1 December 2026. This call started at 10:15 am Sydney "
        "time (AEDT, UTC+11; exactly 2026-12-01 10:15:16 AEDT)."
    )
    assert "Always state dates and times in Sydney time, never in UTC." in preamble
    assert "trust this one" in preamble
    assert "never read out a raw timestamp" in preamble


def test_preamble_renders_afternoon_half_hour_offset_zone() -> None:
    local_now = datetime(2026, 6, 15, 13, 5, tzinfo=ZoneInfo("Australia/Adelaide"))

    first_line = render_live_date_preamble(local_now).splitlines()[0]

    assert first_line == (
        "Today is Monday, 15 June 2026. This call started at 1:05 pm Adelaide "
        "time (ACST, UTC+9:30; exactly 2026-06-15 13:05:00 ACST)."
    )


def test_session_context_puts_date_first_then_instruction_then_household() -> None:
    local_now = datetime(2026, 12, 1, 10, 15, tzinfo=SYDNEY)

    rendered = render_live_session_context(
        local_now=local_now,
        aggregated_context="Known users: Andrew",
        instruction="You are a voice assistant.\n",
    )

    assert rendered.startswith("Today is Tuesday, 1 December 2026.")
    date_at = rendered.index("Today is")
    instruction_at = rendered.index("You are a voice assistant.")
    household_at = rendered.index("# Household context")
    assert date_at < instruction_at < household_at
    assert "Session started at" not in rendered


def test_session_context_omits_empty_household_section() -> None:
    rendered = render_live_session_context(
        local_now=datetime(2026, 12, 1, 10, 15, tzinfo=SYDNEY),
        aggregated_context="  ",
        instruction="You are a voice assistant.",
    )

    assert rendered.endswith("You are a voice assistant.")
    assert "# Household context" not in rendered
