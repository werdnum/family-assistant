"""Script execution log lines name the listener or automation that fired the script."""

import pytest

from family_assistant.task_worker import ScriptExecutionPayload, script_source_label


@pytest.mark.parametrize(
    ("payload", "label"),
    [
        ({"listener_id": "42", "script_code": "1"}, "listener 42"),
        (
            {"automation_type": "schedule", "automation_id": 153, "script_code": "1"},
            "schedule automation 153",
        ),
        ({"automation_id": "7", "script_code": "1"}, "unknown automation 7"),
        ({"script_code": "1"}, "an unattributed script run"),
    ],
)
def testscript_source_label(payload: ScriptExecutionPayload, label: str) -> None:
    assert script_source_label(payload) == label
