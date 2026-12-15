"""Repository for durable AskUserQuestion requests and human answers."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast

from sqlalchemy import and_, insert, or_, select, update

from family_assistant.storage.datetime_utils import normalize_datetime
from family_assistant.storage.repositories.base import BaseRepository
from family_assistant.storage.user_questions import (
    UserQuestionItemDict,
    UserQuestionOptionDict,
    UserQuestionRow,
    UserQuestionStatus,
    user_questions_table,
)

if TYPE_CHECKING:
    from collections.abc import Collection

__all__ = [
    "UserQuestionItemDict",
    "UserQuestionOptionDict",
    "UserQuestionRow",
    "UserQuestionStatus",
    "UserQuestionsRepository",
]


class UserQuestionsRepository(BaseRepository):
    """Repository for durable user question persistence."""

    async def create(
        self,
        *,
        request_id: str,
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
        """Create a new pending user question request."""
        now = datetime.now(UTC)
        stmt = (
            insert(user_questions_table)
            .values(
                id=request_id,
                target_user_id=target_user_id,
                status="pending",
                interface_type=interface_type,
                conversation_id=conversation_id,
                subconversation_id=subconversation_id,
                turn_id=turn_id,
                tool_call_id=tool_call_id,
                processing_profile_id=processing_profile_id,
                title=title,
                questions_json=questions,
                created_at=now,
                updated_at=now,
            )
            .returning(user_questions_table)
        )
        result = await self._execute_with_logging("create_user_question", stmt)
        return self._row_to_typed(dict(result.one()))

    async def get(self, request_id: str) -> UserQuestionRow | None:
        """Fetch a user question by id."""
        stmt = select(user_questions_table).where(
            user_questions_table.c.id == request_id
        )
        row = await self._db.fetch_one(stmt)
        return self._row_to_typed(row) if row is not None else None

    async def list_pending_for_user(
        self,
        user_id: str,
        *,
        conversation_id: str | None = None,
    ) -> list[UserQuestionRow]:
        """List pending user questions owned by *user_id*."""
        conditions = [
            user_questions_table.c.target_user_id == user_id,
            user_questions_table.c.status == "pending",
        ]
        if conversation_id is not None:
            conditions.append(user_questions_table.c.conversation_id == conversation_id)
        stmt = (
            select(user_questions_table)
            .where(and_(*conditions))
            .order_by(user_questions_table.c.created_at.asc())
        )
        rows = await self._db.fetch_all(stmt)
        return [self._row_to_typed(row) for row in rows]

    async def list_pending_for_users(
        self,
        user_ids: Collection[str],
        *,
        conversation_id: str | None = None,
    ) -> list[UserQuestionRow]:
        """List pending user questions for any identity in *user_ids*."""
        if not user_ids:
            return []
        conditions = [
            user_questions_table.c.target_user_id.in_(list(user_ids)),
            user_questions_table.c.status == "pending",
        ]
        if conversation_id is not None:
            conditions.append(user_questions_table.c.conversation_id == conversation_id)
        stmt = (
            select(user_questions_table)
            .where(and_(*conditions))
            .order_by(user_questions_table.c.created_at.asc())
        )
        rows = await self._db.fetch_all(stmt)
        return [self._row_to_typed(row) for row in rows]

    async def list_for_conversation(
        self,
        conversation_id: str,
        *,
        subconversation_id: str | None = None,
        statuses: Collection[UserQuestionStatus] | None = None,
    ) -> list[UserQuestionRow]:
        """List user questions in a conversation, oldest first."""
        conditions = [user_questions_table.c.conversation_id == conversation_id]
        if subconversation_id is None:
            conditions.append(user_questions_table.c.subconversation_id.is_(None))
        else:
            conditions.append(
                user_questions_table.c.subconversation_id == subconversation_id
            )
        if statuses:
            conditions.append(user_questions_table.c.status.in_(list(statuses)))
        stmt = (
            select(user_questions_table)
            .where(and_(*conditions))
            .order_by(user_questions_table.c.created_at.asc())
        )
        rows = await self._db.fetch_all(stmt)
        return [self._row_to_typed(row) for row in rows]

    async def list_answered_for_conversation(
        self,
        conversation_id: str,
        *,
        subconversation_id: str | None = None,
        include_root_conversation: bool = False,
        limit: int = 20,
    ) -> list[UserQuestionRow]:
        """List human-answered (or directly replied) questions in a conversation, oldest first."""
        conditions = [
            user_questions_table.c.conversation_id == conversation_id,
            user_questions_table.c.status.in_(["answered", "superseded"]),
            user_questions_table.c.answered_at.is_not(None),
        ]
        if subconversation_id is None:
            conditions.append(user_questions_table.c.subconversation_id.is_(None))
        elif include_root_conversation:
            conditions.append(
                or_(
                    user_questions_table.c.subconversation_id == subconversation_id,
                    user_questions_table.c.subconversation_id.is_(None),
                )
            )
        else:
            conditions.append(
                user_questions_table.c.subconversation_id == subconversation_id
            )
        stmt = (
            select(user_questions_table)
            .where(and_(*conditions))
            .order_by(user_questions_table.c.answered_at.desc())
            .limit(limit)
        )
        rows = await self._db.fetch_all(stmt)
        return [self._row_to_typed(row) for row in reversed(rows)]

    async def mark_answered(
        self,
        *,
        request_id: str,
        answers: dict[str, list[str]],
        answer_text: str,
        answered_by_user_id: str,
        answered_via_interface: str,
        answer_turn_id: str | None = None,
    ) -> UserQuestionRow | None:
        """Atomically transition a pending question to answered."""
        now = datetime.now(UTC)
        stmt = (
            update(user_questions_table)
            .where(
                user_questions_table.c.id == request_id,
                user_questions_table.c.status == "pending",
            )
            .values(
                status="answered",
                answers_json=answers,
                answer_text=answer_text,
                answer_turn_id=answer_turn_id,
                answered_at=now,
                answered_by_user_id=answered_by_user_id,
                answered_via_interface=answered_via_interface,
                updated_at=now,
            )
            .returning(user_questions_table)
        )
        result = await self._execute_with_logging("answer_user_question", stmt)
        row = result.one_or_none()
        return self._row_to_typed(dict(row)) if row is not None else None

    async def set_answer_turn_id(
        self,
        *,
        request_id: str,
        answer_turn_id: str,
    ) -> UserQuestionRow | None:
        """Attach the continuation turn id to an answered question."""
        now = datetime.now(UTC)
        stmt = (
            update(user_questions_table)
            .where(user_questions_table.c.id == request_id)
            .values(answer_turn_id=answer_turn_id, updated_at=now)
            .returning(user_questions_table)
        )
        result = await self._execute_with_logging(
            "set_user_question_answer_turn_id", stmt
        )
        row = result.one_or_none()
        return self._row_to_typed(dict(row)) if row is not None else None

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
        """Mark all pending questions in a conversation as superseded by a direct user message."""
        now = datetime.now(UTC)
        conditions = [
            user_questions_table.c.conversation_id == conversation_id,
            user_questions_table.c.status == "pending",
        ]
        if subconversation_id is None:
            conditions.append(user_questions_table.c.subconversation_id.is_(None))
        else:
            conditions.append(
                user_questions_table.c.subconversation_id == subconversation_id
            )
        # Skip the UPDATE (and the sync_cursor_counter row lock it takes) when
        # no pending question exists for this conversation.
        existing = await self._db.fetch_one(
            select(user_questions_table.c.id).where(and_(*conditions)).limit(1)
        )
        if existing is None:
            return []
        stmt = (
            update(user_questions_table)
            .where(and_(*conditions))
            .values(
                status="superseded",
                answer_text=answer_text,
                answer_turn_id=answer_turn_id,
                answered_at=now,
                answered_by_user_id=answered_by_user_id,
                answered_via_interface=answered_via_interface,
                updated_at=now,
            )
            .returning(user_questions_table)
        )
        result = await self._execute_with_logging(
            "supersede_pending_user_questions", stmt
        )
        return [self._row_to_typed(dict(row)) for row in result.all()]

    async def list_by_ids(self, request_ids: Collection[str]) -> list[UserQuestionRow]:
        """Fetch user questions matching any id in *request_ids*."""
        if not request_ids:
            return []
        stmt = select(user_questions_table).where(
            user_questions_table.c.id.in_(list(request_ids))
        )
        rows = await self._db.fetch_all(stmt)
        return [self._row_to_typed(row) for row in rows]

    @staticmethod
    def _row_to_typed(row: dict[str, object]) -> UserQuestionRow:
        questions_raw = row["questions_json"]
        if isinstance(questions_raw, str):
            questions_parsed = json.loads(questions_raw)
        else:
            questions_parsed = questions_raw
        answers_raw = row["answers_json"]
        if isinstance(answers_raw, str):
            answers_parsed = json.loads(answers_raw)
        else:
            answers_parsed = answers_raw

        answered_at_raw = row["answered_at"]
        created_at_raw = row["created_at"]
        updated_at_raw = row["updated_at"]
        if not isinstance(created_at_raw, datetime) or not isinstance(
            updated_at_raw, datetime
        ):
            raise TypeError("user_questions timestamps must be datetime instances")

        created_at = normalize_datetime(created_at_raw)
        updated_at = normalize_datetime(updated_at_raw)
        if created_at is None or updated_at is None:
            raise TypeError("user_questions timestamps must not be None")

        return UserQuestionRow(
            id=str(row["id"]),
            target_user_id=str(row["target_user_id"]),
            status=cast("UserQuestionStatus", row["status"]),
            interface_type=str(row["interface_type"]),
            conversation_id=str(row["conversation_id"]),
            subconversation_id=(
                str(row["subconversation_id"])
                if row["subconversation_id"] is not None
                else None
            ),
            turn_id=str(row["turn_id"]) if row["turn_id"] is not None else None,
            tool_call_id=(
                str(row["tool_call_id"]) if row["tool_call_id"] is not None else None
            ),
            processing_profile_id=(
                str(row["processing_profile_id"])
                if row["processing_profile_id"] is not None
                else None
            ),
            title=str(row["title"]) if row["title"] is not None else None,
            questions_json=cast("list[UserQuestionItemDict]", questions_parsed),
            answers_json=cast("dict[str, list[str]] | None", answers_parsed),
            answer_text=(
                str(row["answer_text"]) if row["answer_text"] is not None else None
            ),
            answer_turn_id=(
                str(row["answer_turn_id"])
                if row["answer_turn_id"] is not None
                else None
            ),
            answered_at=(
                normalize_datetime(answered_at_raw)
                if isinstance(answered_at_raw, datetime)
                else None
            ),
            answered_by_user_id=(
                str(row["answered_by_user_id"])
                if row["answered_by_user_id"] is not None
                else None
            ),
            answered_via_interface=(
                str(row["answered_via_interface"])
                if row["answered_via_interface"] is not None
                else None
            ),
            created_at=created_at,
            updated_at=updated_at,
        )
