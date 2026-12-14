"""Telegram inline keyboard builders and callback parsers for AskUserQuestion and suggested chips."""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from typing import TYPE_CHECKING

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from family_assistant.storage.database import Database
    from family_assistant.storage.user_questions import (
        UserQuestionItemDict,
        UserQuestionRow,
    )

USER_QUESTION_CALLBACK_PREFIX = "uq:"
SUGGESTED_RESPONSE_CALLBACK_PREFIX = "sr:"
MAX_TELEGRAM_BUTTON_LABEL_CHARS = 64
_MAX_DRAFT_ENTRIES = 256


@dataclass(frozen=True)
class QuestionAnswerCallback:
    """Single-tap answer for a single-question single-select AskUserQuestion."""

    request_id: str
    option_index: int


@dataclass(frozen=True)
class QuestionToggleCallback:
    """Toggle/select an option in a multi-select or multi-question AskUserQuestion."""

    request_id: str
    question_index: int
    option_index: int


@dataclass(frozen=True)
class QuestionSubmitCallback:
    """Submit accumulated selections for a multi-select or multi-question AskUserQuestion."""

    request_id: str


type UserQuestionCallback = (
    QuestionAnswerCallback | QuestionToggleCallback | QuestionSubmitCallback
)


@dataclass(frozen=True)
class SuggestedResponseCallback:
    """Tap on a suggested follow-up reply chip attached to an assistant message."""

    assistant_internal_id: int
    suggestion_index: int


def _truncate_button_label(label: str) -> str:
    cleaned = " ".join(label.split())
    if len(cleaned) <= MAX_TELEGRAM_BUTTON_LABEL_CHARS:
        return cleaned
    return f"{cleaned[: MAX_TELEGRAM_BUTTON_LABEL_CHARS - 1]}…"


def is_single_quick_select(questions: Sequence[UserQuestionItemDict]) -> bool:
    """Return True when a prompt has a single single-select question (1-tap submit)."""
    return len(questions) == 1 and not bool(questions[0].get("multi_select", False))


def build_question_keyboard(
    question_row: UserQuestionRow,
    selections: Mapping[int, Sequence[int]] | None = None,
) -> InlineKeyboardMarkup:
    """Build an inline keyboard for a pending AskUserQuestion row."""
    request_id = question_row["id"]
    questions = question_row["questions_json"]
    rows: list[list[InlineKeyboardButton]] = []

    if is_single_quick_select(questions):
        item = questions[0]
        for opt_idx, opt in enumerate(item["options"]):
            rows.append([
                InlineKeyboardButton(
                    text=_truncate_button_label(opt["label"]),
                    callback_data=f"{USER_QUESTION_CALLBACK_PREFIX}a:{request_id}:{opt_idx}",
                )
            ])
        return InlineKeyboardMarkup(rows)

    multi_question = len(questions) > 1
    selected_map = selections or {}

    for q_idx, item in enumerate(questions):
        selected_indices = set(selected_map.get(q_idx, ()))
        is_multi = bool(item.get("multi_select", False))
        q_prefix = ""
        if multi_question:
            header = (item.get("header") or "").strip()
            q_prefix = f"{q_idx + 1}. {header}: " if header else f"{q_idx + 1}. "
        for opt_idx, opt in enumerate(item["options"]):
            if is_multi:
                marker = "☑️ " if opt_idx in selected_indices else "☐ "
            else:
                marker = "🔘 " if opt_idx in selected_indices else "⚪ "
            rows.append([
                InlineKeyboardButton(
                    text=_truncate_button_label(f"{marker}{q_prefix}{opt['label']}"),
                    callback_data=(
                        f"{USER_QUESTION_CALLBACK_PREFIX}t:{request_id}:{q_idx}:{opt_idx}"
                    ),
                )
            ])

    answered_count = sum(
        1 for q_idx in range(len(questions)) if selected_map.get(q_idx)
    )
    submit_label = (
        "Submit answers ✅"
        if answered_count == len(questions)
        else f"Submit answers ({answered_count}/{len(questions)})"
    )
    rows.append([
        InlineKeyboardButton(
            text=submit_label,
            callback_data=f"{USER_QUESTION_CALLBACK_PREFIX}s:{request_id}",
        )
    ])
    return InlineKeyboardMarkup(rows)


def build_suggested_responses_keyboard(
    assistant_internal_id: int,
    suggestions: Sequence[str],
) -> InlineKeyboardMarkup:
    """Build an inline keyboard of one-tap suggested follow-up replies."""
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=_truncate_button_label(label),
                callback_data=(
                    f"{SUGGESTED_RESPONSE_CALLBACK_PREFIX}{assistant_internal_id}:{idx}"
                ),
            )
        ]
        for idx, label in enumerate(suggestions)
        if label.strip()
    ]
    return InlineKeyboardMarkup(rows)


def parse_user_question_callback(callback_data: str) -> UserQuestionCallback | None:
    """Parse ``uq:...`` callback data, returning None if malformed."""
    if not callback_data.startswith(USER_QUESTION_CALLBACK_PREFIX):
        return None
    parts = callback_data.split(":")
    if len(parts) == 4 and parts[1] == "a":
        _, _, request_id, raw_opt = parts
        if not request_id:
            return None
        try:
            opt_idx = int(raw_opt)
        except ValueError:
            return None
        if opt_idx < 0:
            return None
        return QuestionAnswerCallback(request_id=request_id, option_index=opt_idx)
    if len(parts) == 5 and parts[1] == "t":
        _, _, request_id, raw_q, raw_opt = parts
        if not request_id:
            return None
        try:
            q_idx = int(raw_q)
            opt_idx = int(raw_opt)
        except ValueError:
            return None
        if q_idx < 0 or opt_idx < 0:
            return None
        return QuestionToggleCallback(
            request_id=request_id,
            question_index=q_idx,
            option_index=opt_idx,
        )
    if len(parts) == 3 and parts[1] == "s":
        _, _, request_id = parts
        if not request_id:
            return None
        return QuestionSubmitCallback(request_id=request_id)
    return None


def parse_suggested_response_callback(
    callback_data: str,
) -> SuggestedResponseCallback | None:
    """Parse ``sr:<assistant_internal_id>:<suggestion_index>`` callback data."""
    if not callback_data.startswith(SUGGESTED_RESPONSE_CALLBACK_PREFIX):
        return None
    parts = callback_data.split(":")
    if len(parts) != 3:
        return None
    _, raw_msg_id, raw_idx = parts
    try:
        msg_id = int(raw_msg_id)
        idx = int(raw_idx)
    except ValueError:
        return None
    if msg_id <= 0 or idx < 0:
        return None
    return SuggestedResponseCallback(
        assistant_internal_id=msg_id,
        suggestion_index=idx,
    )


class TelegramQuestionDraftStore:
    """Bounded in-memory store for multi-select / multi-question inline button drafts."""

    def __init__(self, max_entries: int = _MAX_DRAFT_ENTRIES) -> None:
        self._max_entries = max_entries
        self._drafts: OrderedDict[tuple[int, str], dict[int, list[int]]] = OrderedDict()

    def get(self, chat_id: int, request_id: str) -> dict[int, list[int]]:
        key = (chat_id, request_id)
        existing = self._drafts.get(key)
        if existing is None:
            return {}
        self._drafts.move_to_end(key)
        return {q_idx: list(indices) for q_idx, indices in existing.items()}

    def toggle(
        self,
        chat_id: int,
        question_row: UserQuestionRow,
        question_index: int,
        option_index: int,
    ) -> dict[int, list[int]] | None:
        """Apply a toggle/select tap and return the updated selection map (or None if out of range)."""
        questions = question_row["questions_json"]
        if question_index < 0 or question_index >= len(questions):
            return None
        item = questions[question_index]
        if option_index < 0 or option_index >= len(item["options"]):
            return None

        key = (chat_id, question_row["id"])
        draft = self._drafts.get(key)
        if draft is None:
            draft = {}
            self._drafts[key] = draft
        else:
            self._drafts.move_to_end(key)

        if bool(item.get("multi_select", False)):
            current = list(draft.get(question_index, []))
            if option_index in current:
                current.remove(option_index)
            else:
                current.append(option_index)
                current.sort()
            if current:
                draft[question_index] = current
            else:
                draft.pop(question_index, None)
        else:
            draft[question_index] = [option_index]

        while len(self._drafts) > self._max_entries:
            self._drafts.popitem(last=False)

        return {q_idx: list(indices) for q_idx, indices in draft.items()}

    def pop(self, chat_id: int, request_id: str) -> dict[int, list[int]]:
        removed = self._drafts.pop((chat_id, request_id), None)
        if removed is None:
            return {}
        return {q_idx: list(indices) for q_idx, indices in removed.items()}

    @staticmethod
    def build_answers_payload(
        question_row: UserQuestionRow,
        selections: Mapping[int, Sequence[int]],
    ) -> dict[str, list[str]]:
        """Convert index-based draft selections into ``{question_id: [label, ...]}``."""
        answers: dict[str, list[str]] = {}
        for q_idx, item in enumerate(question_row["questions_json"]):
            chosen_indices = selections.get(q_idx, ())
            labels = [
                item["options"][opt_idx]["label"]
                for opt_idx in chosen_indices
                if 0 <= opt_idx < len(item["options"])
            ]
            if labels:
                answers[item["id"]] = labels
        return answers


async def build_reply_markup_for_assistant_message(
    db_context: Database,
    assistant_internal_id: int | None,
) -> InlineKeyboardMarkup | None:
    """Build an inline keyboard if the persisted assistant row carries a pending question or chips."""
    if assistant_internal_id is None:
        return None
    row = await db_context.message_history.get_row_by_internal_id(assistant_internal_id)
    if row is None:
        return None

    raw_question_id = row.get("user_question_id")
    if raw_question_id:
        question_row = await db_context.user_questions.get(str(raw_question_id))
        if question_row is not None and question_row["status"] == "pending":
            return build_question_keyboard(question_row)

    raw_suggestions = row.get("suggested_responses")
    if isinstance(raw_suggestions, list):
        cleaned = [
            s.strip() for s in raw_suggestions if isinstance(s, str) and s.strip()
        ]
        if cleaned:
            return build_suggested_responses_keyboard(assistant_internal_id, cleaned)

    return None
