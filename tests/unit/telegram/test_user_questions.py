"""Unit tests for Telegram AskUserQuestion and suggested-response keyboards."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

import pytest
from telegram import ForceReply

from family_assistant.storage.user_questions import (
    UserQuestionItemDict,
    UserQuestionRow,
)
from family_assistant.telegram.interface import TelegramChatInterface
from family_assistant.telegram.user_questions import (
    MAX_TELEGRAM_BUTTON_LABEL_CHARS,
    QuestionAnswerCallback,
    QuestionSubmitCallback,
    QuestionToggleCallback,
    SuggestedResponseCallback,
    TelegramQuestionDraftStore,
    build_question_keyboard,
    build_suggested_responses_keyboard,
    is_single_quick_select,
    parse_suggested_response_callback,
    parse_user_question_callback,
)


def _make_question_row(
    questions: list[UserQuestionItemDict],
    *,
    request_id: str = "q_0123456789abcdef",
) -> UserQuestionRow:
    now = datetime.now(UTC)
    return UserQuestionRow(
        id=request_id,
        target_user_id="12345",
        status="pending",
        interface_type="telegram",
        conversation_id="123",
        subconversation_id=None,
        turn_id="turn-1",
        tool_call_id="call-1",
        processing_profile_id="default_assistant",
        title="Confirm action",
        questions_json=questions,
        answers_json=None,
        answer_text=None,
        answer_turn_id=None,
        answered_at=None,
        answered_by_user_id=None,
        answered_via_interface=None,
        created_at=now,
        updated_at=now,
    )


def test_single_quick_select_keyboard_and_callback_data_bounds() -> None:
    long_label = "A" * 100
    row = _make_question_row([
        UserQuestionItemDict(
            id="confirm",
            header="Confirm",
            question="Proceed?",
            options=[
                {"label": "Yes, proceed"},
                {"label": long_label},
            ],
            multi_select=False,
            allow_other=True,
        )
    ])
    assert is_single_quick_select(row["questions_json"])

    keyboard = build_question_keyboard(row)
    assert len(keyboard.inline_keyboard) == 2

    btn0 = keyboard.inline_keyboard[0][0]
    btn1 = keyboard.inline_keyboard[1][0]
    assert btn0.text == "Yes, proceed"
    assert isinstance(btn0.callback_data, str)
    assert btn0.callback_data == "uq:a:q_0123456789abcdef:0"
    assert len(btn0.callback_data.encode("utf-8")) <= 64

    assert len(btn1.text) == MAX_TELEGRAM_BUTTON_LABEL_CHARS
    assert btn1.text.endswith("…")
    assert isinstance(btn1.callback_data, str)
    assert btn1.callback_data == "uq:a:q_0123456789abcdef:1"
    assert len(btn1.callback_data.encode("utf-8")) <= 64


def test_multi_select_and_multi_question_keyboard_markers_and_submit_label() -> None:
    row = _make_question_row([
        UserQuestionItemDict(
            id="env",
            header="Env",
            question="Which environment?",
            options=[{"label": "Staging"}, {"label": "Prod"}],
            multi_select=False,
            allow_other=True,
        ),
        UserQuestionItemDict(
            id="checks",
            header="Checks",
            question="Which checks?",
            options=[{"label": "Lint"}, {"label": "Tests"}],
            multi_select=True,
            allow_other=False,
        ),
    ])
    assert not is_single_quick_select(row["questions_json"])

    initial = build_question_keyboard(row)
    labels = [r[0].text for r in initial.inline_keyboard]
    callbacks = [r[0].callback_data for r in initial.inline_keyboard]
    assert labels == [
        "⚪ 1. Env: Staging",
        "⚪ 1. Env: Prod",
        "☐ 2. Checks: Lint",
        "☐ 2. Checks: Tests",
        "Submit answers (0/2)",
    ]
    assert callbacks == [
        "uq:t:q_0123456789abcdef:0:0",
        "uq:t:q_0123456789abcdef:0:1",
        "uq:t:q_0123456789abcdef:1:0",
        "uq:t:q_0123456789abcdef:1:1",
        "uq:s:q_0123456789abcdef",
    ]
    assert all(
        isinstance(cb, str) and len(cb.encode("utf-8")) <= 64 for cb in callbacks
    )

    complete = build_question_keyboard(row, {0: [1], 1: [0, 1]})
    complete_labels = [r[0].text for r in complete.inline_keyboard]
    assert complete_labels == [
        "⚪ 1. Env: Staging",
        "🔘 1. Env: Prod",
        "☑️ 2. Checks: Lint",
        "☑️ 2. Checks: Tests",
        "Submit answers ✅",
    ]


def test_suggested_responses_keyboard_skips_blank_entries() -> None:
    keyboard = build_suggested_responses_keyboard(
        42, ["Yes please", "   ", "Show details"]
    )
    assert len(keyboard.inline_keyboard) == 2
    assert keyboard.inline_keyboard[0][0].text == "Yes please"
    assert keyboard.inline_keyboard[0][0].callback_data == "sr:42:0"
    assert keyboard.inline_keyboard[1][0].text == "Show details"
    assert keyboard.inline_keyboard[1][0].callback_data == "sr:42:2"


def test_callback_parsers_accept_valid_and_reject_malformed() -> None:
    assert parse_user_question_callback("uq:a:q_abc:1") == QuestionAnswerCallback(
        request_id="q_abc", option_index=1
    )
    assert parse_user_question_callback("uq:t:q_abc:0:2") == QuestionToggleCallback(
        request_id="q_abc", question_index=0, option_index=2
    )
    assert parse_user_question_callback("uq:s:q_abc") == QuestionSubmitCallback(
        request_id="q_abc"
    )
    for bad in [
        "",
        "confirm:123:yes",
        "uq:a::0",
        "uq:a:q_abc:-1",
        "uq:a:q_abc:notint",
        "uq:t:q_abc:0",
        "uq:t:q_abc:-1:0",
        "uq:s:",
        "uq:x:q_abc",
    ]:
        assert parse_user_question_callback(bad) is None

    assert parse_suggested_response_callback("sr:99:0") == SuggestedResponseCallback(
        assistant_internal_id=99, suggestion_index=0
    )
    for bad in [
        "",
        "uq:a:1:0",
        "sr:0:0",
        "sr:-5:0",
        "sr:10:-1",
        "sr:abc:0",
        "sr:1:2:3",
    ]:
        assert parse_suggested_response_callback(bad) is None


def test_draft_store_toggle_payload_and_lru_eviction() -> None:
    row = _make_question_row([
        UserQuestionItemDict(
            id="q_single",
            header="One",
            question="Pick one",
            options=[{"label": "A"}, {"label": "B"}],
            multi_select=False,
            allow_other=True,
        ),
        UserQuestionItemDict(
            id="q_multi",
            header="Many",
            question="Pick many",
            options=[{"label": "X"}, {"label": "Y"}],
            multi_select=True,
            allow_other=True,
        ),
    ])
    store = TelegramQuestionDraftStore(max_entries=2)

    # Single-select replaces previous choice.
    assert store.toggle(123, row, 0, 0) == {0: [0]}
    assert store.toggle(123, row, 0, 1) == {0: [1]}

    # Multi-select toggles on and off, sorted.
    assert store.toggle(123, row, 1, 1) == {0: [1], 1: [1]}
    assert store.toggle(123, row, 1, 0) == {0: [1], 1: [0, 1]}
    assert store.toggle(123, row, 1, 1) == {0: [1], 1: [0]}

    # Out-of-range returns None without corrupting state.
    assert store.toggle(123, row, 5, 0) is None
    assert store.toggle(123, row, 0, 9) is None

    payload = store.build_answers_payload(row, store.get(123, row["id"]))
    assert payload == {"q_single": ["B"], "q_multi": ["X"]}

    # LRU eviction keeps newest two entries.
    row2 = _make_question_row(row["questions_json"], request_id="q_second")
    row3 = _make_question_row(row["questions_json"], request_id="q_third")
    store.toggle(123, row2, 0, 0)
    store.toggle(123, row3, 0, 0)
    assert store.get(123, row["id"]) == {}
    assert store.get(123, "q_second") == {0: [0]}
    assert store.pop(123, "q_third") == {0: [0]}
    assert store.get(123, "q_third") == {}


@pytest.mark.asyncio
async def test_telegram_chat_interface_places_inline_keyboard_on_last_chunk() -> None:
    sent_calls: list[dict[str, object]] = []

    class FakeBot:
        async def send_message(self, **kwargs: object) -> SimpleNamespace:
            sent_calls.append(kwargs)
            return SimpleNamespace(message_id=len(sent_calls))

    interface = TelegramChatInterface(
        application=cast("Any", SimpleNamespace(bot=FakeBot()))
    )
    long_text = ("Paragraph one. " * 200) + "\n\n" + ("Paragraph two. " * 200)
    keyboard = build_suggested_responses_keyboard(7, ["Follow up"])

    first_id = await interface.send_message(
        conversation_id="123",
        text=long_text,
        reply_markup=keyboard,
    )
    assert first_id == "1"
    assert len(sent_calls) >= 2
    assert sent_calls[0]["reply_markup"] is None
    assert sent_calls[-1]["reply_markup"] is keyboard

    sent_calls.clear()
    await interface.send_message(conversation_id="123", text=long_text)
    assert isinstance(sent_calls[0]["reply_markup"], ForceReply)
    assert sent_calls[-1]["reply_markup"] is None
