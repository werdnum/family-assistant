"""What an ``update_automation`` call changes, against the stored automation.

The tool takes each section it changes in full, so its arguments restate a
whole script to change one token. The tool-call reviewer and the person asked
to approve the call both need the change instead: this computes it once, from
the stored row, for both.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from family_assistant.actions import carry_wake_destination
from family_assistant.security.definition_resolution import (
    EventListenerRef,
    ScheduleAutomationRef,
    resolve_definition_closure,
)
from family_assistant.services.tool_call_review import (
    StoredDefinitionChange,
    field_diff,
    stored_definition_status,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from family_assistant.storage.database import Database
    from family_assistant.tools.metadata import ToolDescriptor


async def describe_automation_update(
    db: Database,
    arguments: Mapping[str, object],
) -> StoredDefinitionChange | None:
    """The change an ``update_automation`` call would make, or ``None``.

    ``None`` when the arguments name no automation that exists; the tool
    reports that itself, and there is nothing to compare against.

    Mirrors how the tool applies an update: a supplied ``action_config``
    replaces the stored one (keeping its wake destination unless it names
    one), and ``trigger_config`` changes only the keys it carries.
    """
    automation_id = arguments.get("automation_id")
    automation_type = arguments.get("automation_type")
    if not isinstance(automation_id, int) or automation_type not in {
        "event",
        "schedule",
    }:
        return None
    existing = await db.automations.get_by_id(
        automation_id=automation_id,
        automation_type="event" if automation_type == "event" else "schedule",
        conversation_id=None,
    )
    if existing is None:
        return None

    diffs: list[str | None] = []
    action_type = arguments.get("action_type")
    if isinstance(action_type, str):
        diffs.append(field_diff("action_type", existing.action_type, action_type))
    description = arguments.get("description")
    if description is not None:
        diffs.append(field_diff("description", existing.description, description))
    trigger_config = arguments.get("trigger_config")
    if isinstance(trigger_config, dict):
        if existing.type == "event":
            if "event_filter" in trigger_config:
                diffs.append(
                    field_diff(
                        "event_filter",
                        existing.match_conditions,
                        trigger_config["event_filter"],
                    )
                )
            if "condition_script" in trigger_config:
                diffs.append(
                    field_diff(
                        "condition_script",
                        existing.condition_script,
                        trigger_config["condition_script"],
                    )
                )
        elif trigger_config.get("recurrence_rule") is not None:
            diffs.append(
                field_diff(
                    "recurrence_rule",
                    existing.recurrence_rule,
                    trigger_config["recurrence_rule"],
                )
            )
    action_config = arguments.get("action_config")
    if isinstance(action_config, dict):
        proposed = carry_wake_destination(action_config, existing.action_config)
        for key in sorted(set(existing.action_config) | set(proposed)):
            diffs.append(
                field_diff(
                    f"action_config.{key}",
                    existing.action_config.get(key),
                    proposed.get(key),
                )
            )

    resolution = await resolve_definition_closure(
        db,
        [
            EventListenerRef(existing.id)
            if existing.type == "event"
            else ScheduleAutomationRef(existing.id)
        ],
    )
    return StoredDefinitionChange(
        subject=f'{existing.type} automation {existing.id} ("{existing.name}")',
        stored_status=stored_definition_status(resolution),
        field_diffs=tuple(diff for diff in diffs if diff is not None),
    )


async def describe_stored_definition_change(
    descriptor: ToolDescriptor,
    db: Database,
    arguments: Mapping[str, object],
) -> StoredDefinitionChange | None:
    """The change a call makes to a stored definition, for a tool that edits one."""
    if descriptor.origin != "local" or descriptor.name != "update_automation":
        return None
    return await describe_automation_update(db, arguments)
