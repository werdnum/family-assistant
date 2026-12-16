"""Normalize automations whose action_type was stored inside action_config.

Revision ID: normalize_nested_action_type
Revises: add_user_questions_and_chips
Create Date: 2026-12-16

Previously, ``update_automation`` did not accept a top-level ``action_type``
parameter and did not reject ``action_type`` inside ``action_config``, so callers
attempting to convert a ``wake_llm`` automation to ``script`` could store
``{"action_type": "script", "script_code": ...}`` inside ``action_config`` while
the top-level ``action_type`` column remained ``"wake_llm"``.

This migration repairs any such ``event_listeners`` and ``schedule_automations``
rows on startup by promoting the nested ``action_type`` (or script-backed config)
to the top-level column, stripping ``"action_type"`` from ``action_config``, and
updating ``definition_record.content_hash`` when (and only when) the stored record
matched the pre-migration content. Live pending/queued ``tasks`` rows for
repaired schedule automations are also updated to match.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from enum import Enum

import sqlalchemy as sa

from alembic import op

revision: str = "normalize_nested_action_type"
down_revision: str | None = "add_user_questions_and_chips"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LIVE_TASK_STATUSES = ("pending", "processing", "failed")

# Both tables store ``action_type`` in the shared PostgreSQL ``eventactiontype``
# enum. Declaring the column as ``sa.String`` makes asyncpg bind ``$1::VARCHAR``,
# which PostgreSQL refuses to assign to an enum column.
# ``sa.table`` emits no DDL, so this never creates the type.
_ACTION_TYPE_ENUM = sa.Enum("wake_llm", "script", name="eventactiontype")

_event_listeners_table = sa.table(
    "event_listeners",
    sa.column("id", sa.Integer),
    sa.column("name", sa.String),
    sa.column("description", sa.Text),
    sa.column("source_id", sa.String),
    sa.column("match_conditions", sa.JSON),
    sa.column("action_type", _ACTION_TYPE_ENUM),
    sa.column("action_config", sa.JSON),
    sa.column("condition_script", sa.Text),
    sa.column("definition_record", sa.JSON),
)

_schedule_automations_table = sa.table(
    "schedule_automations",
    sa.column("id", sa.Integer),
    sa.column("name", sa.String),
    sa.column("description", sa.Text),
    sa.column("recurrence_rule", sa.String),
    sa.column("action_type", _ACTION_TYPE_ENUM),
    sa.column("action_config", sa.JSON),
    sa.column("conversation_id", sa.String),
    sa.column("interface_type", sa.String),
    sa.column("processing_profile_id", sa.String),
    sa.column("created_by_user_id", sa.String),
    sa.column("definition_record", sa.JSON),
)

_tasks_table = sa.table(
    "tasks",
    sa.column("id", sa.Integer),
    sa.column("task_id", sa.String),
    sa.column("task_type", sa.String),
    sa.column("payload", sa.JSON),
    sa.column("status", sa.String),
)


def _decode_json(value: object) -> object:
    if isinstance(value, str):
        return json.loads(value)
    return value


def _scalar_action_type(value: object) -> str:
    if isinstance(value, Enum):
        return str(value.value)
    return str(value)


def _canonical_scalar(value: object) -> object:
    if isinstance(value, Enum):
        return value.value
    msg = f"Definition content is not canonicalizable: {type(value).__name__}"
    raise TypeError(msg)


def _definition_content_hash(content: Mapping[str, object]) -> str:
    canonical = json.dumps(
        content,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
        default=_canonical_scalar,
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def _normalize_action_fields(
    old_action_type: str,
    old_action_config: object,
) -> tuple[str, dict[str, object]] | None:
    if not isinstance(old_action_config, dict):
        return None

    has_nested = "action_type" in old_action_config
    has_script_fields = bool(
        old_action_config.get("script_code") or old_action_config.get("script_name")
    )
    wake_with_script_fields = (
        old_action_type == "wake_llm"
        and has_script_fields
        and not old_action_config.get("context")
    )
    if not has_nested and not wake_with_script_fields:
        return None

    cleaned_config: dict[str, object] = {
        k: v for k, v in old_action_config.items() if k != "action_type"
    }
    nested = old_action_config.get("action_type")
    if nested == "script" and has_script_fields:
        new_action_type = "script"
    elif nested == "wake_llm" and not has_script_fields:
        new_action_type = "wake_llm"
    elif wake_with_script_fields:
        new_action_type = "script"
    else:
        new_action_type = old_action_type

    return new_action_type, cleaned_config


def _recompute_definition_record(
    raw_record: object,
    *,
    old_content: Mapping[str, object],
    new_content: Mapping[str, object],
) -> dict[str, object] | None:
    record = _decode_json(raw_record)
    if not isinstance(record, dict):
        return None
    if record.get("content_hash") != _definition_content_hash(old_content):
        return None
    updated = dict(record)
    updated["content_hash"] = _definition_content_hash(new_content)
    return updated


def _migrate_event_listeners(bind: sa.Connection) -> None:
    rows = bind.execute(sa.select(_event_listeners_table)).mappings().all()
    for row in rows:
        old_action_type = _scalar_action_type(row["action_type"])
        old_config = _decode_json(row["action_config"])
        normalized = _normalize_action_fields(old_action_type, old_config)
        if normalized is None:
            continue
        new_action_type, cleaned_config = normalized

        match_conditions = _decode_json(row["match_conditions"])
        source_id = _scalar_action_type(row["source_id"])
        old_content: dict[str, object] = {
            "name": row["name"],
            "description": row["description"],
            "source_id": source_id,
            "match_conditions": match_conditions,
            "action_type": old_action_type,
            "action_config": old_config,
            "condition_script": row["condition_script"],
        }
        new_content: dict[str, object] = {
            **old_content,
            "action_type": new_action_type,
            "action_config": cleaned_config,
        }
        update_values: dict[str, object] = {
            "action_type": new_action_type,
            "action_config": cleaned_config,
        }
        updated_record = _recompute_definition_record(
            row["definition_record"],
            old_content=old_content,
            new_content=new_content,
        )
        if updated_record is not None:
            # ast-grep-ignore: no-unstamped-executable-definition-write - data migration recomputes content_hash only when pre-migration record already matched pre-migration content
            update_values["definition_record"] = updated_record

        bind.execute(
            sa
            .update(_event_listeners_table)
            .where(_event_listeners_table.c.id == row["id"])
            .values(**update_values)
        )


def _build_repaired_task(
    *,
    automation_id: int,
    name: str,
    conversation_id: str,
    interface_type: str,
    processing_profile_id: str | None,
    created_by_user_id: str | None,
    action_type: str,
    action_config: dict[str, object],
    existing_payload: object,
) -> tuple[str, dict[str, object]]:
    payload_dict = existing_payload if isinstance(existing_payload, dict) else {}
    if action_type == "script":
        script_payload: dict[str, object] = {
            "conversation_id": conversation_id,
            "interface_type": interface_type,
            "automation_id": str(automation_id),
            "automation_type": "schedule",
            "task_name": action_config.get("task_name", name),
            "config": dict(action_config),
        }
        if processing_profile_id is not None:
            script_payload["processing_profile_id"] = processing_profile_id
        if created_by_user_id is not None:
            script_payload["created_by_user_id"] = created_by_user_id
        script_name = action_config.get("script_name")
        if script_name:
            script_payload["script_name"] = script_name
            params = action_config.get("parameters")
            if params:
                script_payload["script_parameters"] = params
        else:
            script_payload["script_code"] = action_config.get("script_code", "")
        return "script_execution", script_payload

    wake_payload: dict[str, object] = {
        "conversation_id": conversation_id,
        "interface_type": interface_type,
        "automation_id": str(automation_id),
        "automation_type": "schedule",
        "callback_context": action_config.get("context", ""),
        "scheduling_timestamp": payload_dict.get(
            "scheduling_timestamp", datetime.now(UTC).isoformat()
        ),
        "tool_call_review_trigger_type": "schedule",
        "tool_call_review_trigger_definition": action_config.get("context", ""),
        "tool_call_review_trigger_payload_present": False,
    }
    if created_by_user_id is not None:
        wake_payload["created_by_user_id"] = created_by_user_id
    if processing_profile_id is not None:
        wake_payload["processing_profile_id"] = processing_profile_id
    if action_config.get("conversation") == "new":
        wake_payload["new_conversation"] = True
    if action_config.get("conversation") == "home" and created_by_user_id is not None:
        wake_payload["home_owner_user_id"] = created_by_user_id
    return "llm_callback", wake_payload


def _migrate_schedule_automations(bind: sa.Connection) -> None:
    rows = bind.execute(sa.select(_schedule_automations_table)).mappings().all()
    for row in rows:
        old_action_type = _scalar_action_type(row["action_type"])
        old_config = _decode_json(row["action_config"])
        normalized = _normalize_action_fields(old_action_type, old_config)
        if normalized is None:
            continue
        new_action_type, cleaned_config = normalized

        old_content: dict[str, object] = {
            "name": row["name"],
            "description": row["description"],
            "recurrence_rule": row["recurrence_rule"],
            "action_type": old_action_type,
            "action_config": old_config,
        }
        new_content: dict[str, object] = {
            **old_content,
            "action_type": new_action_type,
            "action_config": cleaned_config,
        }
        update_values: dict[str, object] = {
            "action_type": new_action_type,
            "action_config": cleaned_config,
        }
        updated_record = _recompute_definition_record(
            row["definition_record"],
            old_content=old_content,
            new_content=new_content,
        )
        if updated_record is not None:
            # ast-grep-ignore: no-unstamped-executable-definition-write - data migration recomputes content_hash only when pre-migration record already matched pre-migration content
            update_values["definition_record"] = updated_record

        bind.execute(
            sa
            .update(_schedule_automations_table)
            .where(_schedule_automations_table.c.id == row["id"])
            .values(**update_values)
        )

        prefix = f"sched_auto_{row['id']}_"
        live_tasks = (
            bind
            .execute(
                sa.select(_tasks_table).where(
                    _tasks_table.c.task_id.like(f"{prefix}%"),
                    _tasks_table.c.status.in_(_LIVE_TASK_STATUSES),
                )
            )
            .mappings()
            .all()
        )
        for task_row in live_tasks:
            existing_payload = _decode_json(task_row["payload"])
            task_type, new_payload = _build_repaired_task(
                automation_id=int(row["id"]),
                name=str(row["name"]),
                conversation_id=str(row["conversation_id"]),
                interface_type=str(row["interface_type"]),
                processing_profile_id=row["processing_profile_id"],
                created_by_user_id=row["created_by_user_id"],
                action_type=new_action_type,
                action_config=cleaned_config,
                existing_payload=existing_payload,
            )
            bind.execute(
                sa
                .update(_tasks_table)
                .where(_tasks_table.c.id == task_row["id"])
                .values(task_type=task_type, payload=new_payload)
            )


def upgrade() -> None:
    bind = op.get_bind()
    _migrate_event_listeners(bind)
    _migrate_schedule_automations(bind)


def downgrade() -> None:
    # Data normalization cannot safely reconstruct mismatched legacy rows.
    pass
