"""How a script's new-conversation wake picks its thread.

By default each ``wake_llm(..., new_conversation=True)`` opens a fresh thread.
A script can instead name the thread to continue (``thread_id``), a key that
every wake with the same value shares (``thread_key``), and the title of a
thread it opens (``thread_title``), so a Tuit task's events can land in the one
thread working on that task. The worker checks the target when the wake fires;
see ``threads.wakes.resolve_wake_thread``.
"""

from __future__ import annotations

import uuid
from typing import TypedDict

_KEYED_THREAD_NAMESPACE = uuid.UUID("6f1d2c4b-8a3e-4b7f-9c15-2e7a9d0b3f48")
MAX_ROUTING_VALUE_CHARS = 500
"""The longest thread id, key or title a wake may name."""


class WakeThreadTarget(TypedDict, total=False):
    """Where a new-conversation wake would rather run than a fresh thread.

    ``conversation_id`` names an existing thread to continue; ``key`` names a
    thread every wake with the same key shares, created by the first of them;
    ``title`` names the thread the wake opens. All are optional, and a target
    that cannot be used falls back to the next, and finally to a fresh thread.
    """

    conversation_id: str
    key: str
    title: str


def keyed_wake_conversation_id(owner_user_id: str, key: str) -> str:
    """The conversation every wake of ``owner_user_id`` keyed ``key`` shares.

    The owner is part of the name, so two users' automations using the same
    key never share a thread.
    """
    name = f"{owner_user_id}\x00{key}"
    return f"web_conv_{uuid.uuid5(_KEYED_THREAD_NAMESPACE, name).hex}"
