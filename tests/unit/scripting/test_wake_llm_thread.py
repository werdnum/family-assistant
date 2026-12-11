"""A script's wake_llm() names the thread a new-conversation wake runs in."""

import pytest

from family_assistant.scripting.monty_engine import MontyEngine


def test_a_new_conversation_wake_records_the_thread_it_names() -> None:
    engine = MontyEngine()
    wake_llm = engine._create_wake_llm_function()

    wake_llm(
        "task changed",
        new_conversation=True,
        thread_key=" tuit:task:t1 ",
        thread_title="Book the plumber",
    )

    assert [request["thread"] for request in engine._wake_llm_contexts] == [
        {"key": "tuit:task:t1", "title": "Book the plumber"}
    ]


@pytest.mark.parametrize("setting", ["thread_id", "thread_key", "thread_title"])
def test_naming_a_thread_needs_a_new_conversation(setting: str) -> None:
    wake_llm = MontyEngine()._create_wake_llm_function()

    with pytest.raises(ValueError, match="new_conversation=True"):
        wake_llm("task changed", **{setting: "x"})


def test_a_thread_setting_must_be_text() -> None:
    wake_llm = MontyEngine()._create_wake_llm_function()

    with pytest.raises(TypeError, match="thread_key"):
        wake_llm("task changed", new_conversation=True, thread_key=7)
