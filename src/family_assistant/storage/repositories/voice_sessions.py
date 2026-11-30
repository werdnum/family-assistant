"""Repository for native voice call setup and outcome records."""

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import cast

from sqlalchemy import delete, select, update

from family_assistant.storage.repositories.base import BaseRepository
from family_assistant.storage.voice_sessions import voice_sessions_table


@dataclass(frozen=True, slots=True)
class InterruptedVoiceTurn:
    """An assistant line the user talked over, as far as it had been spoken."""

    partial_text: str
    timestamp: datetime | None


@dataclass(frozen=True, slots=True)
class VoiceSessionOutcome:
    """What the client observed about how a call went, sent with its transcript."""

    gemini_session_id: str | None
    reported_model_version: str | None
    end_reason: str | None
    go_away_time_left: str | None
    interrupted_turns: Sequence[InterruptedVoiceTurn]
    ended_at: datetime


@dataclass(frozen=True, slots=True)
class VoiceSessionRecord:
    """One issued voice token and what the call that used it reported."""

    id: str
    user_id: str
    profile_id: str
    model: str
    live_config: dict[str, object]
    tool_names: list[str]
    session_time_line: str | None
    timezone: str
    system_instruction_sha256: str
    system_instruction: str | None
    created_at: datetime
    conversation_id: str | None
    gemini_session_id: str | None
    reported_model_version: str | None
    end_reason: str | None
    go_away_time_left: str | None
    interrupted_turns: list[dict[str, object]] | None
    ended_at: datetime | None


def system_instruction_sha256(system_instruction: str) -> str:
    return hashlib.sha256(system_instruction.encode("utf-8")).hexdigest()


class VoiceSessionsRepository(BaseRepository):
    """Setup records for native voice calls, keyed by the id the client echoes."""

    async def create(
        self,
        *,
        session_id: str,
        user_id: str,
        profile_id: str,
        model: str,
        live_config: dict[str, object],
        tool_names: Sequence[str],
        session_time_line: str | None,
        timezone: str,
        system_instruction: str,
        created_at: datetime,
    ) -> None:
        await self._execute_with_logging(
            "create_voice_session",
            voice_sessions_table.insert().values(
                id=session_id,
                user_id=user_id,
                profile_id=profile_id,
                model=model,
                live_config=live_config,
                tool_names=list(tool_names),
                session_time_line=session_time_line,
                timezone=timezone,
                system_instruction_sha256=system_instruction_sha256(system_instruction),
                system_instruction=system_instruction,
                created_at=created_at,
            ),
        )

    async def get(self, session_id: str) -> VoiceSessionRecord | None:
        row = await self._db.fetch_one(
            select(voice_sessions_table).where(voice_sessions_table.c.id == session_id)
        )
        if row is None:
            return None
        return VoiceSessionRecord(**cast("dict", dict(row)))

    async def link_conversation(
        self, *, session_id: str, user_id: str, conversation_id: str
    ) -> None:
        """Attach the conversation a call's tool calls and transcript use.

        Scoped to the caller's own sessions, and only the first conversation
        sticks: the client uses one conversation per call, so a second one is
        a client bug the record should show rather than follow.
        """
        await self._execute_with_logging(
            "link_voice_session_conversation",
            update(voice_sessions_table)
            .where(
                voice_sessions_table.c.id == session_id,
                voice_sessions_table.c.user_id == user_id,
                voice_sessions_table.c.conversation_id.is_(None),
            )
            .values(conversation_id=conversation_id),
        )

    async def record_outcome(
        self, *, session_id: str, user_id: str, outcome: VoiceSessionOutcome
    ) -> None:
        await self._execute_with_logging(
            "record_voice_session_outcome",
            update(voice_sessions_table)
            .where(
                voice_sessions_table.c.id == session_id,
                voice_sessions_table.c.user_id == user_id,
            )
            .values(
                gemini_session_id=outcome.gemini_session_id,
                reported_model_version=outcome.reported_model_version,
                end_reason=outcome.end_reason,
                go_away_time_left=outcome.go_away_time_left,
                interrupted_turns=[
                    {
                        "partial_text": turn.partial_text,
                        "timestamp": turn.timestamp.isoformat()
                        if turn.timestamp is not None
                        else None,
                    }
                    for turn in outcome.interrupted_turns
                ],
                ended_at=outcome.ended_at,
            ),
        )

    async def expire_old(
        self, *, instruction_cutoff: datetime, record_cutoff: datetime
    ) -> tuple[int, int]:
        """Drop instruction text before one cutoff and whole records before another.

        The instruction holds the household context the call was given, so it
        is kept only long enough to investigate a recent call; the hash and the
        settings stay for longer. Returns (instructions cleared, records deleted).
        """
        cleared = await self._execute_with_logging(
            "clear_old_voice_session_instructions",
            update(voice_sessions_table)
            .where(
                voice_sessions_table.c.created_at < instruction_cutoff,
                voice_sessions_table.c.system_instruction.is_not(None),
            )
            .values(system_instruction=None),
        )
        deleted = await self._execute_with_logging(
            "delete_old_voice_sessions",
            delete(voice_sessions_table).where(
                voice_sessions_table.c.created_at < record_cutoff
            ),
        )
        return (
            cleared.rowcount,  # type: ignore[attr-defined]  # CursorResult always has rowcount
            deleted.rowcount,  # type: ignore[attr-defined]  # CursorResult always has rowcount
        )
