"""Data migration: normalize automations whose action_type was nested in action_config."""

from datetime import UTC, datetime
from pathlib import Path

from alembic.config import Config
from sqlalchemy import create_engine, select

from alembic import command
from family_assistant.security.definition_records import (
    automation_definition_content,
    definition_content_hash,
    definition_record_from_row,
    listener_definition_content,
    stamp_definition,
)
from family_assistant.security.taint import TurnTaintState
from family_assistant.storage.events import event_listeners_table
from family_assistant.storage.schedule_automations import schedule_automations_table
from family_assistant.storage.tasks import tasks_table

_ALEMBIC_INI = Path(__file__).resolve().parents[3] / "alembic.ini"
_PRIOR_HEAD = "add_user_questions_and_chips"
_NEW_HEAD = "normalize_nested_action_type"
_CREATED_AT = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)


def test_normalizes_nested_action_type_and_preserves_valid_records(
    tmp_path: Path,
) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'normalize_action_type.db'}")
    try:
        config = Config(str(_ALEMBIC_INI))
        # ast-grep-ignore: no-raw-transaction-management - test fixture setup outside app transactions
        with engine.begin() as conn:
            config.attributes["connection"] = conn
            command.upgrade(config, _PRIOR_HEAD)

        valid_broken_record = stamp_definition(
            content=listener_definition_content(
                name="broken-valid-hash",
                description=None,
                source_id="home_assistant",
                match_conditions={"entity_id": "light.kitchen"},
                action_type="wake_llm",
                action_config={  # type: ignore[arg-type]
                    "action_type": "script",
                    "script_code": "x = 1\n",
                },
                condition_script=None,
            ),
            taint_state=TurnTaintState.empty(),
            human_direct=True,
        ).to_dict()

        tampered_record = stamp_definition(
            content=listener_definition_content(
                name="broken-tampered",
                description=None,
                source_id="home_assistant",
                match_conditions={"entity_id": "light.hall"},
                action_type="wake_llm",
                action_config={"context": "different"},
                condition_script=None,
            ),
            taint_state=TurnTaintState.empty(),
            human_direct=True,
        ).to_dict()

        definition_record = stamp_definition(
            content=automation_definition_content(
                name="broken-schedule",
                description=None,
                recurrence_rule="FREQ=DAILY;BYHOUR=7;BYMINUTE=0",
                action_type="wake_llm",
                action_config={  # type: ignore[arg-type]
                    "action_type": "script",
                    "script_code": "y = 2\n",
                },
            ),
            taint_state=TurnTaintState.empty(),
            human_direct=True,
        ).to_dict()

        # ast-grep-ignore: no-raw-transaction-management - test fixture setup outside app transactions
        with engine.begin() as conn:
            conn.execute(
                event_listeners_table.insert(),
                [
                    {
                        "name": "broken-valid-hash",
                        "source_id": "home_assistant",
                        "match_conditions": {"entity_id": "light.kitchen"},
                        "action_type": "wake_llm",
                        "action_config": {
                            "action_type": "script",
                            "script_code": "x = 1\n",
                        },
                        "conversation_id": "conv-1",
                        "created_at": _CREATED_AT,
                        "definition_record": valid_broken_record,
                    },
                    {
                        "name": "broken-tampered",
                        "source_id": "home_assistant",
                        "match_conditions": {"entity_id": "light.hall"},
                        "action_type": "wake_llm",
                        "action_config": {
                            "action_type": "script",
                            "script_code": "evil()\n",
                        },
                        "conversation_id": "conv-2",
                        "created_at": _CREATED_AT,
                        "definition_record": tampered_record,
                    },
                    {
                        "name": "clean-wake-llm",
                        "source_id": "home_assistant",
                        "match_conditions": {},
                        "action_type": "wake_llm",
                        "action_config": {"context": "Normal wake"},
                        "conversation_id": "conv-3",
                        "created_at": _CREATED_AT,
                        "definition_record": None,
                    },
                ],
            )
            sched_id = conn.execute(
                schedule_automations_table
                .insert()
                .values(
                    name="broken-schedule",
                    recurrence_rule="FREQ=DAILY;BYHOUR=7;BYMINUTE=0",
                    recurrence_anchor=_CREATED_AT,
                    next_scheduled_at=_CREATED_AT,
                    action_type="wake_llm",
                    action_config={
                        "action_type": "script",
                        "script_code": "y = 2\n",
                    },
                    conversation_id="conv-sched",
                    interface_type="web",
                    processing_profile_id="default_assistant",
                    created_by_user_id="user-1",
                    created_at=_CREATED_AT,
                    execution_count=0,
                    definition_record=definition_record,
                )
                .returning(schedule_automations_table.c.id)
            ).scalar_one()
            conn.execute(
                tasks_table.insert(),
                [
                    {
                        "task_id": f"sched_auto_{sched_id}_abcd1234",
                        "task_type": "llm_callback",
                        "payload": {"automation_id": str(sched_id)},
                        "status": "pending",
                        "created_at": _CREATED_AT,
                    }
                ],
            )

        # ast-grep-ignore: no-raw-transaction-management - test fixture setup outside app transactions
        with engine.begin() as conn:
            config.attributes["connection"] = conn
            command.upgrade(config, _NEW_HEAD)

        # ast-grep-ignore: no-raw-transaction-management - test assertion read
        with engine.begin() as conn:
            listeners = {
                row["name"]: dict(row)
                for row in conn.execute(select(event_listeners_table)).mappings().all()
            }
            valid = listeners["broken-valid-hash"]
            assert valid["action_type"].value == "script"
            assert valid["action_config"] == {"script_code": "x = 1\n"}
            valid_record = definition_record_from_row(valid["definition_record"])
            assert valid_record is not None
            assert valid_record.matches(
                listener_definition_content(
                    name="broken-valid-hash",
                    description=None,
                    source_id="home_assistant",
                    match_conditions={"entity_id": "light.kitchen"},
                    action_type="script",
                    action_config={"script_code": "x = 1\n"},
                    condition_script=None,
                )
            )

            # Tampered record's content_hash must remain mismatched (not laundered)
            tampered = listeners["broken-tampered"]
            assert tampered["action_type"].value == "script"
            assert tampered["action_config"] == {"script_code": "evil()\n"}
            tampered_parsed = definition_record_from_row(tampered["definition_record"])
            assert tampered_parsed is not None
            assert tampered_parsed.content_hash != definition_content_hash(
                listener_definition_content(
                    name="broken-tampered",
                    description=None,
                    source_id="home_assistant",
                    match_conditions={"entity_id": "light.hall"},
                    action_type="script",
                    action_config={"script_code": "evil()\n"},
                    condition_script=None,
                )
            )

            clean = listeners["clean-wake-llm"]
            assert clean["action_type"].value == "wake_llm"
            assert clean["action_config"] == {"context": "Normal wake"}

            sched = conn.execute(select(schedule_automations_table)).mappings().one()
            assert sched["action_type"].value == "script"
            assert sched["action_config"] == {"script_code": "y = 2\n"}
            sched_parsed = definition_record_from_row(sched["definition_record"])
            assert sched_parsed is not None
            assert sched_parsed.matches(
                automation_definition_content(
                    name="broken-schedule",
                    description=None,
                    recurrence_rule="FREQ=DAILY;BYHOUR=7;BYMINUTE=0",
                    action_type="script",
                    action_config={"script_code": "y = 2\n"},
                )
            )

            task = conn.execute(select(tasks_table)).mappings().one()
            assert task["task_type"] == "script_execution"
            assert task["payload"]["script_code"] == "y = 2\n"
    finally:
        engine.dispose()
