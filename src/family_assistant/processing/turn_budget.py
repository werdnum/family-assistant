"""What a turn is working against, as the model is shown it.

A turn is bounded by its step limit (``max_iterations``) and, when nothing can
stop it by hand, a wall-clock deadline. Only turns with a deadline are shown
the note. Both are enforced elsewhere -- the loop
withdraws tools on the last step, ``asyncio.timeout`` cancels the turn at the
deadline. This module only renders them, so the model can pace itself against
the limits instead of finding them by running into them.

The note is sent after the conversation on every request of the turn and never
saved: it changes each request, so anywhere earlier it would break the cached
prompt prefix, and a later turn has no use for an old count.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta


@dataclass(frozen=True)
class TurnDeadline:
    """When a turn is cut off, and when the budget it runs against started.

    ``started_at`` is the start of the budget rather than of this turn: a
    resumed turn carries on against the time its run started with.
    """

    started_at: datetime
    ends_at: datetime

    @classmethod
    def starting(cls, started_at: datetime, budget_seconds: float) -> TurnDeadline:
        return cls(
            started_at=started_at,
            ends_at=started_at + timedelta(seconds=budget_seconds),
        )

    def remaining_seconds(self, now: datetime) -> float:
        return (self.ends_at - now).total_seconds()


def _minutes(seconds: float) -> str:
    if seconds < 60:
        return "under a minute"
    count = math.floor(seconds / 60)
    return "1 minute" if count == 1 else f"{count} minutes"


def turn_budget_note(
    *,
    now: datetime,
    deadline: TurnDeadline | None,
    step: int | None,
    max_steps: int,
) -> str | None:
    """The budget line for a request of the turn, or None when there is no need.

    Only a turn with a deadline gets it, from the first request: those are the
    unattended turns whose work is lost if they are cut off. A turn anyone can
    stop by hand already learns of its last step when it reaches it.
    ``step`` is None where the runtime does not count steps itself (a Claude
    Code session), and the limit is stated instead.
    """
    if deadline is None:
        return None
    if step is not None:
        steps = (
            f"This is step {step} of {max_steps}. On the last step tools are "
            "withdrawn and you answer with what you have."
        )
    else:
        steps = (
            f"This turn may take at most {max_steps} steps; after that it stops "
            "and you answer with what you have."
        )
    elapsed = (now - deadline.started_at).total_seconds()
    remaining = deadline.remaining_seconds(now)
    total = (deadline.ends_at - deadline.started_at).total_seconds()
    time = (
        f"{_minutes(max(elapsed, 0.0))} of this turn's {_minutes(total)} have "
        f"passed and {_minutes(max(remaining, 0.0))} remain. At the limit the "
        "turn is stopped and whoever asked gets a timeout error instead of "
        "your answer, so wrap up and report what you have before then; "
        "if the work cannot fit, say what is left undone."
    )
    return f"[Turn budget] {steps} {time}"
