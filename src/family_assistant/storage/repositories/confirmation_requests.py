"""Repository for durable tool confirmation requests."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal, TypedDict, cast

from sqlalchemy import and_, insert, or_, select, update

from family_assistant.storage.confirmation_requests import confirmation_requests_table
from family_assistant.storage.datetime_utils import normalize_datetime
from family_assistant.storage.repositories.base import BaseRepository

if TYPE_CHECKING:
    from collections.abc import Collection

    from family_assistant.security.taint import TaintMetadata
    from family_assistant.tools.types import ToolArguments, ToolArgumentsView

ConfirmationStatus = Literal["pending", "approved", "rejected", "expired"]


class ConfirmationRequestRow(TypedDict):
    """Typed representation of a durable tool confirmation request row."""

    id: str
    target_user_id: str
    status: ConfirmationStatus
    tool_name: str
    tool_args_json: ToolArguments
    tool_call_id: str | None
    source_message_internal_id: int | None
    confirmation_prompt: str
    processing_profile_id: str | None
    origin_interface_type: str | None
    origin_conversation_id: str | None
    origin_subconversation_id: str | None
    expires_at: datetime
    created_at: datetime
    updated_at: datetime
    resolved_at: datetime | None
    resolved_by_user_id: str | None
    resolved_via_interface: str | None
    execution_task_id: str | None
    taint_state_json: TaintMetadata | None
    sink_class: str | None
    static_policy_reason: str | None
    taint_policy_reason: str | None
    decision_only: bool
    resolved_by_system: bool


class ConfirmationRequestsRepository(BaseRepository):
    """Repository for durable confirmation request persistence."""

    async def create(
        self,
        *,
        request_id: str,
        target_user_id: str,
        tool_name: str,
        tool_args: ToolArgumentsView,
        tool_call_id: str | None,
        source_message_internal_id: int | None,
        confirmation_prompt: str,
        expires_at: datetime,
        processing_profile_id: str | None = None,
        origin_interface_type: str | None = None,
        origin_conversation_id: str | None = None,
        origin_subconversation_id: str | None = None,
        taint_state_json: TaintMetadata | None = None,
        sink_class: str | None = None,
        static_policy_reason: str | None = None,
        taint_policy_reason: str | None = None,
        decision_only: bool = False,
    ) -> ConfirmationRequestRow:
        """Create a pending confirmation request."""
        if expires_at.tzinfo is None:
            raise ValueError("expires_at must be timezone-aware")

        now = datetime.now(UTC)
        stmt = (
            insert(confirmation_requests_table)
            .values(
                id=request_id,
                target_user_id=target_user_id,
                status="pending",
                tool_name=tool_name,
                tool_args_json=dict(tool_args),
                tool_call_id=tool_call_id,
                source_message_internal_id=source_message_internal_id,
                confirmation_prompt=confirmation_prompt,
                processing_profile_id=processing_profile_id,
                origin_interface_type=origin_interface_type,
                origin_conversation_id=origin_conversation_id,
                origin_subconversation_id=origin_subconversation_id,
                taint_state_json=taint_state_json,
                sink_class=sink_class,
                static_policy_reason=static_policy_reason,
                taint_policy_reason=taint_policy_reason,
                expires_at=expires_at,
                created_at=now,
                updated_at=now,
                decision_only=decision_only,
            )
            .returning(confirmation_requests_table)
        )
        result = await self._execute_with_logging("create_confirmation_request", stmt)
        return self._row_to_typed(dict(result.one()))

    async def get(self, request_id: str) -> ConfirmationRequestRow | None:
        """Get a confirmation request by id."""
        stmt = select(confirmation_requests_table).where(
            confirmation_requests_table.c.id == request_id
        )
        row = await self._db.fetch_one(stmt)
        return self._row_to_typed(row) if row is not None else None

    async def conversations_with_requests(
        self, conversation_ids: Collection[str]
    ) -> set[str]:
        """Which of ``conversation_ids`` have ever asked for a confirmation."""
        if not conversation_ids:
            return set()
        table = confirmation_requests_table
        rows = await self._db.fetch_all(
            select(table.c.origin_conversation_id)
            .where(table.c.origin_conversation_id.in_(list(conversation_ids)))
            .distinct()
        )
        return {row["origin_conversation_id"] for row in rows}

    async def list_pending_for_user(self, user_id: str) -> list[ConfirmationRequestRow]:
        """List pending confirmation requests for a target user."""
        now = datetime.now(UTC)
        stmt = (
            select(confirmation_requests_table)
            .where(
                confirmation_requests_table.c.target_user_id == user_id,
                confirmation_requests_table.c.status == "pending",
                confirmation_requests_table.c.expires_at > now,
            )
            .order_by(confirmation_requests_table.c.created_at.asc())
        )
        rows = await self._db.fetch_all(stmt)
        return [self._row_to_typed(row) for row in rows]

    async def find_pending_duplicate(
        self,
        *,
        target_user_id: str,
        tool_name: str,
        tool_args: ToolArgumentsView,
        processing_profile_id: str | None,
        origin_interface_type: str | None,
        origin_conversation_id: str | None,
        origin_subconversation_id: str | None,
        now: datetime,
    ) -> ConfirmationRequestRow | None:
        """Return an unexpired pending request for the same invocation, if any.

        Tool arguments are compared after loading because JSON equality is not
        portable across the SQLite and PostgreSQL column types; the expected
        arguments go through the same JSON round trip as the stored ones.
        """
        table = confirmation_requests_table
        stmt = (
            select(table)
            .where(
                table.c.target_user_id == target_user_id,
                table.c.status == "pending",
                table.c.expires_at > now,
                table.c.tool_name == tool_name,
                table.c.decision_only.is_(False),
                table.c.processing_profile_id.is_not_distinct_from(
                    processing_profile_id
                ),
                table.c.origin_interface_type.is_not_distinct_from(
                    origin_interface_type
                ),
                table.c.origin_conversation_id.is_not_distinct_from(
                    origin_conversation_id
                ),
                table.c.origin_subconversation_id.is_not_distinct_from(
                    origin_subconversation_id
                ),
            )
            .order_by(table.c.created_at.asc())
        )
        expected_args = json.loads(json.dumps(dict(tool_args)))
        for row in await self._db.fetch_all(stmt):
            candidate = self._row_to_typed(row)
            if candidate["tool_args_json"] == expected_args:
                return candidate
        return None

    async def approve_pending(
        self,
        *,
        request_id: str,
        resolving_user_id: str,
        resolving_interface: str,
        execution_task_id: str | None,
        now: datetime,
    ) -> ConfirmationRequestRow | None:
        """Move a pending request to approved and store the execution task id."""
        stmt = (
            update(confirmation_requests_table)
            .where(
                confirmation_requests_table.c.id == request_id,
                confirmation_requests_table.c.status == "pending",
                confirmation_requests_table.c.expires_at > now,
            )
            .values(
                status="approved",
                updated_at=now,
                resolved_at=now,
                resolved_by_user_id=resolving_user_id,
                resolved_via_interface=resolving_interface,
                execution_task_id=execution_task_id,
            )
            .returning(confirmation_requests_table)
        )
        result = await self._execute_with_logging("approve_confirmation_request", stmt)
        row = result.one_or_none()
        return self._row_to_typed(dict(row)) if row is not None else None

    async def reject_pending(
        self,
        *,
        request_id: str,
        resolving_user_id: str,
        resolving_interface: str,
        now: datetime,
        by_system: bool = False,
    ) -> ConfirmationRequestRow | None:
        """Move a pending request to rejected.

        ``by_system`` marks a rejection nobody decided -- cleanup when a turn
        is stopped or the prompt could not be delivered.
        """
        stmt = (
            update(confirmation_requests_table)
            .where(
                confirmation_requests_table.c.id == request_id,
                confirmation_requests_table.c.status == "pending",
                confirmation_requests_table.c.expires_at > now,
            )
            .values(
                status="rejected",
                updated_at=now,
                resolved_at=now,
                resolved_by_user_id=resolving_user_id,
                resolved_via_interface=resolving_interface,
                resolved_by_system=by_system,
            )
            .returning(confirmation_requests_table)
        )
        result = await self._execute_with_logging("reject_confirmation_request", stmt)
        row = result.one_or_none()
        return self._row_to_typed(dict(row)) if row is not None else None

    async def list_human_decisions_for_tool_calls(
        self,
        *,
        tool_call_ids: Collection[str],
        interface_type: str,
        conversation_id: str,
        include_subconversations_since: datetime | None = None,
    ) -> list[ConfirmationRequestRow]:
        """List the decisions a human made on confirmations for these tool calls.

        Approvals and human rejections only, oldest decision first. Scoped to
        the conversation the requests were raised in, so a tool call id reused
        elsewhere never matches; a request with no recorded origin matches
        nothing. When ``include_subconversations_since`` is provided, decisions
        made in delegated subconversations of the same conversation since that
        timestamp are also included so sibling subagents share approvals.
        """
        distinct_ids = sorted(set(tool_call_ids))
        if not distinct_ids and include_subconversations_since is None:
            return []
        table = confirmation_requests_table
        scope_clauses = []
        if distinct_ids:
            scope_clauses.append(table.c.tool_call_id.in_(distinct_ids))
        if include_subconversations_since is not None:
            scope_clauses.append(
                and_(
                    table.c.origin_subconversation_id.is_not(None),
                    table.c.resolved_at >= include_subconversations_since,
                )
            )
        scope_condition = (
            scope_clauses[0] if len(scope_clauses) == 1 else or_(*scope_clauses)
        )
        stmt = (
            select(table)
            .where(
                scope_condition,
                table.c.origin_interface_type == interface_type,
                table.c.origin_conversation_id == conversation_id,
                or_(
                    table.c.status == "approved",
                    and_(
                        table.c.status == "rejected",
                        table.c.resolved_by_system.is_(False),
                    ),
                ),
                table.c.resolved_at.is_not(None),
            )
            .order_by(table.c.resolved_at.asc(), table.c.id.asc())
        )
        rows = await self._db.fetch_all(stmt)
        return [self._row_to_typed(row) for row in rows]

    async def mark_expired(self, *, now: datetime) -> int:
        """Expire pending requests whose deadline has passed."""
        stmt = (
            update(confirmation_requests_table)
            .where(
                confirmation_requests_table.c.status == "pending",
                confirmation_requests_table.c.expires_at <= now,
            )
            .values(status="expired", updated_at=now)
        )
        result = await self._execute_with_logging("expire_confirmation_requests", stmt)
        return cast("int", result.rowcount)

    @staticmethod
    def _row_to_typed(row: dict[str, object]) -> ConfirmationRequestRow:
        row = dict(row)
        for field in ("expires_at", "created_at", "updated_at", "resolved_at"):
            row[field] = ConfirmationRequestsRepository._normalize_datetime_field(
                row.get(field)
            )
        return ConfirmationRequestRow(**row)  # type: ignore[typeddict-item]  # row keys match TypedDict

    @staticmethod
    def _normalize_datetime_field(value: object) -> datetime | None:
        if value is None:
            return None
        if not isinstance(value, datetime | str):
            raise TypeError(f"Expected datetime or str, got {type(value).__name__}")
        return normalize_datetime(value)
