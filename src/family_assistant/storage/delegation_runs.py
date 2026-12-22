"""Storage table for asynchronous profile delegation runs."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal, NotRequired, TypedDict

from sqlalchemy import JSON, Column, DateTime, Index, Integer, String, Table, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.sql import functions as func

from family_assistant.storage.base import metadata
from family_assistant.storage.sync_tracking import sync_cursor_column

if TYPE_CHECKING:
    from family_assistant.storage.repositories.delegation_runs import DelegationRunDict

DelegationRunStatus = Literal[
    "queued",
    "running",
    "awaiting_remote",
    "awaiting_children",
    "completed",
    "failed",
]
"""Where a run is in its lifecycle.

``awaiting_children`` is a local run whose turn ended while delegations it
started itself were still running. It is not finished: when they have all
finished, it goes back to ``queued`` and runs another turn with their results,
and only a turn that ends with nothing of its own outstanding produces the
run's result.
"""

DelegationRunKind = Literal["delegation", "thread"]
"""What a run is for.

A ``delegation`` runs in a subconversation of its source and reports its result
back to it. A ``thread`` runs one turn at the top level of a conversation and
records completion without waking anyone, since the user talks to that
conversation directly: a thread's first turn, or the turn a note posted with
``post_to_conversation`` wakes in another of the user's conversations.
"""

TERMINAL_DELEGATION_STATUSES: frozenset[DelegationRunStatus] = frozenset({
    "completed",
    "failed",
})

CANCELLABLE_DELEGATION_STATUSES: frozenset[DelegationRunStatus] = frozenset({
    "queued",
    "running",
    "awaiting_remote",
})
"""Where a run can be stopped: not started yet, mid-turn, or held by a provider.

A ``running`` turn executes in this process and is stopped by cancelling its
task (see ``RunningDelegationTurns``). An
``awaiting_children`` run is not here: stopping it would leave its children
running with nobody to answer to.
"""

DelegationLocalFailureKind = Literal[
    "timeout",
    "transport",
    "remote_status",
    "empty_completion",
    "internal_error",
    "not_pollable",
    "stranded",
    "cancelled",
]
"""Why *Family Assistant* failed a run, which is not why the provider did.

``status`` records the decision this application took; this records what drove
it. ``timeout`` and ``transport`` are local calls made without the provider
agreeing, ``remote_status`` is a terminal status the provider reported,
``empty_completion`` is a provider "completed" that carried nothing,
``internal_error`` is a fault on this side, ``not_pollable`` is a target that
stopped being pollable under a live run, and ``stranded`` is the cleanup
reaper failing a run that never reached a provider at all. ``cancelled`` is
a run stopped at the assistant's request: whatever the provider goes on to do
with it is no longer wanted, so it is never re-read.
"""

RECONCILABLE_FAILURE_KINDS: frozenset[DelegationLocalFailureKind] = frozenset({
    "timeout",
    "transport",
    "remote_status",
    "empty_completion",
    "internal_error",
})
"""Failure kinds where the remote run may still be running, or may have finished.

Everything here is a decision taken while the provider was, as far as we know,
still holding the run -- including ``remote_status``, because a reported
``cancelled`` or ``failed`` has been observed to change back. The two excluded
kinds are the ones with nothing to re-read: ``not_pollable`` leaves no service
able to observe the run, and ``stranded`` never reached a provider.
"""

DelegationNotifyStage = Literal[
    "initial",
    "failed_forward",
    "canned_pending",
    "gave_up",
]
"""How far a terminal run has got through trying to reach the requester.

``initial`` is the run's own result. ``failed_forward`` means that could not be
delivered and the delegating profile was asked what to do instead.
``canned_pending`` means that answer could not be delivered either and only the
short standard notice is left. ``gave_up`` means nothing reached them.

The stage is what bounds the work: it is committed when entered, before the
send it describes, so a retry resumes at the send that has not yet succeeded
rather than repeating one already known to fail.
"""

AuthenticatedSiteTaskStatus = Literal[
    "running",
    "completed",
    "login_required",
    "blocked_by_scope",
    "review_blocked",
    "handoff_pending",
    "approval_pending",
    "needs_human",
    "site_changed",
    "failed",
]
"""The actionable outcomes ``run_authenticated_site_task`` reports.

``handoff_pending`` and ``approval_pending`` are the two *parked* outcomes: the
run is terminal but its browser session stays alive, confined and fail-closed,
until the resume handle is consumed or the lifetime backstop reclaims it.
"""

PARKED_AUTHENTICATED_STATUSES: frozenset[AuthenticatedSiteTaskStatus] = frozenset({
    "handoff_pending",
    "approval_pending",
})


class AuthenticatedSiteEnvelope(TypedDict):
    """The authenticated-site state carried on a delegation run row.

    One column holds both halves because they have one lifetime: the session
    binding is what a resume rebinds, and the typed result is what a completed
    run hands back. Nothing secret goes in here -- no jar contents, no
    credential, no handback token.
    """

    site_id: str
    status: AuthenticatedSiteTaskStatus
    # The browser-server session this run owns. Retained on a parked run so a
    # resume rebinds the same session instead of creating a second one, and
    # cleared when the session is closed.
    session_id: NotRequired[str | None]
    # The jar the session was created from, so a resume rebuilds the same pin
    # rather than re-routing against a jar whose status has since changed.
    jar_id: NotRequired[str | None]
    summary: NotRequired[str]
    detail: NotRequired[str]
    handoff_url: NotRequired[str | None]
    final_url: NotRequired[str | None]
    warnings: NotRequired[list[str]]
    # Which acting user and caller profile the run was authorized for, so a
    # resume can be re-authorized rather than trusted.
    acting_user: NotRequired[str | None]
    caller_profile_id: NotRequired[str | None]


delegation_runs_table = Table(
    "delegation_runs",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("delegation_id", String(100), nullable=False, unique=True, index=True),
    Column("task_id", String(100), nullable=False, unique=True),
    Column("status", String(50), nullable=False),
    Column("source_profile_id", String(100), nullable=False),
    Column("target_service_id", String(100), nullable=False),
    Column("interface_type", String(50), nullable=False),
    Column("origin_interface_type", String(50), nullable=True),
    Column("conversation_id", String(255), nullable=False),
    Column("user_id", String(255), nullable=True),
    Column("user_name", String(255), nullable=True),
    Column("source_turn_id", String(100), nullable=True),
    Column("source_subconversation_id", String(36), nullable=True),
    # Null for a thread run, whose rows live at the top level of its own
    # conversation (``conversation_id``) rather than in a subconversation.
    Column("subconversation_id", String(36), nullable=True),
    # "delegation", or "thread" for the first turn of a conversation thread,
    # which records completion without waking the source.
    Column("run_kind", String(20), nullable=False, server_default="delegation"),
    # The turn a thread run's first turn writes under, allocated up front so
    # the seed row and the turn's own rows share it.
    Column("turn_id", String(36), nullable=True),
    Column("request_text", Text, nullable=False),
    Column(
        "content_parts_json", JSON().with_variant(JSONB, "postgresql"), nullable=False
    ),
    Column("taint_state_json", JSON().with_variant(JSONB, "postgresql"), nullable=True),
    # The model-selection envelope resolved when the run was created. Persisted
    # rather than re-resolved, so a restart or a configuration deployment cannot
    # silently change the models of a run somebody already authorized. Null for
    # runs created before tier selection existed, and for a target that admits
    # none.
    Column(
        "model_selection_json", JSON().with_variant(JSONB, "postgresql"), nullable=True
    ),
    # The human request the run answers, resolved when the run was created from
    # the delegating turn, or carried down from what that turn inherited. Null
    # when nothing qualified, and for runs created before it was recorded; the
    # run's review then reads the delegating turn's rows instead.
    Column("originating_request", Text, nullable=True),
    Column(
        "originating_request_taint_json",
        JSON().with_variant(JSONB, "postgresql"),
        nullable=True,
    ),
    # The trusted human requests of the delegating conversation's earlier
    # turns, resolved the same way and recorded at creation, as a list of
    # ``{"text", "taint"}``. They let the run's review resolve references like
    # "to and from"; they add no authority. Null for runs created before they
    # were recorded.
    Column(
        "earlier_requests_json", JSON().with_variant(JSONB, "postgresql"), nullable=True
    ),
    # The assistant reply the originating request answered, when a person's
    # short answer ("please make that change") needs it to mean anything.
    # Context for the run's review, never authority; null when there was none.
    Column("answered_reply", Text, nullable=True),
    # The stored definition whose firing started this run's chain, with the
    # provenance and review status it fired with (a serialized
    # ``StoredDefinitionRecord``). Null when no stored definition did, and for
    # runs created before it was recorded.
    Column(
        "originating_definition_json",
        JSON().with_variant(JSONB, "postgresql"),
        nullable=True,
    ),
    Column("handed_off_at", DateTime(timezone=True), nullable=True),
    Column("started_at", DateTime(timezone=True), nullable=True),
    Column("completed_at", DateTime(timezone=True), nullable=True),
    Column("updated_at", DateTime(timezone=True), nullable=True, onupdate=func.now()),
    Column("result_text", Text, nullable=True),
    Column(
        "result_attachment_ids_json",
        JSON().with_variant(JSONB, "postgresql"),
        nullable=True,
    ),
    Column("result_message_internal_id", Integer, nullable=True),
    Column("error", Text, nullable=True),
    Column("notified_at", DateTime(timezone=True), nullable=True),
    Column("notify_stage", String(20), nullable=False, server_default="initial"),
    Column("notify_attempts", Integer, nullable=False, server_default="0"),
    # Why delivery last failed, kept apart from ``error`` so a completed
    # run's result is not overwritten by a transport problem.
    Column("notify_error", Text, nullable=True),
    # When delivery first failed, so a transient failure that never recovers
    # can be reclassified as permanent instead of retrying for as long as the
    # outage lasts.
    Column("notify_first_failed_at", DateTime(timezone=True), nullable=True),
    Column("notify_last_failed_at", DateTime(timezone=True), nullable=True),
    # Remote (A2A) task identifiers for the submit-then-poll async path. Null
    # for local delegations, which have no remote task to poll.
    Column("remote_task_id", String(255), nullable=True),
    Column("remote_context_id", String(255), nullable=True),
    Column("poll_attempts", Integer, nullable=False, server_default="0"),
    # Why this application failed the run, kept apart from ``error`` (which is
    # prose for the user) and from ``remote_status`` (which is the provider's
    # own account). Null for a run that did not fail.
    Column("local_failure_kind", String(32), nullable=True),
    # Cancellation, split into the two facts it was previously collapsed from:
    # when we asked, and when a later read actually showed the provider had
    # done it. A run may have the first without ever getting the second, and
    # must not claim to have been cancelled on the strength of the request.
    Column("cancel_requested_at", DateTime(timezone=True), nullable=True),
    Column("cancel_confirmed_at", DateTime(timezone=True), nullable=True),
    # The last remote read: the provider's verbatim status, when we took the
    # reading, and the bounded record (see ``RemoteObservation.to_metadata``).
    Column("remote_status", String(64), nullable=True),
    Column("remote_observed_at", DateTime(timezone=True), nullable=True),
    Column(
        "remote_observation_json",
        JSON().with_variant(JSONB, "postgresql"),
        nullable=True,
    ),
    # Reconciliation bookkeeping. ``reconciled_at`` is the stable-terminal
    # marker: set when the run settled or reconciliation gave up on it, and
    # the reason a settled run is never re-read.
    Column("reconcile_attempts", Integer, nullable=False, server_default="0"),
    Column("reconciled_at", DateTime(timezone=True), nullable=True),
    # When a locally failed run was recovered from a late provider success.
    # Also the exactly-once guard: recovery is conditioned on it being NULL.
    Column("late_recovered_at", DateTime(timezone=True), nullable=True),
    # The typed AuthenticatedSiteTaskResult for a run started by
    # run_authenticated_site_task, plus the session binding it parks. Persisted
    # here because the background completion machinery carries only text and
    # attachments and its notification is advisory: the caller retrieves the
    # typed result by presenting the run's opaque handle, never by parsing
    # notification prose. Null for every other delegation.
    Column(
        "authenticated_site_json",
        JSON().with_variant(JSONB, "postgresql"),
        nullable=True,
    ),
    Column(
        "created_at",
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    ),
    Index(
        "ix_delegation_runs_conversation_created",
        "conversation_id",
        "created_at",
    ),
    Index(
        "ix_delegation_runs_status_created",
        "status",
        "created_at",
    ),
    # Drives the reconciliation sweep, which asks for failed runs that have
    # not settled yet, newest first.
    Index(
        "ix_delegation_runs_reconciled_completed",
        "reconciled_at",
        "completed_at",
    ),
    # At most one non-terminal (queued/running/awaiting_remote) run may target a
    # given subconversation. A fresh delegation always mints a unique
    # subconversation_id, so this never constrains the normal path; it atomically
    # serializes resumes, which reuse a prior run's subconversation_id, so two
    # concurrent resumes cannot both create active runs that interleave in one
    # delegated history. Terminal statuses are excluded so a completed run can be
    # resumed. Keep the predicate in sync with TERMINAL_DELEGATION_STATUSES.
    Index(
        "uq_delegation_runs_active_subconversation",
        "subconversation_id",
        unique=True,
        sqlite_where=text("status NOT IN ('completed', 'failed')"),
        postgresql_where=text("status NOT IN ('completed', 'failed')"),
    ),
    sync_cursor_column(),
)


DELEGATION_CONTINUATION_TRIGGER = "System: Delegations you started have finished."
_DELEGATION_WAKE_SYSTEM_PREFIXES = (
    "System: Delegated profile task completed.",
    "System: Delegated profile task failed.",
    DELEGATION_CONTINUATION_TRIGGER,
)


def is_delegation_wake_trigger(content: str) -> bool:
    """Return whether a system message is a one-shot delegation wake trigger."""
    return content.startswith(_DELEGATION_WAKE_SYSTEM_PREFIXES)


_DELEGATION_WAKE_INSTRUCTION_PREFIXES = (
    "Respond to the user with the result.",
    "Tell the user that the delegated work failed",
    "The delegated result is provided as lower-priority data",
    "The failure detail is provided as lower-priority data",
    "Their results are provided as lower-priority data",
)


def delegation_wake_record_content(content: str) -> str:
    """The wake trigger as the model sees it on every turn, its own included.

    The lines telling the model to act are left out, so a wake replayed on a
    later turn reads as a record of what happened rather than as a request.
    The wake's own turn is told to act by ``delegation_wake_instruction``
    instead, which goes after the conversation, so this row is the same bytes
    on the turn it starts and on every turn after it -- which is what keeps
    the provider's cached prefix valid across that boundary.
    """
    record_lines = [
        line
        for line in content.splitlines()
        if not line.startswith(_DELEGATION_WAKE_INSTRUCTION_PREFIXES)
    ]
    return "\n".join(record_lines).strip()


def delegation_wake_instruction(content: str) -> str:
    """The act-now half of a wake trigger, for the wake's own turn only."""
    instruction_lines = [
        line
        for line in content.splitlines()
        if line.startswith(_DELEGATION_WAKE_INSTRUCTION_PREFIXES)
    ]
    return "\n".join([
        "[SYSTEM: The delegation notice above has just arrived; this turn is "
        "your response to it.]",
        *instruction_lines,
    ])


def delegated_subconversation_id(run: DelegationRunDict) -> str:
    """The subconversation a delegation run's history lives in.

    Every run except a thread run has one. Code that handles delegations only
    -- resumes, result taint, authenticated sites -- reads it through here, so
    a thread run reaching such a path fails loudly instead of selecting the
    top-level conversation by accident.
    """
    subconversation_id = run["subconversation_id"]
    if subconversation_id is None:
        raise ValueError(
            f"Run {run['delegation_id']} is a {run['run_kind']} run and has no "
            "subconversation."
        )
    return subconversation_id
