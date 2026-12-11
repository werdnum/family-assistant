"""Filling a wake's thread routing templates from its triggering event."""

import pytest

from family_assistant.threads.wake_routing import (
    keyed_wake_conversation_id,
    render_wake_template,
    render_wake_thread_target,
)

EVENT = {"data": {"task": {"id": "t1", "title": "Book it", "seq": 7, "blank": " "}}}


@pytest.mark.parametrize(
    ("template", "expected"),
    [
        pytest.param("tuit:task:{data.task.id}", "tuit:task:t1", id="string"),
        pytest.param("#{data.task.seq}", "#7", id="number"),
        pytest.param("fixed-key", "fixed-key", id="no-fields"),
        pytest.param("tuit:task:{data.task.missing}", None, id="missing"),
        pytest.param("{data.task}", None, id="not-scalar"),
        pytest.param("x{data.task.blank}", None, id="blank-value"),
        pytest.param("   ", None, id="empty-template"),
    ],
)
def test_a_template_fills_from_the_event_or_resolves_to_nothing(
    template: str, expected: str | None
) -> None:
    assert render_wake_template(template, EVENT) == expected


def test_a_target_keeps_only_the_settings_that_resolved() -> None:
    target = render_wake_thread_target(
        {
            "thread_id": "{data.task.external_keys.fa_thread_alice}",
            "thread_key": "tuit:task:{data.task.id}",
            "thread_title": "{data.task.title}",
        },
        EVENT,
    )

    assert target == {"key": "tuit:task:t1", "title": "Book it"}


def test_the_same_key_names_different_threads_for_different_owners() -> None:
    assert keyed_wake_conversation_id("alice", "k") != keyed_wake_conversation_id(
        "bob", "k"
    )
