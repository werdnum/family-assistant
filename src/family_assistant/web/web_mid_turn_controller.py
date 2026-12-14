"""Cooperative interrupt/steer handle for a single web chat turn.

The web counterpart to ``TelegramMidTurnController``. While a turn's producer
task runs the LLM loop, the cancel/steer HTTP endpoints reach this controller
(stored on the hub's ``TurnRecord``) to:

- request a graceful interrupt (``request_interrupt``), which the loop honors at
  its next iteration boundary by raising ``asyncio.CancelledError``;
- suspend the turn for a graceful shutdown (``request_suspend``), honored at the
  same boundary; and
- inject a mid-turn user message (``add_input``), which the loop drains after the
  next tool round and re-feeds to the model as steering context.

It implements the ``MidTurnInputProvider`` protocol the processing layer expects
(``processing/types.py``). Unlike Telegram there is no follow-up batch
processing — the steering text is the whole payload.
"""

import asyncio

from family_assistant.processing.types import MidTurnUserInput


class WebMidTurnController:
    """Tracks live interrupt/steer requests for one active web turn."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._pending: list[MidTurnUserInput] = []
        self._interrupted = False
        self._suspend_requested = False
        # Every ``interface_message_id`` this turn has accepted, kept for the
        # turn's lifetime rather than cleared on drain: a retry can arrive after
        # the loop has already consumed the original.
        self._accepted_input_ids: set[str] = set()

    def request_interrupt(self) -> None:
        """Mark the turn for a graceful stop at the next loop boundary."""
        self._interrupted = True

    def request_suspend(self) -> None:
        """Halt the turn at the next loop boundary so another process can resume it.

        The loop sees this as an interrupt; the producer tells the two apart by
        :attr:`suspend_requested` and, for a suspension, leaves the turn open
        instead of closing it as stopped.
        """
        self._suspend_requested = True

    @property
    def suspend_requested(self) -> bool:
        return self._suspend_requested

    def should_interrupt(self) -> bool:
        """Return whether the loop should halt before more work starts."""
        return self._interrupted or self._suspend_requested

    async def add_input(self, user_input: MidTurnUserInput) -> bool:
        """Queue a steering message to inject into the next LLM iteration.

        Returns whether it was queued. A client whose response was lost retries
        with the same ``interface_message_id``; queueing that twice would feed
        the instruction to the model twice and can repeat whatever tool work it
        asks for, so a repeat of an id this turn has already accepted is
        dropped. An input with no id is always queued -- there is nothing to
        recognise it by.
        """
        async with self._lock:
            input_id = user_input.interface_message_id
            if input_id is not None:
                if input_id in self._accepted_input_ids:
                    return False
                self._accepted_input_ids.add(input_id)
            self._pending.append(user_input)
            return True

    def pending_inputs(self) -> list[MidTurnUserInput]:
        """Return a snapshot of queued mid-turn inputs not yet drained."""
        return list(self._pending)

    def is_pending(self, user_input: MidTurnUserInput) -> bool:
        """Return whether ``user_input`` is still queued and undrained."""
        return any(item is user_input for item in self._pending)

    async def drain_pending_mid_turn_inputs(self) -> list[MidTurnUserInput]:
        """Return and consume any queued mid-turn user inputs."""
        async with self._lock:
            pending = self._pending
            self._pending = []
            return pending
