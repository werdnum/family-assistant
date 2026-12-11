"""How an automation's new-conversation wake picks its thread.

By default each firing opens a fresh thread. An action can instead name the
thread to continue (``thread_id``), a key that every firing with the same value
shares (``thread_key``), and the title of a thread it opens (``thread_title``).
Each is a template filled from the triggering event, so a Tuit task's events
can land in the one thread working on that task. The worker checks the target
when the wake fires; see ``threads.wakes.resolve_wake_thread``.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
from typing import TypedDict

WAKE_THREAD_CONFIG_KEYS = ("thread_id", "thread_key", "thread_title")
"""The action_config keys that route a new-conversation wake, as templates."""

_KEYED_THREAD_NAMESPACE = uuid.UUID("6f1d2c4b-8a3e-4b7f-9c15-2e7a9d0b3f48")
_TEMPLATE_FIELD = re.compile(r"\{([A-Za-z0-9_.\-]+)\}")
_MAX_ROUTING_VALUE_CHARS = 500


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


def render_wake_template(template: str, data: Mapping[str, object]) -> str | None:
    """Fill ``{a.b.c}`` fields of ``template`` from nested ``data``.

    A field that names nothing, or names a non-scalar or an empty value,
    resolves the whole template to None: a routing value missing a part
    would otherwise route unrelated wakes together.
    """

    def lookup(path: str) -> str | None:
        value: object = data
        for part in path.split("."):
            if not isinstance(value, Mapping) or part not in value:
                return None
            value = value[part]
        if isinstance(value, bool) or not isinstance(value, str | int | float):
            return None
        text = str(value).strip()
        return text or None

    missing = False

    def substitute(match: re.Match[str]) -> str:
        nonlocal missing
        value = lookup(match.group(1))
        if value is None:
            missing = True
            return ""
        return value

    rendered = _TEMPLATE_FIELD.sub(substitute, template).strip()
    if missing or not rendered:
        return None
    return rendered[:_MAX_ROUTING_VALUE_CHARS]


def render_wake_thread_target(
    action_config: Mapping[str, object], data: Mapping[str, object]
) -> WakeThreadTarget:
    """The thread target an action config's templates name for this firing."""
    target = WakeThreadTarget()
    for config_key, target_key in (
        ("thread_id", "conversation_id"),
        ("thread_key", "key"),
        ("thread_title", "title"),
    ):
        template = action_config.get(config_key)
        if not isinstance(template, str):
            continue
        rendered = render_wake_template(template, data)
        if rendered is not None:
            target[target_key] = rendered
    return target


def keyed_wake_conversation_id(owner_user_id: str, key: str) -> str:
    """The conversation every wake of ``owner_user_id`` keyed ``key`` shares.

    The owner is part of the name, so two users' automations using the same
    key never share a thread.
    """
    name = f"{owner_user_id}\x00{key}"
    return f"web_conv_{uuid.uuid5(_KEYED_THREAD_NAMESPACE, name).hex}"
