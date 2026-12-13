"""Service and normalization helpers for durable AskUserQuestion requests and suggested responses."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from family_assistant.services.notifier import (
    QUESTION_CATEGORY,
    NotificationMetadata,
)
from family_assistant.storage.user_questions import (
    UserQuestionItemDict,
    UserQuestionOptionDict,
    UserQuestionRow,
)

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence

    from family_assistant.storage.database import Database

MAX_QUESTIONS = 4
MIN_OPTIONS = 2
MAX_OPTIONS = 4
MAX_HEADER_LENGTH = 24
MAX_OPTION_LABEL_LENGTH = 80
MAX_OPTION_DESCRIPTION_LENGTH = 200
MAX_SUGGESTIONS = 4
MAX_SUGGESTION_LENGTH = 80
MAX_NOTIFICATION_OPTIONS = 3


class UserQuestionNotFoundError(LookupError):
    """Raised when a user question does not exist or is not owned by the caller."""


class UserQuestionAlreadyResolvedError(RuntimeError):
    """Raised when answering a question that was already resolved differently."""

    def __init__(self, question: UserQuestionRow) -> None:
        super().__init__(
            f"Question '{question['id']}' is already {question['status']}."
        )
        self.question = question


def normalize_questions(raw_questions: object) -> list[UserQuestionItemDict]:
    """Validate and normalize ``ask_user_question`` questions input."""
    if not isinstance(raw_questions, list) or not raw_questions:
        raise ValueError("questions must be a non-empty list of 1 to 4 questions.")
    if len(raw_questions) > MAX_QUESTIONS:
        raise ValueError(f"At most {MAX_QUESTIONS} questions are allowed per call.")

    normalized: list[UserQuestionItemDict] = []
    used_ids: set[str] = set()

    for idx, raw_item in enumerate(raw_questions, start=1):
        if not isinstance(raw_item, dict):
            raise ValueError(f"Question {idx} must be an object.")

        raw_q_text = raw_item.get("question")
        if not isinstance(raw_q_text, str) or not raw_q_text.strip():
            raise ValueError(f"Question {idx} must have a non-empty 'question' string.")
        q_text = raw_q_text.strip()

        raw_id = raw_item.get("id")
        if isinstance(raw_id, str) and raw_id.strip():
            q_id = raw_id.strip()[:40]
        else:
            q_id = f"q{idx}"
        if q_id in used_ids:
            q_id = f"{q_id}_{idx}"
        used_ids.add(q_id)

        raw_header = raw_item.get("header")
        if isinstance(raw_header, str) and raw_header.strip():
            header = raw_header.strip()[:MAX_HEADER_LENGTH]
        else:
            header = f"Question {idx}"

        raw_options = raw_item.get("options")
        if not isinstance(raw_options, list) or not (
            MIN_OPTIONS <= len(raw_options) <= MAX_OPTIONS
        ):
            raise ValueError(
                f"Question {idx} must provide between {MIN_OPTIONS} and {MAX_OPTIONS} options."
            )

        options: list[UserQuestionOptionDict] = []
        seen_labels: set[str] = set()
        for opt_idx, raw_opt in enumerate(raw_options, start=1):
            if isinstance(raw_opt, str):
                label = raw_opt.strip()[:MAX_OPTION_LABEL_LENGTH]
                description: str | None = None
            elif isinstance(raw_opt, dict):
                raw_label = raw_opt.get("label")
                if not isinstance(raw_label, str) or not raw_label.strip():
                    raise ValueError(
                        f"Question {idx} option {opt_idx} must have a non-empty 'label'."
                    )
                label = raw_label.strip()[:MAX_OPTION_LABEL_LENGTH]
                raw_desc = raw_opt.get("description")
                if isinstance(raw_desc, str) and raw_desc.strip():
                    description = raw_desc.strip()[:MAX_OPTION_DESCRIPTION_LENGTH]
                else:
                    description = None
            else:
                raise ValueError(
                    f"Question {idx} option {opt_idx} must be an object with a 'label'."
                )
            if not label:
                raise ValueError(
                    f"Question {idx} option {opt_idx} must have a non-empty 'label'."
                )
            lowered = label.casefold()
            if lowered in seen_labels:
                raise ValueError(
                    f"Question {idx} has duplicate option label '{label}'."
                )
            seen_labels.add(lowered)
            opt_entry: UserQuestionOptionDict = {"label": label}
            if description is not None:
                opt_entry["description"] = description
            options.append(opt_entry)

        multi_select = bool(raw_item.get("multi_select", False))
        allow_other = bool(raw_item.get("allow_other", True))

        normalized.append(
            UserQuestionItemDict(
                id=q_id,
                header=header,
                question=q_text,
                options=options,
                multi_select=multi_select,
                allow_other=allow_other,
            )
        )

    return normalized


def normalize_suggestions(raw_suggestions: object) -> list[str]:
    """Validate and normalize ``suggest_responses`` suggestions list."""
    if not isinstance(raw_suggestions, list) or not raw_suggestions:
        raise ValueError(
            "suggestions must be a non-empty list of 1 to 4 short reply strings."
        )
    if len(raw_suggestions) > MAX_SUGGESTIONS:
        raise ValueError(f"At most {MAX_SUGGESTIONS} suggestions are allowed.")

    cleaned: list[str] = []
    seen: set[str] = set()
    for idx, item in enumerate(raw_suggestions, start=1):
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"Suggestion {idx} must be a non-empty string.")
        text = " ".join(item.strip().split())[:MAX_SUGGESTION_LENGTH]
        key = text.casefold()
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(text)
    if not cleaned:
        raise ValueError("suggestions must contain at least one non-empty string.")
    return cleaned


def format_questions_plain_text(
    questions: Sequence[UserQuestionItemDict],
    *,
    title: str | None = None,
) -> str:
    """Format questions as clean plain text for fallback rendering and Telegram."""
    lines: list[str] = []
    if title:
        lines.append(title.strip())
    for q_idx, item in enumerate(questions, start=1):
        if lines:
            lines.append("")
        prefix = f"{q_idx}. " if len(questions) > 1 else ""
        lines.append(f"{prefix}{item['question']}")
        for opt_idx, opt in enumerate(item["options"], start=1):
            desc = opt.get("description")
            if desc:
                lines.append(f"  {opt_idx}. {opt['label']} — {desc}")
            else:
                lines.append(f"  {opt_idx}. {opt['label']}")
    return "\n".join(lines)


def format_answers_text(
    questions: Sequence[UserQuestionItemDict],
    answers: Mapping[str, list[str]],
) -> str:
    """Format normalized human answers into a clear user message."""
    if len(questions) == 1:
        q = questions[0]
        values = answers.get(q["id"], [])
        if values:
            return ", ".join(values)

    parts: list[str] = []
    for q in questions:
        values = answers.get(q["id"], [])
        if not values:
            continue
        label = q.get("header") or q["question"]
        parts.append(f"{label}: {', '.join(values)}")
    return "\n".join(parts)


def resolve_answer_payload(
    question_row: UserQuestionRow,
    *,
    answers: Mapping[str, list[str] | str] | None = None,
    free_text: str | None = None,
    option_index: int | None = None,
) -> tuple[dict[str, list[str]], str]:
    """Validate and normalize an answer submission (structured, option_index, or free_text)."""
    questions = question_row["questions_json"]
    if not questions:
        raise ValueError("Question record has no questions.")

    normalized_answers: dict[str, list[str]] = {}

    if option_index is not None:
        if len(questions) != 1:
            raise ValueError("option_index is only valid for single-question requests.")
        q = questions[0]
        options = q["options"]
        if option_index < 0 or option_index >= len(options):
            raise ValueError(
                f"option_index {option_index} is out of range (0..{len(options) - 1})."
            )
        chosen = options[option_index]["label"]
        normalized_answers[q["id"]] = [chosen]
        return normalized_answers, chosen

    if free_text is not None and not answers:
        cleaned = free_text.strip()
        if not cleaned:
            raise ValueError("free_text must not be blank.")
        q = questions[0]
        normalized_answers[q["id"]] = [cleaned]
        return normalized_answers, cleaned

    if not answers:
        raise ValueError("Provide answers, option_index, or free_text.")

    valid_ids = {q["id"]: q for q in questions}
    for q_id, raw_val in answers.items():
        if q_id not in valid_ids:
            raise ValueError(f"Unknown question id '{q_id}'.")
        q_spec = valid_ids[q_id]
        if isinstance(raw_val, str):
            vals = [raw_val.strip()] if raw_val.strip() else []
        else:
            vals = [v.strip() for v in raw_val if isinstance(v, str) and v.strip()]
        if not vals:
            continue
        if not q_spec["multi_select"] and len(vals) > 1:
            raise ValueError(f"Question '{q_id}' does not allow multiple selections.")
        normalized_answers[q_id] = vals

    if not normalized_answers:
        raise ValueError("At least one question must be answered.")

    missing_ids = [q["id"] for q in questions if q["id"] not in normalized_answers]
    if missing_ids:
        raise ValueError(
            f"Every question must be answered (missing: {', '.join(missing_ids)})."
        )

    answer_text = format_answers_text(questions, normalized_answers)
    return normalized_answers, answer_text


def format_question_notification(
    question_row: UserQuestionRow,
) -> tuple[str, str, NotificationMetadata]:
    """Build push notification title, body, and metadata for a pending question."""
    questions = question_row["questions_json"]
    title = question_row["title"] or "Question from Family Assistant"

    question_options: list[str] | None = None
    allow_free_text = True
    if len(questions) == 1:
        q = questions[0]
        allow_free_text = bool(q.get("allow_other", True))
        if not q.get("multi_select", False):
            # Offer up to 3 option buttons directly on the notification (leaving
            # room for the inline Reply action on iOS's 4-action limit).
            question_options = [
                opt["label"] for opt in q["options"][:MAX_NOTIFICATION_OPTIONS]
            ]
        body = q["question"]
        if len(q["options"]) > MAX_NOTIFICATION_OPTIONS or q.get("multi_select", False):
            opt_labels = ", ".join(opt["label"] for opt in q["options"])
            body = f"{q['question']}\nOptions: {opt_labels}"
    else:
        first_q = questions[0]["question"]
        body = f"{first_q} (+{len(questions) - 1} more)"

    if len(body) > 240:
        body = body[:237] + "..."

    metadata = NotificationMetadata(
        category=QUESTION_CATEGORY,
        request_id=question_row["id"],
        conversation_id=question_row["conversation_id"],
        turn_id=question_row["turn_id"],
        path=(
            f"/chat?conversation_id={question_row['conversation_id']}"
            f"&question_id={question_row['id']}"
        ),
        question_options=question_options,
        allow_free_text=allow_free_text,
        question_count=len(questions),
        mutable_content=True,
    )
    return title, body, metadata


def serialize_user_question(row: UserQuestionRow) -> dict[str, object]:
    """Serialize a ``UserQuestionRow`` to the public API / SSE wire shape."""
    return {
        "request_id": row["id"],
        "status": row["status"],
        "conversation_id": row["conversation_id"],
        "turn_id": row["turn_id"],
        "tool_call_id": row["tool_call_id"],
        "processing_profile_id": row["processing_profile_id"],
        "title": row["title"],
        "questions": row["questions_json"],
        "answers": row["answers_json"],
        "answer_text": row["answer_text"],
        "answer_turn_id": row["answer_turn_id"],
        "answered_at": row["answered_at"].isoformat()
        if row["answered_at"] is not None
        else None,
        "answered_via_interface": row["answered_via_interface"],
        "created_at": row["created_at"].isoformat(),
        "updated_at": row["updated_at"].isoformat(),
    }


class UserQuestionService:
    """Durable AskUserQuestion coordinator with explicit short transactions."""

    def __init__(self, *, db: Database) -> None:
        self._db = db

    async def create_question(
        self,
        *,
        target_user_id: str,
        interface_type: str,
        conversation_id: str,
        questions: list[UserQuestionItemDict],
        subconversation_id: str | None = None,
        turn_id: str | None = None,
        tool_call_id: str | None = None,
        processing_profile_id: str | None = None,
        title: str | None = None,
    ) -> UserQuestionRow:
        """Create and commit a durable pending user question."""
        request_id = f"q_{uuid.uuid4().hex[:16]}"
        async with self._db.transaction() as tx:
            return await tx.user_questions.create(
                request_id=request_id,
                target_user_id=target_user_id,
                interface_type=interface_type,
                conversation_id=conversation_id,
                questions=questions,
                subconversation_id=subconversation_id,
                turn_id=turn_id,
                tool_call_id=tool_call_id,
                processing_profile_id=processing_profile_id,
                title=title,
            )

    async def get_for_user(
        self,
        request_id: str,
        *,
        user_ids: Collection[str],
    ) -> UserQuestionRow | None:
        """Return a question only if it exists and belongs to one of *user_ids*."""
        row = await self._db.user_questions.get(request_id)
        if row is None or row["target_user_id"] not in user_ids:
            return None
        return row

    async def list_pending_for_users(
        self,
        *,
        user_ids: Collection[str],
        conversation_id: str | None = None,
    ) -> list[UserQuestionRow]:
        """List pending questions for any identity in *user_ids*."""
        return await self._db.user_questions.list_pending_for_users(
            user_ids,
            conversation_id=conversation_id,
        )

    async def answer_question(
        self,
        *,
        request_id: str,
        answering_user_ids: Collection[str],
        answering_user_id: str,
        answered_via_interface: str,
        answers: Mapping[str, list[str] | str] | None = None,
        free_text: str | None = None,
        option_index: int | None = None,
    ) -> tuple[UserQuestionRow, bool]:
        """Record a human answer atomically.

        Returns ``(row, newly_answered)``. ``newly_answered`` is False on an
        idempotent replay of the exact same answer by the same user.
        """
        async with self._db.transaction() as tx:
            existing = await tx.user_questions.get(request_id)
            if existing is None or existing["target_user_id"] not in answering_user_ids:
                raise UserQuestionNotFoundError(
                    f"Question '{request_id}' was not found."
                )

            normalized_answers, answer_text = resolve_answer_payload(
                existing,
                answers=answers,
                free_text=free_text,
                option_index=option_index,
            )

            if existing["status"] == "answered":
                if (
                    existing["answer_text"] == answer_text
                    and existing["answers_json"] == normalized_answers
                ):
                    return existing, False
                raise UserQuestionAlreadyResolvedError(existing)

            if existing["status"] != "pending":
                raise UserQuestionAlreadyResolvedError(existing)

            updated = await tx.user_questions.mark_answered(
                request_id=request_id,
                answers=normalized_answers,
                answer_text=answer_text,
                answered_by_user_id=answering_user_id,
                answered_via_interface=answered_via_interface,
            )
            if updated is None:
                # Lost a concurrent race to another answer/supersede.
                latest = await tx.user_questions.get(request_id)
                if latest is None:
                    raise UserQuestionNotFoundError(
                        f"Question '{request_id}' was not found."
                    )
                if (
                    latest["status"] == "answered"
                    and latest["answer_text"] == answer_text
                    and latest["answers_json"] == normalized_answers
                ):
                    return latest, False
                raise UserQuestionAlreadyResolvedError(latest)
            return updated, True

    async def attach_answer_turn(
        self,
        *,
        request_id: str,
        answer_turn_id: str,
    ) -> UserQuestionRow | None:
        """Record the continuation turn id on an answered question."""
        async with self._db.transaction() as tx:
            return await tx.user_questions.set_answer_turn_id(
                request_id=request_id,
                answer_turn_id=answer_turn_id,
            )

    async def supersede_pending_for_conversation(
        self,
        *,
        conversation_id: str,
        answered_by_user_id: str,
        answer_text: str,
        answered_via_interface: str = "chat",
        answer_turn_id: str | None = None,
        subconversation_id: str | None = None,
    ) -> list[UserQuestionRow]:
        """Supersede any pending questions in *conversation_id* when the user replies directly."""
        async with self._db.transaction() as tx:
            return await tx.user_questions.supersede_pending_for_conversation(
                conversation_id=conversation_id,
                answered_by_user_id=answered_by_user_id,
                answer_text=answer_text,
                answered_via_interface=answered_via_interface,
                answer_turn_id=answer_turn_id,
                subconversation_id=subconversation_id,
            )
