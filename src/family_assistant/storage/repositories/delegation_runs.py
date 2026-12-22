"""Repository for asynchronous profile delegation runs."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, NotRequired, Required, TypedDict, cast

from sqlalchemy import insert, or_, select, true, update
from sqlalchemy.sql import functions as func

from family_assistant.llm.model_selection import ResolvedModelSelection
from family_assistant.storage.delegation_runs import (
    CANCELLABLE_DELEGATION_STATUSES,
    RECONCILABLE_FAILURE_KINDS,
    TERMINAL_DELEGATION_STATUSES,
    AuthenticatedSiteEnvelope,
    DelegationLocalFailureKind,
    DelegationNotifyStage,
    DelegationRunKind,
    DelegationRunStatus,
    delegated_subconversation_id,
    delegation_runs_table,
)
from family_assistant.storage.repositories.base import BaseRepository

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping

    from family_assistant.llm.content_parts import ContentPartDict
    from family_assistant.processing.protocol import RemoteObservationMetadata
    from family_assistant.security.taint import TaintMetadata

__all__ = [
    "TERMINAL_DELEGATION_STATUSES",
    "DelegationLocalFailureKind",
    "DelegationRunCreate",
    "DelegationRunDict",
    "DelegationRunStatus",
    "DelegationRunSummary",
    "DelegationRunsRepository",
]


class EarlierRequestRecord(TypedDict):
    """One earlier trusted request recorded on a run, with the provenance it had."""

    text: str
    taint: TaintMetadata


class DelegationRunCreate(TypedDict, total=False):
    """Input fields for creating a delegation run."""

    delegation_id: Required[str]
    task_id: Required[str]
    source_profile_id: Required[str]
    target_service_id: Required[str]
    interface_type: Required[str]
    origin_interface_type: str | None
    conversation_id: Required[str]
    # None only for a thread run; see delegation_runs_table.
    subconversation_id: Required[str | None]
    run_kind: DelegationRunKind
    turn_id: str | None
    request_text: Required[str]
    content_parts_json: Required[list[ContentPartDict]]
    taint_state_json: TaintMetadata | None
    model_selection_json: dict[str, str | None] | None
    # Production creators fill these from tools.services.delegated_run_review_record.
    originating_request: str | None
    originating_request_taint_json: TaintMetadata | None
    earlier_requests_json: list[EarlierRequestRecord] | None
    answered_reply: str | None
    originating_definition_json: dict[str, object] | None
    user_id: str | None
    user_name: str | None
    source_turn_id: str | None
    source_subconversation_id: str | None


class DelegationRunDict(TypedDict):
    """Delegation run row normalized from the database."""

    id: int
    delegation_id: str
    task_id: str
    status: DelegationRunStatus
    source_profile_id: str
    target_service_id: str
    interface_type: str
    origin_interface_type: str | None
    conversation_id: str
    user_id: str | None
    user_name: str | None
    source_turn_id: str | None
    source_subconversation_id: str | None
    subconversation_id: str | None
    run_kind: DelegationRunKind
    turn_id: str | None
    request_text: str
    content_parts_json: list[ContentPartDict]
    taint_state_json: TaintMetadata | None
    # Whatever the column decoded to, uninterpreted:
    # `ResolvedModelSelection.from_json` is what decides whether it is an
    # envelope, and it raises when it is not. Narrowing it here would let a
    # malformed one read as "no selection" and run at the default tier.
    model_selection_json: object | None
    originating_request: str | None
    originating_request_taint_json: TaintMetadata | None
    # Uninterpreted, like ``model_selection_json``: the review trigger that
    # reads it validates each entry and raises on one it cannot read.
    earlier_requests_json: object | None
    answered_reply: str | None
    # Uninterpreted, for the same reason.
    originating_definition_json: object | None
    handed_off_at: datetime | None
    started_at: datetime | None
    completed_at: datetime | None
    updated_at: datetime | None
    result_text: str | None
    result_attachment_ids_json: list[str] | None
    result_message_internal_id: int | None
    error: str | None
    notified_at: datetime | None
    notify_stage: DelegationNotifyStage
    notify_attempts: int
    notify_error: str | None
    notify_first_failed_at: datetime | None
    notify_last_failed_at: datetime | None
    remote_task_id: str | None
    remote_context_id: str | None
    poll_attempts: int
    local_failure_kind: DelegationLocalFailureKind | None
    cancel_requested_at: datetime | None
    cancel_confirmed_at: datetime | None
    remote_status: str | None
    remote_observed_at: datetime | None
    remote_observation_json: RemoteObservationMetadata | None
    reconcile_attempts: int
    reconciled_at: datetime | None
    late_recovered_at: datetime | None
    authenticated_site_json: AuthenticatedSiteEnvelope | None
    created_at: datetime


# Bounds on the request and result text a summary repeats. A council's member
# requests carry the whole question plus context, so a listing that echoed them
# in full ran to six figures of characters and was re-read on every later turn.
DELEGATION_REQUEST_PREVIEW_CHARS = 200
DELEGATION_RESULT_PREVIEW_CHARS = 300


def _preview(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "…"


class DelegationRunSummary(TypedDict):
    """Compact delegation run summary returned by status tools."""

    delegation_id: str
    status: DelegationRunStatus
    target_service_id: str
    source_profile_id: str
    interface_type: str
    conversation_id: str
    # The start of the request, enough to tell runs apart; the caller wrote
    # the request itself and does not need it echoed back.
    request_preview: str
    request_chars: int
    created_at: str
    started_at: str | None
    completed_at: str | None
    handed_off_at: str | None
    # The tier the run was resolved to, where it has one, so a caller that
    # fanned one question out at several specific models can tell which
    # answer came from which.
    model_tier: NotRequired[str]
    # The full result, on a summary asked for with ``include_result``.
    result_text: NotRequired[str | None]
    # Otherwise the start of the result and its length, so a listing stays
    # bounded however many completed runs it covers.
    result_preview: NotRequired[str]
    result_chars: NotRequired[int]
    error: NotRequired[str | None]
    # Present only on a run recovered from a late provider success, so a
    # caller asking after a delegation it was told had failed can see why the
    # answer changed rather than only that it did.
    late_recovered_at: NotRequired[str]
    original_error: NotRequired[str | None]
    # Present only on a run stopped with cancel_delegation, which is otherwise
    # indistinguishable from a run that failed on its own.
    cancelled: NotRequired[bool]


class PendingDelegationSummary(TypedDict):
    """A delegation its conversation is waiting on, with progress on its children."""

    run: DelegationRunDict
    # Delegations the run started itself -- a council's members, say. Both
    # are zero for a run that started none.
    children_total: int
    children_finished: int


class DelegationRunsRepository(BaseRepository):
    """Repository for managing asynchronous delegation runs."""

    async def create_run(self, run: DelegationRunCreate) -> DelegationRunDict:
        """Create a new delegation run."""
        now = datetime.now(UTC)
        values = dict(run)
        values.update(status="queued", created_at=now, updated_at=now)
        stmt = (
            insert(delegation_runs_table)
            .values(**values)
            .returning(delegation_runs_table)
        )
        result = await self._execute_with_logging("create_delegation_run", stmt)
        row = result.one()
        return self._row_to_dict(dict(row))

    async def get_by_delegation_id(
        self, delegation_id: str
    ) -> DelegationRunDict | None:
        """Return a delegation run by public reference ID."""
        stmt = select(delegation_runs_table).where(
            delegation_runs_table.c.delegation_id == delegation_id
        )
        row = await self._db.fetch_one(stmt)
        if row is None:
            return None
        return self._row_to_dict(row)

    async def get_by_delegation_ids(
        self, delegation_ids: Collection[str]
    ) -> dict[str, DelegationRunDict]:
        """Runs by public reference ID; ids with no run are absent."""
        if not delegation_ids:
            return {}
        rows = await self._db.fetch_all(
            select(delegation_runs_table).where(
                delegation_runs_table.c.delegation_id.in_(list(delegation_ids))
            )
        )
        runs = [self._row_to_dict(row) for row in rows]
        return {run["delegation_id"]: run for run in runs}

    async def conversations_with_active_runs(
        self, conversation_ids: Collection[str]
    ) -> set[str]:
        """Which of ``conversation_ids`` have a run not yet finished, of any kind."""
        if not conversation_ids:
            return set()
        rows = await self._db.fetch_all(
            select(delegation_runs_table.c.conversation_id)
            .where(delegation_runs_table.c.conversation_id.in_(list(conversation_ids)))
            .where(
                delegation_runs_table.c.status.not_in(
                    list(TERMINAL_DELEGATION_STATUSES)
                )
            )
            .distinct()
        )
        return {row["conversation_id"] for row in rows}

    async def conversations_with_runs(
        self, conversation_ids: Collection[str]
    ) -> set[str]:
        """Which of ``conversation_ids`` have ever started a run, of any kind."""
        if not conversation_ids:
            return set()
        rows = await self._db.fetch_all(
            select(delegation_runs_table.c.conversation_id)
            .where(delegation_runs_table.c.conversation_id.in_(list(conversation_ids)))
            .distinct()
        )
        return {row["conversation_id"] for row in rows}

    async def get_by_subconversation_id(
        self, subconversation_id: str
    ) -> DelegationRunDict | None:
        """Return the most recent run targeting a delegated history.

        The authenticated-session binding resolves a nested run's owner through
        this: the visual hop's own subconversation names a run whose
        ``source_subconversation_id`` is the owning semantic run's.
        """
        stmt = (
            select(delegation_runs_table)
            .where(delegation_runs_table.c.subconversation_id == subconversation_id)
            .order_by(delegation_runs_table.c.created_at.desc())
            .limit(1)
        )
        row = await self._db.fetch_one(stmt)
        if row is None:
            return None
        return self._row_to_dict(row)

    async def set_authenticated_site_state(
        self, delegation_id: str, state: AuthenticatedSiteEnvelope | None
    ) -> DelegationRunDict | None:
        """Persist a run's authenticated-site binding and typed result."""
        return await self._update_run(delegation_id, authenticated_site_json=state)

    async def list_for_conversation(
        self,
        *,
        conversation_id: str,
        interface_type: str | None = None,
        status: str | None = None,
        limit: int = 10,
    ) -> list[DelegationRunDict]:
        """List recent delegation runs for a conversation."""
        bounded_limit = min(max(limit, 1), 50)
        stmt = (
            select(delegation_runs_table)
            .where(delegation_runs_table.c.conversation_id == conversation_id)
            # A thread run is the thread's own first turn, not something the
            # conversation delegated.
            .where(delegation_runs_table.c.run_kind == "delegation")
            .order_by(delegation_runs_table.c.created_at.desc())
            .limit(bounded_limit)
        )
        if interface_type is not None:
            stmt = stmt.where(delegation_runs_table.c.interface_type == interface_type)
        if status is not None:
            stmt = stmt.where(delegation_runs_table.c.status == status)

        rows = await self._db.fetch_all(stmt)
        return [self._row_to_dict(row) for row in rows]

    async def conversation_ids_with_pending(self) -> set[str]:
        """Conversations that ``list_pending_for_conversation`` lists anything for."""
        runs_table = delegation_runs_table
        rows = await self._db.fetch_all(
            select(runs_table.c.conversation_id)
            .where(runs_table.c.source_subconversation_id.is_(None))
            .where(runs_table.c.handed_off_at.is_not(None))
            .where(runs_table.c.notified_at.is_(None))
            .where(runs_table.c.notify_stage != "gave_up")
            .distinct()
        )
        return {row["conversation_id"] for row in rows}

    async def list_pending_for_conversation(
        self,
        *,
        conversation_id: str,
    ) -> list[PendingDelegationSummary]:
        """Delegations the conversation is still waiting to hear back from.

        A run is pending from the moment it is handed off to the background
        until its result has been delivered, so a run that has finished but
        whose reply is still being written counts too. Only runs started from
        the main conversation are listed: a run started from inside another
        delegation reports to its parent, and shows up as that parent's child
        count instead.
        """
        runs_table = delegation_runs_table
        stmt = (
            select(runs_table)
            .where(runs_table.c.conversation_id == conversation_id)
            .where(runs_table.c.source_subconversation_id.is_(None))
            .where(runs_table.c.handed_off_at.is_not(None))
            .where(runs_table.c.notified_at.is_(None))
            # A run whose delivery gave up will never be notified; nothing
            # more is coming for the conversation to wait on.
            .where(runs_table.c.notify_stage != "gave_up")
            .order_by(runs_table.c.created_at.asc())
        )
        runs = [self._row_to_dict(row) for row in await self._db.fetch_all(stmt)]
        return await self._summarize_pending_runs(runs)

    async def list_pending_children(
        self,
        *,
        conversation_id: str,
        source_subconversation_id: str,
    ) -> list[PendingDelegationSummary]:
        """Delegations spawned by a running subconversation that have not yet been delivered."""
        runs_table = delegation_runs_table
        stmt = (
            select(runs_table)
            .where(runs_table.c.conversation_id == conversation_id)
            .where(runs_table.c.source_subconversation_id == source_subconversation_id)
            .where(runs_table.c.handed_off_at.is_not(None))
            .where(runs_table.c.notified_at.is_(None))
            .where(runs_table.c.notify_stage != "gave_up")
            .order_by(runs_table.c.created_at.asc())
        )
        runs = [self._row_to_dict(row) for row in await self._db.fetch_all(stmt)]
        return await self._summarize_pending_runs(runs)

    async def get_latest_for_subconversation(
        self,
        *,
        conversation_id: str,
        subconversation_id: str,
    ) -> DelegationRunDict | None:
        """Return the latest delegation run targeting ``subconversation_id`` in ``conversation_id``."""
        runs_table = delegation_runs_table
        stmt = (
            select(runs_table)
            .where(runs_table.c.conversation_id == conversation_id)
            .where(runs_table.c.subconversation_id == subconversation_id)
            .order_by(runs_table.c.created_at.desc(), runs_table.c.id.desc())
            .limit(1)
        )
        row = await self._db.fetch_one(stmt)
        return self._row_to_dict(row) if row is not None else None

    async def count_children_for_subconversation(
        self,
        *,
        conversation_id: str,
        source_subconversation_id: str,
    ) -> tuple[int, int]:
        """Return ``(total, finished)`` counts of child delegations for a subconversation."""
        runs_table = delegation_runs_table
        stmt = select(runs_table.c.status).where(
            runs_table.c.conversation_id == conversation_id,
            runs_table.c.source_subconversation_id == source_subconversation_id,
        )
        rows = await self._db.fetch_all(stmt)
        total = len(rows)
        finished = sum(
            1 for row in rows if row["status"] in TERMINAL_DELEGATION_STATUSES
        )
        return total, finished

    async def _summarize_pending_runs(
        self, runs: list[DelegationRunDict]
    ) -> list[PendingDelegationSummary]:
        if not runs:
            return []

        runs_table = delegation_runs_table
        child_stmt = select(
            runs_table.c.source_subconversation_id,
            runs_table.c.status,
        ).where(
            runs_table.c.source_subconversation_id.in_([
                delegated_subconversation_id(run) for run in runs
            ])
        )
        children: dict[str, list[str]] = {}
        for row in await self._db.fetch_all(child_stmt):
            children.setdefault(row["source_subconversation_id"], []).append(
                row["status"]
            )

        summaries: list[PendingDelegationSummary] = []
        for run in runs:
            child_statuses = children.get(delegated_subconversation_id(run), [])
            summaries.append(
                PendingDelegationSummary(
                    run=run,
                    children_total=len(child_statuses),
                    children_finished=sum(
                        1
                        for child_status in child_statuses
                        if child_status in TERMINAL_DELEGATION_STATUSES
                    ),
                )
            )
        return summaries

    async def has_active_run_for_subconversation(
        self,
        *,
        conversation_id: str,
        subconversation_id: str,
    ) -> bool:
        """Return whether a non-terminal run already targets this subconversation.

        Used to reject a resume when another run is already executing (or queued)
        against the same delegated history, so two resumed runs cannot interleave
        messages and tool side effects in one subconversation.
        """
        stmt = (
            select(delegation_runs_table.c.id)
            .where(delegation_runs_table.c.conversation_id == conversation_id)
            .where(delegation_runs_table.c.subconversation_id == subconversation_id)
            .where(
                delegation_runs_table.c.status.notin_(
                    list(TERMINAL_DELEGATION_STATUSES)
                )
            )
            .limit(1)
        )
        row = await self._db.fetch_one(stmt)
        return row is not None

    async def get_latest_chainable_run(
        self,
        *,
        conversation_id: str,
        subconversation_id: str,
        target_service_id: str,
        include_failed: bool,
    ) -> DelegationRunDict | None:
        """Return the latest run in this delegated lineage that a resume can chain onto.

        Used by a pollable local target to chain a resumed delegation onto its
        prior run's remote state: a resume reuses the same
        ``subconversation_id`` (see ``_resolve_resume_subconversation`` in
        ``tools/services.py``), and at most one lineage can occupy a given
        subconversation at a time, so this is unambiguous. Only a run that
        reached the provider (it has a ``remote_task_id``) is eligible.

        ``include_failed`` admits runs that failed: a sandboxed agent's failed
        run often did real work -- it may have failed only on our side, after a
        connection blip -- and its sandbox still holds it, so resuming without
        it would start the agent from nothing. A target whose failed remote
        state is worth nothing keeps to ``completed`` runs.
        """
        statuses = ["completed", "failed"] if include_failed else ["completed"]
        stmt = (
            select(delegation_runs_table)
            .where(delegation_runs_table.c.conversation_id == conversation_id)
            .where(delegation_runs_table.c.subconversation_id == subconversation_id)
            .where(delegation_runs_table.c.target_service_id == target_service_id)
            .where(delegation_runs_table.c.status.in_(statuses))
            .where(delegation_runs_table.c.remote_task_id.is_not(None))
            .order_by(delegation_runs_table.c.created_at.desc())
            .limit(1)
        )
        row = await self._db.fetch_one(stmt)
        if row is None:
            return None
        return self._row_to_dict(row)

    async def mark_running(
        self, delegation_id: str, started_at: datetime
    ) -> DelegationRunDict | None:
        """Mark a ``queued`` delegation run as running and return the updated row.

        Conditioned on the row still being ``queued`` so a run the stale-run
        reaper already failed — or one a sibling worker already claimed — is not
        resurrected to ``running`` and re-executed. Returns ``None`` when the row
        is no longer ``queued`` (already running/terminal) or is absent.
        """
        stmt = (
            update(delegation_runs_table)
            .where(delegation_runs_table.c.delegation_id == delegation_id)
            .where(delegation_runs_table.c.status == "queued")
            .values(
                status="running",
                started_at=started_at,
                updated_at=datetime.now(UTC),
            )
            .returning(delegation_runs_table)
        )
        result = await self._execute_with_logging("mark_delegation_run_running", stmt)
        row = result.one_or_none()
        return self._row_to_dict(dict(row)) if row is not None else None

    async def absorb_queued_thread_run(
        self, conversation_id: str, now: datetime
    ) -> bool:
        """Retire a thread's first run that has not started, for a user's turn.

        A message the user sends into a fresh thread becomes the thread's first
        turn: the request the run would have answered is already in the thread's
        history, so the user's turn answers it. Only a run still ``queued`` is
        absorbed -- one the worker has claimed is in progress and is steered
        instead. Returns whether a run was absorbed.
        """
        result = await self._db.execute(
            update(delegation_runs_table)
            .where(delegation_runs_table.c.conversation_id == conversation_id)
            .where(delegation_runs_table.c.run_kind == "thread")
            .where(delegation_runs_table.c.status == "queued")
            .values(
                status="completed",
                completed_at=now,
                notified_at=now,
                updated_at=now,
            )
        )
        return result.rowcount > 0

    async def mark_awaiting_children(
        self, delegation_id: str
    ) -> DelegationRunDict | None:
        """Park a ``running`` run whose turn left its own delegations outstanding.

        Conditioned on ``running`` so a run the reaper failed meanwhile stays
        failed. Returns ``None`` when the row was not ``running``.
        """
        stmt = (
            update(delegation_runs_table)
            .where(delegation_runs_table.c.delegation_id == delegation_id)
            .where(delegation_runs_table.c.status == "running")
            .values(status="awaiting_children", updated_at=datetime.now(UTC))
            .returning(delegation_runs_table)
        )
        result = await self._execute_with_logging(
            "mark_delegation_run_awaiting_children", stmt
        )
        row = result.one_or_none()
        return self._row_to_dict(dict(row)) if row is not None else None

    async def requeue_for_continuation(self, delegation_id: str, now: datetime) -> bool:
        """Move an ``awaiting_children`` run back to ``queued`` (atomic CAS).

        The CAS is what makes the continuation happen once: every child that
        finishes tries it, and only the one that finds the run still waiting
        wins. ``started_at`` restarts so the stale-run reaper measures the
        continuation, not the whole wait for the children.
        """
        stmt = (
            update(delegation_runs_table)
            .where(delegation_runs_table.c.delegation_id == delegation_id)
            .where(delegation_runs_table.c.status == "awaiting_children")
            .values(status="queued", started_at=now, updated_at=datetime.now(UTC))
        )
        result = await self._execute_with_logging(
            "requeue_delegation_run_for_continuation", stmt
        )
        return result.rowcount > 0  # type: ignore[union-attr]

    async def get_active_for_subconversation(
        self,
        *,
        conversation_id: str,
        subconversation_id: str,
    ) -> DelegationRunDict | None:
        """The non-terminal run that owns a delegated history, if any.

        At most one exists, by the active-subconversation unique index.
        """
        stmt = (
            select(delegation_runs_table)
            .where(delegation_runs_table.c.conversation_id == conversation_id)
            .where(delegation_runs_table.c.subconversation_id == subconversation_id)
            .where(
                delegation_runs_table.c.status.notin_(
                    list(TERMINAL_DELEGATION_STATUSES)
                )
            )
            .limit(1)
        )
        row = await self._db.fetch_one(stmt)
        return self._row_to_dict(row) if row is not None else None

    async def has_active_children(self, parent: DelegationRunDict) -> bool:
        """Whether a run this run started is still unfinished.

        Unlike :meth:`list_undelivered_children`, this counts a child the
        run's turn is still waiting on inline, before any handoff.
        """
        if parent["subconversation_id"] is None:
            return False
        stmt = (
            select(delegation_runs_table.c.id)
            .where(delegation_runs_table.c.conversation_id == parent["conversation_id"])
            .where(
                delegation_runs_table.c.source_subconversation_id
                == parent["subconversation_id"]
            )
            .where(delegation_runs_table.c.created_at >= parent["created_at"])
            .where(
                delegation_runs_table.c.status.notin_(
                    list(TERMINAL_DELEGATION_STATUSES)
                )
            )
            .limit(1)
        )
        return await self._db.fetch_one(stmt) is not None

    async def list_undelivered_children(
        self, parent: DelegationRunDict
    ) -> list[DelegationRunDict]:
        """Handed-off runs a run started from its history, not yet delivered.

        These are the results the run still owes a turn to: running ones it
        must wait for, and finished ones it has not yet been given. A run that
        returned inline was never handed off, and its result already reached
        the turn that started it. A resumed run shares its history with the
        run before it, so only children created since this run count.

        A thread run has no history of its own to start runs from: what it
        delegates belongs to the thread's conversation, whose own wakes deliver
        it, so it never waits on children.
        """
        if parent["subconversation_id"] is None:
            return []
        stmt = (
            select(delegation_runs_table)
            .where(delegation_runs_table.c.conversation_id == parent["conversation_id"])
            .where(
                delegation_runs_table.c.source_subconversation_id
                == parent["subconversation_id"]
            )
            .where(delegation_runs_table.c.created_at >= parent["created_at"])
            .where(delegation_runs_table.c.handed_off_at.is_not(None))
            .where(delegation_runs_table.c.notified_at.is_(None))
            .where(delegation_runs_table.c.notify_stage != "gave_up")
            .order_by(delegation_runs_table.c.created_at)
        )
        rows = await self._db.fetch_all(stmt)
        return [self._row_to_dict(row) for row in rows]

    async def mark_awaiting_remote(
        self,
        delegation_id: str,
        *,
        remote_task_id: str | None,
        remote_context_id: str | None,
        started_at: datetime,
    ) -> DelegationRunDict | None:
        """Claim a ``queued`` run as ``awaiting_remote`` and store remote IDs.

        The submit-then-poll A2A path calls this BEFORE submitting (so the
        ``awaiting_remote`` retry-guard prevents a duplicate concurrent submit
        and the wall-clock cap starts), with ``remote_task_id=None`` because the
        remote assigns the id and the caller only learns it from the submit
        response (then reconciles it via :meth:`update_remote_task`). A run left
        ``awaiting_remote`` with a NULL id — a submit whose response was lost —
        is recovered by re-submitting on the next poll. Conditioned on the row
        still being ``queued`` so a reaped or sibling-claimed run is not
        resurrected. Returns ``None`` when the row is no longer ``queued`` or is
        absent.
        """
        stmt = (
            update(delegation_runs_table)
            .where(delegation_runs_table.c.delegation_id == delegation_id)
            .where(delegation_runs_table.c.status == "queued")
            .values(
                status="awaiting_remote",
                remote_task_id=remote_task_id,
                remote_context_id=remote_context_id,
                started_at=started_at,
                updated_at=datetime.now(UTC),
            )
            .returning(delegation_runs_table)
        )
        result = await self._execute_with_logging(
            "mark_delegation_run_awaiting_remote", stmt
        )
        row = result.one_or_none()
        return self._row_to_dict(dict(row)) if row is not None else None

    async def update_remote_task(
        self,
        delegation_id: str,
        *,
        remote_task_id: str,
        remote_context_id: str | None,
    ) -> DelegationRunDict | None:
        """Record the remote-assigned task id once the submit response is known.

        The submit path claims ``awaiting_remote`` with a NULL id, then calls
        this with the id the remote assigned so polling and cancellation target
        the real task.
        """
        return await self._update_run(
            delegation_id,
            remote_task_id=remote_task_id,
            remote_context_id=remote_context_id,
        )

    async def bump_poll_attempt(self, delegation_id: str, now: datetime) -> int | None:
        """Increment and return the poll attempt counter for a run.

        Returns the new count, or ``None`` if the run is absent.
        """
        stmt = (
            update(delegation_runs_table)
            .where(delegation_runs_table.c.delegation_id == delegation_id)
            .values(
                poll_attempts=delegation_runs_table.c.poll_attempts + 1,
                updated_at=now,
            )
            .returning(delegation_runs_table.c.poll_attempts)
        )
        result = await self._execute_with_logging("bump_delegation_poll_attempt", stmt)
        attempts = result.scalar_one_or_none()
        return int(attempts) if attempts is not None else None

    async def list_awaiting_remote(
        self, *, limit: int = 100
    ) -> list[DelegationRunDict]:
        """Return runs in ``awaiting_remote`` state, oldest first.

        Backstop for the recurring sweep that re-enqueues lost poll tasks.
        """
        bounded_limit = min(max(limit, 1), 500)
        stmt = (
            select(delegation_runs_table)
            .where(delegation_runs_table.c.status == "awaiting_remote")
            .order_by(delegation_runs_table.c.created_at.asc())
            .limit(bounded_limit)
        )
        rows = await self._db.fetch_all(stmt)
        return [self._row_to_dict(row) for row in rows]

    async def mark_handed_off(
        self, delegation_id: str, handed_off_at: datetime
    ) -> bool:
        """Atomically claim the async handoff for a non-terminal run.

        Returns ``True`` if this caller won the handoff (the worker will deliver
        the terminal result via notification). Returns ``False`` if the run is
        already terminal or already handed off, in which case the caller should
        deliver the result inline.
        """
        stmt = (
            update(delegation_runs_table)
            .where(delegation_runs_table.c.delegation_id == delegation_id)
            .where(delegation_runs_table.c.handed_off_at.is_(None))
            .where(
                delegation_runs_table.c.status.notin_(
                    list(TERMINAL_DELEGATION_STATUSES)
                )
            )
            .values(handed_off_at=handed_off_at, updated_at=datetime.now(UTC))
        )
        result = await self._execute_with_logging("mark_delegation_handed_off", stmt)
        return result.rowcount > 0  # type: ignore[union-attr]

    async def mark_completed(
        self,
        *,
        delegation_id: str,
        result_text: str | None,
        result_attachment_ids: list[str],
        completed_at: datetime,
        authenticated_site_state: AuthenticatedSiteEnvelope | None = None,
    ) -> DelegationRunDict | None:
        """Mark a non-terminal delegation run completed (atomic CAS).

        Conditioned on the run still being non-terminal so a concurrent finalizer
        (the cleanup reaper, or a racing poll) cannot be overwritten and an
        already-terminal run cannot be resurrected. Returns the updated row when
        this caller won the transition, else ``None``.
        """
        return await self._terminate(
            delegation_id,
            **(
                {"authenticated_site_json": authenticated_site_state}
                if authenticated_site_state is not None
                else {}
            ),
            status="completed",
            result_text=result_text,
            result_attachment_ids_json=result_attachment_ids,
            completed_at=completed_at,
        )

    async def mark_failed(
        self,
        *,
        delegation_id: str,
        error: str,
        completed_at: datetime,
        authenticated_site_state: AuthenticatedSiteEnvelope | None = None,
        local_failure_kind: DelegationLocalFailureKind | None = None,
    ) -> DelegationRunDict | None:
        """Mark a non-terminal delegation run failed (atomic CAS).

        Conditioned on the run still being non-terminal (see ``mark_completed``).
        Returns the updated row when this caller won the transition, else ``None``.

        ``local_failure_kind`` records *why this application* gave up, which is
        what decides whether the run is worth re-reading later. It is optional
        so a caller with nothing to say leaves it null rather than inventing a
        kind, and such a run is simply never reconciled.
        """
        return await self._terminate(
            delegation_id,
            **(
                {"authenticated_site_json": authenticated_site_state}
                if authenticated_site_state is not None
                else {}
            ),
            status="failed",
            error=error,
            completed_at=completed_at,
            local_failure_kind=local_failure_kind,
        )

    async def mark_cancel_requested(
        self, delegation_id: str, *, now: datetime
    ) -> DelegationRunDict | None:
        """Record that cancellation was *asked for*, which is not that it happened.

        Only a later remote read can set ``cancel_confirmed_at``. Keeping the
        two apart is what stops a run reporting a cancellation the provider
        never performed -- the case where the provider instead carried on and
        completed.
        """
        return await self._update_run(delegation_id, cancel_requested_at=now)

    async def record_remote_observation(
        self,
        delegation_id: str,
        *,
        observation: RemoteObservationMetadata,
        observed_at: datetime,
        remote_status: str,
        cancel_confirmed: bool,
    ) -> DelegationRunDict | None:
        """Store the latest remote reading, refusing to go backwards.

        Guarded on ``remote_observed_at`` so a slow read that returns after a
        newer one cannot overwrite it: observations arrive from a poll, a
        reconciliation task and a recovery sweep, and out-of-order delivery
        between them is ordinary rather than exceptional. Returns ``None`` when
        the write was rejected as stale (or the run is gone).

        ``cancel_confirmed`` only ever sets the timestamp, never clears it: a
        provider that reported ``cancelled`` once and something else later did
        cancel the run, whatever it says now.
        """
        values: dict[str, object] = {
            "remote_observation_json": observation,
            "remote_observed_at": observed_at,
            "remote_status": remote_status[:64],
            "updated_at": observed_at,
        }
        if cancel_confirmed:
            values["cancel_confirmed_at"] = func.coalesce(
                delegation_runs_table.c.cancel_confirmed_at, observed_at
            )
        stmt = (
            update(delegation_runs_table)
            .where(delegation_runs_table.c.delegation_id == delegation_id)
            .where(
                or_(
                    delegation_runs_table.c.remote_observed_at.is_(None),
                    delegation_runs_table.c.remote_observed_at <= observed_at,
                )
            )
            .values(**values)
            .returning(delegation_runs_table)
        )
        result = await self._execute_with_logging("record_remote_observation", stmt)
        row = result.one_or_none()
        return self._row_to_dict(dict(row)) if row is not None else None

    async def bump_reconcile_attempt(
        self, delegation_id: str, *, now: datetime
    ) -> int | None:
        """Increment and return the reconciliation read counter for a run."""
        stmt = (
            update(delegation_runs_table)
            .where(delegation_runs_table.c.delegation_id == delegation_id)
            .values(
                reconcile_attempts=delegation_runs_table.c.reconcile_attempts + 1,
                updated_at=now,
            )
            .returning(delegation_runs_table.c.reconcile_attempts)
        )
        result = await self._execute_with_logging("bump_reconcile_attempt", stmt)
        attempts = result.scalar_one_or_none()
        return int(attempts) if attempts is not None else None

    async def mark_reconciled(
        self, delegation_id: str, *, now: datetime
    ) -> DelegationRunDict | None:
        """Settle a run: it has stopped changing, or we have stopped looking.

        The single marker for "do not re-read this", whichever bound was
        reached, so the sweep has one predicate rather than re-deriving the
        bounds it was given.
        """
        return await self._update_run(delegation_id, reconciled_at=now)

    async def recover_late_completion(
        self,
        *,
        delegation_id: str,
        result_text: str | None,
        result_attachment_ids: list[str],
        recovered_at: datetime,
        observed_at: datetime | None = None,
    ) -> DelegationRunDict | None:
        """Turn a locally failed run into a completed one, exactly once.

        The compare-and-set is the whole exactly-once guarantee: conditioned on
        the run still being ``failed`` with no recovery recorded, so concurrent
        reconcilers, a re-enqueued sweep and a retried task may all attempt it
        and precisely one wins. Returns the updated row to that winner.

        ``error`` is deliberately left alone. The original failure is the run's
        history and stays readable; ``late_recovered_at`` is what says the
        history was superseded. Delivery state is reset because the failure
        notice already went out and the result has not -- the run re-enters the
        ordinary terminal-delivery path as though it had just finished, which
        is also what applies the usual taint and review rules to it.

        ``completed_at`` moves to the recovery time so the unnotified-run sweep
        measures the delivery that is now owed, not the one already made.

        ``observed_at`` is the reading this recovery is based on. Passing it
        folds the freshness check into the same statement: a newer reading
        landing between the caller's observation write and this transition
        means the result is already superseded, and separating the two checks
        would leave exactly that window open.
        """
        stmt = (
            update(delegation_runs_table)
            .where(delegation_runs_table.c.delegation_id == delegation_id)
            .where(delegation_runs_table.c.status == "failed")
            .where(delegation_runs_table.c.late_recovered_at.is_(None))
            .where(
                or_(
                    delegation_runs_table.c.remote_observed_at.is_(None),
                    delegation_runs_table.c.remote_observed_at <= observed_at,
                )
                if observed_at is not None
                else true()
            )
            .values(
                status="completed",
                result_text=result_text,
                result_attachment_ids_json=result_attachment_ids,
                completed_at=recovered_at,
                late_recovered_at=recovered_at,
                reconciled_at=recovered_at,
                notified_at=None,
                notify_stage="initial",
                notify_attempts=0,
                notify_error=None,
                notify_first_failed_at=None,
                notify_last_failed_at=None,
                updated_at=recovered_at,
            )
            .returning(delegation_runs_table)
        )
        result = await self._execute_with_logging("recover_late_completion", stmt)
        row = result.one_or_none()
        return self._row_to_dict(dict(row)) if row is not None else None

    async def list_reconcilable(
        self,
        *,
        completed_after: datetime,
        completed_before: datetime,
        max_attempts: int,
        limit: int = 100,
    ) -> list[DelegationRunDict]:
        """Locally failed runs whose remote state is still worth re-reading.

        Bounded on every axis the sweep has: a run must have failed for a
        reason that leaves the provider possibly still holding it, must have a
        remote id to read, must not have settled, must not have exhausted its
        reads, and must lie inside the age window. Newest first, because a
        late completion is most likely on a run that failed recently.
        """
        bounded_limit = min(max(limit, 1), 500)
        stmt = (
            select(delegation_runs_table)
            .where(delegation_runs_table.c.status == "failed")
            .where(delegation_runs_table.c.reconciled_at.is_(None))
            .where(delegation_runs_table.c.remote_task_id.isnot(None))
            .where(
                delegation_runs_table.c.local_failure_kind.in_(
                    sorted(RECONCILABLE_FAILURE_KINDS)
                )
            )
            .where(delegation_runs_table.c.reconcile_attempts < max_attempts)
            .where(delegation_runs_table.c.completed_at > completed_after)
            .where(delegation_runs_table.c.completed_at <= completed_before)
            .order_by(delegation_runs_table.c.completed_at.desc())
            .limit(bounded_limit)
        )
        rows = await self._db.fetch_all(stmt)
        return [self._row_to_dict(row) for row in rows]

    async def _terminate(
        self, delegation_id: str, **values: object
    ) -> DelegationRunDict | None:
        """Transition a non-terminal run to a terminal status (atomic CAS)."""
        stmt = (
            update(delegation_runs_table)
            .where(delegation_runs_table.c.delegation_id == delegation_id)
            .where(
                delegation_runs_table.c.status.notin_(
                    list(TERMINAL_DELEGATION_STATUSES)
                )
            )
            .values(**values, updated_at=datetime.now(UTC))
            .returning(delegation_runs_table)
        )
        if values.get("local_failure_kind") == "stranded":
            stmt = stmt.where(delegation_runs_table.c.status.in_(["queued", "running"]))
        elif values.get("local_failure_kind") == "cancelled":
            stmt = stmt.where(
                delegation_runs_table.c.status.in_(
                    list(CANCELLABLE_DELEGATION_STATUSES)
                )
            )
        result = await self._execute_with_logging("terminate_delegation_run", stmt)
        row = result.one_or_none()
        return self._row_to_dict(dict(row)) if row is not None else None

    async def mark_notified(
        self,
        *,
        delegation_id: str,
        result_message_internal_id: int | None,
        notified_at: datetime,
    ) -> DelegationRunDict | None:
        """Record that a terminal delegation notification was delivered."""
        return await self._update_run(
            delegation_id,
            result_message_internal_id=result_message_internal_id,
            notified_at=notified_at,
        )

    async def find_stale(self, *, created_before: datetime) -> list[DelegationRunDict]:
        """Find stranded queued/running runs for settlement by the task worker.

        Measured from the current attempt's start where there is one, so a run
        that waited on its own delegations and is now running its follow-up
        turn is judged by that turn rather than by how long the children took.
        """
        stmt = (
            select(delegation_runs_table)
            .where(delegation_runs_table.c.status.in_(["queued", "running"]))
            .where(
                func.coalesce(
                    delegation_runs_table.c.started_at,
                    delegation_runs_table.c.created_at,
                )
                < created_before
            )
        )
        rows = await self._db.fetch_all(stmt)
        return [self._row_to_dict(row) for row in rows]

    async def find_terminal_unnotified(
        self, *, completed_before: datetime
    ) -> list[DelegationRunDict]:
        """Return terminal runs whose completion notification was never delivered.

        A terminal run can be left unnotified when the caller crashed after the
        run finished but before delivering inline or claiming the handoff (so the
        worker's ``handed_off_at``-gated notification was skipped), or when a
        prior force-notify delivery failed. Gated on ``completed_at`` so a run a
        live inline caller is about to deliver within its short handoff window is
        not double-delivered.
        """
        stmt = (
            select(delegation_runs_table)
            .where(
                delegation_runs_table.c.status.in_(list(TERMINAL_DELEGATION_STATUSES))
            )
            .where(delegation_runs_table.c.notified_at.is_(None))
            .where(delegation_runs_table.c.notify_stage != "gave_up")
            .where(delegation_runs_table.c.completed_at < completed_before)
        )
        rows = await self._db.fetch_all(stmt)
        return [self._row_to_dict(row) for row in rows]

    async def record_notify_failure(
        self, delegation_id: str, *, now: datetime
    ) -> DelegationRunDict | None:
        """Count a failed delivery attempt and stamp when they started.

        ``notify_first_failed_at`` is only set once, so it measures how long
        this run has been failing rather than when it last failed -- which is
        what decides that a transient failure has gone on too long to still be
        treated as one. ``notify_last_failed_at`` moves every time, so the wait
        before the next attempt can be measured from the most recent one.
        """
        stmt = (
            update(delegation_runs_table)
            .where(delegation_runs_table.c.delegation_id == delegation_id)
            .values(
                notify_attempts=delegation_runs_table.c.notify_attempts + 1,
                notify_first_failed_at=func.coalesce(
                    delegation_runs_table.c.notify_first_failed_at, now
                ),
                notify_last_failed_at=now,
                updated_at=now,
            )
            .returning(delegation_runs_table)
        )
        result = await self._execute_with_logging("record_notify_failure", stmt)
        row = result.one_or_none()
        return self._row_to_dict(dict(row)) if row is not None else None

    async def advance_notify_stage(
        self,
        delegation_id: str,
        *,
        stage: DelegationNotifyStage,
        now: datetime,
        notify_error: str | None = None,
    ) -> DelegationRunDict | None:
        """Move a run to its next delivery stage, committed before that send.

        Recording the stage first is what bounds the work: a retry that arrives
        after the stage was entered but before its send succeeded resumes at
        that send, rather than repeating the one that already failed.
        """
        values: dict[str, object] = {"notify_stage": stage, "updated_at": now}
        if notify_error is not None:
            values["notify_error"] = notify_error
        stmt = (
            update(delegation_runs_table)
            .where(delegation_runs_table.c.delegation_id == delegation_id)
            .values(**values)
            .returning(delegation_runs_table)
        )
        result = await self._execute_with_logging("advance_notify_stage", stmt)
        row = result.one_or_none()
        return self._row_to_dict(dict(row)) if row is not None else None

    async def _update_run(
        self, delegation_id: str, **values: object
    ) -> DelegationRunDict | None:
        """Update a run row and return the updated row (or ``None`` if absent)."""
        update_values = {**values, "updated_at": datetime.now(UTC)}
        stmt = (
            update(delegation_runs_table)
            .where(delegation_runs_table.c.delegation_id == delegation_id)
            .values(**update_values)
            .returning(delegation_runs_table)
        )
        result = await self._execute_with_logging("update_delegation_run", stmt)
        row = result.one_or_none()
        return self._row_to_dict(dict(row)) if row is not None else None

    @staticmethod
    def _summary_model_tier(run: DelegationRunDict) -> str | None:
        """The tier to show for *run*, if its envelope names one.

        A malformed envelope is not raised here: the worker already fails the
        run over it, with the reason in ``error``, and one bad row must not
        take the whole listing down with it.
        """
        if run["model_selection_json"] is None:
            return None
        try:
            return ResolvedModelSelection.from_json(run["model_selection_json"]).tier
        except ValueError:
            return None

    def summarize_run(
        self, run: DelegationRunDict, *, include_result: bool
    ) -> DelegationRunSummary:
        """Return a compact summary suitable for tool callers.

        ``include_result`` carries a completed run's full result; without it
        the summary holds only a preview of the result.
        """
        request_text = run["request_text"]
        summary = DelegationRunSummary(
            delegation_id=run["delegation_id"],
            status=run["status"],
            target_service_id=run["target_service_id"],
            source_profile_id=run["source_profile_id"],
            interface_type=run["interface_type"],
            conversation_id=run["conversation_id"],
            request_preview=_preview(request_text, DELEGATION_REQUEST_PREVIEW_CHARS),
            request_chars=len(request_text),
            created_at=run["created_at"].isoformat(),
            started_at=self._to_iso(run["started_at"]),
            completed_at=self._to_iso(run["completed_at"]),
            handed_off_at=self._to_iso(run["handed_off_at"]),
        )
        if (tier := self._summary_model_tier(run)) is not None:
            summary["model_tier"] = tier
        if run["status"] == "completed":
            result_text = run["result_text"]
            if include_result or result_text is None:
                summary["result_text"] = result_text
            else:
                summary["result_preview"] = _preview(
                    result_text, DELEGATION_RESULT_PREVIEW_CHARS
                )
                summary["result_chars"] = len(result_text)
            late_recovered_at = self._to_iso(run["late_recovered_at"])
            if late_recovered_at is not None:
                summary["late_recovered_at"] = late_recovered_at
                summary["original_error"] = run["error"]
        if run["status"] == "failed":
            summary["error"] = run["error"]
            if run["local_failure_kind"] == "cancelled":
                summary["cancelled"] = True
        return summary

    @staticmethod
    def _to_iso(value: datetime | None) -> str | None:
        if value is None:
            return None
        return value.isoformat()

    def _row_to_dict(self, row: Mapping[str, Any]) -> DelegationRunDict:
        """Normalize JSON and datetime fields from a delegation run row."""
        return DelegationRunDict(
            id=row["id"],
            delegation_id=row["delegation_id"],
            task_id=row["task_id"],
            status=row["status"],
            source_profile_id=row["source_profile_id"],
            target_service_id=row["target_service_id"],
            interface_type=row["interface_type"],
            origin_interface_type=row.get("origin_interface_type"),
            conversation_id=row["conversation_id"],
            user_id=row.get("user_id"),
            user_name=row.get("user_name"),
            source_turn_id=row.get("source_turn_id"),
            source_subconversation_id=row.get("source_subconversation_id"),
            subconversation_id=row["subconversation_id"],
            run_kind=row["run_kind"],
            turn_id=row.get("turn_id"),
            request_text=row["request_text"],
            content_parts_json=self._json_list(row["content_parts_json"]),
            taint_state_json=self._json_mapping(row.get("taint_state_json")),
            model_selection_json=self._json_value(row.get("model_selection_json")),
            originating_request=row.get("originating_request"),
            originating_request_taint_json=self._json_mapping(
                row.get("originating_request_taint_json")
            ),
            earlier_requests_json=self._json_value(row.get("earlier_requests_json")),
            answered_reply=row.get("answered_reply"),
            originating_definition_json=self._json_value(
                row.get("originating_definition_json")
            ),
            handed_off_at=row.get("handed_off_at"),
            started_at=row.get("started_at"),
            completed_at=row.get("completed_at"),
            updated_at=row.get("updated_at"),
            result_text=row.get("result_text"),
            result_attachment_ids_json=self._json_str_list(
                row.get("result_attachment_ids_json")
            ),
            result_message_internal_id=row.get("result_message_internal_id"),
            error=row.get("error"),
            notified_at=row.get("notified_at"),
            notify_stage=row.get("notify_stage") or "initial",
            notify_attempts=row.get("notify_attempts") or 0,
            notify_error=row.get("notify_error"),
            notify_first_failed_at=row.get("notify_first_failed_at"),
            notify_last_failed_at=row.get("notify_last_failed_at"),
            remote_task_id=row.get("remote_task_id"),
            remote_context_id=row.get("remote_context_id"),
            poll_attempts=row.get("poll_attempts") or 0,
            local_failure_kind=row.get("local_failure_kind"),
            cancel_requested_at=row.get("cancel_requested_at"),
            cancel_confirmed_at=row.get("cancel_confirmed_at"),
            remote_status=row.get("remote_status"),
            remote_observed_at=row.get("remote_observed_at"),
            remote_observation_json=cast(
                "RemoteObservationMetadata | None",
                self._json_mapping(row.get("remote_observation_json")),
            ),
            reconcile_attempts=row.get("reconcile_attempts") or 0,
            reconciled_at=row.get("reconciled_at"),
            late_recovered_at=row.get("late_recovered_at"),
            authenticated_site_json=cast(
                "AuthenticatedSiteEnvelope | None",
                self._json_object(row.get("authenticated_site_json")),
            ),
            created_at=row["created_at"],
        )

    @staticmethod
    # ast-grep-ignore: no-dict-any - the authenticated-site envelope is free JSON
    def _json_object(value: Any) -> dict[str, Any] | None:  # noqa: ANN401
        """Return a JSON column's value when it decoded to an object."""
        if isinstance(value, dict):
            return cast("dict[str, Any]", value)
        if isinstance(value, str):
            decoded = json.loads(value)
            if isinstance(decoded, dict):
                return cast("dict[str, Any]", decoded)
        return None

    @staticmethod
    def _json_list(value: Any) -> list[ContentPartDict]:  # noqa: ANN401
        if isinstance(value, list):
            return cast("list[ContentPartDict]", value)
        if isinstance(value, str):
            loaded = json.loads(value)
            return (
                cast("list[ContentPartDict]", loaded)
                if isinstance(loaded, list)
                else []
            )
        return []

    @staticmethod
    def _json_mapping(value: Any) -> TaintMetadata | None:  # noqa: ANN401
        if value is None:
            return None
        if isinstance(value, str):
            value = json.loads(value)
        return cast("TaintMetadata", value) if isinstance(value, dict) else None

    @staticmethod
    def _json_value(value: Any) -> object | None:  # noqa: ANN401
        """Decode a JSON column and stop there.

        Deliberately shapes nothing: a payload coerced into the type a caller
        expects is a malformed payload that has become a plausible one, and the
        caller then acts on it. Whoever knows what the column means validates
        it -- and raises.
        """
        if isinstance(value, str):
            return json.loads(value)
        return value

    @staticmethod
    def _json_str_list(value: Any) -> list[str] | None:  # noqa: ANN401
        if value is None:
            return None
        if isinstance(value, str):
            value = json.loads(value)
        if isinstance(value, list):
            return [str(item) for item in value]
        return None
