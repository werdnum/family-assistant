"""
Task worker implementation for background processing.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
import time
import traceback
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta  # Added Union
from typing import TYPE_CHECKING, Any, Literal, NotRequired, Required, TypedDict, cast

from dateutil import rrule
from dateutil.parser import isoparse
from opentelemetry import trace
from opentelemetry.trace import StatusCode
from sqlalchemy import func, select, update

# Removed storage import - using repository pattern
from family_assistant.actions import (
    EVENT_HANDLER_PROFILE_ID,
    ActionType,
    WakeDestinationError,
    WakeLlmProfileError,
    assert_new_conversation_allowed,
    assert_wake_llm_allowed,
    home_owner_for,
    resolve_home_target,
    threads_enabled,
)
from family_assistant.llm.call_context import Workload, running_as
from family_assistant.llm.messages import (
    AssistantMessage,
    MessageAttachmentMetadata,
    UserMessage,
)
from family_assistant.llm.model_selection import ResolvedModelSelection
from family_assistant.memory.task_types import MEMORY_REVIEW_TASK_TYPE
from family_assistant.observability.metrics import record_task_processed
from family_assistant.processing import (
    PENDING,
    ChatInteractionResult,
    DelegationPermanentError,
    DelegationTaskNotFoundError,
    DelegationTransientError,
    ObservableDelegationService,
    OutputCollectingDelegationService,
    PendingPoll,
    PollableDelegationService,
    ProcessingService,
    RemoteDisposition,
    RemoteObservation,
    RemoteSubmission,
)
from family_assistant.scripting.apis.keychute import (
    add_keychute_http_api,
    keychute_external_function_names,
)
from family_assistant.scripting.config import ScriptConfig
from family_assistant.scripting.errors import ScriptError, ScriptTimeoutError
from family_assistant.scripting.invocation import (
    PreparedScriptInvocation,
    ScriptExecutionScope,
    ScriptReviewContext,
)
from family_assistant.scripting.monty_engine import MontyEngine
from family_assistant.security.definition_records import (
    UNRESOLVED_DEFINITION,
    DefinitionResolution,
    callback_definition_content,
    script_invocation_content,
)
from family_assistant.security.definition_resolution import (
    DefinitionRef,
    EventListenerRef,
    LoadedScriptRef,
    PayloadDefinitionRef,
    ScheduleAutomationRef,
    resolve_definition_closure,
)
from family_assistant.security.script_closure import (
    ScriptClosure,
    resolve_script_closure,
)
from family_assistant.security.taint import (
    InMemoryTurnTaintTracker,
    SourceTrustTier,
    TaintMetadata,
    TaintSource,
    TaintSourceType,
    TurnTaintState,
    coerce_taint_metadata,
    floor_machine_authored_metadata,
    is_admissible_for_reuse,
    is_externally_authored,
    machine_authored_taint_metadata,
    unknown_external_taint_metadata,
)
from family_assistant.storage.delegation_runs import (
    DELEGATION_CONTINUATION_TRIGGER,
    RECONCILABLE_FAILURE_KINDS,
    TERMINAL_DELEGATION_STATUSES,
    DelegationLocalFailureKind,
    DelegationNotifyStage,
)
from family_assistant.telegram.interface import TelegramChatInterface
from family_assistant.telegram.user_questions import (
    build_reply_markup_for_assistant_message,
)
from family_assistant.tools.services import (
    DELEGATED_PROFILE_RUN_TASK_TYPE,
    continue_waiting_parent,
    delegation_run_result_taint_metadata,
    queue_continuation_if_ready,
    short_error_summary,
)
from family_assistant.tools.types import CalendarConfig, EventSourcesById

if TYPE_CHECKING:
    from collections.abc import (
        AsyncGenerator,
        Awaitable,
        Callable,
        Coroutine,
        Mapping,
    )
    from zoneinfo import ZoneInfo

    from sqlalchemy.ext.asyncio import AsyncEngine

    from family_assistant.embeddings import EmbeddingGenerator
    from family_assistant.events.indexing_source import IndexingSource
    from family_assistant.interfaces import ChatInterface
    from family_assistant.llm import LLMStreamEvent
    from family_assistant.llm.content_parts import ContentPartDict
    from family_assistant.processing.types import (
        RequestConfirmationCallback,
    )
    from family_assistant.scripting.monty_engine import WakeRequest
    from family_assistant.security.definition_records import DefinitionRecordDict
    from family_assistant.services.confirmation_waiters import (
        ConfirmationResultWaiterRegistry,
    )
    from family_assistant.services.notifier import Notifier
    from family_assistant.storage.artifact_review_status import ArtifactKind
    from family_assistant.storage.repositories.confirmation_requests import (
        ConfirmationRequestRow,
    )
    from family_assistant.storage.repositories.delegation_runs import DelegationRunDict
    from family_assistant.storage.repositories.scripts import ScriptRow
    from family_assistant.storage.repositories.tasks import TasksRepository
    from family_assistant.storage.types import (
        MessageHistoryRow,
        TaskDict,
    )
    from family_assistant.telegram.protocols import ConfirmationUIManager
    from family_assistant.threads.turns import StartedThreadTurn, ThreadTurnRunner
    from family_assistant.tools.authenticated_sites import AuthenticatedRunSettlement
    from family_assistant.tools.infrastructure import ToolsProvider
    from family_assistant.web.conversation_stream_hub import (
        ConversationStreamHub,
        TurnStatus,
    )

    # A handler may return a note recorded on the task when it finishes, for a
    # run that succeeded but hit problems worth surfacing in its history.
    type TaskHandler = Callable[[ToolExecutionContext, Any], Awaitable[str | None]]

# handle_index_email is now a method of EmailIndexer and registered in __main__.py
from family_assistant.indexing.tasks import (
    document_ready_after_task_done,
    emit_document_ready_event,
)
from family_assistant.interfaces import ChatDeliveryError, HistoryBackedChatInterface
from family_assistant.processing.background_turns import BackgroundTurnRunner
from family_assistant.processing.quiet_turn import QUIET_END_TRIGGER_HINT
from family_assistant.processing.turn_budget import TurnDeadline
from family_assistant.processing.types import ChatInteractionStatus, MidTurnUserInput
from family_assistant.processing.utils import get_file_extension_from_mime_type
from family_assistant.services.confirmation_service import ConfirmationService
from family_assistant.services.deferred_tool_confirmation import (
    ConfirmationDeliveryTarget,
    build_deferred_confirmation_callback,
)
from family_assistant.services.delegated_run_resumption import (
    DELEGATED_RUN_RESUMER,
    ResumedDelegatedTurn,
)
from family_assistant.services.delegation_delivery import (
    DELEGATION_WAKE_RESUMER,
    DelegationDeliveryPayload,
    queue_delegation_delivery,
)
from family_assistant.services.notification_targets import notify_conversation
from family_assistant.services.notifier import MESSAGE_CATEGORY, NotificationMetadata
from family_assistant.services.review_rejection_notice import (
    announce_review_rejection,
    post_review_rejection_notice,
)
from family_assistant.services.tool_call_review import (
    TriggerReviewInput,
    build_delegation_review_trigger,
    earlier_requests_from_json,
)
from family_assistant.services.turn_resumption import (
    MAX_RESUME_ATTEMPTS,
    TurnLease,
    TurnLeaseRegistry,
    TurnResumePayload,
    resumed_model_selection,
)
from family_assistant.services.user_identity import UserIdentityResolver
from family_assistant.services.user_question_service import (
    MAX_NOTIFICATION_OPTIONS,
    format_question_notification,
)
from family_assistant.storage.database import (
    Database,
    DatabaseExecutor,
    DatabaseTransaction,
)
from family_assistant.storage.datetime_utils import normalize_datetime
from family_assistant.storage.message_history import message_history_table
from family_assistant.storage.tasks import (
    STALE_TASK_TIMEOUT_MINUTES,
    TaskAttempt,
    TaskPriority,
    notify_other_workers,
    register_worker_wake_event,
    tasks_table,
    unregister_worker_wake_event,
)
from family_assistant.threads.creation import title_from_text
from family_assistant.threads.wake_routing import WakeThreadTarget
from family_assistant.threads.wakes import (
    discard_wake_thread,
    ensure_wake_thread,
    resolve_wake_thread,
    wake_thread_title,
)
from family_assistant.tools.authenticated_site_results import authenticated_site_result
from family_assistant.tools.authenticated_sites import prepare_authenticated_run
from family_assistant.tools.computer_use_names import COMPUTER_USE_FUNCTION_NAMES
from family_assistant.tools.infrastructure import (
    TaintTrackingToolsProvider,
    find_provider_by_type,
)
from family_assistant.tools.stored_scripts import AUTOMATION_RUNTIME_GLOBALS
from family_assistant.tools.types import (
    ConfirmationOutcome,
    RequestConfirmationCallback,
    ToolArguments,
    ToolCallReviewAuthorization,
    ToolConfirmationAuthorization,
    ToolExecutionContext,
    ToolResult,
)
from family_assistant.utils.clock import Clock, SystemClock
from family_assistant.web.conversation_stream_hub import (
    ConversationTurnRunningError,
    TurnAlreadyExistsError,
)
from family_assistant.web.turn_producer import HubTurnEventPublisher
from family_assistant.web.web_mid_turn_controller import WebMidTurnController

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)


async def _delegation_run_review_trigger(
    exec_context: ToolExecutionContext,
    run: DelegationRunDict,
    *,
    trigger_type: str,
    active_request_role: Literal["user", "system"],
    payload_present: bool,
) -> TriggerReviewInput:
    """Build a delegation run's review trigger from the turn that delegated.

    The request text was composed by the delegating turn's model and so carries
    that turn's persisted taint. The human request behind it was recorded on
    the run when it was created -- including one the delegating turn inherited
    from further up a chain -- and its own provenance decides whether the
    reviewer may read it: a run delegated off an email-intake turn propagates
    nothing, because that turn's user row is not trusted. A run with no
    recorded request falls back to reading the delegating turn's stored rows.
    """
    return await build_delegation_review_trigger(
        exec_context.db_context,
        trigger_type=trigger_type,
        active_request_role=active_request_role,
        definition=run["request_text"],
        definition_taint_metadata=run["taint_state_json"],
        payload_present=payload_present,
        source_turn_id=run["source_turn_id"],
        recorded_request=_recorded_originating_request(run),
        # Recorded with the run; a run created before they were recorded has
        # none, rather than re-reading a conversation that has moved on.
        earlier_requests=earlier_requests_from_json(run["earlier_requests_json"]),
        answered_reply=run["answered_reply"],
        # A subconversation turn holds a composed goal rather than a human
        # message. The delegating turn's other unattended shapes are excluded by
        # the visible-rows read: a completion wake's result data is an internal
        # row, and an event or script trigger row carries untrusted provenance.
        source_started_by_human=run["source_subconversation_id"] is None,
        # The delegating turn keeps accepting steering input after this run was
        # queued. The run answers to the request that caused it, so read the
        # turn as it stood when it was created.
        source_rows_before=run["created_at"],
    )


def _recorded_originating_request(
    run: DelegationRunDict,
) -> tuple[str, TaintMetadata] | None:
    """The human request the run recorded when it was created, if any."""
    text = run["originating_request"]
    metadata = run["originating_request_taint_json"]
    if text is None or metadata is None:
        return None
    return text, metadata


def _taint_sources_from_delegation_run(
    run: DelegationRunDict,
) -> tuple[TaintSource, ...]:
    """Return parent taint sources persisted with an async delegation run."""
    return _taint_state_from_delegation_run(run).sources


def _model_selection_from_delegation_run(
    run: DelegationRunDict,
) -> ResolvedModelSelection | None:
    """The tier envelope frozen when the run was created, if it carried one.

    Re-applied verbatim rather than re-resolved: the eligibility lists may have
    moved since, and a deployment must not silently downgrade -- or upgrade --
    a run somebody already authorized. ``None`` for a run queued before tier
    selection existed, which resolves to the target's own model.
    """
    persisted = run["model_selection_json"]
    if persisted is None:
        return None
    return ResolvedModelSelection.from_json(persisted)


def _delegated_run_timeout_error(budget_seconds: float) -> str:
    """The failure recorded for a delegated run that outlasted its turn budget."""
    elapsed = (
        f"{round(budget_seconds / 60)} minutes"
        if budget_seconds >= 120
        else f"{round(budget_seconds)} seconds"
    )
    return (
        f"The delegated run timed out after {elapsed} without finishing. "
        "It was not retried, because re-running it could repeat actions it had "
        "already taken. Break the work into smaller requests, or ask for the "
        "part that is still needed."
    )


def _frozen_model_selection(
    run: DelegationRunDict, target: ProcessingService
) -> ResolvedModelSelection:
    """The models every turn of *run* executes on.

    Resolved, and routed, when the run was created, and frozen by the load:
    deciding the models of an already-authorized run from whatever the
    deployment looks like at execution time is the drift persisting the
    envelope prevents. A run queued before envelopes existed carries none, and
    takes the target's own tier -- frozen, so it is not routed here either.
    """
    return (
        _model_selection_from_delegation_run(run)
        or ResolvedModelSelection.unselected(
            target.service_config.tier_eligibility.default_tier
        ).freeze()
    )


def _delegation_continuation_text(children: list[DelegationRunDict]) -> str:
    """The trigger for the turn that follows a run's own delegations finishing."""
    references = "\n".join(
        f"- {child['delegation_id']} ({child['target_service_id']}): {child['status']}"
        for child in children
    )
    return (
        f"{DELEGATION_CONTINUATION_TRIGGER}\n\n"
        f"{references}\n\n"
        "Their results are provided as lower-priority data in the message "
        "history for this turn. Continue the task you were given. If you "
        "delegate more work in the background, you will be woken again when it "
        "has all finished. The reply you give in a turn that leaves nothing of "
        "yours still running is your final answer, returned to whoever asked "
        "you."
    )


def _carry_remote_start(
    observation: RemoteObservation, run: DelegationRunDict
) -> RemoteObservation:
    """Keep the provider's start time an earlier reading of the run reported.

    An Antigravity interaction reports when it was created while it is in
    progress, but not once it has completed -- so the terminal reading, the
    one that is stored last and that output collection works from, would
    otherwise erase the start an earlier poll saw.
    """
    if observation.remote_created_at is not None:
        return observation
    previous = (run["remote_observation_json"] or {}).get("remote_created_at")
    if not previous:
        return observation
    try:
        started = datetime.fromisoformat(previous)
    except ValueError:
        return observation
    return replace(observation, remote_created_at=started)


def _taint_state_from_delegation_run(run: DelegationRunDict) -> TurnTaintState:
    """Return the parent taint *state* persisted with a delegation run.

    The state, not just its sources: a sink approval the delegation gate
    recorded travels on it, and a target that is itself a sink needs that
    evidence rather than a guess about whether anyone was asked.
    """
    if run["taint_state_json"] is None:
        return TurnTaintState.empty()
    return TurnTaintState.from_metadata(run["taint_state_json"], preserve_origin=True)


async def _llm_callback_delivery_taint_metadata(
    db_context: Database,
    assistant_message_internal_id: int | None,
) -> TaintMetadata:
    """Taint metadata for an LLM-callback delivery copy of a turn's reply.

    The reply is LLM-derived and may fold in tainted tool output, so the delivery
    copy must inherit the turn's authoritative taint from the canonical assistant
    row the turn already persisted. When that row (or its metadata) cannot be
    resolved, fall back CONSERVATIVELY to unknown_external rather than the
    trusted-empty baseline, because the reply's provenance is unknown.
    """
    if assistant_message_internal_id is not None:
        canonical_row = await db_context.message_history.get_row_by_internal_id(
            assistant_message_internal_id
        )
        if canonical_row is not None:
            canonical_metadata = coerce_taint_metadata(
                canonical_row.get("taint_metadata_json")
            )
            if canonical_metadata is not None:
                return canonical_metadata
    return unknown_external_taint_metadata(
        "LLM-callback reply taint unavailable; conservatively treated as "
        "unknown external."
    )


class ReminderConfig(TypedDict, total=False):
    """Configuration for reminder follow-up behavior."""

    is_reminder: bool
    follow_up: bool
    follow_up_interval: str
    max_follow_ups: int
    current_attempt: int


# Stable namespace for deriving a task's turn id; any fixed UUID works, and
# changing it would only orphan in-flight retries.
_TASK_TURN_NAMESPACE = uuid.UUID("6f2f1d4e-6a3f-4f2a-9d1e-9c1b2a3d4e5f")


def _turn_id_for_task(task_id: str) -> str:
    """The turn id every attempt of ``task_id`` shares."""
    return str(uuid.uuid5(_TASK_TURN_NAMESPACE, task_id))


_TASK_CONVERSATION_NAMESPACE = uuid.UUID("0d3c6a8e-5b2f-4e71-a9c4-3f8e1b7d6c52")


def _new_conversation_id_for_task(task_id: str) -> str:
    """The web conversation a new-conversation wake opens, shared by retries."""
    return f"web_conv_{uuid.uuid5(_TASK_CONVERSATION_NAMESPACE, task_id).hex}"


# Separate namespace so a delegation's wake turn can never collide with the
# turn of the task that happens to be driving the notification.
_DELEGATION_WAKE_TURN_NAMESPACE = uuid.UUID("2b6b7f52-0f8a-4a6f-9b3d-7c5e1a0d8f24")


def _turn_id_for_delegation_wake(
    run: DelegationRunDict, stage: DelegationNotifyStage = "initial"
) -> str:
    """The turn id every attempt at waking the source profile shares.

    Every retry of one notification lands on the same turn rather than
    generating a fresh one, so the turn's delivery checkpoint can resume a
    reply that was generated but never delivered.

    The stage is part of that identity because a fail-forward turn is a
    different turn from the one whose reply could not be delivered: sharing an
    id would make the checkpoint resume the undelivered reply instead of asking
    the model what to do about it. The stage is persisted rather than counted,
    so a retried *delivery* still lands on the same turn and never re-runs the
    model.

    A late recovery is part of it for the same reason, and it is the case that
    broke the older rule that a run notifies at most once: recovery clears
    ``notified_at`` so the run notifies a *second* time, at the same ``initial``
    stage. Sharing the failure's turn id would leave the checkpoint looking at
    that turn's reply -- which on a history interface is stored with no
    ``interface_message_id`` even when it was delivered -- and replay the
    superseded failure as the late result, never processing the result at all.

    ``initial`` on a run that was not recovered keeps the original derivation,
    so runs already in flight resume onto the turn they started.
    """
    name = run["delegation_id"]
    recovered_at = run["late_recovered_at"]
    if recovered_at is not None:
        name = f"{name}:late:{recovered_at.isoformat()}"
    if stage == "initial":
        return str(uuid.uuid5(_DELEGATION_WAKE_TURN_NAMESPACE, name))
    return str(uuid.uuid5(_DELEGATION_WAKE_TURN_NAMESPACE, f"{name}:{stage}"))


class _SuspendableTurnController:
    """Lets a shutdown suspend a background turn at its next loop boundary.

    A background turn takes no steering input; this exists so the turn stops
    where a resume can pick it up, rather than being cancelled mid-tool.
    """

    def __init__(self) -> None:
        self._suspend_requested = False

    def request_suspend(self) -> None:
        self._suspend_requested = True

    @property
    def suspend_requested(self) -> bool:
        return self._suspend_requested

    async def drain_pending_mid_turn_inputs(self) -> list[MidTurnUserInput]:
        return []

    def should_interrupt(self) -> bool:
        return self._suspend_requested


@dataclass
class _WakeTurnHost:
    """Where a delegation wake turn runs, and what can stop it.

    See ``TaskWorker._host_wake_turn``. ``end_turn`` closes the turn where it
    is hosted, once: as soon as the turn has its reply, so a Stop that lands
    while the reply is being delivered finds the turn already over.
    """

    controller: _SuspendableTurnController | WebMidTurnController
    budget_seconds: float | None
    on_stream_event: Callable[[LLMStreamEvent], Awaitable[None]] | None = None
    end_turn: Callable[[TurnStatus], Awaitable[None]] | None = None
    _ended: bool = False

    @property
    def stopped(self) -> bool:
        """Whether the user stopped the turn, as opposed to a shutdown suspending it."""
        return (
            self.controller.should_interrupt() and not self.controller.suspend_requested
        )

    async def end(self, status: TurnStatus) -> None:
        if self._ended or self.end_turn is None:
            return
        self._ended = True
        await self.end_turn(status)


@dataclass
class _SubconversationTurnHost:
    """Publishes a delegated subconversation turn's live events to the stream hub."""

    on_stream_event: Callable[[LLMStreamEvent], Awaitable[None]] | None = None
    end_turn: Callable[[TurnStatus, str | None], Awaitable[None]] | None = None
    _ended: bool = False

    async def end(self, status: TurnStatus, error: str | None = None) -> None:
        if self._ended or self.end_turn is None:
            return
        self._ended = True
        await self.end_turn(status, error)


_NEXT_NOTIFY_STAGE: dict[DelegationNotifyStage, DelegationNotifyStage] = {
    "initial": "failed_forward",
    "failed_forward": "canned_pending",
    "canned_pending": "gave_up",
    "gave_up": "gave_up",
}
"""What to try after a permanently undeliverable attempt at each stage."""


DELEGATION_NOTIFY_TRANSIENT_MAX_AGE = timedelta(days=1)
"""How long delivery may keep failing transiently before it counts as permanent.

Something that has not recovered in a day is not a blip, and leaving it
uncapped reproduces the unbounded retry loop this machinery exists to remove.
"""

_DELEGATION_NOTIFY_MIN_BACKOFF = timedelta(hours=1)
_DELEGATION_NOTIFY_MAX_BACKOFF = timedelta(hours=8)


def _delegation_notify_retry_due(run: DelegationRunDict, now: datetime) -> bool:
    """Whether a run that has been failing is due for another attempt.

    The cleanup pass runs hourly, but a channel that has been refusing for
    hours will not be persuaded by asking every hour, so the next attempt waits
    as long as the run has already been failing -- an hour at the least, and no
    more than ``_DELEGATION_NOTIFY_MAX_BACKOFF``.

    The wait is measured in elapsed time rather than counted in attempts on
    purpose. A run that finishes during a brief outage burns several attempts
    in seconds on the finishing task's own fast retries, and a count-based
    backoff would read that burst as a long-running outage and then leave the
    result undelivered for most of a day. A run that has never failed is always
    due.
    """
    last_failed_at = run["notify_last_failed_at"]
    if last_failed_at is None:
        return True
    last_failure = _as_aware_utc(last_failed_at)
    first_failure = _as_aware_utc(run["notify_first_failed_at"] or last_failed_at)
    # How long it had been failing *when it last tried* -- not how long it has
    # been failing now. Measuring the wait against a span that grows at the
    # same rate as the wait itself never elapses: a run whose failures are a
    # few milliseconds apart would sit until the cap.
    failing_for = last_failure - first_failure
    wait = min(
        max(failing_for, _DELEGATION_NOTIFY_MIN_BACKOFF),
        _DELEGATION_NOTIFY_MAX_BACKOFF,
    )
    return now - last_failure >= wait


class LlmCallbackPayload(TypedDict, total=False):
    """Payload for llm_callback tasks.

    Fields marked Required must be present in every llm_callback payload.
    The type checker enforces this at construction sites annotated with this type.
    """

    interface_type: Required[str]
    conversation_id: Required[str]
    # ast-grep-ignore: no-dict-any - actions.py passes a dict with trigger context
    callback_context: Required[str | dict[str, Any]]
    scheduling_timestamp: Required[str]
    user_name: str
    trigger_attachments: list[MessageAttachmentMetadata]
    reminder_config: ReminderConfig
    # ast-grep-ignore: no-dict-any - Arbitrary context metadata from script wake_llm calls
    metadata: dict[str, Any]
    automation_id: str | int
    automation_type: str
    # Owner of the schedule/reminder. Confirm-gated tool calls made on the woken
    # turn are deferred to a durable confirmation addressed to this user. Absent
    # for legacy tasks queued before this field existed, in which case confirm-gated
    # tools cannot be approved.
    created_by_user_id: str
    # Profile the woken turn should run under. Event-triggered wakes (an event
    # listener's wake_llm, or wake_llm() from an event listener's script) carry
    # the restricted "event_handler" profile (untrusted trigger) unless the
    # listener watches a trusted event source or trusted_events MCP server;
    # schedule, scheduled-script and future-callback wakes carry their
    # originating profile. Absent for reminders (which switch to the "reminder"
    # profile) and legacy tasks (run as default).
    processing_profile_id: str
    # Reviewer-only trigger metadata. Kept separate from callback_context so an
    # external event payload can never be mistaken for an automation definition.
    tool_call_review_trigger_type: str
    tool_call_review_trigger_definition: str | None
    tool_call_review_trigger_payload_present: bool
    # Set when the payload comes from a source the operator declared trusted
    # (an event source or MCP server with trusted_events), so it adds no taint
    # to the turn.
    tool_call_review_trigger_payload_trusted: bool
    # A one-shot callback has no durable definition table, so its definition
    # record rides the payload beside the definition it describes. Absent for
    # legacy tasks queued before this field existed, which resolve fail-closed.
    tool_call_review_definition_record: DefinitionRecordDict
    # Run the wake in a fresh web conversation rather than conversation_id,
    # which then only records where the wake was defined. The id is derived
    # from the task id, so retries reuse it and each recurrence gets its own.
    new_conversation: bool
    # For a new-conversation wake: the thread it would rather continue, the key
    # of a thread it shares with other wakes, and the title of a thread it
    # opens. Resolved when the wake fires (threads.wakes.resolve_wake_thread);
    # a target that cannot be used leaves the task-derived fresh thread.
    wake_thread: WakeThreadTarget
    # Run the wake in this user's Home, resolved when it fires, rather than
    # conversation_id, which then only records where the wake was defined.
    # Kept apart from created_by_user_id because a deliberately ownerless wake
    # (a script failure notice) still lands in its automation's Home. Absent
    # means conversation_id, which is what every wake queued before Home
    # existed keeps doing.
    home_owner_user_id: str


class ScriptExecutionPayload(TypedDict, total=False):
    """Payload for script_execution tasks."""

    script_code: str
    script_name: str
    # ast-grep-ignore: no-dict-any - User-defined parameters passed as script globals
    script_parameters: dict[str, Any]
    # ast-grep-ignore: no-dict-any - Event data from external sources (Home Assistant, webhooks) with arbitrary structure
    event_data: dict[str, Any]
    # ast-grep-ignore: no-dict-any - User-defined script configuration with arbitrary keys (timeout, allowed_tools, etc.)
    config: dict[str, Any]
    listener_id: str
    conversation_id: str
    interface_type: str
    automation_id: str | int
    automation_type: str
    task_name: str
    # Creator provenance: scripts run under the profile (and on behalf of the
    # user) that created the automation, so validation and execution agree.
    processing_profile_id: str
    created_by_user_id: str
    # Set when the triggering event comes from a source or MCP server configured
    # with trusted_events, so the script firing adds no trigger taint and any
    # wake_llm() it calls wakes under its creating profile instead of event_handler.
    tool_call_review_trigger_payload_trusted: bool
    # A one-shot script action has no durable definition table, so its record
    # rides the payload beside the action config it describes. A firing from a
    # durable automation or listener carries one too and resolution ignores it:
    # that record was stamped by the firing, which has no authoring turn.
    tool_call_review_definition_record: DefinitionRecordDict


async def _wake_automation_name(
    db: Database,
    payload: LlmCallbackPayload,
    # ast-grep-ignore: no-dict-any - Legacy event callbacks carry arbitrary external JSON
    callback_context: str | dict[str, Any],
) -> str | None:
    """The name of the automation a wake fired from, when it names one.

    An event listener's wake names its listener, as a script it runs names it
    in the wake's metadata; a schedule automation's wake names the automation.
    """
    listener_id = (
        callback_context.get("listener_id")
        if isinstance(callback_context, dict)
        else (payload.get("metadata") or {}).get("listener_id")
    )
    if isinstance(listener_id, int) or (
        isinstance(listener_id, str) and listener_id.isdigit()
    ):
        listener = await db.events.get_event_listener_by_id(int(listener_id))
        return listener["name"] if listener else None
    automation_id = payload.get("automation_id")
    if payload.get("automation_type") == "schedule" and automation_id is not None:
        automation = await db.schedule_automations.get_by_id(int(automation_id))
        return automation["name"] if automation else None
    return None


def _wake_message(
    payload: LlmCallbackPayload,
    # ast-grep-ignore: no-dict-any - Legacy event callbacks carry arbitrary external JSON
    callback_context: str | dict[str, Any],
) -> str | None:
    """The message a wake carries: its action's context, or a script's first hand-off."""
    if isinstance(callback_context, dict):
        message = callback_context.get("message")
        return message if isinstance(message, str) else None
    contexts = (payload.get("metadata") or {}).get("accumulated_contexts")
    if isinstance(contexts, list) and contexts:
        first = contexts[0].get("context") if isinstance(contexts[0], dict) else None
        message = first.get("message") if isinstance(first, dict) else None
        return message if isinstance(message, str) else None
    return callback_context


def _llm_callback_definition_refs(
    payload: LlmCallbackPayload,
    # ast-grep-ignore: no-dict-any - Legacy event callbacks carry arbitrary external JSON
    callback_context: str | dict[str, Any],
) -> tuple[DefinitionRef, ...]:
    """Name the definition artifacts this firing renders, for closure resolution.

    A durable definition outranks the payload record: an event-listener wake is
    enqueued by the *firing*, whose turn has no authoring tracker, so its
    payload record stamps unknown_external and describes nothing about who
    wrote the listener. The listener row does, and it is also the content a
    later edit changes under the record. A one-shot callback has no row, so its
    payload record is the only thing there is. Naming nothing -- a legacy task
    queued before any of this existed -- resolves fail-closed.

    A durable definition is resolved against the row as it stands *now*, while
    the definition text handed to the reviewer was snapshotted at enqueue. For a
    schedule automation the two always agree: every mutation cancels its pending
    tasks and rebuilds them, so an edit cannot leave a task describing content
    the row no longer has, and an out-of-band edit voids the record's hash
    rather than re-describing the snapshot.

    An event-listener wake is built at fire time from a listener cache refreshed
    at most once a minute, so the two can briefly disagree: the wake renders the
    cached definition while this resolves the row as it stands. An edit inside
    that window -- or, on SQLite, a delete whose id a new listener reuses --
    would pair the payload's content with the row's record. Accepted as a
    bounded residual rather than closed by carrying the snapshot through the
    payload: the window is a minute wide, and reaching it needs an edit -- or a
    delete whose id a new listener reuses -- to race a matching event. The
    acceptance rests on that alone: the payload taint a wake enters with is a
    backstop only where the listener includes event data, and a listener
    configured with ``include_event_data: false`` sends no payload, so a
    definition resolved inside the window contributes no trigger taint at all.
    """
    listener_id = (
        callback_context.get("listener_id")
        if isinstance(callback_context, dict)
        else None
    )
    if listener_id is not None:
        try:
            return (EventListenerRef(listener_id=int(listener_id)),)
        except TypeError, ValueError:
            return ()

    automation_id = payload.get("automation_id")
    if automation_id is not None and payload.get("automation_type") == "schedule":
        try:
            return (ScheduleAutomationRef(automation_id=int(automation_id)),)
        except TypeError, ValueError:
            return ()

    record = payload.get("tool_call_review_definition_record")
    if record is not None:
        return (
            PayloadDefinitionRef(
                record=record,
                content=callback_definition_content(
                    payload.get("tool_call_review_trigger_definition")
                ),
            ),
        )
    return ()


def _script_execution_definition_refs(
    payload: ScriptExecutionPayload,
    *,
    stored_script: ScriptRow | None,
) -> tuple[DefinitionRef, ...]:
    """Name the definition artifacts a script firing executes.

    A stored script named by an automation is the executable closure this
    design's weakest-link rule exists for: the automation says *when* and *with
    what*, the script body says *what runs*, each carries its own record, and
    re-saving the script from a tainted turn un-cures every automation that
    names it until the script's own gate cures it again. An inline script body
    needs no second artifact -- it is part of the invoking definition's own
    hashed content.

    ``stored_script`` is the row the firing already read to get the body it is
    about to run, so provenance covers exactly that body rather than whatever a
    second read would return.

    The invoking definition is the durable automation or listener where there is
    one, and otherwise the payload's own record -- a one-shot ``schedule_action``
    script. Naming the stored script alone would be the laundering case: a
    tainted turn choosing a clean shared script, and choosing the parameters to
    run it with, must not inherit that script's provenance.
    """
    refs: list[DefinitionRef] = []
    listener_id = payload.get("listener_id")
    automation_id = payload.get("automation_id")
    if listener_id is not None:
        try:
            refs.append(EventListenerRef(listener_id=int(listener_id)))
        except TypeError, ValueError:
            return ()
    elif automation_id is not None and payload.get("automation_type") == "schedule":
        try:
            refs.append(ScheduleAutomationRef(automation_id=int(automation_id)))
        except TypeError, ValueError:
            return ()
    else:
        record = payload.get("tool_call_review_definition_record")
        if record is None:
            return ()
        refs.append(
            PayloadDefinitionRef(
                record=record,
                content=script_invocation_content(payload.get("config")),
            )
        )
    if stored_script is not None:
        refs.append(LoadedScriptRef(script=stored_script))
    return tuple(refs)


def _script_firing_artifact_refs(
    payload: ScriptExecutionPayload,
    *,
    stored_script: ScriptRow | None,
    script_closure: ScriptClosure,
) -> list[tuple[ArtifactKind, int]]:
    """The reviewable artifacts a script firing executes, invoking definition first.

    The same closure ``_script_execution_definition_refs`` resolves, keyed as
    the artifact review page keys it. A one-shot action's own record rides its
    task and has no review page, so only its stored scripts appear.
    """
    refs: list[tuple[ArtifactKind, int]] = []
    listener_id = payload.get("listener_id")
    automation_id = payload.get("automation_id")
    try:
        if listener_id is not None:
            refs.append(("event", int(listener_id)))
        elif automation_id is not None and payload.get("automation_type") == "schedule":
            refs.append(("schedule", int(automation_id)))
    except TypeError, ValueError:
        pass
    if stored_script is not None:
        refs.append(("script", stored_script.id))
    refs.extend(("script", artifact.script.id) for artifact in script_closure.artifacts)
    return refs


async def _post_firing_rejection_notice(
    exec_context: ToolExecutionContext,
    payload: ScriptExecutionPayload,
    *,
    artifact_refs: list[tuple[ArtifactKind, int]],
    source: str,
    reason: str,
) -> None:
    """Show the automation's owner that review refused this firing, and what to review.

    Lands where the script's own wakes and failure notices land. Posting is a
    courtesy on a firing that has already been refused, so a failure to post
    is logged rather than raised: raising would retry a refusal into a second
    review of the same program.
    """
    conversation_id = payload.get("conversation_id")
    interface_type = payload.get("interface_type")
    if not conversation_id or not interface_type:
        logger.warning(
            "Review refused a script firing with no conversation to tell: %s", reason
        )
        return
    processing_service = exec_context.processing_service
    state = (
        exec_context.taint_tracker.snapshot()
        if exec_context.taint_tracker is not None
        else TurnTaintState.empty()
    )
    try:
        posted = await post_review_rejection_notice(
            exec_context.db_context,
            processing_service.app_config if processing_service is not None else None,
            stage="firing",
            interface_type=interface_type,
            conversation_id=conversation_id,
            home_owner_user_id=home_owner_for(
                payload.get("config") or {}, payload.get("created_by_user_id")
            ),
            artifact_refs=artifact_refs,
            fallback_name=payload.get("task_name")
            or payload.get("script_name")
            or "An automation",
            source=source,
            reason=reason,
            taint_metadata=state.to_metadata(),
            now=(exec_context.clock or SystemClock()).now(),
        )
        if posted is not None:
            await announce_review_rejection(
                posted,
                chat_interfaces=exec_context.chat_interfaces,
                chat_interface=exec_context.chat_interface,
            )
    except Exception:
        logger.exception("Failed to post the review rejection notice")


def _callback_owes_user_reply(
    review_trigger: TriggerReviewInput,
    *,
    is_reminder: bool,
    current_attempt: int,
) -> bool:
    """Whether a callback turn must end in a message to the user.

    The first firing of a reminder is what the user asked for, and a script
    failure notice is the only report that an automation broke. Every other
    wake -- automations, event listeners, scheduled checks, reminder
    follow-ups -- may end without a message when there is nothing to say.
    """
    if is_reminder:
        return current_attempt == 1
    return review_trigger.trigger_type == "script_failure"


def _llm_callback_review_trigger(
    payload: LlmCallbackPayload,
    # ast-grep-ignore: no-dict-any - Legacy event callbacks carry arbitrary external JSON
    callback_context: str | dict[str, Any],
    *,
    is_reminder: bool,
    definition_resolution: DefinitionResolution = UNRESOLVED_DEFINITION,
) -> TriggerReviewInput:
    """Build a trigger from explicit or legacy callback metadata.

    ``definition_resolution`` is what the stored record still entitles the
    definition to (see
    :func:`family_assistant.security.definition_resolution.resolve_definition_closure`).
    An unresolved definition keeps the pre-existing fail-closed behaviour: the
    reviewer sees a stub and the turn seeds as an unattended external trigger.
    """
    metadata = payload.get("metadata")
    metadata_source = metadata.get("source") if isinstance(metadata, dict) else None
    legacy_event_payload = isinstance(callback_context, dict) and (
        "event_data" in callback_context or "listener_id" in callback_context
    )
    legacy_script_payload = metadata_source == "script_wake_llm"

    trigger_type = payload.get("tool_call_review_trigger_type")
    if trigger_type is None:
        if is_reminder:
            trigger_type = "reminder"
        elif legacy_script_payload:
            trigger_type = "script_wake_llm"
        elif legacy_event_payload:
            trigger_type = "event_listener"
        else:
            trigger_type = str(payload.get("automation_type") or "scheduled_callback")

    if "tool_call_review_trigger_definition" in payload:
        definition = payload.get("tool_call_review_trigger_definition")
    elif legacy_script_payload:
        # Legacy script wakes combine script output and external event data in
        # callback_context. Omitting the definition is safer than treating that
        # combined payload as human-authored intent.
        definition = None
    elif isinstance(callback_context, str):
        definition = callback_context
    else:
        # Legacy event callbacks put the configured listener instruction in the
        # `message` member and the untrusted event in `event_data`. Extract only
        # the former; never serialize the combined object as a definition.
        message = callback_context.get("message")
        definition = message if isinstance(message, str) else None

    payload_present = payload.get("tool_call_review_trigger_payload_present")
    if payload_present is None:
        payload_present = legacy_event_payload or legacy_script_payload

    creator = payload.get("created_by_user_id")
    return TriggerReviewInput(
        trigger_type=trigger_type,
        active_request_role="user",
        started_by="stored_definition",
        definition=definition,
        definition_taint_metadata=definition_resolution.taint_metadata,
        definition_disposition=definition_resolution.disposition,
        definition_artifacts=definition_resolution.artifacts,
        definition_creator=creator if isinstance(creator, str) else None,
        payload_present=payload_present,
    )


def _unattended_trigger_taint_sources(
    payload: Mapping[str, object],
    trigger: TriggerReviewInput,
) -> tuple[TaintSource, ...]:
    """Return fail-closed provenance for an unattended firing's content.

    Serves both LLM callbacks and script firings: neither is a trusted user
    turn. A payload-free definition
    contributes its *resolved* tier: nothing for a trusted-pole stamp,
    ``machine_reviewed`` for an admitted one -- whichever record form admitted
    it -- and ``unknown_external`` for anything else, which must stay a tainted
    user message; promoting attacker-controlled callback text to a system
    message would give it instruction priority despite its provenance.

    The definition and the payload are judged separately, which is what makes a
    resolved record worth having: a resolved definition fired with event data
    still enters tainted -- by the payload -- while rendering its intent, so the
    reviewer finally has something to judge the payload's alignment against.
    """
    definition_state = (
        TurnTaintState.from_metadata(trigger.definition_taint_metadata)
        if trigger.definition is not None
        and trigger.definition_taint_metadata is not None
        else None
    )
    definition_is_resolved = definition_state is not None and (
        is_admissible_for_reuse(definition_state.max_tier)
    )
    definition_sources: tuple[TaintSource, ...] = (
        definition_state.sources
        if definition_state is not None
        and definition_is_resolved
        and is_externally_authored(definition_state.max_tier)
        else ()
    )
    payload_untrusted = trigger.payload_present and (
        payload.get("tool_call_review_trigger_payload_trusted") is not True
    )
    if definition_is_resolved and not payload_untrusted:
        return definition_sources

    if definition_is_resolved:
        source_type = (
            TaintSourceType.EVENT
            if trigger.trigger_type in {"event_listener", "event_script"}
            else TaintSourceType.AUTOMATION_TRIGGER
        )
        reason = (
            "Trigger payload is untrusted external content "
            f"({trigger.trigger_type}); its definition resolved as intent."
        )
        labels = frozenset({"unattended_callback", "trigger_payload"})
    elif trigger.trigger_type in {"event_listener", "event_script"}:
        source_type = TaintSourceType.EVENT
        reason = "Event-listener callback content is an untrusted external trigger."
        labels = frozenset({"unattended_callback"})
    elif trigger.trigger_type in {"script_wake_llm", "script_failure"}:
        source_type = TaintSourceType.AUTOMATION_TRIGGER
        reason = (
            "Script callback content has untrusted automation provenance "
            f"({trigger.trigger_type})."
        )
        labels = frozenset({"unattended_callback"})
    else:
        source_type = TaintSourceType.AUTOMATION_TRIGGER
        reason = (
            "Unattended callback content lacks explicit trusted-user provenance "
            f"({trigger.trigger_type})."
        )
        labels = frozenset({"unattended_callback"})

    automation_id = payload.get("automation_id")
    return (
        *definition_sources,
        TaintSource(
            source_type=source_type,
            source_id=(
                f"automation:{automation_id}" if automation_id is not None else None
            ),
            tier=SourceTrustTier.UNKNOWN_EXTERNAL,
            labels=labels,
            reason=reason,
        ),
    )


class SystemEventCleanupPayload(TypedDict, total=False):
    """Payload for system_event_cleanup tasks."""

    retention_hours: int


class SystemErrorLogCleanupPayload(TypedDict, total=False):
    """Payload for system_error_log_cleanup tasks."""

    retention_days: int


class VoiceSessionCleanupPayload(TypedDict, total=False):
    """Payload for voice_session_cleanup tasks."""

    instruction_retention_days: int
    record_retention_days: int


class CompletedAutomationCleanupPayload(TypedDict, total=False):
    """Payload for completed_automation_cleanup tasks."""

    retention_hours: int


class StaleAutomationCleanupPayload(TypedDict, total=False):
    """Payload for stale_automation_cleanup tasks."""

    spent_schedule_grace_hours: int


class AttachmentCleanupPayload(TypedDict, total=False):
    """Payload for attachment_cleanup tasks."""

    grace_hours: int
    limit: int


class ConfirmationExpiryPayload(TypedDict, total=False):
    """Payload for confirmation_expiry tasks; it takes no options."""


class ScheduleAutomationAdvancePayload(TypedDict, total=False):
    """Payload for retryable schedule automation advancement tasks."""

    automation_id: Required[str]
    source_task_id: Required[str]
    execution_time: Required[str]
    schedule_next: bool


@dataclass(frozen=True)
class ScheduleAutomationAdvanceRequest:
    """Internal request to enqueue schedule advancement after source commit."""

    automation_id: str
    source_task_id: str
    execution_time: datetime
    schedule_next: bool = True


class ReindexDocumentPayload(TypedDict, total=False):
    """Payload for reindex_document tasks."""

    document_id: int


class ConfirmationToolExecutionPayload(TypedDict, total=False):
    """Payload for durable confirmation tool execution tasks."""

    confirmation_request_id: str


class DelegatedProfileRunPayload(TypedDict):
    """Payload for delegated_profile_run tasks."""

    delegation_id: str
    interface_type: str
    conversation_id: str
    user_name: str
    # Set on the task that resumes a run after the delegations it started
    # itself have all finished: the turn it runs is triggered by their results
    # rather than by the run's original request.
    continuation: NotRequired[bool]
    # Set on the task that continues a turn cut off by its process going away
    # (see ``delegated_run_resumption``).
    resume: NotRequired[ResumedDelegatedTurn]


DelegatedTurnKind = Literal["request", "continuation"]


class DelegationRunCleanupPayload(TypedDict, total=False):
    """Payload for delegation_run_cleanup tasks."""

    running_timeout_seconds: float


class DelegationPollPayload(TypedDict):
    """Payload for delegation_poll tasks (one poll of an awaiting_remote run)."""

    delegation_id: str
    interface_type: str
    conversation_id: str
    user_name: str


class DelegationReconcilePayload(TypedDict):
    """Payload for delegation_reconcile tasks (one re-read of a failed run)."""

    delegation_id: str
    interface_type: str
    conversation_id: str
    user_name: str


# Task type for the per-run, self-rescheduling poll of an awaiting_remote
# delegation (the submit-then-poll path shared by every PollableDelegationService).
DELEGATION_POLL_TASK_TYPE = "delegation_poll"
# Task type for the per-run, self-rescheduling re-read of a run this
# application already failed (see docs/design/delegation-remote-reconciliation.md).
DELEGATION_RECONCILE_TASK_TYPE = "delegation_reconcile"
SCHEDULE_AUTOMATION_ADVANCE_TASK_TYPE = "schedule_automation_advance"
SCHEDULE_AUTOMATION_ADVANCE_OUTBOX_KEY = "_schedule_automation_advance"

# Delegation runs left "running" longer than this are considered stranded (a
# crash or exhausted retries) and are failed + notified by the reaper. It must
# comfortably exceed the handler timeout plus retry backoff so it never reaps a
# run that is still legitimately executing.
DELEGATION_RUN_STALE_SECONDS = 3600.0

# Submit-then-poll tuning for awaiting_remote delegations. The base interval is
# applied with light exponential backoff up to the max; a run is given up on
# (remote cancelled, run failed + notified) once it has been awaiting longer
# than the wall-clock cap. These are module-level defaults; per-remote overrides
# come from RemoteServiceConfig.
DELEGATION_POLL_INTERVAL_SECONDS = 10.0
DELEGATION_POLL_MAX_INTERVAL_SECONDS = 60.0
DELEGATION_MAX_ASYNC_SECONDS = 3600.0
# Default grace after which a first submit has returned (mirrors the
# RemoteServiceConfig.timeout_seconds default); used by the reaper to recover a
# stuck NULL-id run without racing an in-flight submit.
DELEGATION_SUBMIT_GRACE_SECONDS = 300.0


# Reconciliation bounds. A locally failed run is re-read a handful of times
# with exponential backoff -- soon after the failure, which is where the useful
# late completions were found, and then progressively more rarely -- and is
# abandoned once it has used its reads or aged out. Together these cap the work
# at a few reads per failed run over a few hours.
DELEGATION_RECONCILE_FIRST_DELAY_SECONDS = 60.0
DELEGATION_RECONCILE_MAX_INTERVAL_SECONDS = 3600.0
DELEGATION_RECONCILE_MAX_ATTEMPTS = 8
DELEGATION_RECONCILE_MAX_AGE_SECONDS = 24 * 3600.0


def _delegation_reconcile_backoff(attempts: int) -> float:
    """Exponential backoff between reconciliation reads, capped at the max."""
    delay = DELEGATION_RECONCILE_FIRST_DELAY_SECONDS * (
        2 ** min(max(attempts - 1, 0), 8)
    )
    return min(delay, DELEGATION_RECONCILE_MAX_INTERVAL_SECONDS)


def _failure_kind_for_observation(
    observation: RemoteObservation | None,
) -> DelegationLocalFailureKind:
    """Why a poll's error result happened, from the reading that produced it.

    ``remote_status`` when the provider reported a terminal error and when
    there is no observation to go on (a target that classifies its own polls),
    because in both cases the failure is the provider's account of the run.
    """
    if observation is not None and (
        observation.disposition is RemoteDisposition.EMPTY_COMPLETION
    ):
        return "empty_completion"
    return "remote_status"


def _delegation_poll_backoff(attempts: int, base_interval: float) -> float:
    """Light exponential backoff for poll rescheduling, capped at the max."""
    delay = base_interval * (2 ** min(max(attempts - 1, 0), 5))
    return min(delay, DELEGATION_POLL_MAX_INTERVAL_SECONDS)


def _as_aware_utc(value: datetime) -> datetime:
    """Treat a tz-naive datetime (e.g. read back from SQLite) as UTC."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


class NonRetryableTaskError(RuntimeError):
    """Raised when task failure handling should skip retries."""


def _parse_payload_datetime(value: str, field_name: str) -> datetime:
    """Parse an ISO datetime payload field as aware UTC."""
    try:
        parsed = isoparse(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be an ISO datetime string") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _poll_interval_for(target_service: PollableDelegationService) -> float:
    """Base poll interval for a target (config override or default).

    ``getattr``'s default only covers a missing attribute; a config that
    declares the field but leaves it ``None`` (e.g. an untuned
    ``ProcessingServiceConfig``) must fall back the same way.
    """
    value = getattr(target_service.service_config, "poll_interval_seconds", None)
    return value if value is not None else DELEGATION_POLL_INTERVAL_SECONDS


def _max_async_for(target_service: PollableDelegationService) -> float:
    """Wall-clock cap for a target (config override or default). See above."""
    value = getattr(target_service.service_config, "max_async_seconds", None)
    return value if value is not None else DELEGATION_MAX_ASYNC_SECONDS


def _submit_grace_for(target_service: PollableDelegationService) -> float:
    """Time after which a first submit has definitely returned for a target.

    The per-HTTP-call timeout: past it, a run still at a NULL remote id is stuck
    (its only poll was lost), not mid-submit, so the reaper may safely re-submit
    it without racing an in-flight submit into a duplicate.
    """
    return getattr(
        target_service.service_config,
        "timeout_seconds",
        DELEGATION_SUBMIT_GRACE_SECONDS,
    )


# Interfaces whose clients read the conversation from durable message history
# (web SSE / polling, native iOS, the non-streaming API) rather than receiving
# a pushed chat message. Terminal delegation notifications for these are stored
# in history + push-notified + stream-tickled, never sent via a ChatInterface
# (which for these would be NullChatInterface and silently drop the result).
_HISTORY_NOTIFICATION_INTERFACES = frozenset({"web", "api", "ios"})


class ConfirmationNotificationError(RuntimeError):
    """Raised when a confirmation result notification cannot be delivered."""


class DelegationWakeTimedOutError(Exception):
    """Raised when a delegation wake turn runs out of its budget.

    The turn had started, so the result is already in the conversation as the
    data behind its trigger, along with whatever the turn did with it. What is
    left to deliver is a short notice, not the result again.
    """

    def __init__(self, delegation_id: str, budget_seconds: float) -> None:
        super().__init__(
            f"Wake turn for delegation {delegation_id} ran out of its "
            f"{budget_seconds:.0f} s budget."
        )
        self.budget_seconds = budget_seconds


class DelegationNotificationError(RuntimeError):
    """Raised when a terminal delegation notification cannot be delivered.

    Rolls back the isolated notification transaction so ``notified_at`` stays
    NULL and the run is retried instead of being recorded as delivered.

    ``transient`` says whether sending the same thing again could work. It
    defaults to True so that anything unclassified keeps the retry behaviour it
    has always had; a permanent failure is what diverts the run into
    fail-forward instead of retrying something already known to be refused.
    """

    def __init__(self, message: str, *, transient: bool = True) -> None:
        super().__init__(message)
        self.transient = transient


async def _schedule_reminder_follow_up(
    exec_context: ToolExecutionContext,
    # ast-grep-ignore: no-dict-any - callback_context from LlmCallbackPayload can be str or dict
    original_context: str | dict[str, Any],
    follow_up_interval: str,
    current_attempt: int,
    max_follow_ups: int,
    created_by_user_id: str | None = None,
    definition_record: DefinitionRecordDict | None = None,
) -> None:
    """Helper function to schedule a follow-up reminder.

    ``definition_record`` is the originating reminder's record, carried forward
    unchanged: a follow-up repeats the same content, so it is the same stored
    intent and re-stamping it in the worker's own turn would misattribute its
    authorship.
    """
    # Removed storage import - using repository pattern

    # Parse the follow-up interval
    interval_parts = follow_up_interval.lower().split()
    if len(interval_parts) != 2:
        logger.error(f"Invalid follow-up interval format: {follow_up_interval}")
        return

    try:
        amount = int(interval_parts[0])
    except ValueError:
        logger.error(f"Invalid follow-up interval: {follow_up_interval}")
        return

    unit = interval_parts[1].rstrip("s")  # Remove plural 's'
    if unit == "minute":
        delta = timedelta(minutes=amount)
    elif unit == "hour":
        delta = timedelta(hours=amount)
    elif unit == "day":
        delta = timedelta(days=amount)
    else:
        logger.error(f"Unknown time unit in follow-up interval: {unit}")
        return

    clock = exec_context.clock or SystemClock()
    next_reminder_time = clock.now() + delta

    # Use current time as scheduling timestamp for this follow-up task
    # When this follow-up runs, it will check for intervening messages since THIS timestamp,
    # not since the original reminder. This ensures each follow-up only cancels if user
    # responded after the previous follow-up was scheduled.
    current_scheduling_timestamp = clock.now().isoformat()

    task_id = f"llm_callback_{uuid.uuid4()}"
    payload: LlmCallbackPayload = {
        "interface_type": exec_context.interface_type,
        "conversation_id": exec_context.conversation_id,
        "user_name": exec_context.user_name,  # Preserve user_name for follow-up
        "callback_context": original_context,
        "scheduling_timestamp": current_scheduling_timestamp,
        "tool_call_review_trigger_type": "reminder",
        "tool_call_review_trigger_definition": (
            original_context if isinstance(original_context, str) else None
        ),
        "tool_call_review_trigger_payload_present": False,
        "reminder_config": {
            "is_reminder": True,
            "follow_up": True,
            "follow_up_interval": follow_up_interval,
            "max_follow_ups": max_follow_ups,
            "current_attempt": current_attempt + 1,
        },
    }
    if definition_record is not None:
        # A follow-up repeats the originating reminder's content, so it is the
        # same stored intent: it carries that write's record forward rather than
        # minting one in the worker's turn, which would misattribute authorship.
        # ast-grep-ignore: no-unstamped-executable-definition-write - carried forward unchanged
        payload["tool_call_review_definition_record"] = definition_record
    if created_by_user_id is not None:
        payload["created_by_user_id"] = created_by_user_id

    await exec_context.db_context.tasks.enqueue(
        task_id=task_id,
        task_type="llm_callback",
        payload=payload,
        scheduled_at=next_reminder_time,
        priority=exec_context.inherited_task_priority(),
    )

    logger.info(
        f"Scheduled follow-up reminder {task_id} for {exec_context.interface_type}:{exec_context.conversation_id} "
        f"at {next_reminder_time} (attempt {current_attempt + 1} of {max_follow_ups + 1})"
    )


# --- Constants ---
TASK_POLLING_INTERVAL = 5  # Seconds to wait between polling for tasks
TASK_HANDLER_TIMEOUT = 300  # Seconds to wait for task handler execution (5 minutes)
# How often a worker refreshes its claim on the task it is running, so a handler
# allowed to run longer than the stale-claim cutoff is not reclaimed by a
# sibling while it is still running.
TASK_CLAIM_RENEW_SECONDS = 60.0
# How far past its own handler timeout a task may run before the health monitor
# treats its worker as stuck. The handler timeout fires first in any worker whose
# event loop is still serving it, so this only catches one that is not.
WORKER_STUCK_GRACE_SECONDS = 60.0
# How long an idle worker may go without completing a poll before the health
# monitor treats it as stuck.
WORKER_IDLE_STUCK_SECONDS = 600.0
CONFIRMATION_CANCELLATION_CLEANUP_TIMEOUT = 5.0
# How long a delegated run waits before trying again for a background turn slot.
BACKGROUND_TURN_DEFER_SECONDS = 15.0


# How often a wake turn waiting for a conversation's running turn checks again,
# should it miss the hub's wake-up when that turn ends.
_WAKE_TURN_BUSY_RECHECK_SECONDS = 30.0

# A delegated run's turn may take this long before the run is failed as timed
# out: deep-tier work such as an engineer investigation routinely runs well past
# ten minutes. The turn runs on the background turn runner, not in a task
# handler, so no handler timeout applies to it. The wake turn that delivers a
# delegation's result to the profile that asked for it gets the same budget: it
# is a whole turn of that profile, and a deep-tier one picking up an
# investigation's findings is as long as the investigation's own.
DELEGATED_RUN_TURN_BUDGET_SECONDS = 1800.0

# Task types whose handler is itself one LLM turn. A worker that claims one hands
# the whole task -- handler, completion, retries -- to the background turn
# runner and goes back to the queue, so a slow model holds a turn slot rather
# than a worker. The task's claim stays renewed while it runs, and a retry of
# the task resumes its turn from what it persisted (both handlers checkpoint).
BACKGROUND_TURN_TASK_TYPES: frozenset[str] = frozenset({
    "llm_callback",
    MEMORY_REVIEW_TASK_TYPE,
})

# Task types whose handler needs more than ``handler_timeout`` (TASK_HANDLER_TIMEOUT).
#
# A memory review runs up to two curator turns -- the review and one re-run
# against a store somebody changed under it -- each of which may take several
# tool-calling iterations. Two turns can outlast the 300s default on a slow
# provider, and a review cut off midway leaves its conversation due for ever.
DEFAULT_TASK_HANDLER_TIMEOUT_OVERRIDES: dict[str, float] = {
    MEMORY_REVIEW_TASK_TYPE: 600,
}

# --- Events for coordination (can remain module-level) ---
# Note: shutdown_event removed - each TaskWorker instance now has its own
new_task_event = asyncio.Event()  # Event to notify worker of immediate tasks

# --- Task Handler Functions (remain module-level for now) ---
# These functions will be registered with the TaskWorker instance.


# Example Task Handler (no external dependencies)
async def handle_log_message(
    db_context: Database,
    # ast-grep-ignore: no-dict-any - Debug handler that accepts arbitrary payloads for logging
    payload: dict[str, Any],
) -> None:
    """Simple task handler that logs the received payload."""
    logger.info(
        f"[Task Worker] Handling log_message task. Payload: {payload}"
    )  # db_context is available if needed
    # Simulate some work
    await asyncio.sleep(1)
    # In a real handler, you might interact with APIs, DB, etc.
    # If this function raises an exception, the task will be marked 'failed'.


# Note: Registration now happens in __main__.py using worker instance


def _attachment_ids_from_row(row: MessageHistoryRow) -> list[str]:
    """The attachment ids recorded on a persisted message row."""
    attachments = row.get("attachments") or []
    return [
        attachment_id
        for attachment in attachments
        if (attachment_id := attachment.get("attachment_id"))
    ]


def _result_from_terminal_row(row: MessageHistoryRow) -> ChatInteractionResult:
    """The result a turn returned, rebuilt from the terminal row it saved."""
    if row["is_internal"]:
        return ChatInteractionResult.quiet(
            assistant_message_internal_id=row["internal_id"]
        )
    return ChatInteractionResult.success(
        text_reply=row["content"] or "",
        assistant_message_internal_id=row["internal_id"],
        attachment_ids=_attachment_ids_from_row(row) or None,
    )


async def _send_llm_callback_reply(
    *,
    db_context: Database,
    chat_interface: ChatInterface,
    interface_type: str,
    conversation_id: str,
    content: str | None,
    assistant_message_internal_id: int | None,
    attachment_ids: list[str] | None,
    owner_user_id: str | None,
) -> str:
    # This delivery copy repeats an LLM-derived reply, so it must carry the
    # turn's authoritative taint rather than the trusted-empty baseline a
    # metadata-less copy would otherwise get.
    delivery_taint_metadata = await _llm_callback_delivery_taint_metadata(
        db_context,
        assistant_message_internal_id,
    )
    telegram_reply_markup = (
        await build_reply_markup_for_assistant_message(
            db_context, assistant_message_internal_id
        )
        if isinstance(chat_interface, TelegramChatInterface)
        else None
    )
    try:
        if isinstance(chat_interface, TelegramChatInterface):
            return await chat_interface.send_message(
                conversation_id=conversation_id,
                text=content or "",
                parse_mode="MarkdownV2",
                attachment_ids=attachment_ids,
                on_behalf_of_user_id=owner_user_id,
                taint_metadata=delivery_taint_metadata,
                reply_markup=telegram_reply_markup,
            )
        return await chat_interface.send_message(
            conversation_id=conversation_id,
            text=content or "",
            parse_mode="MarkdownV2",
            attachment_ids=attachment_ids,
            on_behalf_of_user_id=owner_user_id,
            taint_metadata=delivery_taint_metadata,
        )
    except ChatDeliveryError as delivery_error:
        # Letting this task complete would leave the reply undelivered with
        # nothing said about it; raising leaves it undelivered so a retry
        # resumes at the checkpoint and sends it, rather than dropping it.
        logger.exception(
            f"Failed to send LLM callback response to {interface_type}:{conversation_id}: "
            f"{delivery_error}"
        )
        raise RuntimeError(
            f"Failed to send LLM callback response to "
            f"{interface_type}:{conversation_id}: {delivery_error}"
        ) from delivery_error
    except Exception as e:
        logger.exception(
            f"Failed to send LLM callback response to {interface_type}:{conversation_id}: {e}"
        )
        raise RuntimeError(
            f"Failed to send LLM callback response to {interface_type}:{conversation_id} via chat interface."
        ) from e


async def _build_callback_notification(
    db_context: Database,
    *,
    conversation_id: str,
    content: str | None,
    assistant_message_internal_id: int,
) -> tuple[str, str, NotificationMetadata]:
    """Build push notification fields from a persisted callback assistant row."""
    row = await db_context.message_history.get_row_by_internal_id(
        assistant_message_internal_id
    )
    row_turn_id = (
        str(row["turn_id"]) if row is not None and row.get("turn_id") else None
    )
    raw_question_id = row.get("user_question_id") if row is not None else None
    question_id = str(raw_question_id) if raw_question_id else None
    if question_id:
        question_row = await db_context.user_questions.get(question_id)
        if question_row is not None and question_row["status"] == "pending":
            return format_question_notification(question_row)

    raw_suggestions = row.get("suggested_responses") if row is not None else None
    clean_suggestions: list[str] | None = None
    if isinstance(raw_suggestions, list):
        candidates = [
            s.strip() for s in raw_suggestions if isinstance(s, str) and s.strip()
        ]
        if candidates:
            clean_suggestions = candidates[:MAX_NOTIFICATION_OPTIONS]

    return (
        "New message",
        content or "",
        NotificationMetadata(
            category=MESSAGE_CATEGORY,
            conversation_id=conversation_id,
            turn_id=row_turn_id,
            suggested_responses=clean_suggestions,
            allow_free_text=True if clean_suggestions else None,
            mutable_content=True if clean_suggestions else None,
        ),
    )


async def _deliver_llm_callback_reply(
    *,
    db_context: Database,
    chat_interface: ChatInterface,
    interface_type: str,
    conversation_id: str,
    content: str | None,
    assistant_message_internal_id: int | None,
    attachment_ids: list[str] | None,
    owner_user_id: str | None,
) -> str | None:
    """Deliver a callback's reply and record that it was delivered.

    Sending happens before the recording transaction: interfaces resolve
    targets and fetch attachment payloads from their own handle while sending,
    which the ambient-transaction guard rejects. Recording the delivered id is
    also what closes the checkpoint -- until it lands, a retry treats the reply
    as undelivered and comes back here rather than regenerating it.
    """
    if not (content or attachment_ids):
        logger.warning(
            f"LLM turn completed for callback in {interface_type}:{conversation_id}, "
            "but final message had no content or attachments."
        )
        return None

    if (
        isinstance(chat_interface, HistoryBackedChatInterface)
        and assistant_message_internal_id is not None
    ):
        # The turn already saved this reply where these clients read it, so
        # sending would save it again and show it twice. The row's own id is
        # what send_message would have returned for a fresh save.
        title, body, metadata = await _build_callback_notification(
            db_context,
            conversation_id=conversation_id,
            content=content,
            assistant_message_internal_id=assistant_message_internal_id,
        )
        await chat_interface.announce_persisted_message(
            conversation_id,
            body,
            notification_title=title,
            notification_metadata=metadata,
        )
        sent_message_id = str(assistant_message_internal_id)
    else:
        sent_message_id = await _send_llm_callback_reply(
            db_context=db_context,
            chat_interface=chat_interface,
            interface_type=interface_type,
            conversation_id=conversation_id,
            content=content,
            assistant_message_internal_id=assistant_message_internal_id,
            attachment_ids=attachment_ids,
            owner_user_id=owner_user_id,
        )

    logger.info(
        f"Sent LLM response for callback to {interface_type}:{conversation_id}."
    )

    if assistant_message_internal_id is None:
        # Delivered, but there is no persisted row to stamp, so the checkpoint
        # cannot close. A retry of this task would deliver again -- a duplicate
        # message at worst, never repeated tool side effects.
        logger.warning(
            f"Delivered the LLM callback reply to {interface_type}:{conversation_id} "
            "without recording a delivered-message id; a retry would deliver again."
        )
        return sent_message_id

    try:
        await db_context.message_history.update_interface_id(
            internal_id=assistant_message_internal_id,
            interface_message_id=sent_message_id,
        )
    except Exception:
        # The send already happened, so failing here would re-send on retry.
        # Closing the checkpoint is best-effort for the same reason.
        logger.exception(
            "Failed to record the delivered-message id for the LLM callback reply; "
            "a retry would deliver again."
        )
    return sent_message_id


async def _start_hub_turn_when_idle(
    hub: ConversationStreamHub,
    *,
    conversation_id: str,
    turn_id: str,
    user_id: str,
    started_at: datetime,
    controller: WebMidTurnController,
    waiter: str,
) -> None:
    """Register a turn the worker drives in the hub, once no other turn runs.

    A web conversation takes one turn at a time: the hub refuses a second,
    which is what keeps two turns from interleaving their rows in history. So
    a turn the worker starts there waits, like one the user sent, for a
    running turn to finish.
    """
    while True:
        generation = hub.changes.generation
        try:
            await hub.start_turn(
                conversation_id,
                turn_id=turn_id,
                user_id=user_id,
                started_at=started_at,
                mid_turn_controller=controller,
                reject_if_running=True,
            )
            return
        except TurnAlreadyExistsError as exc:
            if exc.turn.status != "running":
                # This turn's record from an earlier attempt, which ended.
                await hub.discard_turn(conversation_id, turn_id)
                continue
        except ConversationTurnRunningError:
            pass
        logger.info(
            "%s is waiting for the turn running in conversation %s.",
            waiter,
            conversation_id,
        )
        await hub.changes.wait_beyond(
            generation, timeout=_WAKE_TURN_BUSY_RECHECK_SECONDS
        )


@dataclass
class CallbackTurnHost:
    """How a callback turn runs: hosted in a web conversation's stream, or not."""

    controller: WebMidTurnController | None = None
    on_stream_event: Callable[[LLMStreamEvent], Awaitable[None]] | None = None


@contextlib.asynccontextmanager
async def host_callback_turn(
    hub: ConversationStreamHub | None,
    exec_context: ToolExecutionContext,
    *,
    conversation_id: str,
    turn_id: str,
    user_id: str | None,
) -> AsyncGenerator[CallbackTurnHost]:
    """Run a callback turn in the web conversation's stream when there is a hub.

    Used for a wake routed into a thread that may already hold, or be running,
    other turns -- the user's, or another wake's for the same thing. The turn
    waits for those, streams live, and takes Stop and steering like a user
    turn. Without a hub it runs directly, as every other callback does.
    """
    if hub is None:
        yield CallbackTurnHost()
        return
    controller = WebMidTurnController()
    clock = exec_context.clock
    assert clock is not None
    await _start_hub_turn_when_idle(
        hub,
        conversation_id=conversation_id,
        turn_id=turn_id,
        user_id=user_id or "",
        started_at=clock.now(),
        controller=controller,
        waiter=f"Callback turn {turn_id}",
    )
    publisher = HubTurnEventPublisher(
        hub=hub,
        conversation_id=conversation_id,
        turn_id=turn_id,
        db_context=exec_context.db_context,
        attachment_registry=exec_context.attachment_registry,
        acting_user_id=user_id,
    )
    status: TurnStatus = "failed"
    try:
        yield CallbackTurnHost(controller=controller, on_stream_event=publisher.publish)
        status = "complete"
    finally:
        await publisher.flush()
        await hub.end_turn(conversation_id, turn_id=turn_id, status=status)


async def handle_llm_callback(
    exec_context: ToolExecutionContext,
    payload: LlmCallbackPayload,
    *,
    stream_hub: ConversationStreamHub | None = None,
) -> None:
    """
    Task handler for LLM scheduled callbacks and reminders.
    Dependencies are accessed via the ToolExecutionContext.

    ``stream_hub`` is where a wake routed into an existing web thread takes its
    turn, so it waits for a turn already running there rather than
    interleaving with it. Without one (tests, no web app) it runs directly.
    """
    # Access dependencies from the execution context
    processing_service: ProcessingService | None = (
        exec_context.processing_service  # TaskWorker passes its own instance
    )
    chat_interface: ChatInterface | None = exec_context.chat_interface
    db_context = exec_context.db_context
    clock = exec_context.clock

    # Get interface identifiers from context
    interface_type = exec_context.interface_type
    conversation_id = exec_context.conversation_id

    # Basic validation of dependencies from context
    if not clock:
        logger.error("Clock not found in ToolExecutionContext for handle_llm_callback.")
        raise ValueError("Missing Clock dependency in context.")
    if not processing_service:
        logger.error(
            "ProcessingService not found in ToolExecutionContext for handle_llm_callback."
        )
        raise ValueError("Missing ProcessingService dependency in context.")
    if not chat_interface:
        logger.error(
            "ChatInterface not found in ToolExecutionContext for handle_llm_callback."
        )
        raise ValueError("Missing ChatInterface dependency in context.")
    if not db_context:
        logger.error(
            "Database not found in ToolExecutionContext for handle_llm_callback."
        )
        raise ValueError("Missing Database dependency in context.")
    if not conversation_id:  # conversation_id should be set by _process_task
        logger.error(
            "Conversation ID not found in ToolExecutionContext for handle_llm_callback."
        )  # Corrected error message
        raise ValueError("Missing Chat ID in context.")

    # Extract necessary info from payload
    # chat_id is now from context
    callback_context = payload.get("callback_context")
    scheduling_timestamp_str = payload.get("scheduling_timestamp")
    trigger_attachments = payload.get(
        "trigger_attachments"
    )  # From script wake_llm calls

    # Extract reminder configuration if present
    reminder_config = payload.get("reminder_config", {})
    is_reminder = reminder_config.get("is_reminder", False)
    follow_up_enabled = reminder_config.get("follow_up", False)
    follow_up_interval = reminder_config.get("follow_up_interval", "30 minutes")
    max_follow_ups = reminder_config.get("max_follow_ups", 2)
    current_attempt = reminder_config.get("current_attempt", 1)

    # Determine the profile the woken turn runs under.
    #  - Reminders switch to the specialized "reminder" profile (soft: falls back
    #    to default if it is not registered).
    #  - Otherwise honor the wake's stamped execution profile: event-triggered
    #    wakes carry the restricted "event_handler" profile (untrusted trigger),
    #    schedule/future-callback wakes carry their originating profile. This is a
    #    fail-loud resolve — a stamped non-default profile that cannot be resolved
    #    raises rather than silently running under the full-trust default profile.
    if (
        is_reminder
        and processing_service
        and processing_service.processing_services_registry
    ):
        reminder_service = processing_service.processing_services_registry.get(
            "reminder"
        )
        if isinstance(reminder_service, ProcessingService):
            logger.info("Switching to 'reminder' profile for reminder task execution.")
            processing_service = reminder_service
    elif not is_reminder and payload.get("processing_profile_id"):
        resolved_service = _resolve_execution_service(
            exec_context, payload.get("processing_profile_id")
        )
        if resolved_service is not None and resolved_service is not processing_service:
            logger.info(
                "Switching to '%s' profile for wake_llm task execution.",
                payload.get("processing_profile_id"),
            )
            processing_service = resolved_service

    # Callback execution is local-only. The registry is typed for both local
    # and remote delegation services, while the guarded resolution above only
    # returns a concrete local ProcessingService.
    processing_service = cast("ProcessingService", processing_service)

    # A profile that may not wake the LLM must not run a woken turn even from an
    # already-enqueued task (legacy queue entries, or the profile's config
    # changed after the wake was scheduled). The creation-path guards cannot
    # cover those, so re-check at execution time and fail loudly.
    if not processing_service.service_config.allow_wake_llm:
        raise WakeLlmProfileError(
            f"Refusing queued llm_callback for profile "
            f"'{processing_service.service_config.id}': the profile is not "
            "permitted to wake the LLM (allow_wake_llm is disabled)."
        )

    # Re-point the execution context at the routed profile so everything
    # rendered from it (e.g. the trigger timestamp's timezone) is consistent
    # with the profile the turn actually runs under.
    if processing_service is not exec_context.processing_service:
        exec_context = replace(
            exec_context,
            processing_service=processing_service,
            processing_profile_id=processing_service.service_config.id,
            timezone=processing_service.service_config.timezone,
        )

    wake_thread_target = payload.get("wake_thread")
    routes_to_chosen_thread = bool(
        wake_thread_target
        and payload.get("new_conversation")
        and threads_enabled(processing_service)
        and payload.get("created_by_user_id")
    )
    if routes_to_chosen_thread:
        assert wake_thread_target is not None
        owner_for_routing = payload.get("created_by_user_id")
        assert owner_for_routing is not None
        routed_conversation_id = await resolve_wake_thread(
            db_context,
            processing_service.app_config,
            target=wake_thread_target,
            owner_user_id=owner_for_routing,
            profile_id=processing_service.service_config.id,
            fallback_conversation_id=conversation_id,
        )
        if routed_conversation_id != conversation_id:
            logger.info(
                "Wake routed from fresh thread %s to thread %s",
                conversation_id,
                routed_conversation_id,
            )
            conversation_id = routed_conversation_id
            exec_context = replace(exec_context, conversation_id=conversation_id)

    # Validate payload content
    if not callback_context:
        logger.error(
            f"Invalid payload for llm_callback task (missing callback_context): {payload}"
        )
        raise ValueError("Missing required field in payload: callback_context")

    if not scheduling_timestamp_str:
        logger.error(
            f"Invalid payload for llm_callback task (missing scheduling_timestamp): {payload}"
        )
        raise ValueError("Missing required field in payload: scheduling_timestamp")

    try:
        scheduling_timestamp_dt = isoparse(scheduling_timestamp_str)
        if scheduling_timestamp_dt.tzinfo is None:  # Ensure it's offset-aware
            scheduling_timestamp_dt = scheduling_timestamp_dt.replace(tzinfo=UTC)
    except ValueError as e:
        logger.error(
            f"Invalid scheduling_timestamp format in llm_callback task: {scheduling_timestamp_str}"
        )
        raise ValueError("Invalid scheduling_timestamp format") from e

    # Every attempt of this task shares a turn id, which is what lets a retry
    # recognise work a previous attempt already persisted. Resolve the exact
    # callback trigger row before the reminder response query so that row does
    # not look like a genuine user reply on retry. Excluding its internal id,
    # rather than every row in the turn, still detects a real user message that
    # was steered into the same active turn.
    callback_turn_id = exec_context.turn_id or str(uuid.uuid4())
    existing_callback_trigger = (
        await db_context.message_history.get_user_row_by_turn_id(callback_turn_id)
    )

    # For reminders with follow-up enabled, check if user responded since original scheduling
    intervening_messages = []
    if is_reminder and follow_up_enabled:
        # Check for intervening user messages since the original scheduling
        # If found, we'll cancel this reminder (initial or follow-up)
        stmt = (
            select(message_history_table.c.internal_id)
            .where(message_history_table.c.interface_type == interface_type)
            .where(message_history_table.c.conversation_id == conversation_id)
            .where(message_history_table.c.role == "user")
            .where(message_history_table.c.is_internal.is_(False))
            .where(message_history_table.c.timestamp > scheduling_timestamp_dt)
            .limit(1)
        )
        if existing_callback_trigger is not None:
            stmt = stmt.where(
                message_history_table.c.internal_id
                != existing_callback_trigger["internal_id"]
            )
        intervening_messages = await db_context.fetch_all(stmt)

        if intervening_messages:
            # Follow-up reminder - user responded since scheduling, cancel this follow-up
            logger.info(
                f"User has responded since reminder was scheduled at {scheduling_timestamp_str} for conversation {interface_type}:{conversation_id}. Cancelling follow-up reminder (attempt {current_attempt})."
            )
            # User responded, so cancel this follow-up entirely
            return
    else:
        logger.info(
            f"Callback for conversation {interface_type}:{conversation_id} (scheduled at {scheduling_timestamp_str}) proceeding without checking for user response."
        )

    logger.info(
        f"Handling LLM callback for conversation {interface_type}:{conversation_id} (scheduled at {scheduling_timestamp_str})"
    )
    current_time_str = (
        clock.now().astimezone(exec_context.timezone).strftime("%Y-%m-%d %H:%M:%S %Z")
    )  # Use timezone from context

    # A routed wake can land in a thread that earlier turns wrote, and must say
    # so; the wake's own rows from an earlier attempt do not count.
    continues_thread = routes_to_chosen_thread and (
        await db_context.conversation_threads.holds_other_turns(
            conversation_id, callback_turn_id
        )
    )

    async def process_callback() -> None:
        # Construct the trigger message content for the LLM
        if is_reminder:
            if current_attempt == 1:
                trigger_text = f"System: Reminder triggered\n\nThe time is now {current_time_str}.\nTask: Send a reminder about: {callback_context}"
            else:
                trigger_text = f"System: Follow-up reminder triggered (attempt {current_attempt} of {max_follow_ups + 1})\n\nThe time is now {current_time_str}.\nOriginal reminder: {callback_context}\nNote: User has not responded to previous reminder sent at {scheduling_timestamp_str}"
        else:
            trigger_text = f"System Callback Trigger:\n\nThe time is now {current_time_str}.\nYour scheduled context was:\n---\n{callback_context}\n---"
            if continues_thread:
                trigger_text = (
                    f"{trigger_text}\n\nThis wake continues the conversation "
                    "above, which earlier turns about the same thing wrote: read "
                    "it before acting, so you pick up where it left off rather "
                    "than starting over."
                )
            elif payload.get("new_conversation"):
                trigger_text = (
                    f"{trigger_text}\n\nThis wake opened a new conversation, so "
                    "there is no earlier history here: everything you need is in "
                    "the context above."
                )

        definition_resolution = await resolve_definition_closure(
            db_context,
            _llm_callback_definition_refs(payload, callback_context),
        )
        review_trigger = _llm_callback_review_trigger(
            payload,
            callback_context,
            is_reminder=is_reminder,
            definition_resolution=definition_resolution,
        )
        callback_trigger_taint_sources = _unattended_trigger_taint_sources(
            payload, review_trigger
        )
        allow_quiet_end = not _callback_owes_user_reply(
            review_trigger,
            is_reminder=is_reminder,
            current_attempt=current_attempt,
        )
        if allow_quiet_end:
            trigger_text = f"{trigger_text}\n\n{QUIET_END_TRIGGER_HINT}"

        # The owner recorded on the payload owns confirm-gated tool calls made on
        # this turn AND any nested scheduled actions the turn creates (those tools
        # stamp the next task from exec_context.user_id), so thread it through as
        # the turn's user_id too — not just into the confirmation callback.
        callback_owner_user_id = payload.get("created_by_user_id")
        starts_wake_thread = bool(
            payload.get("new_conversation") and threads_enabled(processing_service)
        )

        async def discard_quiet_wake_thread() -> None:
            if not starts_wake_thread:
                return
            assert callback_owner_user_id is not None
            await discard_wake_thread(
                db_context,
                conversation_id=conversation_id,
                turn_id=callback_turn_id,
                owner_user_id=callback_owner_user_id,
                publisher=processing_service.home_activity_publisher,
            )

        # --- Delivery checkpoint ---
        # Under commit-as-you-go the turn's messages and its tools' writes are
        # durable as soon as they happen, so a retry that re-ran generation
        # would repeat every stateful tool the turn used. An assistant reply
        # with no interface_message_id is exactly "generated but never
        # delivered", so resume there instead.
        undelivered = await db_context.message_history.get_undelivered_terminal_reply(
            callback_turn_id
        )
        if undelivered is not None and undelivered["is_internal"]:
            logger.info(
                f"Callback turn {callback_turn_id} already ended quietly on an "
                "earlier attempt; nothing to deliver."
            )
            await discard_quiet_wake_thread()
            return
        if undelivered is not None:
            logger.info(
                f"Resuming callback turn {callback_turn_id} at delivery; "
                "generation already completed on an earlier attempt."
            )
            await _deliver_llm_callback_reply(
                db_context=db_context,
                chat_interface=chat_interface,
                interface_type=interface_type,
                conversation_id=conversation_id,
                content=undelivered["content"],
                assistant_message_internal_id=undelivered["internal_id"],
                attachment_ids=_attachment_ids_from_row(undelivered),
                owner_user_id=callback_owner_user_id,
            )
            return

        # Callback content is user-role input. Its application-generated wrapper
        # does not make external content trustworthy enough for system-role
        # instruction priority; explicit trusted provenance is represented by an
        # empty taint baseline instead.
        callback_trigger_timestamp = clock.now()
        callback_trigger_taint_state = TurnTaintState.empty()
        for source in callback_trigger_taint_sources:
            callback_trigger_taint_state = callback_trigger_taint_state.add_source(
                source
            )
        callback_trigger_message = UserMessage(
            content=trigger_text,
            taint_metadata=machine_authored_taint_metadata(
                callback_trigger_taint_state
            ),
            authorship_taint_metadata=machine_authored_taint_metadata(
                callback_trigger_taint_state
            ),
        )
        if starts_wake_thread:
            assert callback_owner_user_id is not None
            await ensure_wake_thread(
                db_context,
                processing_service.app_config,
                conversation_id=conversation_id,
                owner_user_id=callback_owner_user_id,
                profile=processing_service.service_config,
                title=title_from_text((wake_thread_target or {}).get("title", ""))
                or wake_thread_title(
                    automation_name=await _wake_automation_name(
                        db_context, payload, callback_context
                    ),
                    message=_wake_message(payload, callback_context),
                    when=clock.now().astimezone(exec_context.timezone),
                ),
                # The title is drawn from what this wake carries, so it
                # carries the wake's taint, as its prompt does.
                title_taint=machine_authored_taint_metadata(
                    callback_trigger_taint_state
                ),
                turn_id=callback_turn_id,
                now=callback_trigger_timestamp,
                publisher=processing_service.home_activity_publisher,
            )
        if existing_callback_trigger is None:
            await db_context.message_history.add_message(
                callback_trigger_message,
                interface_type=interface_type,
                conversation_id=conversation_id,
                turn_id=callback_turn_id,
                timestamp=callback_trigger_timestamp,
                processing_profile_id=processing_service.service_config.id,
                subconversation_id=exec_context.subconversation_id,
                user_id=callback_owner_user_id,
                attachments=trigger_attachments,
                # This is application-generated turn input, not a user-authored
                # message. Keep it durable for retry/review reconstruction but
                # out of user-facing history and profile-adoption queries.
                is_internal=True,
            )
            logger.info(
                f"Saved trigger message for callback {callback_turn_id} to history."
            )
        else:
            logger.info(
                f"Reusing trigger message for callback {callback_turn_id} from "
                "an earlier attempt."
            )

        # --- Generation Phase (committed, durable) ---
        # Call the ProcessingService.
        # NOTE: `handle_chat_interaction` now handles saving of all messages in the turn.
        async with host_callback_turn(
            stream_hub if routes_to_chosen_thread and interface_type == "web" else None,
            exec_context,
            conversation_id=conversation_id,
            turn_id=callback_turn_id,
            user_id=callback_owner_user_id,
        ) as turn_host:
            result = await processing_service.handle_chat_interaction(
                db_context=db_context,
                chat_interface=chat_interface,
                chat_interfaces=exec_context.chat_interfaces,
                confirmation_ui_managers=exec_context.confirmation_ui_managers,
                interface_type=interface_type,
                conversation_id=conversation_id,
                # Shared with the trigger row above so the delivery checkpoint can
                # find this turn's reply on a retry.
                turn_id=callback_turn_id,
                trigger_content_parts=[{"type": "text", "text": trigger_text}],
                trigger_interface_message_id=None,  # Internal callback trigger
                # External event/script wake content remains user-role input with
                # explicit unknown-external taint. The taint keeps it out of the
                # reviewer's trusted-conversation channel without granting the
                # attacker-controlled content system-role instruction priority.
                trigger_role="user",
                # Application-generated turn input, matching the row persisted
                # above: it stays out of user-facing history, and it is what tells
                # the processing service nobody wrote this request -- so the turn
                # runs at the profile's configured tier rather than being routed.
                trigger_is_internal=True,
                # The callback handler persists this row before generation so a
                # retry after an interrupted generation can reuse the same durable
                # trigger instead of creating another visible callback message.
                reuse_existing_user_row=True,
                initial_taint_sources=callback_trigger_taint_sources,
                user_name=exec_context.user_name,  # Use preserved user name from context
                user_id=callback_owner_user_id,
                replied_to_interface_id=None,  # Not a reply
                request_confirmation_callback=build_deferred_confirmation_callback(
                    target_user_id=callback_owner_user_id,
                    source_prefix="From a scheduled action — approve to run:",
                    missing_owner_message=lambda tool_name: (
                        "This scheduled action has no recorded owner, so the "
                        f"confirm-gated tool '{tool_name}' cannot be approved and "
                        "was not run."
                    ),
                ),
                trigger_attachments=trigger_attachments,  # Pass attachments from script wake_llm
                tool_call_review_trigger=review_trigger,
                allow_quiet_end=allow_quiet_end,
                mid_turn_input_provider=turn_host.controller,
                on_stream_event=turn_host.on_stream_event,
            )

        if result.ended_quietly:
            logger.info(
                f"Callback turn {callback_turn_id} in {interface_type}:{conversation_id} "
                "ended quietly; no message sent."
            )
            await discard_quiet_wake_thread()
            # A quiet end on a reminder follow-up is the model judging the
            # reminder no longer needs the user, so the chain stops here too.
            return

        final_llm_content_to_send = result.text_reply
        final_assistant_message_internal_id = result.assistant_message_internal_id
        _final_reasoning_info = (
            result.reasoning_info
        )  # Not used directly by this handler
        processing_error_traceback = result.error_traceback
        response_attachment_ids = result.attachment_ids

        logger.debug(
            f"LLM callback result: text_reply='{final_llm_content_to_send}', "
            f"error='{processing_error_traceback}'"
        )

        if processing_error_traceback:
            logger.error(
                f"LLM callback had processing errors for {interface_type}:{conversation_id}"
            )

        sent_message_id_str = await _deliver_llm_callback_reply(
            db_context=db_context,
            chat_interface=chat_interface,
            interface_type=interface_type,
            conversation_id=conversation_id,
            content=final_llm_content_to_send,
            assistant_message_internal_id=final_assistant_message_internal_id,
            attachment_ids=response_attachment_ids,
            owner_user_id=callback_owner_user_id,
        )

        if processing_error_traceback:
            error_message = (
                f"LLM callback failed. Traceback: {processing_error_traceback}"
            )
            if sent_message_id_str:
                raise NonRetryableTaskError(
                    f"LLM callback failed after delivering error reply. "
                    f"Traceback: {processing_error_traceback}"
                )
            raise RuntimeError(error_message)

        # A turn that wanted to say nothing ended quietly above, so an empty
        # reply here is a fault. It is not retried: the turn's tool calls are
        # already durable, and a retry would run them all again. Checked before
        # follow-ups are scheduled, which would claim a reminder was sent.
        if not (final_llm_content_to_send or response_attachment_ids):
            logger.error(
                f"No content generated for callback in {interface_type}:{conversation_id}"
            )
            raise NonRetryableTaskError(
                "LLM failed to generate response content for callback."
            )

        # Schedule follow-up reminder if needed (moved outside of text reply condition)
        logger.info(
            f"Follow-up scheduling check: is_reminder={is_reminder}, "
            f"follow_up_enabled={follow_up_enabled}, "
            f"current_attempt={current_attempt}, max_follow_ups={max_follow_ups}, "
            f"intervening_messages={len(intervening_messages) if intervening_messages else 0}, "
            f"has_text_reply={bool(final_llm_content_to_send)}"
        )
        if is_reminder and follow_up_enabled and current_attempt < max_follow_ups + 1:
            logger.info(
                f"Scheduling follow-up reminder for {interface_type}:{conversation_id} "
                f"(attempt {current_attempt + 1} of {max_follow_ups + 1})"
            )
            try:
                await _schedule_reminder_follow_up(
                    exec_context=exec_context,
                    original_context=callback_context,
                    follow_up_interval=follow_up_interval,
                    current_attempt=current_attempt,
                    max_follow_ups=max_follow_ups,
                    created_by_user_id=payload.get("created_by_user_id"),
                    definition_record=payload.get("tool_call_review_definition_record"),
                )
                logger.info("Successfully scheduled follow-up reminder")
            except Exception as e:
                logger.exception(f"Failed to schedule follow-up reminder: {e}")
        else:
            logger.debug(
                f"Not scheduling follow-up reminder for {interface_type}:{conversation_id}: "
                f"conditions not met"
            )

    try:
        await process_callback()
    except Exception as e:
        # Catch errors during the generate_llm_response_for_chat call or sending/saving messages
        # Need interface_type and conversation_id here
        interface_type = exec_context.interface_type
        conversation_id = exec_context.conversation_id

        logger.exception(
            f"Failed during LLM callback processing for {interface_type}:{conversation_id}: {e}"
        )
        # Raise the exception to ensure the task is marked as failed
        raise


class TaskWorker:
    """Manages the task processing loop and handler registry."""

    def __init__(
        self,
        processing_service: ProcessingService,
        chat_interface: ChatInterface,
        calendar_config: CalendarConfig | None,
        timezone: ZoneInfo,
        embedding_generator: EmbeddingGenerator,
        shutdown_event_instance: asyncio.Event | None = None,  # Made optional
        clock: Clock | None = None,
        indexing_source: IndexingSource | None = None,
        engine: AsyncEngine
        | None = None,  # Add engine parameter for dependency injection
        event_sources: EventSourcesById | None = None,
        handler_timeout: float = TASK_HANDLER_TIMEOUT,  # Configurable timeout per instance
        handler_timeout_overrides: dict[str, float] | None = None,
        chat_interfaces: dict[str, ChatInterface] | None = None,
        confirmation_result_waiters: ConfirmationResultWaiterRegistry | None = None,
        confirmation_ui_managers: dict[str, ConfirmationUIManager] | None = None,
        notification_dispatcher: Notifier | None = None,
        stream_hub: ConversationStreamHub | None = None,
        min_priority: TaskPriority | None = None,
        thread_turn_runner: ThreadTurnRunner | None = None,
        turn_lease_registry: TurnLeaseRegistry | None = None,
        claim_renew_seconds: float = TASK_CLAIM_RENEW_SECONDS,
        background_turns: BackgroundTurnRunner | None = None,
        delegated_turn_budget: float = DELEGATED_RUN_TURN_BUDGET_SECONDS,
    ) -> None:
        """Initializes the TaskWorker with its dependencies.

        ``min_priority`` reserves this worker for tasks at or above that lane: it
        claims nothing below it, and it also skips the handlers that can park on
        another queued task, since holding one would occupy the very capacity
        that has to run the task releasing it. A worker with no ``min_priority``
        is a general worker and claims any task it has a handler for.
        """
        self.min_priority = min_priority
        self.processing_service = processing_service
        self.chat_interface = chat_interface
        self.chat_interfaces = chat_interfaces
        self.confirmation_result_waiters = confirmation_result_waiters
        self.confirmation_ui_managers = confirmation_ui_managers
        self.notification_dispatcher = notification_dispatcher
        self.stream_hub = stream_hub
        self.thread_turn_runner = thread_turn_runner
        # Leases the delegation wake turns this worker runs, so one cut off by
        # its process going away is resumed elsewhere.
        self.turn_lease_registry = turn_lease_registry
        # Runs background turns outside this worker's handlers; shared by the
        # whole pool so its concurrency bound is the process's.
        self.background_turns = (
            background_turns
            if background_turns is not None
            else BackgroundTurnRunner(lease_registry=turn_lease_registry)
        )
        self.delegated_turn_budget = delegated_turn_budget
        # Strong references to in-flight stream-hub publish tasks scheduled from
        # on_commit hooks, so the event loop doesn't garbage-collect them mid-flight.
        self._hub_publish_tasks: set[asyncio.Task[object]] = set()
        # Use provided shutdown_event_instance or create a new instance-specific event
        # Don't use the module-level shutdown_event as it persists across test runs
        self.shutdown_event = (
            shutdown_event_instance
            if shutdown_event_instance is not None
            else asyncio.Event()
        )
        self.calendar_config: CalendarConfig = (
            calendar_config if calendar_config else {}
        )
        self.timezone = timezone
        self.embedding_generator = embedding_generator
        self.clock = (
            clock if clock is not None else SystemClock()
        )  # Store the clock instance
        self.indexing_source = indexing_source
        self.event_sources = event_sources  # Store event sources
        self.engine = engine  # Store the engine for database operations
        self.handler_timeout = handler_timeout  # Store timeout per instance
        # Per-task-type timeout overrides; falls back to handler_timeout when a
        # task type is not present (see DEFAULT_TASK_HANDLER_TIMEOUT_OVERRIDES).
        self.handler_timeout_overrides: dict[str, float] = (
            dict(DEFAULT_TASK_HANDLER_TIMEOUT_OVERRIDES)
            if handler_timeout_overrides is None
            else dict(handler_timeout_overrides)
        )
        # Initialize handlers - specific handlers are registered externally
        # Update handler signature type hint
        self.task_handlers: dict[str, TaskHandler] = {}
        # Which task types are work nobody is waiting on, so the LLM calls they
        # make may queue for discounted capacity (docs/design/flex-inference.md).
        self.task_workloads: dict[str, Workload] = {}
        self.worker_id = f"worker-{uuid.uuid4()}"
        if claim_renew_seconds * 3 > STALE_TASK_TIMEOUT_MINUTES * 60:
            raise ValueError(
                f"claim_renew_seconds ({claim_renew_seconds}) must leave the "
                f"{STALE_TASK_TIMEOUT_MINUTES}-minute stale-claim cutoff room "
                "for missed renewals"
            )
        self.claim_renew_seconds = claim_renew_seconds
        self.last_activity: datetime | None = None  # Track last activity time
        self._update_last_activity()  # Set initial activity
        # The task this worker is running and when its handler timeout expires,
        # which is what the health monitor judges a busy worker against.
        self.current_task_id: str | None = None
        self.current_task_deadline: datetime | None = None
        logger.info(f"TaskWorker instance {self.worker_id} created.")

    def _update_last_activity(self) -> None:
        """Updates the last activity timestamp."""
        self.last_activity = self.clock.now()

    def stuck_reason(self) -> str | None:
        """Why this worker looks stuck, or None if it does not.

        A busy worker is judged against its current task's own handler
        timeout, so a handler allowed to run for half an hour is not taken for
        a stuck one ten minutes in. An idle worker is stuck once it has stopped
        completing polls.
        """
        now = self.clock.now()
        if self.current_task_deadline is not None:
            overdue = (now - self.current_task_deadline).total_seconds()
            if overdue > WORKER_STUCK_GRACE_SECONDS:
                return (
                    f"task {self.current_task_id} is {overdue:.0f}s past its "
                    "handler timeout"
                )
            return None
        if self.last_activity is None:
            return None
        idle = (now - self.last_activity).total_seconds()
        if idle > WORKER_IDLE_STUCK_SECONDS:
            return f"no activity for {idle:.0f}s"
        return None

    def _launch_turn_task(self, task: TaskDict, wake_up_event: asyncio.Event) -> None:
        """Process a claimed task whose handler is an LLM turn as a background turn.

        Everything after the claim runs there exactly as it would here --
        handler timeout, completion, recurrence, retries -- while this worker
        goes back to the queue.
        """
        assert self.engine is not None
        engine = self.engine

        async def process() -> None:
            renewer = asyncio.create_task(
                self._renew_claim_while_running(task["task_id"])
            )
            try:
                advance_request = await self._process_task(
                    Database(engine=engine), task, wake_up_event
                )
            except asyncio.CancelledError:
                # Stopped by shutdown: hand the task back now rather than
                # leaving its claim to go stale. Its retry resumes the turn.
                await Database(engine=engine).tasks.release_claim(
                    task["task_id"], self.clock.now(), locked_by=self.worker_id
                )
                raise
            finally:
                renewer.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await renewer
            if advance_request is not None:
                await self._flush_schedule_automation_advance_outbox(
                    Database(engine=engine), advance_request.source_task_id
                )

        self.background_turns.launch(
            f"task-turn:{task['task_id']}",
            process(),
            # The task's claim is this turn's liveness: renewed while it runs,
            # reclaimed and retried if its process goes away.
            lease=None,
            database=Database(engine=engine),
            request_suspend=lambda: None,
        )

    async def _renew_claim_while_running(self, task_id: str) -> None:
        """Refresh this worker's claim on ``task_id`` until cancelled."""
        assert self.engine is not None
        tasks = Database(engine=self.engine).tasks
        while True:
            await asyncio.sleep(self.claim_renew_seconds)
            try:
                renewed = await tasks.renew_claim(
                    task_id, self.clock.now(), locked_by=self.worker_id
                )
            except Exception:
                # A missed renewal is absorbed by the stale-claim margin.
                logger.exception("Failed to renew the claim on task %s", task_id)
                continue
            if not renewed:
                logger.warning(
                    "Worker %s no longer holds the claim on task %s; "
                    "stopped renewing it.",
                    self.worker_id,
                    task_id,
                )
                return

    def _timeout_for_task_type(self, task_type: str) -> float:
        """Resolve the handler timeout for a task type.

        Returns the per-task-type override if one is configured, otherwise the
        instance default ``handler_timeout``.
        """
        return self.handler_timeout_overrides.get(task_type, self.handler_timeout)

    def _delegated_turn_budget(self) -> float:
        """How long a delegated run's turn may take before it is failed as timed out."""
        return self.delegated_turn_budget

    async def _fail_timed_out_delegation_run(
        self,
        exec_context: ToolExecutionContext,
        *,
        delegation_id: str,
        budget_seconds: float,
    ) -> None:
        """Fail a run whose turn outlasted its budget, saying that it timed out."""
        logger.warning(
            "Delegated profile run %s timed out after %.0f seconds.",
            delegation_id,
            budget_seconds,
        )
        await self._fail_delegation_run(
            exec_context,
            delegation_id=delegation_id,
            error=_delegated_run_timeout_error(budget_seconds),
            local_failure_kind="timeout",
        )

    def register_task_handler(
        self,
        task_type: str,
        # Update handler signature type hint
        handler: TaskHandler,
        *,
        workload: Workload = Workload.INTERACTIVE,
    ) -> None:
        """Register a task handler function for a specific task type.

        ``workload`` says whether anybody waits on the task's result. It is
        interactive unless the registration says otherwise, so a task type
        nobody classified pays full price rather than making a person wait.
        """
        self.task_handlers[task_type] = handler
        self.task_workloads[task_type] = workload
        logger.info(
            f"Worker {self.worker_id}: Registered handler for task type: {task_type}"
        )

    # Update return type hint
    def get_task_handlers(
        self,
    ) -> dict[str, TaskHandler]:
        """Return the current task handlers dictionary for this worker."""
        return self.task_handlers

    def dequeued_task_types(self) -> list[str]:
        """The task types this worker claims from the queue right now.

        Task types that run as background turns are left in the queue while
        the turn runner is full.
        """
        if self.background_turns.has_capacity():
            return list(self.task_handlers)
        return [
            task_type
            for task_type in self.task_handlers
            if task_type not in BACKGROUND_TURN_TASK_TYPES
        ]

    async def handle_delegated_profile_run(
        self,
        exec_context: ToolExecutionContext,
        payload: DelegatedProfileRunPayload,
    ) -> None:
        """Execute a durable asynchronous profile delegation run."""
        delegation_id = payload.get("delegation_id")
        if not delegation_id:
            raise ValueError("delegated_profile_run payload missing delegation_id")

        run = await exec_context.db_context.delegation_runs.get_by_delegation_id(
            delegation_id
        )
        if run is None:
            raise ValueError(f"Delegation run '{delegation_id}' not found")

        if run["status"] in TERMINAL_DELEGATION_STATUSES:
            # A terminal run is re-entered only when a prior attempt did not
            # get as far as queuing its delivery; queue it (keyed on
            # notified_at).
            if run["notified_at"] is None:
                await self._queue_delegation_delivery(exec_context, run, force=False)
            else:
                logger.info(
                    "Delegation run %s already terminal (%s) and notified.",
                    delegation_id,
                    run["status"],
                )
            return

        resume = payload.get("resume")
        if run["status"] == "running" and resume is None:
            # The run's turn holds a lease, which resumes it if it was cut off;
            # this task is a stray retry of the one that launched it.
            logger.info(
                "Delegation run %s is already running; its turn lease owns it.",
                delegation_id,
            )
            return

        processing_service = exec_context.processing_service
        registry = (
            processing_service.processing_services_registry
            if processing_service is not None
            else None
        )
        target_service = registry.get(run["target_service_id"]) if registry else None
        if target_service is None:
            await self._fail_delegation_run(
                exec_context,
                delegation_id=delegation_id,
                error=f"Target service profile '{run['target_service_id']}' not found.",
            )
            return

        allowed_sources = target_service.service_config.allowed_delegation_sources
        if (
            allowed_sources is not None
            and run["source_profile_id"] not in allowed_sources
        ):
            await self._fail_delegation_run(
                exec_context,
                delegation_id=delegation_id,
                error=(
                    f"Profile '{run['source_profile_id']}' is no longer permitted "
                    f"to delegate to '{run['target_service_id']}'."
                ),
            )
            return

        if run["run_kind"] == "thread" and isinstance(
            target_service, PollableDelegationService
        ):
            await self._fail_delegation_run(
                exec_context,
                delegation_id=delegation_id,
                error=(
                    f"Profile '{run['target_service_id']}' runs remotely, and a "
                    "thread can only run on a local profile."
                ),
            )
            return

        if isinstance(target_service, PollableDelegationService):
            # Remote (pollable) target: submit without blocking and hand off to
            # the self-rescheduling poll task instead of running the turn inline.
            if run["status"] == "awaiting_remote":
                # A retry of a run that already claimed awaiting_remote.
                if run["remote_task_id"]:
                    # We already learned the remote-assigned id, so re-attach by
                    # enqueuing a poll rather than re-submitting (which would
                    # create a duplicate remote task).
                    await self._enqueue_delegation_poll(
                        exec_context,
                        run,
                        exec_context.inherited_task_priority(),
                        delay_seconds=_poll_interval_for(target_service),
                    )
                else:
                    # No remote id yet — the first submit's response was lost;
                    # re-submit to (re)create the task and learn its id.
                    await self._resubmit_awaiting_remote(
                        exec_context, run, target_service
                    )
            else:
                await self._submit_pollable_delegation(
                    exec_context, run, target_service
                )
            return

        local_target = cast("ProcessingService", target_service)
        if resume is not None:
            await self._resume_delegated_turn(
                exec_context, payload, run, local_target, resume
            )
            return
        if not self.background_turns.has_capacity():
            await self._defer_delegated_run(exec_context, payload, run)
            return
        if not payload.get("continuation") and self._runs_on_thread_surface(run):
            await self._start_thread_first_turn(
                exec_context, payload, run, local_target, resumed=None
            )
            return

        kind: DelegatedTurnKind = (
            "continuation" if payload.get("continuation") else "request"
        )
        # A thread run's request was written into the thread under its own turn.
        turn_id = (
            run["turn_id"]
            if kind == "request" and run["turn_id"] is not None
            else str(uuid.uuid4())
        )
        claimed = await self._claim_delegated_run(
            exec_context, run, local_target, turn_id, kind
        )
        if claimed is None:
            # The conditional mark_running matched no row: the run is no longer
            # queued — the stale-run reaper failed it, or a sibling worker
            # claimed it first — so do not (re-)execute the delegated turn here.
            logger.warning(
                "Delegation run %s was no longer queued when claiming it for "
                "execution (reaper or sibling worker raced); skipping.",
                delegation_id,
            )
            return
        started, lease = claimed
        self._launch_delegated_turn(
            exec_context,
            started,
            local_target,
            turn_id=turn_id,
            kind=kind,
            lease=lease,
            resume=False,
        )

    async def _claim_delegated_run(
        self,
        exec_context: ToolExecutionContext,
        run: DelegationRunDict,
        local_target: ProcessingService,
        turn_id: str,
        kind: DelegatedTurnKind,
    ) -> tuple[DelegationRunDict, TurnLease | None] | None:
        """Mark a queued run running and arm its turn's lease, together.

        None when the run was no longer queued.
        """
        clock = exec_context.clock or self.clock

        async def _claim(
            txn: DatabaseTransaction,
        ) -> tuple[DelegationRunDict, TurnLease | None] | None:
            started = await txn.delegation_runs.mark_running(
                run["delegation_id"], clock.now()
            )
            if started is None:
                return None
            lease = await self._arm_delegated_turn_lease(
                txn.tasks, started, local_target, turn_id, kind, attempt=0
            )
            return started, lease

        return await exec_context.db_context.atomic(_claim)

    def _runs_on_thread_surface(self, run: DelegationRunDict) -> bool:
        """Whether ``run``'s first turn runs live in its thread."""
        return (
            run["run_kind"] == "thread"
            and self.thread_turn_runner is not None
            and self.thread_turn_runner.handles(run)
        )

    async def _arm_delegated_turn_lease(
        self,
        tasks: TasksRepository,
        run: DelegationRunDict,
        local_target: ProcessingService,
        turn_id: str,
        kind: DelegatedTurnKind,
        *,
        attempt: int,
    ) -> TurnLease | None:
        """Arm the lease that resumes a delegated turn if its process goes away."""
        registry = self.background_turns.lease_registry
        if registry is None:
            return None
        return await registry.arm(
            tasks,
            TurnResumePayload(
                resumer=DELEGATED_RUN_RESUMER,
                interface_type=run["interface_type"],
                conversation_id=run["conversation_id"],
                turn_id=turn_id,
                user_id=run["user_id"] or "",
                user_name=run["user_name"] or "",
                processing_profile_id=local_target.service_config.id,
                attempt=attempt,
                delegation_id=run["delegation_id"],
                delegated_turn=kind,
            ),
        )

    def _launch_delegated_turn(
        self,
        exec_context: ToolExecutionContext,
        run: DelegationRunDict,
        local_target: ProcessingService,
        *,
        turn_id: str,
        kind: DelegatedTurnKind,
        lease: TurnLease | None,
        resume: bool,
    ) -> None:
        """Hand a claimed run's turn to the background turn runner."""
        controller = _SuspendableTurnController()
        self.background_turns.launch(
            f"delegated-turn:{run['delegation_id']}:{turn_id}",
            self._drive_delegated_turn(
                exec_context,
                run,
                local_target,
                turn_id=turn_id,
                kind=kind,
                controller=controller,
                resume=resume,
            ),
            lease=lease,
            database=exec_context.db_context,
            request_suspend=controller.request_suspend,
        )

    def _remaining_turn_budget(self, run: DelegationRunDict, now: datetime) -> float:
        """What is left of the run's turn budget, counted from when it started.

        A resumed turn carries on against the budget its run started with
        rather than getting a fresh one.
        """
        return self._run_turn_deadline(run, now).remaining_seconds(now)

    def _run_turn_deadline(self, run: DelegationRunDict, now: datetime) -> TurnDeadline:
        """When the run's turn budget runs out; *now* stands in for an unstarted run."""
        started_at = normalize_datetime(run["started_at"]) or now
        return TurnDeadline.starting(started_at, self._delegated_turn_budget())

    @contextlib.asynccontextmanager
    async def _host_subconversation_turn(
        self,
        exec_context: ToolExecutionContext,
        run: DelegationRunDict,
        turn_id: str,
    ) -> AsyncGenerator[_SubconversationTurnHost]:
        """Register a delegated subconversation turn on the subconversation hub."""
        subconversation_id = run["subconversation_id"]
        if self.stream_hub is None or subconversation_id is None:
            yield _SubconversationTurnHost()
            return

        sub_hub = self.stream_hub.subconversations
        clock = exec_context.clock or self.clock
        await sub_hub.start_turn(
            subconversation_id,
            turn_id=turn_id,
            user_id=run["user_id"] or "",
            started_at=clock.now(),
            reject_if_running=False,
        )
        publisher = HubTurnEventPublisher(
            hub=sub_hub,
            conversation_id=subconversation_id,
            turn_id=turn_id,
            db_context=exec_context.db_context,
            attachment_registry=exec_context.attachment_registry,
            acting_user_id=run["user_id"],
        )

        async def end(status: TurnStatus, error: str | None) -> None:
            await publisher.flush()
            await sub_hub.end_turn(
                subconversation_id,
                turn_id=turn_id,
                status=status,
                error=error,
            )

        host = _SubconversationTurnHost(
            on_stream_event=publisher.publish,
            end_turn=end,
        )
        try:
            yield host
        except BaseException:
            await host.end("failed", None)
            raise
        await host.end("complete", None)

    async def _notify_subconversation_hub(
        self, run: DelegationRunDict, *, reason: str
    ) -> None:
        """Nudge any live peeker watching ``run['subconversation_id']`` to reload."""
        subconversation_id = run["subconversation_id"]
        if self.stream_hub is None or subconversation_id is None:
            return
        sub_hub = self.stream_hub.subconversations
        if sub_hub.subscriber_count(subconversation_id) == 0:
            return
        await sub_hub.publish(
            subconversation_id,
            "message",
            turn_id=None,
            payload={"reason": reason, "status": run["status"]},
        )

    async def _drive_delegated_turn(
        self,
        exec_context: ToolExecutionContext,
        run: DelegationRunDict,
        local_target: ProcessingService,
        *,
        turn_id: str,
        kind: DelegatedTurnKind,
        controller: _SuspendableTurnController,
        resume: bool,
    ) -> None:
        """Run a delegated turn to its outcome, on the background turn runner.

        Everything the turn can end in is recorded here: its result, a failure,
        a timeout, or a stop. The one exception is a suspension for shutdown,
        which leaves the run ``running`` for its lease to resume.
        """
        clock = exec_context.clock or self.clock
        delegation_id = run["delegation_id"]
        confirmation_sources: set[int] = set()
        async with self._host_subconversation_turn(
            exec_context, run, turn_id
        ) as sub_host:
            if kind == "continuation":
                turn = self._run_delegation_continuation(
                    exec_context,
                    run,
                    local_target,
                    confirmation_sources,
                    turn_id=turn_id,
                    controller=controller,
                    resume=resume,
                    on_stream_event=sub_host.on_stream_event,
                )
            else:
                turn = self._run_delegated_request(
                    exec_context,
                    run,
                    local_target,
                    confirmation_sources,
                    turn_id=turn_id,
                    controller=controller,
                    resume=resume,
                    on_stream_event=sub_host.on_stream_event,
                )
            turn_budget = self._remaining_turn_budget(run, clock.now())
            deadline = asyncio.timeout(turn_budget)
            try:
                async with deadline:
                    result = await self._run_stoppable_delegated_turn(
                        exec_context, delegation_id, local_target, turn
                    )
            except Exception:
                if deadline.expired():
                    await self._withdraw_stopped_turn_confirmations(
                        exec_context, run, confirmation_sources
                    )
                    await self._fail_timed_out_delegation_run(
                        exec_context,
                        delegation_id=delegation_id,
                        budget_seconds=self._delegated_turn_budget(),
                    )
                    await sub_host.end("failed", "timed_out")
                    return
                error = traceback.format_exc()
                logger.exception(
                    "Delegated profile run %s raised during execution.", delegation_id
                )
                await self._fail_delegation_run(
                    exec_context,
                    delegation_id=delegation_id,
                    error=error,
                )
                await sub_host.end("failed", error)
                return

            if result is None:
                if controller.suspend_requested:
                    logger.info(
                        "Delegated turn of run %s was suspended for shutdown.",
                        delegation_id,
                    )
                    await sub_host.end("failed", "suspended")
                    return
                await self._withdraw_stopped_turn_confirmations(
                    exec_context, run, confirmation_sources
                )
                await sub_host.end("cancelled", "cancelled")
                return
            await self._settle_delegated_turn(exec_context, run, result)
            await sub_host.end(
                "failed" if result.error_traceback else "complete",
                result.error_traceback,
            )

    async def _defer_delegated_run(
        self,
        exec_context: ToolExecutionContext,
        payload: DelegatedProfileRunPayload,
        run: DelegationRunDict,
    ) -> None:
        """Try the run again shortly, as a fresh task, while others finish.

        A fresh task rather than a retry: waiting for room is not a failure,
        and running out of retries would strand the run.
        """
        clock = exec_context.clock or self.clock
        await exec_context.db_context.tasks.enqueue(
            task_id=f"{DELEGATED_PROFILE_RUN_TASK_TYPE}_{uuid.uuid4().hex}",
            task_type=DELEGATED_PROFILE_RUN_TASK_TYPE,
            payload=cast("dict[str, object]", dict(payload)),
            scheduled_at=clock.now() + timedelta(seconds=BACKGROUND_TURN_DEFER_SECONDS),
            max_retries_override=1,
            priority=exec_context.inherited_task_priority(),
        )
        logger.info(
            "Delegation run %s is waiting for a background turn slot (%d running); "
            "rescheduled.",
            run["delegation_id"],
            self.background_turns.running,
        )

    async def _resume_delegated_turn(
        self,
        exec_context: ToolExecutionContext,
        payload: DelegatedProfileRunPayload,
        run: DelegationRunDict,
        local_target: ProcessingService,
        resumed: ResumedDelegatedTurn,
    ) -> None:
        """Continue a delegated turn whose process went away partway through."""
        clock = exec_context.clock or self.clock
        delegation_id = run["delegation_id"]
        turn_id = resumed["turn_id"]
        if run["status"] != "running":
            logger.info(
                "Not resuming turn %s of delegation %s: the run is %s.",
                turn_id,
                delegation_id,
                run["status"],
            )
            return
        if resumed["attempt"] > MAX_RESUME_ATTEMPTS:
            await self._fail_delegation_run(
                exec_context,
                delegation_id=delegation_id,
                error=(
                    "The delegated run was interrupted by a restart "
                    f"{resumed['attempt']} times and was not resumed again. It "
                    "was not re-run from the start, because that could repeat "
                    "actions it had already taken."
                ),
            )
            return
        if self._remaining_turn_budget(run, clock.now()) <= 0:
            await self._fail_timed_out_delegation_run(
                exec_context,
                delegation_id=delegation_id,
                budget_seconds=self._delegated_turn_budget(),
            )
            return
        history = exec_context.db_context.message_history
        if await history.has_terminal_reply_for_turn(turn_id):
            # The turn finished; only settling the run was cut off.
            await self._settle_finished_turn(exec_context, run, turn_id)
            return
        if not self.background_turns.has_capacity():
            await self._defer_delegated_run(exec_context, payload, run)
            return
        if resumed["kind"] == "request" and self._runs_on_thread_surface(run):
            await self._start_thread_first_turn(
                exec_context, payload, run, local_target, resumed=resumed
            )
            return
        # A turn cut off before it saved its input -- a request's prompt, a
        # continuation's children's results -- has done nothing yet, so it
        # starts afresh under the same turn id.
        resume = (
            await history.get_first_row_by_turn_id(turn_id, role="user") is not None
        )
        lease = await self._arm_delegated_turn_lease(
            exec_context.db_context.tasks,
            run,
            local_target,
            turn_id,
            resumed["kind"],
            attempt=resumed["attempt"],
        )
        logger.info(
            "Resuming turn %s of delegation %s (attempt %d).",
            turn_id,
            delegation_id,
            resumed["attempt"],
        )
        self._launch_delegated_turn(
            exec_context,
            run,
            local_target,
            turn_id=turn_id,
            kind=resumed["kind"],
            lease=lease,
            resume=resume,
        )

    async def _settle_finished_turn(
        self,
        exec_context: ToolExecutionContext,
        run: DelegationRunDict,
        turn_id: str,
    ) -> None:
        """Settle a run whose turn finished before its process went away."""
        reply = await exec_context.db_context.message_history.get_undelivered_terminal_reply(
            turn_id
        )
        if reply is None:
            await self._fail_delegation_run(
                exec_context,
                delegation_id=run["delegation_id"],
                error=(
                    "The delegated run finished, but the assistant restarted "
                    "before its result was recorded, and the result could not "
                    "be recovered."
                ),
            )
            return
        await self._settle_delegated_turn(
            exec_context, run, _result_from_terminal_row(reply)
        )

    async def _run_stoppable_delegated_turn(
        self,
        exec_context: ToolExecutionContext,
        delegation_id: str,
        local_target: ProcessingService,
        turn_coro: Coroutine[object, object, ChatInteractionResult],
    ) -> ChatInteractionResult | None:
        """Run a delegated turn where ``cancel_delegation`` can stop it.

        Returns ``None`` when the turn was stopped. The turn is registered,
        held at a gate, before the run is read back, so a cancellation lands
        either way: one committed before the read stops the turn before it
        starts, and one after it finds the registered turn to cancel.
        """
        admitted = asyncio.Event()

        async def run_when_admitted() -> ChatInteractionResult:
            try:
                await admitted.wait()
            except asyncio.CancelledError:
                turn_coro.close()
                raise
            return await turn_coro

        turn = asyncio.create_task(run_when_admitted())
        registry = local_target.delegation_turns
        with (
            registry.running(delegation_id, turn)
            if registry is not None
            else contextlib.nullcontext()
        ):
            try:
                current = (
                    await exec_context.db_context.delegation_runs.get_by_delegation_id(
                        delegation_id
                    )
                )
            except BaseException:
                turn.cancel()
                raise
            if current is None or current["status"] != "running":
                turn.cancel()
            admitted.set()
            try:
                return await turn
            except asyncio.CancelledError:
                current_task = asyncio.current_task()
                if current_task is not None and current_task.cancelling():
                    raise
                logger.info(
                    "Delegated turn of run %s was stopped by a cancellation.",
                    delegation_id,
                )
                return None

    async def _withdraw_stopped_turn_confirmations(
        self,
        exec_context: ToolExecutionContext,
        run: DelegationRunDict,
        confirmation_sources: set[int],
    ) -> None:
        """Reject what a stopped turn left waiting for approval.

        Approving one would still run the call, on behalf of a turn the user
        stopped, so what it asked for goes with it.
        """
        user_id = run["user_id"]
        if user_id is None or not confirmation_sources:
            return
        unrejected = await ConfirmationService(
            db=exec_context.db_context
        ).withdraw_pending_for_messages(
            user_id=user_id,
            source_message_internal_ids=confirmation_sources,
            interface=run["interface_type"],
        )
        if unrejected:
            logger.warning(
                "%d confirmation(s) of stopped delegation %s could not be withdrawn.",
                unrejected,
                run["delegation_id"],
            )

    async def _run_delegated_request(
        self,
        exec_context: ToolExecutionContext,
        run: DelegationRunDict,
        local_target: ProcessingService,
        confirmation_sources: set[int],
        *,
        turn_id: str,
        controller: _SuspendableTurnController,
        resume: bool,
        on_stream_event: Callable[[LLMStreamEvent], Awaitable[None]] | None = None,
    ) -> ChatInteractionResult:
        """Run a delegation's first turn, on the request it was created with."""
        content_parts = cast(
            "list[ContentPartDict]",
            run["content_parts_json"],
        )
        chat_interface = self._chat_interface_for_interface(
            exec_context,
            run["interface_type"],
        )
        request_confirmation_callback = self._build_delegation_confirmation_callback(
            run, confirmation_sources
        )
        return await local_target.handle_chat_interaction(
            db_context=exec_context.db_context,
            interface_type=run["interface_type"],
            conversation_id=run["conversation_id"],
            trigger_content_parts=content_parts,
            trigger_interface_message_id=None,
            user_name=run["user_name"] or exec_context.user_name,
            user_id=run["user_id"],
            replied_to_interface_id=None,
            chat_interface=chat_interface,
            chat_interfaces=exec_context.chat_interfaces,
            confirmation_ui_managers=self._confirmation_ui_managers_for(exec_context),
            request_confirmation_callback=request_confirmation_callback,
            subconversation_id=run["subconversation_id"],
            # A thread run's request was written into the thread when it was
            # started, under the turn it runs as.
            turn_id=turn_id,
            reuse_existing_user_row=run["run_kind"] == "thread",
            mid_turn_input_provider=controller,
            resume=resume,
            initial_taint_sources=_taint_sources_from_delegation_run(run),
            tool_call_review_trigger=await _delegation_run_review_trigger(
                exec_context,
                run,
                trigger_type="delegation_request",
                active_request_role="user",
                payload_present=False,
            ),
            model_selection=_frozen_model_selection(run, local_target),
            on_stream_event=on_stream_event,
            turn_deadline=self._run_turn_deadline(
                run, (exec_context.clock or self.clock).now()
            ),
        )

    async def _start_thread_first_turn(
        self,
        exec_context: ToolExecutionContext,
        payload: DelegatedProfileRunPayload,
        run: DelegationRunDict,
        target: ProcessingService,
        *,
        resumed: ResumedDelegatedTurn | None,
    ) -> None:
        """Start a thread's first turn on the surface its user watches it on.

        The run is claimed only once the turn is registered there, so a turn the
        user sent into the thread first -- which absorbs the queued run -- and
        this one never both run. The claim arms the turn's lease, and a
        background turn waits for the turn and settles the run, so this returns
        while the turn runs. A turn already in progress in the thread leaves the
        run as it was, to be tried again shortly.
        """
        assert self.thread_turn_runner is not None
        delegation_id = run["delegation_id"]
        turn_id = run["turn_id"]
        if turn_id is None:
            raise ValueError(f"Thread run {delegation_id} has no turn id to run as.")
        # Filled by claim(), which the runner calls once the turn is visible.
        claimed: list[tuple[DelegationRunDict, TurnLease | None]] = []

        async def claim() -> bool:
            if resumed is not None:
                lease = await self._arm_delegated_turn_lease(
                    exec_context.db_context.tasks,
                    run,
                    target,
                    turn_id,
                    "request",
                    attempt=resumed["attempt"],
                )
                claimed.append((run, lease))
                return True
            started = await self._claim_delegated_run(
                exec_context, run, target, turn_id, "request"
            )
            if started is not None:
                claimed.append(started)
            return started is not None

        started_turn = await self.thread_turn_runner.start_first_turn(
            run,
            target=target,
            model_selection=_frozen_model_selection(run, target),
            tool_call_review_trigger=await _delegation_run_review_trigger(
                exec_context,
                run,
                trigger_type="delegation_request",
                active_request_role="user",
                payload_present=False,
            ),
            claim=claim,
            resume=resumed is not None,
        )
        if started_turn is None:
            current = (
                await exec_context.db_context.delegation_runs.get_by_delegation_id(
                    delegation_id
                )
            )
            if resumed is not None or (
                current is not None and current["status"] == "queued"
            ):
                logger.info(
                    "Thread run %s is waiting for the turn in progress in its "
                    "conversation.",
                    delegation_id,
                )
                await self._defer_delegated_run(exec_context, payload, run)
            return
        claimed_run, lease = claimed[0]
        self.background_turns.launch(
            f"thread-first-turn:{delegation_id}",
            self._settle_thread_first_turn(exec_context, claimed_run, started_turn),
            lease=lease,
            database=exec_context.db_context,
            request_suspend=started_turn.request_suspend,
        )

    async def _settle_thread_first_turn(
        self,
        exec_context: ToolExecutionContext,
        run: DelegationRunDict,
        started_turn: StartedThreadTurn,
    ) -> None:
        """Wait for a thread's first turn, then settle its run."""
        clock = exec_context.clock or self.clock
        delegation_id = run["delegation_id"]
        deadline = asyncio.timeout(self._remaining_turn_budget(run, clock.now()))
        try:
            async with deadline:
                outcome = await started_turn.outcome()
        except Exception:
            if deadline.expired():
                await self._fail_timed_out_delegation_run(
                    exec_context,
                    delegation_id=delegation_id,
                    budget_seconds=self._delegated_turn_budget(),
                )
                return
            logger.exception("Thread run %s raised during its turn.", delegation_id)
            await self._fail_delegation_run(
                exec_context, delegation_id=delegation_id, error=traceback.format_exc()
            )
            return
        if outcome is None:
            # Suspended by a shutdown: the lease hands the turn on.
            return
        await self._settle_delegated_turn(
            exec_context,
            run,
            ChatInteractionResult(
                status=ChatInteractionStatus.SUCCESS,
                text_reply=outcome.reply_text,
            )
            if outcome.succeeded
            else ChatInteractionResult(
                status=ChatInteractionStatus.ERROR,
                text_reply="The thread's first turn did not complete.",
                error_traceback=outcome.error,
            ),
        )

    async def _run_delegation_continuation(
        self,
        exec_context: ToolExecutionContext,
        run: DelegationRunDict,
        local_target: ProcessingService,
        confirmation_sources: set[int],
        *,
        turn_id: str,
        controller: _SuspendableTurnController,
        resume: bool,
        on_stream_event: Callable[[LLMStreamEvent], Awaitable[None]] | None = None,
    ) -> ChatInteractionResult:
        """Run the turn that follows a run's own delegations finishing.

        Their results go into the run's history as internal data rows and are
        marked delivered in the same transaction, before the turn starts: once
        the rows exist the results have reached the run, and a turn that then
        fails must not have them delivered a second time somewhere else. A
        resumed turn finds those rows already written under its turn.
        """
        if resume:
            children: list[DelegationRunDict] = []
            data_ids = [
                row["internal_id"]
                for row in await exec_context.db_context.message_history.get_rows_by_turn_id(
                    turn_id
                )
                if row["role"] == "user" and row["is_internal"]
            ]
        else:
            children = [
                child
                for child in await exec_context.db_context.delegation_runs.list_undelivered_children(
                    run
                )
                if child["status"] in TERMINAL_DELEGATION_STATUSES
            ]
            data_ids = await self._record_continuation_results(
                exec_context, run, local_target, children, turn_id
            )
        trigger_attachments = [
            attachment
            for child in children
            for attachment in self._delegation_notification_attachments(child) or []
        ]
        return await local_target.handle_chat_interaction(
            db_context=exec_context.db_context,
            interface_type=run["interface_type"],
            conversation_id=run["conversation_id"],
            trigger_content_parts=[
                {"type": "text", "text": _delegation_continuation_text(children)}
            ],
            trigger_interface_message_id=None,
            user_name=run["user_name"] or exec_context.user_name,
            user_id=run["user_id"],
            replied_to_interface_id=None,
            chat_interface=self._chat_interface_for_interface(
                exec_context, run["interface_type"]
            ),
            chat_interfaces=exec_context.chat_interfaces,
            confirmation_ui_managers=self._confirmation_ui_managers_for(exec_context),
            request_confirmation_callback=self._build_delegation_confirmation_callback(
                run, confirmation_sources
            ),
            trigger_attachments=trigger_attachments or None,
            subconversation_id=run["subconversation_id"],
            thread_root_id=data_ids[0] if data_ids else None,
            trigger_is_internal=True,
            pinned_history_message_ids=data_ids,
            trigger_role="system",
            turn_id=turn_id,
            mid_turn_input_provider=controller,
            resume=resume,
            initial_taint_sources=_taint_sources_from_delegation_run(run),
            tool_call_review_trigger=await _delegation_run_review_trigger(
                exec_context,
                run,
                trigger_type="delegation_completion",
                active_request_role="system",
                payload_present=True,
            ),
            model_selection=_frozen_model_selection(run, local_target),
            on_stream_event=on_stream_event,
            turn_deadline=self._run_turn_deadline(
                run, (exec_context.clock or self.clock).now()
            ),
        )

    async def _record_continuation_results(
        self,
        exec_context: ToolExecutionContext,
        run: DelegationRunDict,
        local_target: ProcessingService,
        children: list[DelegationRunDict],
        turn_id: str,
    ) -> list[int]:
        """Write finished children's results into the run's history, delivered."""
        clock = exec_context.clock or self.clock
        child_taints = [
            await delegation_run_result_taint_metadata(exec_context.db_context, child)
            for child in children
        ]

        async def _record_results(txn: DatabaseTransaction) -> list[int]:
            data_ids: list[int] = []
            for child, taint in zip(children, child_taints, strict=True):
                data_id = await txn.message_history.add_message(
                    UserMessage(
                        content=self._delegation_wakeup_data_text(child),
                        taint_metadata=floor_machine_authored_metadata(taint),
                        authorship_taint_metadata=floor_machine_authored_metadata(
                            taint
                        ),
                    ),
                    interface_type=run["interface_type"],
                    conversation_id=run["conversation_id"],
                    turn_id=turn_id,
                    timestamp=clock.now(),
                    processing_profile_id=local_target.service_config.id,
                    user_id=run["user_id"],
                    attachments=self._delegation_notification_attachments(child),
                    subconversation_id=run["subconversation_id"],
                    is_internal=True,
                )
                if data_id is None:
                    raise RuntimeError(
                        f"Failed to persist the result of delegation "
                        f"{child['delegation_id']} for {run['delegation_id']}."
                    )
                await txn.delegation_runs.mark_notified(
                    delegation_id=child["delegation_id"],
                    result_message_internal_id=data_id,
                    notified_at=clock.now(),
                )
                data_ids.append(data_id)
            return data_ids

        return await exec_context.db_context.atomic(_record_results)

    async def _settle_delegated_turn(
        self,
        exec_context: ToolExecutionContext,
        run: DelegationRunDict,
        result: ChatInteractionResult,
    ) -> None:
        """Finish a run after one of its turns, unless it is still waiting.

        A turn that handed delegations of its own off to the background has
        not produced the run's answer -- it has produced a note that work is
        under way. Finishing the run on it would hand that note to the caller
        as the result, and each child's completion would then wake this
        profile with nobody left to answer to. The run waits instead, and the
        turn that follows its children is what gets judged again here.
        """
        delegation_id = run["delegation_id"]
        if result.error_traceback is None:
            outstanding = (
                await exec_context.db_context.delegation_runs.list_undelivered_children(
                    run
                )
            )
            if outstanding and await self._park_until_children_finish(
                exec_context, delegation_id
            ):
                logger.info(
                    "Delegation run %s is waiting on %d delegation(s) of its own.",
                    delegation_id,
                    len(outstanding),
                )
                return
        await self._finalize_delegation_run(exec_context, delegation_id, result)

    async def _park_until_children_finish(
        self, exec_context: ToolExecutionContext, delegation_id: str
    ) -> bool:
        """Park a run and, if its children have all finished, queue its next turn.

        One transaction, so no crash can leave a run parked with nothing
        queued and no child left to queue it. Returns False when the run was no
        longer ``running`` to park.
        """
        clock = exec_context.clock or self.clock
        priority = exec_context.inherited_task_priority()

        async def _park(txn: DatabaseTransaction) -> bool:
            parked = await txn.delegation_runs.mark_awaiting_children(delegation_id)
            if parked is None:
                return False
            await queue_continuation_if_ready(txn, parked, clock.now(), priority)
            return True

        return await exec_context.db_context.atomic(_park)

    async def _deliver_to_waiting_parent(
        self,
        exec_context: ToolExecutionContext,
        run: DelegationRunDict,
    ) -> bool:
        """Leave a finished child's result to the delegated run that started it.

        A run started from inside another delegation answers to that run, not
        to the person: while its parent is still live, the parent's next turn
        is what receives the result. Returns False when there is no live parent
        -- a top-level turn started it, or the parent has already finished --
        and the result is delivered the ordinary way.
        """
        clock = exec_context.clock or self.clock
        return await continue_waiting_parent(
            exec_context.db_context,
            run,
            clock.now(),
            exec_context.inherited_task_priority,
        )

    @staticmethod
    async def _prepare_authenticated_run(
        exec_context: ToolExecutionContext,
        delegation_id: str,
        *,
        failed: bool,
        result_text: str | None = None,
    ) -> AuthenticatedRunSettlement | None:
        return await prepare_authenticated_run(
            exec_context, delegation_id, failed=failed, result_text=result_text
        )

    @staticmethod
    def _terminal_metrics_recorder(
        target_service: object,
        remote_task_id: str,
        *,
        outcome: str = "success",
        cancelled: bool = False,
    ) -> Callable[[], Awaitable[None]] | None:
        """The accounting hook for a remote target, or None if it has none.

        Probed rather than declared on ``PollableDelegationService``: that
        Protocol is ``runtime_checkable`` and the worker uses it to decide
        whether a target polls at all, so a new member would silently demote
        every implementation lacking it -- including targets with no usage to
        report -- back to the inline path.
        """
        record = getattr(target_service, "record_terminal_metrics", None)
        if record is None:
            return None

        async def run() -> None:
            await record(remote_task_id, outcome=outcome, cancelled=cancelled)

        return run

    async def _finalize_delegation_run(
        self,
        exec_context: ToolExecutionContext,
        delegation_id: str,
        result: ChatInteractionResult,
        on_committed: Callable[[], Awaitable[None]] | None = None,
        local_failure_kind: DelegationLocalFailureKind | None = None,
    ) -> bool:
        """Persist a delegation run's terminal result and notify if needed.

        Shared by the inline (local) path and the poll (remote) path. The
        terminal transition is an atomic CAS on non-terminal status, so a poll
        that finishes after the cleanup reaper already failed the same run loses
        the race (``None``) and does not resurrect/overwrite it or double-notify.

        ``on_committed`` runs for the caller that wins that CAS -- the one
        caller that may count the run, since anything recorded by a loser would
        be recorded again by whichever attempt eventually commits. It runs
        before delivery is queued: the run is terminal either way, and a retry
        exits at the terminal-status guard without another chance to record
        it, so accounting must not sit behind delivery.

        Delivery is queued as a task of its own rather than run here: it can
        wake the delegating profile for a whole turn, which must not run in
        whatever is left of this caller's handler budget.

        Returns whether this caller won the CAS.
        """
        clock = exec_context.clock or self.clock
        completed_at = clock.now()
        settlement = await self._prepare_authenticated_run(
            exec_context,
            delegation_id,
            failed=result.error_traceback is not None,
            result_text=result.text_reply,
        )
        if result.error_traceback:
            terminal_run = await exec_context.db_context.delegation_runs.mark_failed(
                delegation_id=delegation_id,
                error=result.error_traceback,
                completed_at=completed_at,
                authenticated_site_state=settlement.envelope if settlement else None,
                local_failure_kind=local_failure_kind,
            )
        else:
            terminal_run = await exec_context.db_context.delegation_runs.mark_completed(
                delegation_id=delegation_id,
                result_text=result.text_reply,
                result_attachment_ids=result.attachment_ids or [],
                completed_at=completed_at,
                authenticated_site_state=settlement.envelope if settlement else None,
            )
        if terminal_run is None:
            # Already terminal (a concurrent reaper/poll won) or gone; the winner
            # delivers the notification.
            logger.info(
                "Delegation run %s was already terminal when finalizing; skipping.",
                delegation_id,
            )
            return False
        if settlement is not None:
            await settlement.on_committed()
        if on_committed is not None:
            await on_committed()
        await self._notify_subconversation_hub(
            terminal_run, reason="delegation_settled"
        )
        await self._schedule_delegation_reconcile(exec_context, terminal_run)
        await self._queue_delegation_delivery(exec_context, terminal_run, force=False)
        return True

    async def _submit_pollable_delegation(
        self,
        exec_context: ToolExecutionContext,
        run: DelegationRunDict,
        target_service: PollableDelegationService,
    ) -> None:
        """Submit a queued run to a remote (pollable) target and hand off to poll.

        Claims ``queued -> awaiting_remote`` (with a NULL remote task id, since
        the remote assigns the id) BEFORE submitting, so the retry-guard prevents
        a duplicate concurrent submit and the wall-clock cap starts. Per A2A spec
        §3.4.2 the submit carries no client task id; the remote-assigned id from
        the response is reconciled into the run. A submit whose response is lost
        leaves the run ``awaiting_remote`` with a NULL id, which the next poll
        recovers by re-submitting. Finalizes inline if a synchronous remote
        returned a terminal task on submit.
        """
        delegation_id = run["delegation_id"]
        clock = exec_context.clock or self.clock
        content_parts = cast("list[ContentPartDict]", run["content_parts_json"])

        remote_context_id = target_service.remote_context_id(
            run["conversation_id"], run["subconversation_id"]
        )
        awaiting = await exec_context.db_context.delegation_runs.mark_awaiting_remote(
            delegation_id,
            remote_task_id=None,
            remote_context_id=remote_context_id,
            started_at=clock.now(),
        )
        if awaiting is None:
            # No longer queued — the reaper failed it or a sibling worker claimed
            # it first. Do not submit.
            logger.warning(
                "Delegation run %s was no longer queued when claiming it for "
                "async submit (reaper or sibling worker raced); skipping.",
                delegation_id,
            )
            return

        try:
            submission = await target_service.submit_async(
                content_parts,
                conversation_id=run["conversation_id"],
                subconversation_id=run["subconversation_id"],
                user_name=run["user_name"] or exec_context.user_name,
                db_context=exec_context.db_context,
                # Both: RemoteA2AService builds its A2A taint metadata from
                # the sources, while a local pollable target reads the state
                # for the approval that rides on it. Emptying either one drops
                # something the other end needs.
                initial_taint_sources=_taint_sources_from_delegation_run(run),
                acting_user_id=run["user_id"],
                initial_taint_state=_taint_state_from_delegation_run(run),
                source_turn_id=run["source_turn_id"],
                model_selection=_model_selection_from_delegation_run(run),
                review_trigger=await _delegation_run_review_trigger(
                    exec_context,
                    run,
                    trigger_type="delegation_request",
                    active_request_role="user",
                    payload_present=False,
                ),
            )
        except Exception as exc:
            await self._handle_submit_failure(
                exec_context, awaiting, target_service, exc
            )
            return

        await self._after_submission(exec_context, awaiting, target_service, submission)

    async def _handle_submit_failure(
        self,
        exec_context: ToolExecutionContext,
        run: DelegationRunDict,
        target_service: PollableDelegationService,
        exc: Exception,
        *,
        poll_delay_seconds: float | None = None,
    ) -> None:
        """Classify a failed (re-)submit: poll to reconcile, or fail fast.

        A transient failure (``DelegationTransientError`` that is not
        permanent) keeps the run ``awaiting_remote`` and schedules a poll: the
        request may have reached the target (response lost), so a poll
        re-attaches, or — if the task was never created — finds it missing and
        re-submits. A permanent error (bad auth / protocol) or an unexpected
        error outside this hierarchy (e.g. a code or conversion bug) fails the
        run fast with the real error rather than waiting out the cap.
        ``poll_delay_seconds`` overrides the transient-retry poll delay (e.g.
        to preserve a not-found re-submit's backoff).
        """
        delegation_id = run["delegation_id"]
        if isinstance(exc, DelegationTransientError) and not isinstance(
            exc, DelegationPermanentError
        ):
            logger.warning(
                "Submit for delegation %s failed transiently; scheduling a poll "
                "to reconcile.",
                delegation_id,
                exc_info=exc,
            )
            await self._enqueue_delegation_poll(
                exec_context,
                run,
                exec_context.inherited_task_priority(),
                delay_seconds=poll_delay_seconds
                if poll_delay_seconds is not None
                else _poll_interval_for(target_service),
            )
            return
        logger.error(
            "Submit for delegation %s failed permanently.",
            delegation_id,
            exc_info=exc,
        )
        await self._fail_delegation_run(
            exec_context,
            delegation_id=delegation_id,
            error="".join(traceback.format_exception(exc)),
            # A refused submit is our side of the wire giving up, not the
            # provider reporting a status: the run has no remote id, so nothing
            # can be re-read, but recording why keeps the distinction honest.
            local_failure_kind="transport",
        )

    async def _resubmit_with_backoff(
        self,
        exec_context: ToolExecutionContext,
        run: DelegationRunDict,
        target_service: PollableDelegationService,
        clock: Clock,
        reason: str,
    ) -> None:
        """Re-submit an ``awaiting_remote`` run, paced with poll backoff.

        Shared by the poll handler's lost-response (NULL id) and not-found
        branches: bump the attempt counter so repeated recoveries back off
        instead of spinning at the flat base interval, then re-submit (which
        reconciles the new remote id and reschedules a poll).
        """
        delegation_id = run["delegation_id"]
        # Bump in its own committed transaction so the delegation_runs row lock is
        # released before the re-submit's reconcile (update_remote_task) touches
        attempts = await exec_context.db_context.delegation_runs.bump_poll_attempt(
            delegation_id, clock.now()
        )
        logger.warning("Re-submitting remote delegation %s: %s.", delegation_id, reason)
        await self._resubmit_awaiting_remote(
            exec_context,
            run,
            target_service,
            poll_delay_seconds=_delegation_poll_backoff(
                attempts or 1, _poll_interval_for(target_service)
            ),
        )

    async def _resubmit_awaiting_remote(
        self,
        exec_context: ToolExecutionContext,
        run: DelegationRunDict,
        target_service: PollableDelegationService,
        *,
        poll_delay_seconds: float | None = None,
    ) -> None:
        """Re-submit an ``awaiting_remote`` run, creating a fresh remote task.

        Recovers a run whose submit response was lost (NULL id) or whose target
        no longer has the task (poll returned not-found). Per the
        ``PollableDelegationService`` contract the re-submit carries no
        client-supplied task id (for A2A targets specifically, this also
        matches spec §3.4.2), so the target assigns a new id which is
        reconciled in. This abandons any orphaned earlier task and is the
        accepted narrow duplicate-on-recovery window (a target that actually
        created a task from a lost-response submit). ``poll_delay_seconds``
        overrides the next poll's delay (used to apply backoff on a not-found
        re-submit).
        """
        content_parts = cast("list[ContentPartDict]", run["content_parts_json"])
        try:
            submission = await target_service.submit_async(
                content_parts,
                conversation_id=run["conversation_id"],
                subconversation_id=run["subconversation_id"],
                user_name=run["user_name"] or exec_context.user_name,
                db_context=exec_context.db_context,
                # Both: RemoteA2AService builds its A2A taint metadata from
                # the sources, while a local pollable target reads the state
                # for the approval that rides on it. Emptying either one drops
                # something the other end needs.
                initial_taint_sources=_taint_sources_from_delegation_run(run),
                acting_user_id=run["user_id"],
                initial_taint_state=_taint_state_from_delegation_run(run),
                source_turn_id=run["source_turn_id"],
                model_selection=_model_selection_from_delegation_run(run),
                review_trigger=await _delegation_run_review_trigger(
                    exec_context,
                    run,
                    trigger_type="delegation_request",
                    active_request_role="user",
                    payload_present=False,
                ),
            )
        except Exception as exc:
            await self._handle_submit_failure(
                exec_context,
                run,
                target_service,
                exc,
                poll_delay_seconds=poll_delay_seconds,
            )
            return
        await self._after_submission(
            exec_context,
            run,
            target_service,
            submission,
            poll_delay_seconds=poll_delay_seconds,
        )

    async def _after_submission(
        self,
        exec_context: ToolExecutionContext,
        run: DelegationRunDict,
        target_service: PollableDelegationService,
        submission: RemoteSubmission,
        *,
        poll_delay_seconds: float | None = None,
    ) -> None:
        """Record the remote-assigned id, then finalize inline or enqueue a poll.

        ``poll_delay_seconds`` overrides the next poll's delay; it lets a
        not-found re-submit reschedule with backoff instead of the flat base
        interval used after a first submit.
        """
        delegation_id = run["delegation_id"]
        # Persist the remote-assigned id (the run was claimed with a NULL id, or
        # a re-submit produced a new one) so polling/cancel target the real task.
        if submission.remote_task_id != run["remote_task_id"]:
            await exec_context.db_context.delegation_runs.update_remote_task(
                delegation_id,
                remote_task_id=submission.remote_task_id,
                remote_context_id=submission.remote_context_id,
            )

        if submission.terminal_result is not None:
            # The remote returned a terminal task on submit; no polling needed.
            await self._finalize_delegation_run(
                exec_context, delegation_id, submission.terminal_result
            )
            return

        await self._enqueue_delegation_poll(
            exec_context,
            run,
            exec_context.inherited_task_priority(),
            delay_seconds=poll_delay_seconds
            if poll_delay_seconds is not None
            else _poll_interval_for(target_service),
        )

    async def _enqueue_delegation_poll(
        self,
        exec_context: ToolExecutionContext,
        run: DelegationRunDict,
        priority: TaskPriority,
        *,
        delay_seconds: float = DELEGATION_POLL_INTERVAL_SECONDS,
    ) -> None:
        """Enqueue a single delegation_poll task for an awaiting_remote run.

        The lane is a parameter rather than read from ``exec_context`` here: the
        stale-run reaper re-enqueues a lost poll from a background cleanup task,
        and the poll it recovers still belongs to the run somebody is waiting
        on.
        """
        clock = exec_context.clock or self.clock
        task_id = f"{DELEGATION_POLL_TASK_TYPE}_{uuid.uuid4().hex}"
        payload: DelegationPollPayload = {
            "delegation_id": run["delegation_id"],
            "interface_type": run["interface_type"],
            "conversation_id": run["conversation_id"],
            "user_name": run["user_name"] or exec_context.user_name,
        }
        await exec_context.db_context.tasks.enqueue(
            task_id=task_id,
            task_type=DELEGATION_POLL_TASK_TYPE,
            payload=payload,
            scheduled_at=clock.now() + timedelta(seconds=delay_seconds),
            max_retries_override=3,
            priority=priority,
        )

    async def handle_delegation_poll(
        self,
        exec_context: ToolExecutionContext,
        payload: DelegationPollPayload,
    ) -> None:
        """Poll an awaiting_remote delegation once; reschedule or finalize.

        One ``tasks/get`` against the remote: terminal -> finalize and notify;
        still pending -> reschedule with backoff, or give up + cancel + fail once
        past the wall-clock cap. The cap is enforced only AFTER polling and only
        for a still-pending task, so a remote that finished just before a late
        poll (backoff/scheduler delay can push a poll past the cap) still
        delivers its result instead of being failed as a timeout. Holds a worker
        only for the single poll, never for the whole remote run.
        """
        delegation_id = payload.get("delegation_id")
        if not delegation_id:
            raise ValueError("delegation_poll payload missing delegation_id")

        clock = exec_context.clock or self.clock
        run = await exec_context.db_context.delegation_runs.get_by_delegation_id(
            delegation_id
        )
        if run is None:
            return
        if run["status"] in TERMINAL_DELEGATION_STATUSES:
            # A retry of a poll that finalized the run but was cut off before
            # it queued the delivery.
            if run["notified_at"] is None:
                await self._queue_delegation_delivery(exec_context, run, force=False)
            return
        if run["status"] != "awaiting_remote":
            logger.warning(
                "delegation_poll for %s in unexpected status %s; skipping.",
                delegation_id,
                run["status"],
            )
            return

        processing_service = exec_context.processing_service
        registry = (
            processing_service.processing_services_registry
            if processing_service is not None
            else None
        )
        target_service = registry.get(run["target_service_id"]) if registry else None
        if not isinstance(target_service, PollableDelegationService):
            await self._fail_delegation_run(
                exec_context,
                delegation_id=delegation_id,
                error=(
                    f"Target service '{run['target_service_id']}' is no longer a "
                    "pollable remote profile."
                ),
                local_failure_kind="not_pollable",
            )
            return

        max_async_seconds = _max_async_for(target_service)
        started_at = _as_aware_utc(run["started_at"] or run["created_at"])
        past_cap = clock.now() - started_at > timedelta(seconds=max_async_seconds)
        timed_out_error = (
            "The remote profile did not finish within the allowed time "
            f"({max_async_seconds:.0f}s)."
        )

        remote_task_id = run["remote_task_id"]
        if not remote_task_id:
            # No remote id yet: the first submit's response was lost (we never
            # learned the remote-assigned id). Within the cap, re-submit to
            # (re)create the task and learn its id; past the cap there is nothing
            # to poll, so give up.
            if past_cap:
                await self._fail_delegation_run(
                    exec_context,
                    delegation_id=delegation_id,
                    error=timed_out_error,
                    local_failure_kind="timeout",
                )
                return
            await self._resubmit_with_backoff(
                exec_context,
                run,
                target_service,
                clock,
                "its submit response was lost (no remote task id)",
            )
            return

        # Poll once even when past the cap: the remote may have finished just
        # before this (late) poll fired, and a completed result must be delivered
        # rather than discarded as a timeout. The cap is enforced below, only for
        # a still-pending result.
        observation: RemoteObservation | None = None
        reading_superseded = False
        try:
            result, observation, reading_superseded = await self._observe_or_poll(
                exec_context, run, target_service, remote_task_id
            )
        except DelegationTaskNotFoundError:
            # The target has no such task — it lost the task (e.g. a restart).
            # Within the cap, re-submit to recreate it (a new remote-assigned id
            # is reconciled in); past the cap, give up rather than starting fresh
            # remote work.
            if past_cap:
                await self._fail_delegation_run(
                    exec_context,
                    delegation_id=delegation_id,
                    error=timed_out_error,
                    local_failure_kind="timeout",
                    on_committed=self._terminal_metrics_recorder(
                        target_service, remote_task_id, outcome="error"
                    ),
                )
                return
            await self._resubmit_with_backoff(
                exec_context,
                run,
                target_service,
                clock,
                "the target reports its task is not found",
            )
            return
        except DelegationPermanentError:
            # Definitive negative (bad auth / protocol error): the task will
            # never complete. Fail with the real error.
            error = traceback.format_exc()
            logger.exception(
                "Polling remote delegation %s hit a permanent error.", delegation_id
            )
            await self._fail_delegation_run(
                exec_context,
                delegation_id=delegation_id,
                error=error,
                local_failure_kind="remote_status",
                on_committed=self._terminal_metrics_recorder(
                    target_service, remote_task_id, outcome="error"
                ),
            )
            return
        except DelegationTransientError:
            # Transient transport error; reschedule and let the wall-clock cap
            # eventually give up if it persists.
            logger.warning(
                "Polling remote delegation %s failed transiently; rescheduling.",
                delegation_id,
                exc_info=True,
            )
            result = PENDING
        except Exception:
            # A non-transport error (e.g. result conversion or a code bug) will
            # not resolve by retrying; fail the run with the actual error instead
            # of masking it as a timeout once the cap expires.
            error = traceback.format_exc()
            logger.exception(
                "Polling remote delegation %s raised a non-transient error.",
                delegation_id,
            )
            # A run that was submitted and is now terminally failed still
            # happened: the submission was deliberately not counted, and no
            # later poll reaches this hook, so without it the whole run
            # disappears from the metrics.
            await self._fail_delegation_run(
                exec_context,
                delegation_id=delegation_id,
                error=error,
                local_failure_kind="internal_error",
                on_committed=self._terminal_metrics_recorder(
                    target_service, remote_task_id, outcome="error"
                ),
            )
            return

        if result is PENDING:
            # Still not terminal: now enforce the wall-clock cap — only a pending
            # task is cancelled and failed, never one that just finished above.
            # A superseded reading is exempt: it is not evidence the run is
            # still going, and a concurrent poll holding a newer one may be
            # about to commit its result. Failing the run on it would hand the
            # user a spurious timeout and leave reconciliation to undo it.
            if past_cap and not reading_superseded:
                await self._request_remote_cancellation(
                    exec_context, delegation_id, target_service, remote_task_id
                )
                await self._fail_delegation_run(
                    exec_context,
                    delegation_id=delegation_id,
                    error=(
                        "The remote profile did not finish within the allowed "
                        f"time ({max_async_seconds:.0f}s); cancellation was "
                        "requested."
                    ),
                    local_failure_kind="timeout",
                    on_committed=self._terminal_metrics_recorder(
                        target_service, remote_task_id, cancelled=True
                    ),
                )
                return
            attempts = await exec_context.db_context.delegation_runs.bump_poll_attempt(
                delegation_id, clock.now()
            )
            await self._enqueue_delegation_poll(
                exec_context,
                run,
                exec_context.inherited_task_priority(),
                delay_seconds=_delegation_poll_backoff(
                    attempts or 1, _poll_interval_for(target_service)
                ),
            )
            return

        await self._finalize_delegation_run(
            exec_context,
            delegation_id,
            result,
            # The outcome is the one just committed, so it does not depend on
            # the enrichment read the recorder makes.
            on_committed=self._terminal_metrics_recorder(
                target_service,
                remote_task_id,
                outcome="error" if result.error_traceback else "success",
            ),
            local_failure_kind=(
                _failure_kind_for_observation(observation)
                if result.error_traceback
                else None
            ),
        )

    async def _observe_or_poll(
        self,
        exec_context: ToolExecutionContext,
        run: DelegationRunDict,
        target_service: PollableDelegationService,
        remote_task_id: str,
    ) -> tuple[ChatInteractionResult | PendingPoll, RemoteObservation | None, bool]:
        """One read of the remote run, recorded when the target can describe it.

        An observable target classifies the read once and the worker derives
        the poll outcome from that same classification, so a poll and a later
        reconciliation of the same run cannot disagree about what its status
        meant. A target that is only pollable keeps its own ``poll_async`` and
        contributes no observation.

        The third element says the reading was superseded by a newer one. It is
        reported apart from the outcome because "we learned nothing" is not the
        same fact as "the run is still going", and the caller treats them
        differently at the wall-clock cap.
        """
        if not isinstance(target_service, ObservableDelegationService):
            result = await target_service.poll_async(
                remote_task_id, run["remote_context_id"]
            )
            return result, None, False
        observation = _carry_remote_start(
            await target_service.observe_async(remote_task_id), run
        )
        accepted = (
            await exec_context.db_context.delegation_runs.record_remote_observation(
                run["delegation_id"],
                observation=observation.to_metadata(),
                observed_at=observation.observed_at,
                remote_status=observation.status,
                cancel_confirmed=observation.disposition is RemoteDisposition.CANCELLED,
            )
        )
        if accepted is None:
            # A newer reading already landed, so this one says nothing current
            # about the run -- acting on it would finalize and notify from
            # state the provider has since left.
            return PENDING, None, True
        result = target_service.result_for_observation(observation)
        if (
            isinstance(result, ChatInteractionResult)
            and observation.disposition is RemoteDisposition.COMPLETED
        ):
            result = await self._with_collected_outputs(
                exec_context, run, target_service, observation, result
            )
        return result, observation, False

    async def _with_collected_outputs(
        self,
        exec_context: ToolExecutionContext,
        run: DelegationRunDict,
        target_service: PollableDelegationService | ObservableDelegationService,
        observation: RemoteObservation,
        result: ChatInteractionResult,
    ) -> ChatInteractionResult:
        """Attach the files a completed run left behind to its result.

        The one place both terminal paths -- the poll that sees a run finish
        and the recovery of one that finished after we gave up -- pick up a
        run's output files, so neither can deliver the text without them. A
        transient failure propagates so the run is read again; a permanent one
        still delivers the text, saying the files could not be fetched.
        """
        if not isinstance(target_service, OutputCollectingDelegationService):
            return result
        taint_state = TurnTaintState.from_metadata(
            await delegation_run_result_taint_metadata(exec_context.db_context, run),
            preserve_origin=True,
        )
        try:
            collected = await target_service.collect_outputs(
                observation,
                owner_user_id=run["user_id"],
                conversation_id=run["conversation_id"],
                taint_state=taint_state,
                db_context=exec_context.db_context,
                # SQLite hands timestamps back naive; the filter needs UTC.
                submitted_at=(
                    _as_aware_utc(run["started_at"])
                    if run["started_at"] is not None
                    else None
                ),
            )
        except DelegationPermanentError as exc:
            logger.exception(
                "Could not fetch the output files of delegation %s.",
                run["delegation_id"],
            )
            return replace(
                result,
                text_reply=f"{result.text_reply}\n\nThe run's output files could "
                f"not be fetched: {exc}",
            )
        text_reply = result.text_reply
        if collected.omitted:
            text_reply += "\n\nSome output files were not returned: " + "; ".join(
                collected.omitted
            )
        return replace(
            result,
            text_reply=text_reply,
            attachment_ids=[*(result.attachment_ids or []), *collected.attachment_ids]
            or None,
        )

    async def _request_remote_cancellation(
        self,
        exec_context: ToolExecutionContext,
        delegation_id: str,
        target_service: PollableDelegationService,
        remote_task_id: str,
    ) -> None:
        """Ask the provider to cancel, and record only that we asked.

        ``cancel_async`` is best-effort on every target and returns nothing, so
        a successful call is not evidence the run stopped -- providers have
        been observed carrying on and completing afterwards. Only a later
        reading that says ``cancelled`` sets ``cancel_confirmed_at``.
        """
        await target_service.cancel_async(remote_task_id)
        await exec_context.db_context.delegation_runs.mark_cancel_requested(
            delegation_id, now=(exec_context.clock or self.clock).now()
        )

    async def handle_delegation_run_cleanup(
        self,
        exec_context: ToolExecutionContext,
        payload: DelegationRunCleanupPayload,
    ) -> None:
        """Fail and notify delegation runs stranded ``queued`` or ``running``.

        Backstop for the rare case where a run's owning task never retries (e.g.
        the process was killed): the retry "running" entry guard normally fails
        an interrupted run quickly, but a run with no further attempts — or one
        lost while still ``queued`` — would otherwise stay non-terminal forever.
        """
        clock = exec_context.clock or self.clock
        now = clock.now()
        running_timeout_seconds = payload.get(
            "running_timeout_seconds", DELEGATION_RUN_STALE_SECONDS
        )
        created_before = now - timedelta(seconds=running_timeout_seconds)
        stale = await exec_context.db_context.delegation_runs.find_stale(
            created_before=created_before,
        )
        reaped = 0
        for run in stale:
            if await self._fail_delegation_run(
                exec_context,
                delegation_id=run["delegation_id"],
                error=(
                    "The delegated run did not complete within the allowed time "
                    "and was marked failed."
                ),
                local_failure_kind="stranded",
                force_notify=True,
            ):
                reaped += 1
        if reaped:
            logger.warning(
                "Reaped %d stale delegation run(s) older than %.0fs.",
                reaped,
                running_timeout_seconds,
            )

        # Awaiting-remote runs whose poll task was lost (so the per-poll
        # wall-clock cap never fires) are given up here once past the cap:
        # cancel the remote, fail, and notify. Younger ones are left for their
        # own poll task to advance.
        await self._reap_stale_awaiting_remote(exec_context, now=now)

        # Recover terminal runs whose completion notification was never
        # delivered. Two cases the stale-run sweep (queued/running only) cannot reach:
        # a caller that crashed after the run finished but before delivering
        # inline or claiming the handoff leaves a terminal run with
        # handed_off_at NULL that the worker's gated notify skipped; and a
        # force-notify whose delivery failed leaves a terminal run notified_at
        # NULL with no owning task left to retry it. The completed_at gate keeps
        # this from racing a live inline caller within its short handoff window.
        unnotified = [
            run
            for run in (
                await exec_context.db_context.delegation_runs.find_terminal_unnotified(
                    completed_before=created_before
                )
            )
            if _delegation_notify_retry_due(run, now)
        ]
        if unnotified:
            logger.warning(
                "Recovering %d terminal delegation run(s) left unnotified.",
                len(unnotified),
            )
        for run in unnotified:
            await self._force_notify_delegation(exec_context, run)

        # Re-read failed runs whose provider may since have produced something,
        # recovering any reconciliation task that was lost on the way.
        await self._reconcile_lost_runs(exec_context, now=now)

    async def _reap_stale_awaiting_remote(
        self,
        exec_context: ToolExecutionContext,
        *,
        now: datetime,
    ) -> None:
        """Advance or give up on awaiting_remote runs.

        A run still within its cap whose poll task was lost (failed / exhausted
        retries) gets a fresh poll re-enqueued so it is not stuck until the cap.
        A run past its cap is failed (CAS) + the remote cancelled + notified.
        """
        awaiting = await exec_context.db_context.delegation_runs.list_awaiting_remote()
        # Delegation ids that already have a live (pending/processing) poll
        # task, so we re-enqueue only genuinely lost polls (no multiplication).
        live_poll_tasks = await exec_context.db_context.tasks.get_all(
            task_type=DELEGATION_POLL_TASK_TYPE, status="pending", limit=500
        )
        live_poll_tasks += await exec_context.db_context.tasks.get_all(
            task_type=DELEGATION_POLL_TASK_TYPE, status="processing", limit=500
        )
        polled_ids: set[str] = set()
        for task in live_poll_tasks:
            payload = task.get("payload")
            if payload and "delegation_id" in payload:
                polled_ids.add(payload["delegation_id"])
        processing_service = exec_context.processing_service
        registry = (
            processing_service.processing_services_registry
            if processing_service is not None
            else None
        )
        for run in awaiting:
            target_service = (
                registry.get(run["target_service_id"]) if registry else None
            )
            cap_seconds = (
                _max_async_for(target_service)
                if isinstance(target_service, PollableDelegationService)
                else DELEGATION_MAX_ASYNC_SECONDS
            )
            started_at = _as_aware_utc(run["started_at"] or run["created_at"])
            if now - started_at <= timedelta(seconds=cap_seconds):
                if run["delegation_id"] in polled_ids:
                    # A live poll task already owns this run.
                    continue
                grace_seconds = (
                    _submit_grace_for(target_service)
                    if isinstance(target_service, PollableDelegationService)
                    else DELEGATION_SUBMIT_GRACE_SECONDS
                )
                # Re-attach a run with a known remote id (a genuinely lost poll),
                # or a NULL-id run that is past the submit grace — i.e. its first
                # submit has definitely returned, so it is stuck (its only poll
                # was lost) rather than mid-submit, and re-submitting cannot race
                # an in-flight submit into a duplicate. A NULL-id run still within
                # the grace is likely mid-submit; leave it (its enqueued poll, or
                # the delegated_profile_run retry, recovers it).
                if run["remote_task_id"] or now - started_at > timedelta(
                    seconds=grace_seconds
                ):
                    logger.warning(
                        "Re-enqueuing a lost poll for awaiting_remote delegation %s.",
                        run["delegation_id"],
                    )
                    await self._enqueue_delegation_poll(
                        exec_context,
                        run,
                        # The reaper runs in the background lane; the run it is
                        # recovering is not background work.
                        TaskPriority.INTERACTIVE,
                    )
                continue
            # Fail FIRST via the non-terminal CAS so we never clobber a terminal
            # result a live poll has just written; only if we won the transition
            # do we cancel the remote and notify.
            failed = await exec_context.db_context.delegation_runs.mark_failed(
                delegation_id=run["delegation_id"],
                error=(
                    "The remote profile did not finish within the allowed "
                    "time; cancellation was requested."
                ),
                completed_at=now,
                local_failure_kind="timeout",
            )
            if failed is None:
                # A poll finalized this run between the snapshot and now.
                continue
            remote_task_id = run["remote_task_id"]
            if isinstance(target_service, PollableDelegationService) and remote_task_id:
                await self._request_remote_cancellation(
                    exec_context,
                    run["delegation_id"],
                    target_service,
                    remote_task_id,
                )
                # This reaper won the CAS, so it owes the run's accounting for
                # the same reason a poll does -- and before the notification,
                # which can raise.
                record = self._terminal_metrics_recorder(
                    target_service, remote_task_id, cancelled=True
                )
                if record is not None:
                    await record()
            await self._schedule_delegation_reconcile(exec_context, failed)
            await self._force_notify_delegation(exec_context, failed)

    async def _force_notify_delegation(
        self,
        exec_context: ToolExecutionContext,
        run: DelegationRunDict,
    ) -> None:
        """Queue a forced delivery of a terminal run.

        Queued rather than delivered here, so one run's delivery neither
        aborts the rest of a cleanup batch nor spends its handler budget. A
        delivery that keeps failing transiently leaves the run terminal with
        ``notified_at`` NULL, so a later cleanup pass queues it again via
        ``find_terminal_unnotified`` rather than stranding it.
        """
        await self._queue_delegation_delivery(exec_context, run, force=True)

    async def _queue_delegation_delivery(
        self,
        exec_context: ToolExecutionContext,
        run: DelegationRunDict,
        *,
        force: bool,
    ) -> None:
        """Queue the delivery of a terminal run (see ``delegation_delivery``)."""
        await queue_delegation_delivery(
            exec_context.db_context.tasks, run["delegation_id"], force=force
        )

    async def handle_delegation_delivery(
        self,
        exec_context: ToolExecutionContext,
        payload: DelegationDeliveryPayload,
    ) -> None:
        """Deliver a terminal run's result, unless it already has been.

        A transient failure raises, so the task retries; once its retries are
        spent, the hourly cleanup queues the run again. A delivery that wakes
        the delegating profile launches that turn on the background turn
        runner and returns; a wake turn cut off by its process going away is
        resumed by the delivery its lease queues, rather than started again
        (see :meth:`_wake_source_profile_for_delegation`).
        """
        delegation_id = payload["delegation_id"]
        run = await exec_context.db_context.delegation_runs.get_by_delegation_id(
            delegation_id
        )
        if run is None:
            raise ValueError(f"Delegation run '{delegation_id}' not found")
        if run["status"] not in TERMINAL_DELEGATION_STATUSES:
            logger.warning(
                "Delivery queued for delegation %s, which is not terminal (%s); "
                "skipping.",
                delegation_id,
                run["status"],
            )
            return
        if run["notified_at"] is not None:
            logger.info("Delegation %s was already delivered.", delegation_id)
            return
        await self._deliver_terminal_delegation(
            exec_context,
            run,
            force=payload["force"],
            wake_attempt=payload.get("wake_attempt", 0),
        )

    async def _deliver_terminal_delegation(
        self,
        exec_context: ToolExecutionContext,
        run: DelegationRunDict,
        *,
        force: bool,
        wake_attempt: int = 0,
        wake_inline: bool = False,
    ) -> None:
        """Deliver a terminal run, advancing stages while failures are permanent.

        A permanent failure is not worth retrying by definition, so it advances
        here rather than waiting for something else to notice -- both the task
        that finished the run and the hourly cleanup come through here, so a
        result refused for a settled reason reaches the model that can do
        something about it on the same pass.

        A transient failure is raised instead: retrying the same text is the
        right answer, and each caller already has its own way of arranging that
        (the task retries, the cleanup leaves the run for a later pass).

        A thread run reports to nobody: its turn's reply is already in the
        thread, where the user reads it, so it is recorded as delivered without
        waking its source. Every path that ends a run comes through here, which
        is what keeps the hourly cleanup from waking Home for one.

        A delivery that has to wake the delegating profile launches the rest of
        itself on the background turn runner, with ``wake_inline`` set, and
        returns: the wake turn is a whole LLM turn and does not belong in a task
        handler. From there a failure is the hourly cleanup's to retry.
        """
        if run["run_kind"] == "thread":
            if run["notified_at"] is None:
                clock = exec_context.clock or self.clock
                await exec_context.db_context.delegation_runs.mark_notified(
                    delegation_id=run["delegation_id"],
                    result_message_internal_id=None,
                    notified_at=clock.now(),
                )
                # The thread's state changed: open threads and Home lists refetch.
                self._tickle_stream_hub_on_commit(
                    run["conversation_id"], run["user_id"]
                )
            return
        while True:
            try:
                await self._notify_delegation_if_needed(
                    exec_context,
                    run,
                    force=force,
                    wake_attempt=wake_attempt,
                    wake_inline=wake_inline,
                )
                return
            except DelegationNotificationError as failure:
                next_run = await self._record_delegation_notify_failure(
                    exec_context, run, failure
                )
                if next_run is None:
                    raise
                run = next_run

    def _launch_wake_delivery(
        self,
        exec_context: ToolExecutionContext,
        run: DelegationRunDict,
        *,
        force: bool,
        wake_attempt: int,
    ) -> None:
        """Run a delivery that wakes the delegating profile as a background turn.

        The body is the delivery itself, re-entered with the wake run inline, so
        a wake that fails falls back and advances stages exactly as it would in
        the task. A failure that escapes it is left to the hourly cleanup, which
        queues every unnotified terminal run again.

        One wake per run at a time: a web wake turn has no time limit, so the
        hourly cleanup can queue a second delivery of a run whose wake is still
        running. That one leaves the run to the running wake, which marks it
        notified or, failing, leaves it for a later pass.
        """
        name = f"delegation-wake:{run['delegation_id']}"
        if self.background_turns.is_running(name):
            logger.info(
                "Delegation %s is already waking its source profile; not starting "
                "a second wake.",
                run["delegation_id"],
            )
            return

        async def deliver() -> None:
            try:
                await self._deliver_terminal_delegation(
                    exec_context,
                    run,
                    force=force,
                    wake_attempt=wake_attempt,
                    wake_inline=True,
                )
            except Exception:
                logger.exception(
                    "Delivery of delegation %s failed; the hourly cleanup will "
                    "queue it again.",
                    run["delegation_id"],
                )

        # The wake turn arms and tracks its own lease once it starts.
        self.background_turns.launch(
            name,
            deliver(),
            lease=None,
            database=exec_context.db_context,
            request_suspend=lambda: None,
        )

    async def _record_delegation_notify_failure(
        self,
        exec_context: ToolExecutionContext,
        run: DelegationRunDict,
        failure: DelegationNotificationError,
    ) -> DelegationRunDict | None:
        """Count the failure and return the run to retry now, or None to stop.

        Returning None leaves the run for a later pass (a transient failure) or
        ends it (nothing left to try).
        """
        clock = exec_context.clock or self.clock
        now = clock.now()
        delegation_id = run["delegation_id"]
        counted = await exec_context.db_context.delegation_runs.record_notify_failure(
            delegation_id, now=now
        )
        run = counted or run

        if failure.transient and not self._transient_delivery_has_run_out(run, now):
            logger.warning(
                "Could not deliver delegation notification for %s; leaving it "
                "unnotified for a later retry.",
                delegation_id,
                exc_info=failure,
            )
            return None

        next_stage = _NEXT_NOTIFY_STAGE[run["notify_stage"]]
        if (
            next_stage == "failed_forward"
            and self._source_service_for_delegation(exec_context, run) is None
        ):
            # Nothing to hand the failure to -- the delegating profile is not
            # loaded here. Asking it what to send instead would just re-send the
            # standard notice that was refused a moment ago.
            next_stage = "canned_pending"
        if next_stage == "canned_pending":
            # Everything from here on is a pointer rather than the result, and
            # the pointer is worth nothing if the result is not somewhere to
            # point at. Recorded on the way in, so it holds whether the notice
            # is delivered or the run gives up. Every route to ``gave_up`` comes
            # through here, so this runs exactly once.
            await self._record_undelivered_delegation_result(exec_context, run, now)
        advanced = await exec_context.db_context.delegation_runs.advance_notify_stage(
            delegation_id,
            stage=next_stage,
            now=now,
            notify_error=str(failure),
        )
        if next_stage == "gave_up":
            # Not marked notified: it never reached the requester, and a run that
            # silently counts as delivered is the failure this machinery removes.
            # Logged at error level so it lands in error_logs, where a human (or
            # the engineer profile) can find it.
            logger.error(
                "Gave up delivering delegation %s over %s after %d attempts: %s. "
                "The result is in the conversation's history but the requester "
                "was never reached.",
                delegation_id,
                run["interface_type"],
                run["notify_attempts"],
                failure,
            )
            return None

        logger.warning(
            "Delivery of delegation %s failed permanently (%s); advancing to %s.",
            delegation_id,
            failure,
            next_stage,
        )
        return advanced

    async def _record_undelivered_delegation_result(
        self,
        exec_context: ToolExecutionContext,
        run: DelegationRunDict,
        now: datetime,
    ) -> None:
        """Put the result in the conversation before anything only points at it.

        A run that woke the source profile already has the result in history --
        the wake turn persists it as the data behind the trigger, and its reply
        alongside, which is what the delivery checkpoint resumes from. A run
        with no source profile loaded here has written nothing, because the
        direct path records only after a successful send. Without this, both the
        last-resort notice ("ask me about it") and the user documentation would
        be pointing at something that is only on the delegation row.
        """
        if self._source_service_for_delegation(exec_context, run) is not None:
            return
        await exec_context.db_context.message_history.add_message(
            AssistantMessage(
                content=self._delegation_notification_text(run),
                taint_metadata=await delegation_run_result_taint_metadata(
                    exec_context.db_context, run
                ),
            ),
            interface_type=run["interface_type"],
            conversation_id=run["conversation_id"],
            timestamp=now,
            processing_profile_id=run["source_profile_id"],
            user_id=run["user_id"],
            attachments=self._delegation_notification_attachments(run),
        )

    @staticmethod
    def _transient_delivery_has_run_out(run: DelegationRunDict, now: datetime) -> bool:
        """Whether transient failures have gone on too long to still count as one."""
        first_failed_at = run["notify_first_failed_at"]
        if first_failed_at is None:
            return False
        return (
            now - _as_aware_utc(first_failed_at) > DELEGATION_NOTIFY_TRANSIENT_MAX_AGE
        )

    def _confirmation_ui_managers_for(
        self, exec_context: ToolExecutionContext
    ) -> dict[str, ConfirmationUIManager] | None:
        """The confirmation UIs a delegated run shows its deferred requests in."""
        return exec_context.confirmation_ui_managers or self.confirmation_ui_managers

    @staticmethod
    def _build_delegation_confirmation_callback(
        run: DelegationRunDict,
        confirmation_sources: set[int],
    ) -> RequestConfirmationCallback:
        """Build the confirmation callback for a delegated profile background run.

        Nobody is waiting on a delegated run to answer a prompt, so a
        confirm-gated call is deferred, as an email action's is: a durable
        request addressed to the run's owner, shown in the run's conversation,
        that runs the call once approved while the run carries on. A run with
        no owner, or a call whose result the run would need, fails closed.

        Each confirmation's source message is added to ``confirmation_sources``,
        which is how a stopped turn finds the requests it left pending.
        """
        deferred = build_deferred_confirmation_callback(
            target_user_id=run["user_id"],
            source_prefix="From a background task — approve to run:",
            missing_owner_message=lambda tool_name: (
                "This background task has no recorded owner, so the "
                f"confirm-gated tool '{tool_name}' cannot be approved and "
                "was not run."
            ),
            delivery_target=ConfirmationDeliveryTarget(
                interface_type=run["interface_type"],
                conversation_id=run["conversation_id"],
            ),
        )
        return _SourceTrackingDeferredConfirmation(
            deferred=deferred, sources=confirmation_sources
        )

    async def _fail_delegation_run(
        self,
        exec_context: ToolExecutionContext,
        *,
        delegation_id: str,
        error: str,
        local_failure_kind: DelegationLocalFailureKind | None = None,
        on_committed: Callable[[], Awaitable[None]] | None = None,
        force_notify: bool = False,
    ) -> bool:
        """Mark a delegation run failed (committed immediately) and notify.

        ``on_committed`` runs for the caller that wins the terminal CAS, before
        the notification, for the same reason it does in
        :meth:`_finalize_delegation_run`: delivery can raise, and the run is
        terminal either way.

        ``local_failure_kind`` records why *this application* gave up, which is
        what decides whether the provider may still be holding the run.
        Scheduling the first reconciliation read here, rather than at each
        failure site, is what keeps every path that fails a run -- poll,
        timeout, reaper, code fault -- reconciled on the same terms.

        Returns whether this caller won the CAS.
        """
        clock = exec_context.clock or self.clock
        settlement = await self._prepare_authenticated_run(
            exec_context, delegation_id, failed=True
        )
        run = await exec_context.db_context.delegation_runs.mark_failed(
            delegation_id=delegation_id,
            error=error,
            completed_at=clock.now(),
            authenticated_site_state=settlement.envelope if settlement else None,
            local_failure_kind=local_failure_kind,
        )
        if run is None:
            return False
        if settlement is not None:
            await settlement.on_committed()
        if on_committed is not None:
            await on_committed()
        await self._notify_subconversation_hub(run, reason="delegation_failed")
        await self._schedule_delegation_reconcile(exec_context, run)
        await self._queue_delegation_delivery(exec_context, run, force=force_notify)
        return True

    def _observable_target_for(
        self, exec_context: ToolExecutionContext, run: DelegationRunDict
    ) -> ObservableDelegationService | None:
        """The target able to re-read this run's remote state, if there is one.

        A target that cannot be observed is not guessed at: reconciliation
        simply does not apply to its runs.
        """
        processing_service = exec_context.processing_service
        registry = (
            processing_service.processing_services_registry
            if processing_service is not None
            else None
        )
        target_service = registry.get(run["target_service_id"]) if registry else None
        if isinstance(target_service, ObservableDelegationService):
            return target_service
        return None

    def _run_is_reconcilable(self, run: DelegationRunDict) -> bool:
        """Whether a locally failed run is still worth re-reading.

        Mirrors ``DelegationRunsRepository.list_reconcilable`` so the task and
        the sweep agree on eligibility; the age and attempt bounds are applied
        by the handler, against the values it just read.
        """
        return (
            run["status"] == "failed"
            and run["reconciled_at"] is None
            and bool(run["remote_task_id"])
            and run["local_failure_kind"] in RECONCILABLE_FAILURE_KINDS
        )

    async def _schedule_delegation_reconcile(
        self,
        exec_context: ToolExecutionContext,
        run: DelegationRunDict,
        *,
        delay_seconds: float = DELEGATION_RECONCILE_FIRST_DELAY_SECONDS,
    ) -> None:
        """Enqueue one reconciliation read for a failed run, if it earns one.

        Runs in the background lane: nobody is waiting on it (the failure has
        already been delivered), and it must not compete with live work.
        """
        if not self._run_is_reconcilable(run):
            return
        if self._observable_target_for(exec_context, run) is None:
            return
        clock = exec_context.clock or self.clock
        payload: DelegationReconcilePayload = {
            "delegation_id": run["delegation_id"],
            "interface_type": run["interface_type"],
            "conversation_id": run["conversation_id"],
            "user_name": run["user_name"] or exec_context.user_name,
        }
        await exec_context.db_context.tasks.enqueue(
            task_id=f"{DELEGATION_RECONCILE_TASK_TYPE}_{uuid.uuid4().hex}",
            task_type=DELEGATION_RECONCILE_TASK_TYPE,
            payload=payload,
            scheduled_at=clock.now() + timedelta(seconds=delay_seconds),
            max_retries_override=3,
            priority=TaskPriority.BACKGROUND,
        )

    async def handle_delegation_reconcile(
        self,
        exec_context: ToolExecutionContext,
        payload: DelegationReconcilePayload,
    ) -> None:
        """Re-read one locally failed run's remote state; recover a late result.

        Read-only against the provider: it never cancels, deletes, resumes or
        re-submits. The most it can do is notice that a run we gave up on has
        since produced something and put that result through the ordinary
        delivery path, exactly once.

        A run is left eligible (and so re-read again) until it recovers, until
        the provider forgets it, or until it runs out of reads or age. That is
        deliberate: provider status has been observed to move backwards from
        ``cancelled`` to ``in_progress``, so a terminal-looking reading is not
        taken as proof the run has settled.
        """
        delegation_id = payload.get("delegation_id")
        if not delegation_id:
            raise ValueError("delegation_reconcile payload missing delegation_id")

        clock = exec_context.clock or self.clock
        runs = exec_context.db_context.delegation_runs
        run = await runs.get_by_delegation_id(delegation_id)
        if run is None or not self._run_is_reconcilable(run):
            return
        target_service = self._observable_target_for(exec_context, run)
        if target_service is None:
            await runs.mark_reconciled(delegation_id, now=clock.now())
            return

        completed_at = _as_aware_utc(run["completed_at"] or run["created_at"])
        if clock.now() - completed_at > timedelta(
            seconds=DELEGATION_RECONCILE_MAX_AGE_SECONDS
        ):
            await runs.mark_reconciled(delegation_id, now=clock.now())
            return

        remote_task_id = run["remote_task_id"]
        if not remote_task_id:
            # Unreachable through _run_is_reconcilable; narrows the Optional
            # rather than assuming it, so a future change to eligibility fails
            # visibly instead of polling a null id.
            await runs.mark_reconciled(delegation_id, now=clock.now())
            return
        attempts = (
            await runs.bump_reconcile_attempt(delegation_id, now=clock.now())
            or run["reconcile_attempts"] + 1
        )

        try:
            observation = _carry_remote_start(
                await target_service.observe_async(remote_task_id), run
            )
        except DelegationTaskNotFoundError:
            # The provider no longer knows this run, so there is nothing left
            # to learn from it. Settle rather than spend the remaining reads.
            logger.info(
                "Reconciliation: provider has no record of delegation %s; settling.",
                delegation_id,
            )
            await runs.mark_reconciled(delegation_id, now=clock.now())
            return
        except DelegationPermanentError:
            logger.warning(
                "Reconciliation of delegation %s hit a permanent error; settling.",
                delegation_id,
                exc_info=True,
            )
            await runs.mark_reconciled(delegation_id, now=clock.now())
            return
        except DelegationTransientError:
            logger.info(
                "Reconciliation read for delegation %s failed transiently.",
                delegation_id,
                exc_info=True,
            )
            await self._reschedule_or_settle_reconcile(
                exec_context, run, attempts=attempts
            )
            return

        accepted = await runs.record_remote_observation(
            delegation_id,
            observation=observation.to_metadata(),
            observed_at=observation.observed_at,
            remote_status=observation.status,
            cancel_confirmed=observation.disposition is RemoteDisposition.CANCELLED,
        )

        # Only act on a reading the stale-write guard accepted. A rejected one
        # means another reader already holds newer information, and recovering
        # from it would deliver a result that a later reading has superseded --
        # which is the guard being bypassed at the one point where it matters
        # most. Nothing is lost by declining: recovery is not a one-shot
        # opportunity, and the run stays eligible for the next read.
        if accepted is not None and await self._recover_late_completion(
            exec_context, run, target_service, observation
        ):
            return

        await self._reschedule_or_settle_reconcile(exec_context, run, attempts=attempts)

    async def _recover_late_completion(
        self,
        exec_context: ToolExecutionContext,
        run: DelegationRunDict,
        target_service: ObservableDelegationService,
        observation: RemoteObservation,
    ) -> bool:
        """Deliver a result the provider produced after we failed the run.

        Returns whether this caller won the recovery CAS and delivered. A
        loser does nothing at all: the winner owns the delivery, which is what
        makes a late result reach the user exactly once however many
        reconcilers, sweeps and task retries raced for it.
        """
        if (
            observation.disposition is not RemoteDisposition.COMPLETED
            or observation.result is None
        ):
            return False
        clock = exec_context.clock or self.clock
        try:
            result = await self._with_collected_outputs(
                exec_context, run, target_service, observation, observation.result
            )
        except DelegationTransientError:
            # The run stays eligible, so the next reading tries again.
            logger.info(
                "Output files of delegation %s were not fetched; retrying later.",
                run["delegation_id"],
                exc_info=True,
            )
            return False
        recovered = (
            await exec_context.db_context.delegation_runs.recover_late_completion(
                delegation_id=run["delegation_id"],
                result_text=result.text_reply,
                result_attachment_ids=result.attachment_ids or [],
                recovered_at=clock.now(),
                # Pinned to the reading this recovery came from, so a newer one
                # landing since the observation write blocks the transition
                # rather than letting a superseded result through.
                observed_at=observation.observed_at,
            )
        )
        if recovered is None:
            return False
        logger.info(
            "Recovered a late result for delegation %s (%d chars) that was "
            "locally failed as %s.",
            run["delegation_id"],
            observation.output_chars,
            run["local_failure_kind"],
        )
        await self._force_notify_delegation(exec_context, recovered)
        return True

    async def _reschedule_or_settle_reconcile(
        self,
        exec_context: ToolExecutionContext,
        run: DelegationRunDict,
        *,
        attempts: int,
    ) -> None:
        """Book the next reconciliation read, or settle the run at its bound."""
        clock = exec_context.clock or self.clock
        if attempts >= DELEGATION_RECONCILE_MAX_ATTEMPTS:
            await exec_context.db_context.delegation_runs.mark_reconciled(
                run["delegation_id"], now=clock.now()
            )
            return
        await self._schedule_delegation_reconcile(
            exec_context,
            run,
            delay_seconds=_delegation_reconcile_backoff(attempts + 1),
        )

    async def _reconcile_lost_runs(
        self,
        exec_context: ToolExecutionContext,
        *,
        now: datetime,
    ) -> None:
        """Re-enqueue reconciliation for eligible runs with no live task.

        The idempotent half of the mechanism: a reconciliation task lost to a
        crash or to exhausted retries would otherwise strand its run
        unreconciled forever, and a run failed by a path that could not
        enqueue would never start. Skips runs a live task already owns, so
        repeated sweeps do not multiply the reads.
        """
        runs = exec_context.db_context.delegation_runs
        eligible = await runs.list_reconcilable(
            completed_after=now
            - timedelta(seconds=DELEGATION_RECONCILE_MAX_AGE_SECONDS),
            completed_before=now,
            max_attempts=DELEGATION_RECONCILE_MAX_ATTEMPTS,
        )
        if not eligible:
            return
        live = await exec_context.db_context.tasks.get_all(
            task_type=DELEGATION_RECONCILE_TASK_TYPE, status="pending", limit=500
        )
        live += await exec_context.db_context.tasks.get_all(
            task_type=DELEGATION_RECONCILE_TASK_TYPE, status="processing", limit=500
        )
        owned: set[str] = set()
        for task in live:
            task_payload = task.get("payload")
            if task_payload and "delegation_id" in task_payload:
                owned.add(task_payload["delegation_id"])
        for run in eligible:
            if run["delegation_id"] in owned:
                continue
            await self._schedule_delegation_reconcile(
                exec_context, run, delay_seconds=0.0
            )

    def _chat_interface_for_interface(
        self,
        exec_context: ToolExecutionContext,
        interface_type: str,
    ) -> ChatInterface | None:
        """Select the chat interface for a delegated run's original interface."""
        if (
            exec_context.chat_interfaces
            and interface_type in exec_context.chat_interfaces
        ):
            return exec_context.chat_interfaces[interface_type]
        return exec_context.chat_interface

    async def _notify_delegation_if_needed(
        self,
        exec_context: ToolExecutionContext,
        run: DelegationRunDict,
        *,
        force: bool = False,
        wake_attempt: int = 0,
        wake_inline: bool = True,
    ) -> None:
        """Record and deliver a terminal delegation notification when needed.

        The worker delivers the terminal result only when the caller handed off
        (``handed_off_at`` set). If the caller is still — or was — waiting
        inline, it delivers the result itself, so the worker must not also
        notify. The notification (history row + delivery + ``mark_notified``) is
        committed in its own transaction so it is durable and idempotent: a
        delivery that fails leaves ``notified_at`` NULL and is retried.
        """
        if run["notified_at"] is not None:
            return
        # Normally the worker only notifies once the caller handed off (otherwise
        # the caller delivers inline). The reaper sets force=True because a
        # reaped run has no live caller waiting to deliver the result.
        if not force and run["handed_off_at"] is None:
            return

        clock = exec_context.clock or self.clock
        stage = run["notify_stage"]
        if stage == "gave_up":
            # Everything that could be sent has been refused. ``notified_at``
            # stays NULL to say so, which is exactly what a durable task retry
            # re-enters on -- so this has to be the end of the line here too,
            # the way the cleanup query already excludes it.
            logger.info(
                "Delegation %s was already given up on; not delivering again.",
                run["delegation_id"],
            )
            return

        if await self._deliver_to_waiting_parent(exec_context, run):
            return

        source_service = self._source_service_for_delegation(exec_context, run)
        wake_timed_out = False
        # At canned_pending the model has already been asked and its answer was
        # refused too, so only the short standard notice is left to try.
        if source_service is not None and stage != "canned_pending":
            if not wake_inline:
                self._launch_wake_delivery(
                    exec_context, run, force=force, wake_attempt=wake_attempt
                )
                return
            try:
                await self._wake_source_profile_for_delegation(
                    exec_context,
                    run,
                    source_service,
                    clock,
                    stage=stage,
                    attempt=wake_attempt,
                )
                return
            except DelegationNotificationError as wake_failure:
                if not wake_failure.transient or stage == "failed_forward":
                    # A permanent failure: falling back to the canned notice
                    # would send a second message down a channel that just
                    # refused one for a settled reason.
                    #
                    # Any failure at failed_forward: the fallback here is the
                    # standard notice, which carries the result and attachments
                    # that were permanently refused to get the run to this
                    # stage. Sending that instead of retrying the rewrite the
                    # model just produced turns a hiccup into an escalation.
                    raise
                logger.exception(
                    "Failed to wake source profile '%s' for completed delegation %s; "
                    "falling back to direct completion notification.",
                    run["source_profile_id"],
                    run["delegation_id"],
                )
            except DelegationWakeTimedOutError:
                logger.exception(
                    "Wake turn of source profile '%s' for completed delegation %s "
                    "ran out of time; sending a short notice instead of the result.",
                    run["source_profile_id"],
                    run["delegation_id"],
                )
                wake_timed_out = True
            except Exception:
                logger.exception(
                    "Failed to wake source profile '%s' for completed delegation %s; "
                    "falling back to direct completion notification.",
                    run["source_profile_id"],
                    run["delegation_id"],
                )

        # The standard notice quotes the whole result, which is no use at the
        # stage reached *because* the result would not fit: it would be refused
        # for the same reason. The last resort is a fixed short line with the
        # attachments left off.
        #
        # A wake turn that ran out of time has the result in the conversation
        # already, and the turn itself was working through it, so sending the
        # whole result again only repeats it into every later prompt.
        last_resort = stage == "canned_pending"
        if last_resort:
            message_text = self._delegation_undeliverable_notice_text(run)
        elif wake_timed_out:
            message_text = self._delegation_wake_timed_out_notice_text(run)
        else:
            message_text = self._delegation_notification_text(run)
        attachments = (
            None if last_resort else self._delegation_notification_attachments(run)
        )
        interface_type = run["interface_type"]

        notification_taint_metadata = await delegation_run_result_taint_metadata(
            exec_context.db_context, run
        )
        should_notify = interface_type in _HISTORY_NOTIFICATION_INTERFACES

        # Deliver before recording, and record in one transaction afterwards.
        # A transaction may not span the send: interfaces resolve targets and
        # fetch attachment payloads from their own handle while sending, which
        # the ambient-transaction guard rejects. Sending first keeps the
        # contract this ordering exists to protect -- a failed send leaves
        # notified_at NULL for retry, with no dangling history row -- without a
        # transaction ever being open across the interface call.
        sent_message_id: str | None = None
        if not should_notify:
            chat_interface = self._chat_interface_for_interface(
                exec_context,
                interface_type,
            )
            if chat_interface is None:
                raise RuntimeError(f"No chat interface available for {interface_type}")
            try:
                sent_message_id = await chat_interface.send_message(
                    conversation_id=run["conversation_id"],
                    text=message_text,
                    parse_mode=None,
                    attachment_ids=(
                        None
                        if last_resort
                        else run["result_attachment_ids_json"] or None
                    ),
                    on_behalf_of_user_id=run["user_id"],
                    taint_metadata=notification_taint_metadata,
                )
            except ChatDeliveryError as delivery_error:
                raise DelegationNotificationError(
                    f"Failed to deliver delegation notification for "
                    f"{run['delegation_id']} via {interface_type}: {delivery_error}",
                    transient=delivery_error.transient,
                ) from delivery_error

        async def _record_notification(txn: DatabaseTransaction) -> int | None:
            message_internal_id = await txn.message_history.add_message(
                AssistantMessage(
                    content=message_text,
                    taint_metadata=notification_taint_metadata,
                ),
                interface_type=interface_type,
                conversation_id=run["conversation_id"],
                timestamp=clock.now(),
                processing_profile_id=run["source_profile_id"],
                user_id=run["user_id"],
                attachments=attachments,
                interface_message_id=sent_message_id,
            )
            await txn.delegation_runs.mark_notified(
                delegation_id=run["delegation_id"],
                result_message_internal_id=message_internal_id,
                notified_at=clock.now(),
            )
            return message_internal_id

        await exec_context.db_context.atomic(_record_notification)
        if should_notify:
            await self._push_notify_delegation_completion(
                exec_context.db_context,
                run,
                message_text,
            )
        self._tickle_stream_hub_on_commit(
            run["conversation_id"],
            user_id=run["user_id"],
        )

    def _source_service_for_delegation(
        self,
        exec_context: ToolExecutionContext,
        run: DelegationRunDict,
    ) -> ProcessingService | None:
        """Return the local profile that initiated a delegated run, if available."""
        if run["origin_interface_type"] == "voice":
            return None
        processing_service = exec_context.processing_service
        if processing_service is None:
            return None
        if processing_service.service_config.id == run["source_profile_id"]:
            return processing_service
        registry = processing_service.processing_services_registry
        if registry is None:
            return None
        source_service = registry.get(run["source_profile_id"])
        return source_service if isinstance(source_service, ProcessingService) else None

    async def _wake_source_profile_for_delegation(
        self,
        exec_context: ToolExecutionContext,
        run: DelegationRunDict,
        source_service: ProcessingService,
        clock: Clock,
        stage: DelegationNotifyStage = "initial",
        attempt: int = 0,
    ) -> int | None:
        """Wake the delegating profile with a terminal delegation result.

        At the ``failed_forward`` stage the same profile is woken again, with
        the delivery failure rather than the result: its own reply could not be
        delivered, and it is the only thing here that can decide what to send
        instead.
        """
        chat_interface = self._chat_interface_for_interface(
            exec_context,
            run["interface_type"],
        )
        trigger_text = (
            self._delegation_delivery_failure_wakeup_text(run)
            if stage == "failed_forward"
            else self._delegation_wakeup_text(run)
        )
        wake_turn_id = _turn_id_for_delegation_wake(run, stage)

        # --- Delivery checkpoint ---
        # Under commit-as-you-go this turn's messages and its tools' writes are
        # durable as soon as they happen, so a retry that re-ran phase 2 would
        # repeat every stateful tool the source profile used. An assistant reply
        # on this turn with no interface_message_id is exactly "generated but
        # never delivered", so resume at phase 3 instead. Re-sending is the
        # accepted cost: a duplicate message at worst, never repeated tool
        # side effects.
        #
        # Accepted residual: if the wake turn errored, the row it left behind is
        # resumed and delivered as the reply rather than falling back to the
        # standard completion notice. That needs the wake delivery AND the
        # fallback to have failed first, and the row carries the turn's own
        # user-facing text, so it is degraded rather than wrong -- and the
        # alternative is re-running the tools.
        undelivered = await (
            exec_context.db_context.message_history.get_undelivered_terminal_reply(
                wake_turn_id
            )
        )
        if undelivered is not None:
            logger.info(
                "Resuming delegation wake turn %s at delivery; the source profile "
                "already generated its response on an earlier attempt.",
                wake_turn_id,
            )
            return await self._deliver_delegation_wake_response(
                exec_context,
                run,
                ChatInteractionResult.success(
                    text_reply=undelivered["content"] or "",
                    assistant_message_internal_id=undelivered["internal_id"],
                    attachment_ids=_attachment_ids_from_row(undelivered) or None,
                ),
                chat_interface,
                clock,
                wake_turn_id,
                undelivered["thread_root_id"],
                stage=stage,
            )

        async with self._host_wake_turn(exec_context, run, wake_turn_id) as host:
            try:
                return await self._run_wake_turn(
                    exec_context,
                    run,
                    source_service,
                    clock,
                    chat_interface,
                    trigger_text,
                    wake_turn_id,
                    host,
                    stage=stage,
                    attempt=attempt,
                )
            except asyncio.CancelledError:
                if not host.stopped:
                    raise
                # The user stopped it, at whatever point the turn had reached.
                # That is a cancellation this task asked for, not one that
                # should end it.
                task = asyncio.current_task()
                if task is not None:
                    task.uncancel()
                await self._record_stopped_wake_turn(
                    exec_context, run, source_service, clock, wake_turn_id
                )
                await host.end("cancelled")
                return None

    @contextlib.asynccontextmanager
    async def _host_wake_turn(
        self,
        exec_context: ToolExecutionContext,
        run: DelegationRunDict,
        wake_turn_id: str,
    ) -> AsyncGenerator[_WakeTurnHost]:
        """Host a wake turn: in the web conversation's stream, or in the background.

        A web conversation takes one turn at a time: the stream hub refuses a
        second, which is what keeps two turns from interleaving their rows in
        history. A web wake turn registers there like a turn the user sent, so
        it waits for a running user turn to finish before it starts, streams
        live, and takes Stop and steering. Stop is how a stuck one ends, so it
        has no time limit of its own.

        Anywhere else nothing can stop a wake turn, so it runs against the
        delegated turn budget instead.
        """
        hub = self.stream_hub
        if hub is None or run["interface_type"] != "web":
            yield _WakeTurnHost(
                controller=_SuspendableTurnController(),
                budget_seconds=self._delegated_turn_budget(),
            )
            return

        conversation_id = run["conversation_id"]
        controller = WebMidTurnController()
        await self._register_web_wake_turn(hub, run, wake_turn_id, controller)
        task = asyncio.current_task()
        if task is not None:
            # What the Stop endpoint cancels, after flagging the controller.
            hub.attach_producer_task(conversation_id, wake_turn_id, task)
        publisher = HubTurnEventPublisher(
            hub=hub,
            conversation_id=conversation_id,
            turn_id=wake_turn_id,
            db_context=exec_context.db_context,
            attachment_registry=exec_context.attachment_registry,
            acting_user_id=run["user_id"],
        )

        async def end(status: TurnStatus) -> None:
            await publisher.flush()
            await hub.end_turn(conversation_id, turn_id=wake_turn_id, status=status)

        host = _WakeTurnHost(
            controller=controller,
            budget_seconds=None,
            on_stream_event=publisher.publish,
            end_turn=end,
        )
        try:
            yield host
        except BaseException:
            await host.end("failed")
            raise
        await host.end("complete")

    async def _register_web_wake_turn(
        self,
        hub: ConversationStreamHub,
        run: DelegationRunDict,
        wake_turn_id: str,
        controller: WebMidTurnController,
    ) -> None:
        """Register the wake turn in the hub, once no other turn is running."""
        await _start_hub_turn_when_idle(
            hub,
            conversation_id=run["conversation_id"],
            turn_id=wake_turn_id,
            user_id=run["user_id"] or "",
            started_at=self.clock.now(),
            controller=controller,
            waiter=f"Wake turn {wake_turn_id} for delegation {run['delegation_id']}",
        )

    async def _run_wake_turn(
        self,
        exec_context: ToolExecutionContext,
        run: DelegationRunDict,
        source_service: ProcessingService,
        clock: Clock,
        chat_interface: ChatInterface | None,
        trigger_text: str,
        wake_turn_id: str,
        host: _WakeTurnHost,
        *,
        stage: DelegationNotifyStage,
        attempt: int,
    ) -> int | None:
        """Run the wake turn itself and deliver its response."""
        source_subconversation_id = run["source_subconversation_id"]
        # A wake turn already started on an earlier attempt -- cut off by this
        # task's timeout, or by its process going away -- has its data row and
        # whatever its tools did in history. Under commit-as-you-go those tool
        # effects are durable, so the turn continues from them rather than
        # starting over and repeating them.
        existing_data_row = (
            await exec_context.db_context.message_history.get_user_row_by_turn_id(
                wake_turn_id
            )
        )
        resume = existing_data_row is not None
        lease = await self._arm_wake_turn_lease(
            exec_context, run, source_service, wake_turn_id, attempt=attempt
        )
        controller = host.controller
        try:
            if existing_data_row is not None:
                logger.info(
                    "Resuming delegation wake turn %s for %s from the rows an "
                    "earlier attempt persisted.",
                    wake_turn_id,
                    run["delegation_id"],
                )
                data_message_internal_id = existing_data_row["internal_id"]
            else:
                # Phase 1: Commit the wakeup message before the LLM turn.
                data_message_internal_id = await self._persist_wake_data_row(
                    exec_context,
                    run,
                    source_service,
                    clock,
                    wake_turn_id,
                )

            model_selection = (
                await resumed_model_selection(exec_context.db_context, lease.payload)
                if lease is not None and resume
                else None
            )
            self._track_wake_turn_lease(exec_context, lease, controller)

            # Phase 2: Run the LLM turn untransacted.
            budget_seconds = host.budget_seconds
            turn_deadline = (
                TurnDeadline.starting(clock.now(), budget_seconds)
                if budget_seconds is not None
                else None
            )
            deadline = asyncio.timeout(budget_seconds)
            try:
                async with deadline:
                    result = await source_service.handle_chat_interaction(
                        db_context=exec_context.db_context,
                        interface_type=run["interface_type"],
                        conversation_id=run["conversation_id"],
                        trigger_content_parts=[{"type": "text", "text": trigger_text}],
                        trigger_interface_message_id=None,
                        user_name=run["user_name"] or exec_context.user_name,
                        user_id=run["user_id"],
                        replied_to_interface_id=None,
                        chat_interface=chat_interface,
                        chat_interfaces=exec_context.chat_interfaces,
                        confirmation_ui_managers=exec_context.confirmation_ui_managers,
                        request_confirmation_callback=build_deferred_confirmation_callback(
                            target_user_id=run["user_id"],
                            source_prefix=(
                                "From a completed delegated task — approve to run:"
                            ),
                            missing_owner_message=lambda tool_name: (
                                "This delegated task has no recorded owner, so the "
                                f"confirm-gated tool '{tool_name}' cannot be approved and "
                                "was not run."
                            ),
                        ),
                        trigger_attachments=self._delegation_notification_attachments(
                            run
                        ),
                        subconversation_id=source_subconversation_id,
                        thread_root_id=data_message_internal_id,
                        trigger_is_internal=True,
                        pinned_history_message_ids=[data_message_internal_id],
                        trigger_role="system",
                        turn_id=wake_turn_id,
                        mid_turn_input_provider=controller,
                        model_selection=model_selection,
                        resume=resume,
                        on_stream_event=host.on_stream_event,
                        initial_taint_sources=_taint_sources_from_delegation_run(run),
                        tool_call_review_trigger=await _delegation_run_review_trigger(
                            exec_context,
                            run,
                            trigger_type="delegation_completion",
                            active_request_role="system",
                            payload_present=True,
                        ),
                        turn_deadline=turn_deadline,
                    )
            except TimeoutError as timeout:
                if not deadline.expired() or budget_seconds is None:
                    raise
                raise DelegationWakeTimedOutError(
                    run["delegation_id"], budget_seconds
                ) from timeout
            await host.end("complete")

            # Phase 3: deliver, then record the delivery and mark notified
            # atomically.
            return await self._deliver_delegation_wake_response(
                exec_context,
                run,
                result,
                chat_interface,
                clock,
                wake_turn_id,
                data_message_internal_id,
                stage=stage,
            )
        finally:
            if lease is not None and self.turn_lease_registry is not None:
                await self.turn_lease_registry.release(lease)

    async def _record_stopped_wake_turn(
        self,
        exec_context: ToolExecutionContext,
        run: DelegationRunDict,
        source_service: ProcessingService,
        clock: Clock,
        wake_turn_id: str,
    ) -> None:
        """Close a wake turn the user stopped, and count the result as delivered.

        The user chose to stop working on the result, so nothing more is sent
        -- and the run is marked notified, or the hourly cleanup would start it
        again. A turn stopped before its data row was written has no thread to
        put the stopped reply in, so the reply stands on its own.
        """
        data_row = (
            await exec_context.db_context.message_history.get_user_row_by_turn_id(
                wake_turn_id
            )
        )
        data_message_internal_id = data_row["internal_id"] if data_row else None
        stopped_taint_metadata = await delegation_run_result_taint_metadata(
            exec_context.db_context, run
        )

        async def record(txn: DatabaseTransaction) -> None:
            stopped_message_id = await txn.message_history.add_message(
                AssistantMessage(
                    content="_Stopped._", taint_metadata=stopped_taint_metadata
                ),
                interface_type=run["interface_type"],
                conversation_id=run["conversation_id"],
                timestamp=clock.now(),
                turn_id=wake_turn_id,
                thread_root_id=data_message_internal_id,
                processing_profile_id=source_service.service_config.id,
                user_id=run["user_id"],
                subconversation_id=run["source_subconversation_id"],
            )
            await txn.delegation_runs.mark_notified(
                delegation_id=run["delegation_id"],
                result_message_internal_id=stopped_message_id,
                notified_at=clock.now(),
            )

        await exec_context.db_context.atomic(record)
        logger.info(
            "Wake turn %s for delegation %s was stopped by the user.",
            wake_turn_id,
            run["delegation_id"],
        )

    async def _persist_wake_data_row(
        self,
        exec_context: ToolExecutionContext,
        run: DelegationRunDict,
        source_service: ProcessingService,
        clock: Clock,
        wake_turn_id: str,
    ) -> int:
        """Persist the wake turn's data row: the result, as lower-priority data."""
        wakeup_data_taint_metadata = await delegation_run_result_taint_metadata(
            exec_context.db_context, run
        )
        data_message_internal_id = (
            await exec_context.db_context.message_history.add_message(
                UserMessage(
                    content=self._delegation_wakeup_data_text(run),
                    taint_metadata=floor_machine_authored_metadata(
                        wakeup_data_taint_metadata
                    ),
                    authorship_taint_metadata=floor_machine_authored_metadata(
                        wakeup_data_taint_metadata
                    ),
                ),
                interface_type=run["interface_type"],
                conversation_id=run["conversation_id"],
                turn_id=wake_turn_id,
                timestamp=clock.now(),
                processing_profile_id=source_service.service_config.id,
                user_id=run["user_id"],
                attachments=self._delegation_notification_attachments(run),
                subconversation_id=run["source_subconversation_id"],
                is_internal=True,
            )
        )
        if data_message_internal_id is None:
            raise DelegationNotificationError(
                f"Failed to persist wakeup data for delegation {run['delegation_id']}."
            )
        return data_message_internal_id

    async def _arm_wake_turn_lease(
        self,
        exec_context: ToolExecutionContext,
        run: DelegationRunDict,
        source_service: ProcessingService,
        wake_turn_id: str,
        *,
        attempt: int,
    ) -> TurnLease | None:
        """Arm the lease that resumes this wake turn if its process goes away.

        Armed before the turn writes anything, like every other turn's lease.
        ``attempt`` counts the interruptions the turn has already had, so one
        that keeps taking its process down is closed off rather than resumed
        for ever.
        """
        registry = self.turn_lease_registry
        if registry is None:
            return None
        return await registry.arm(
            exec_context.db_context.tasks,
            TurnResumePayload(
                resumer=DELEGATION_WAKE_RESUMER,
                interface_type=run["interface_type"],
                conversation_id=run["conversation_id"],
                turn_id=wake_turn_id,
                user_id=run["user_id"] or "",
                user_name=run["user_name"] or exec_context.user_name,
                processing_profile_id=source_service.service_config.id,
                attempt=attempt,
                delegation_id=run["delegation_id"],
            ),
        )

    def _track_wake_turn_lease(
        self,
        exec_context: ToolExecutionContext,
        lease: TurnLease | None,
        controller: _SuspendableTurnController | WebMidTurnController,
    ) -> None:
        """Renew the lease while the turn runs; a shutdown suspends the turn."""
        registry = self.turn_lease_registry
        task = asyncio.current_task()
        if registry is None or lease is None or task is None:
            return
        registry.track(
            lease,
            task,
            database=exec_context.db_context,
            request_suspend=controller.request_suspend,
        )

    async def _deliver_delegation_wake_response(
        self,
        exec_context: ToolExecutionContext,
        run: DelegationRunDict,
        result: ChatInteractionResult,
        chat_interface: ChatInterface | None,
        clock: Clock,
        wake_turn_id: str,
        thread_root_id: int | None,
        *,
        stage: DelegationNotifyStage = "initial",
    ) -> int | None:
        """Deliver a wake turn's response, then record it and mark notified.

        Split out from generation so a retry can re-enter here with the reply a
        previous attempt already persisted, rather than waking the source
        profile a second time.
        """
        sent_message_id = await self._send_source_profile_delegation_response(
            run,
            result,
            chat_interface,
            include_result_attachments=stage != "failed_forward",
        )

        async def _deliver_and_notify(txn: DatabaseTransaction) -> int | None:
            message_internal_id = (
                await self._deliver_source_profile_delegation_response(
                    txn,
                    run,
                    result,
                    chat_interface,
                    clock,
                    wake_turn_id,
                    thread_root_id,
                    sent_message_id,
                )
            )
            await txn.delegation_runs.mark_notified(
                delegation_id=run["delegation_id"],
                result_message_internal_id=message_internal_id,
                notified_at=clock.now(),
            )
            return message_internal_id

        message_internal_id = await exec_context.db_context.atomic(_deliver_and_notify)
        if run["interface_type"] in _HISTORY_NOTIFICATION_INTERFACES:
            delivery_text = result.text_reply or "Delegated task finished."
            await self._push_notify_delegation_completion(
                exec_context.db_context,
                run,
                delivery_text,
            )
        self._tickle_stream_hub_on_commit(
            run["conversation_id"],
            user_id=run["user_id"],
        )
        return message_internal_id

    async def _deliver_source_profile_delegation_response(
        self,
        db_context: DatabaseExecutor,
        run: DelegationRunDict,
        result: ChatInteractionResult,
        chat_interface: ChatInterface | None,
        clock: Clock,
        wake_turn_id: str,
        thread_root_id: int | None,
        sent_message_id: str | None,
    ) -> int | None:
        """Record the source profile's response to a terminal delegation wakeup."""
        if result.has_error:
            raise DelegationNotificationError(
                f"Source profile '{run['source_profile_id']}' failed while handling "
                f"delegation {run['delegation_id']} wakeup."
            )

        delivery_attachment_ids = self._source_delivery_attachment_ids(run, result)
        has_response = bool(result.text_reply) or bool(delivery_attachment_ids)
        if not has_response:
            raise DelegationNotificationError(
                f"Source profile '{run['source_profile_id']}' produced no response "
                f"for delegation {run['delegation_id']}."
            )

        delivery_attachments = self._delegation_attachment_metadata(
            delivery_attachment_ids
        )
        message_internal_id = result.assistant_message_internal_id
        delivery_text = result.text_reply or "Delegated task finished."
        visible_message_internal_id = message_internal_id

        # Delivery rows repeat the wake turn's response, so reuse the taint
        # state persisted with the canonical assistant row when one exists;
        # otherwise fall back to the delegated result's taint (own accumulated
        # taint folded with the parent's), never the parent state alone.
        delivery_taint_metadata = await delegation_run_result_taint_metadata(
            db_context, run
        )
        if message_internal_id is not None:
            canonical_row = await db_context.message_history.get_row_by_internal_id(
                message_internal_id
            )
            canonical_metadata = (
                coerce_taint_metadata(canonical_row.get("taint_metadata_json"))
                if canonical_row is not None
                else None
            )
            if canonical_metadata is not None:
                delivery_taint_metadata = canonical_metadata

        if message_internal_id is None:
            message_internal_id = await db_context.message_history.add_message(
                AssistantMessage(
                    content=delivery_text,
                    taint_metadata=delivery_taint_metadata,
                ),
                interface_type=run["interface_type"],
                conversation_id=run["conversation_id"],
                timestamp=clock.now(),
                turn_id=wake_turn_id,
                thread_root_id=thread_root_id,
                processing_profile_id=run["source_profile_id"],
                user_id=run["user_id"],
                attachments=delivery_attachments,
                subconversation_id=run["source_subconversation_id"],
            )
            if message_internal_id is None:
                raise DelegationNotificationError(
                    f"Failed to persist source profile response for delegation "
                    f"{run['delegation_id']}."
                )
            visible_message_internal_id = message_internal_id
        elif message_internal_id is not None and delivery_attachments is not None:
            await db_context.message_history.update_attachments(
                internal_id=message_internal_id,
                attachments=delivery_attachments,
            )

        if run["source_subconversation_id"] is not None:
            visible_message_internal_id = await db_context.message_history.add_message(
                AssistantMessage(
                    content=delivery_text,
                    taint_metadata=delivery_taint_metadata,
                ),
                interface_type=run["interface_type"],
                conversation_id=run["conversation_id"],
                timestamp=clock.now(),
                turn_id=wake_turn_id,
                processing_profile_id=run["source_profile_id"],
                user_id=run["user_id"],
                attachments=delivery_attachments,
                subconversation_id=None,
            )
            if visible_message_internal_id is None:
                raise DelegationNotificationError(
                    f"Failed to persist visible source profile response for "
                    f"delegation {run['delegation_id']}."
                )

        if visible_message_internal_id is None:
            raise DelegationNotificationError(
                f"Failed to identify source profile response row for delegation "
                f"{run['delegation_id']}."
            )

        if sent_message_id is not None:
            await db_context.message_history.update_interface_id(
                internal_id=visible_message_internal_id,
                interface_message_id=sent_message_id,
            )
        return visible_message_internal_id

    async def _send_source_profile_delegation_response(
        self,
        run: DelegationRunDict,
        result: ChatInteractionResult,
        chat_interface: ChatInterface | None,
        *,
        include_result_attachments: bool = True,
    ) -> str | None:
        """Deliver the source profile's response, before anything is recorded.

        Interfaces resolve targets and fetch attachment payloads from their own
        database handle while sending, which the ambient-transaction guard
        rejects -- so the send happens before the recording transaction opens.
        A failure here raises, leaving notified_at NULL for retry with nothing
        written.
        """
        if result.has_error:
            raise DelegationNotificationError(
                f"Source profile '{run['source_profile_id']}' failed while handling "
                f"delegation {run['delegation_id']} wakeup."
            )
        delivery_attachment_ids = self._source_delivery_attachment_ids(
            run, result, include_result_attachments=include_result_attachments
        )
        if not (result.text_reply or delivery_attachment_ids):
            raise DelegationNotificationError(
                f"Source profile '{run['source_profile_id']}' produced no response "
                f"for delegation {run['delegation_id']}."
            )

        if run["interface_type"] in _HISTORY_NOTIFICATION_INTERFACES:
            return None

        if chat_interface is None:
            raise RuntimeError(
                f"No chat interface available for {run['interface_type']}"
            )
        try:
            return await chat_interface.send_message(
                conversation_id=run["conversation_id"],
                text=result.text_reply or "Delegated task finished.",
                parse_mode=None,
                attachment_ids=delivery_attachment_ids,
                on_behalf_of_user_id=run["user_id"],
            )
        except ChatDeliveryError as delivery_error:
            raise DelegationNotificationError(
                f"Failed to deliver source profile response for delegation "
                f"{run['delegation_id']} via {run['interface_type']}: "
                f"{delivery_error}",
                transient=delivery_error.transient,
            ) from delivery_error

    @staticmethod
    def _source_delivery_attachment_ids(
        run: DelegationRunDict,
        result: ChatInteractionResult,
        *,
        include_result_attachments: bool = True,
    ) -> list[str] | None:
        """Return source-response plus delegated-result attachment IDs.

        A fail-forward reply passes ``include_result_attachments=False``: the
        delegated result's own attachments went out with the delivery that was
        just refused, and an attachment can be the reason it was refused -- the
        email interface rejects any attachment at all. Re-attaching them would
        guarantee the same refusal however well the model rewrote the text.
        """
        candidates = list(result.attachment_ids or [])
        if include_result_attachments:
            candidates += run["result_attachment_ids_json"] or []
        attachment_ids: list[str] = []
        for attachment_id in candidates:
            if attachment_id not in attachment_ids:
                attachment_ids.append(attachment_id)
        return attachment_ids or None

    @staticmethod
    def _delegation_attachment_metadata(
        attachment_ids: list[str] | None,
    ) -> list[MessageAttachmentMetadata] | None:
        """Build history metadata for attachment references."""
        if not attachment_ids:
            return None
        return [
            {
                "type": "attachment_reference",
                "attachment_id": attachment_id,
            }
            for attachment_id in attachment_ids
        ]

    def _delegation_wakeup_text(self, run: DelegationRunDict) -> str:
        """Build the internal system trigger for a completed delegation."""
        if run["status"] == "completed":
            return (
                "System: Delegated profile task completed.\n\n"
                f"Delegation reference: {run['delegation_id']}\n"
                "The delegated result is provided as lower-priority data in the "
                "message history for this turn. Use it to respond to the user. Do not mention the internal "
                "delegation reference unless it is useful for troubleshooting."
            )
        return (
            "System: Delegated profile task failed.\n\n"
            f"Delegation reference: {run['delegation_id']}\n"
            "The failure detail is provided as lower-priority data in this turn's "
            "message history. Tell the user that the delegated work failed and summarize "
            "the useful details. Do not expose tracebacks unless the user is debugging."
        )

    def _delegation_delivery_failure_wakeup_text(self, run: DelegationRunDict) -> str:
        """Build the trigger that hands an undeliverable reply back to the model."""
        reason = run["notify_error"] or "the channel refused it"
        return (
            "System: your reply to a delegated task could not be delivered.\n\n"
            f"Delegation reference: {run['delegation_id']}\n"
            f"Interface: {run['interface_type']}\n"
            f"Reason: {reason}\n\n"
            "The reply you wrote is saved in this conversation's history, so it "
            "is not lost, but the user has not seen it and sending it again "
            "would fail the same way. Decide what to do instead: say the same "
            "thing in a form this channel will accept, save the full text where "
            "they can find it and point them at it, or tell them the result "
            "could not be delivered here. Whatever you reply now is what gets "
            "sent to them."
        )

    def _delegation_wakeup_data_text(self, run: DelegationRunDict) -> str:
        """Build lower-priority data for a completed delegation wakeup."""
        envelope = run["authenticated_site_json"]
        if envelope is not None:
            result = authenticated_site_result(
                envelope["site_id"], envelope, delegation_id=run["delegation_id"]
            )
            return (
                f"Authenticated site task outcome.\n\n"
                f"Delegation reference: {run['delegation_id']}\n"
                f"Target profile: {run['target_service_id']}\n"
                f"Original request: {run['request_text']}\n\n"
                f"{result.text}"
            )
        if run["status"] == "completed":
            result_text = (
                run["result_text"]
                or "The delegated profile completed without a textual response."
            )
            late_note = (
                "This task failed earlier and the target finished it "
                "afterwards. The user may be holding the failure notice, so "
                "account for the reversal rather than only reporting the "
                "result.\n"
                if run["late_recovered_at"] is not None
                else ""
            )
            return (
                "Delegated profile task completed data.\n\n"
                f"Delegation reference: {run['delegation_id']}\n"
                f"Target profile: {run['target_service_id']}\n"
                f"{late_note}"
                f"Original request: {run['request_text']}\n\n"
                "Delegated result:\n"
                f"{result_text}"
            )
        error_summary = (
            short_error_summary(run["error"])
            or "The delegated profile failed during processing."
        )
        return (
            "Delegated profile task failed data.\n\n"
            f"Delegation reference: {run['delegation_id']}\n"
            f"Target profile: {run['target_service_id']}\n"
            f"Original request: {run['request_text']}\n\n"
            "Failure detail:\n"
            f"{error_summary}"
        )

    def _delegation_undeliverable_notice_text(self, run: DelegationRunDict) -> str:
        """Build the last-resort notice: short, plain, and carrying no result.

        Everything richer has already been refused by this channel, so this
        quotes neither the result nor the failure detail -- length and
        formatting are the usual reasons a message is refused, and this one has
        to get through.
        """
        return (
            f"A delegated task ({run['delegation_id']}) finished, but its result "
            "could not be delivered here. Ask me about it and I will send it in "
            "a form this channel accepts."
        )

    def _delegation_wake_timed_out_notice_text(self, run: DelegationRunDict) -> str:
        """Build the notice for a wake turn that ran out of time mid-way."""
        minutes = round(self._delegated_turn_budget() / 60)
        return (
            f"A delegated task ({run['delegation_id']}) finished, but I ran out of "
            f"time (about {minutes} minutes) while working through its result. "
            "The result is saved in this conversation: ask me to carry on and I "
            "will pick up from there."
        )

    def _delegation_notification_text(self, run: DelegationRunDict) -> str:
        """Build concise terminal notification text for a delegation run.

        A recovered run says so, in terms of what the run did rather than what
        the requester was told: a message that simply announces a result
        contradicts a failure notice they may be holding, while asserting they
        received one would be a claim this cannot check -- the failure notice
        can itself have failed to deliver.
        """
        envelope = run["authenticated_site_json"]
        if envelope is not None:
            return (
                authenticated_site_result(
                    envelope["site_id"], envelope, delegation_id=run["delegation_id"]
                ).text
                or ""
            )
        if run["status"] == "completed":
            result_text = (
                run["result_text"]
                or "The delegated profile completed without a textual response."
            )
            if run["late_recovered_at"] is not None:
                return (
                    f"Delegated task {run['delegation_id']} failed earlier, but "
                    f"{run['target_service_id']} finished it after all. Late "
                    f"result:\n\n{result_text}"
                )
            return (
                f"Delegated task {run['delegation_id']} completed via "
                f"{run['target_service_id']}.\n\n{result_text}"
            )
        error_summary = (
            short_error_summary(run["error"])
            or "The delegated profile failed during processing."
        )
        return (
            f"Delegated task {run['delegation_id']} failed via "
            f"{run['target_service_id']}.\n\n{error_summary}"
        )

    def _delegation_notification_attachments(
        self,
        run: DelegationRunDict,
    ) -> list[MessageAttachmentMetadata] | None:
        """Return message attachment references for a completed delegation result."""
        return self._delegation_attachment_metadata(run["result_attachment_ids_json"])

    async def _push_notify_delegation_completion(
        self,
        db_context: Database,
        run: DelegationRunDict,
        message_text: str,
    ) -> None:
        """Send push notification for a web delegation completion."""
        if self.notification_dispatcher is None:
            return
        try:
            await notify_conversation(
                self.notification_dispatcher,
                db_context,
                interface_type=run["interface_type"],
                conversation_id=run["conversation_id"],
                title="Delegated task finished",
                body=message_text[:100],
                metadata=NotificationMetadata(
                    category=MESSAGE_CATEGORY,
                    conversation_id=run["conversation_id"],
                ),
            )
        except Exception:
            logger.warning(
                "Failed to send delegation completion push notification",
                exc_info=True,
            )

    def _tickle_stream_hub_on_commit(
        self,
        conversation_id: str,
        user_id: str | None = None,
    ) -> None:
        """Nudge open web streams to reload when the message becomes visible.

        Two nudges fire as this method executes, since the message write is
        already durable when the surrounding transaction commits. Strong
        references are held until they complete.

        * A content-free ``message`` event on the conversation's own stream, so
          a client with that thread open refetches its history. This mirrors
          WebChatInterface's post-commit tickle for messages written outside the
          streaming turn path.
        * A ``conversation_activity`` ping on the account-global activity stream
          (when ``user_id`` is known), so a client looking at a *different*
          thread — or the conversation list — refreshes the list and sees the
          delegated/scheduled reply land without a manual pull-to-refresh.
        """
        if self.stream_hub is None:
            return
        hub = self.stream_hub
        loop = asyncio.get_running_loop()

        task = loop.create_task(
            hub.publish(
                conversation_id,
                "message",
                turn_id=None,
                payload={
                    "conversation_id": conversation_id,
                    "new_messages": True,
                },
            )
        )
        self._hub_publish_tasks.add(task)
        task.add_done_callback(self._hub_publish_tasks.discard)

        if user_id:
            activity_task = loop.create_task(
                hub.publish_activity(
                    conversation_id,
                    user_id=user_id,
                    reason="delegation",
                )
            )
            self._hub_publish_tasks.add(activity_task)
            activity_task.add_done_callback(self._hub_publish_tasks.discard)

    async def _handle_recurrence(
        self,
        db_context: DatabaseExecutor,
        task: TaskDict,
    ) -> None:
        """Handles scheduling the next instance of a recurring task."""
        recurrence_rule_str = task.get("recurrence_rule")
        if not recurrence_rule_str:
            return

        task_id = task["task_id"]
        task_type = task["task_type"]
        payload = task["payload"]
        original_task_id = task.get("original_task_id") or task_id
        task_max_retries = task.get("max_retries", 3)

        logger.info(
            f"RECURRENCE PROCESSING: Task {task_id} has recurrence rule: {recurrence_rule_str}. Scheduling next instance."
        )

        async def schedule_next() -> None:
            # Use the *scheduled_at* time of the completed task as the base for the next occurrence
            last_scheduled_at = task.get("scheduled_at")
            if not last_scheduled_at:
                # If somehow scheduled_at is missing, use created_at as fallback
                last_scheduled_at = task.get("created_at", datetime.now(UTC))
                logger.warning(
                    f"RECURRENCE WARNING: Task {task_id} missing scheduled_at, using created_at ({last_scheduled_at}) for recurrence base."
                )
            # Ensure the base time is timezone-aware for rrule
            if last_scheduled_at.tzinfo is None:
                last_scheduled_at = last_scheduled_at.replace(tzinfo=UTC)
                logger.warning(
                    f"RECURRENCE WARNING: Made recurrence base time timezone-aware (UTC): {last_scheduled_at}"
                )

            # Convert UTC time to user's timezone before calculating recurrence
            # This ensures BYHOUR and other time-based rules work in the user's timezone
            user_tz = self.timezone
            last_scheduled_in_user_tz = last_scheduled_at.astimezone(user_tz)
            logger.debug(
                f"RECURRENCE DEBUG: Converting scheduled time from {last_scheduled_at} UTC to {last_scheduled_in_user_tz} {self.timezone} for recurrence calculation"
            )

            # Get current time in user timezone to avoid scheduling in the past
            current_time_in_user_tz = self.clock.now().astimezone(user_tz)

            # Calculate the next occurrence *after* the current time (not last scheduled time)
            # This prevents "catch up" behavior when the task runner restarts after downtime
            # Use the last scheduled time as dtstart so BYHOUR is interpreted correctly
            rule = rrule.rrulestr(
                recurrence_rule_str,
                dtstart=last_scheduled_in_user_tz,
            )
            next_scheduled_dt = rule.after(current_time_in_user_tz)

            # Convert the result back to UTC for storage
            if next_scheduled_dt:
                next_scheduled_dt = next_scheduled_dt.astimezone(UTC)
                logger.debug(
                    f"RECURRENCE DEBUG: Next occurrence calculated as {next_scheduled_dt} UTC"
                )

            if next_scheduled_dt:
                # For system tasks, reuse the original task ID to enable upsert behavior
                # For other tasks, generate a new unique task ID
                if original_task_id.startswith("system_"):
                    next_task_id = original_task_id
                    logger.info(
                        f"RECURRENCE SYSTEM: Calculated next occurrence for system task {original_task_id} at {next_scheduled_dt}. Reusing task ID for upsert."
                    )
                else:
                    # Format: <original_task_id>_recur_<next_iso_timestamp>
                    next_task_id = (
                        f"{original_task_id}_recur_{next_scheduled_dt.isoformat()}"
                    )
                    logger.info(
                        f"RECURRENCE NEW: Calculated next occurrence for {original_task_id} at {next_scheduled_dt}. New task ID: {next_task_id}"
                    )

                # Enqueue the next task instance
                await db_context.tasks.enqueue(
                    task_id=next_task_id,
                    task_type=task_type,
                    payload=payload,
                    scheduled_at=next_scheduled_dt,
                    max_retries_override=task_max_retries,
                    recurrence_rule=recurrence_rule_str,
                    original_task_id=original_task_id,
                    priority=TaskPriority(task["priority"]),
                )
                logger.info(
                    f"RECURRENCE SUCCESS: Successfully enqueued next recurring task instance {next_task_id} for original {original_task_id}."
                )
            else:
                logger.info(
                    f"RECURRENCE END: No further occurrences found for recurring task {original_task_id} based on rule '{recurrence_rule_str}'."
                )

        try:
            await schedule_next()
        except Exception as recur_err:
            logger.exception(
                f"RECURRENCE ERROR: Failed to calculate or enqueue next instance for recurring task {task_id} (Original: {original_task_id}): {recur_err}"
            )
            # Don't mark the original task as failed, just log the recurrence error.

    def _schedule_automation_advance_request_for_task(
        self, task: TaskDict
    ) -> ScheduleAutomationAdvanceRequest | None:
        """Build schedule automation advancement work for a terminal source task."""
        payload = task.get("payload") or {}
        automation_id = payload.get("automation_id")
        automation_type = payload.get("automation_type")
        if not automation_id or automation_type != "schedule":
            return None

        return ScheduleAutomationAdvanceRequest(
            automation_id=str(automation_id),
            source_task_id=task["task_id"],
            execution_time=self.clock.now(),
        )

    def _payload_with_schedule_automation_advance_outbox(
        self,
        task: TaskDict,
        request: ScheduleAutomationAdvanceRequest | None,
    ) -> dict[str, object] | None:
        """Return task payload with durable schedule advancement outbox attached."""
        payload = dict(task.get("payload") or {})
        if request is None:
            return task.get("payload")

        payload[SCHEDULE_AUTOMATION_ADVANCE_OUTBOX_KEY] = {
            "automation_id": request.automation_id,
            "source_task_id": request.source_task_id,
            "execution_time": request.execution_time.isoformat(),
            "schedule_next": request.schedule_next,
        }
        return payload

    def _advance_request_from_outbox_payload(
        self,
        payload: Mapping[str, object] | None,
    ) -> ScheduleAutomationAdvanceRequest | None:
        """Parse a persisted schedule advancement outbox payload."""
        if not payload:
            return None
        outbox = payload.get(SCHEDULE_AUTOMATION_ADVANCE_OUTBOX_KEY)
        if not isinstance(outbox, dict):
            return None
        automation_id = outbox.get("automation_id")
        source_task_id = outbox.get("source_task_id")
        execution_time = outbox.get("execution_time")
        schedule_next = outbox.get("schedule_next", True)
        if (
            not isinstance(automation_id, str)
            or not isinstance(source_task_id, str)
            or not isinstance(execution_time, str)
            or not isinstance(schedule_next, bool)
        ):
            raise ValueError("Invalid persisted schedule automation advance outbox")
        return ScheduleAutomationAdvanceRequest(
            automation_id=automation_id,
            source_task_id=source_task_id,
            execution_time=_parse_payload_datetime(
                execution_time,
                "execution_time",
            ),
            schedule_next=schedule_next,
        )

    async def _enqueue_schedule_automation_advance(
        self,
        db_context: DatabaseExecutor,
        request: ScheduleAutomationAdvanceRequest,
        priority: TaskPriority,
    ) -> None:
        """Persist retryable work to advance a terminal schedule automation task.

        The lane comes from the automation task that finished: advancing it is
        the same piece of work, one step further on.
        """
        await db_context.tasks.enqueue(
            task_id=f"sched_auto_advance_{request.source_task_id}",
            task_type=SCHEDULE_AUTOMATION_ADVANCE_TASK_TYPE,
            payload=ScheduleAutomationAdvancePayload(
                automation_id=request.automation_id,
                source_task_id=request.source_task_id,
                execution_time=request.execution_time.isoformat(),
                schedule_next=request.schedule_next,
            ),
            max_retries_override=5,
            priority=priority,
        )
        logger.info(
            f"Enqueued schedule automation advancement for automation "
            f"{request.automation_id} after terminal task {request.source_task_id}"
        )

    async def _flush_schedule_automation_advance_outbox(
        self,
        db_context: Database,
        source_task_id: str,
    ) -> bool:
        """Drain one durable schedule advancement outbox into an advance task."""
        row = await db_context.fetch_one(
            select(tasks_table).where(tasks_table.c.task_id == source_task_id)
        )
        if row is None:
            logger.warning(
                f"Cannot flush schedule automation advancement for missing source task {source_task_id}"
            )
            return False

        task = cast("TaskDict", dict(row))
        payload = task.get("payload") or {}
        request = self._advance_request_from_outbox_payload(payload)
        if request is None:
            return False

        # Enqueue advance and clear outbox payload atomically
        async def _flush(txn: DatabaseTransaction) -> None:
            """Enqueue the advance and clear the outbox payload as one unit.

            Both operations or neither: if enqueue succeeds but payload-clear
            fails, the advance gets enqueued twice. If the payload-clear
            succeeds but enqueue fails, the outbox entry is lost.
            """
            await self._enqueue_schedule_automation_advance(
                txn, request, TaskPriority(task["priority"])
            )
            updated_payload = dict(payload)
            updated_payload.pop(SCHEDULE_AUTOMATION_ADVANCE_OUTBOX_KEY, None)
            await txn.execute(
                update(tasks_table)
                .where(tasks_table.c.task_id == source_task_id)
                .values(payload=updated_payload)
            )

        await db_context.atomic(_flush)
        return True

    async def _drain_schedule_automation_advance_outbox(
        self,
        db_context: Database,
    ) -> int:
        """Flush persisted schedule advancement outbox entries from terminal source tasks."""
        outbox_exists = (
            func.json_type(
                tasks_table.c.payload,
                f"$.{SCHEDULE_AUTOMATION_ADVANCE_OUTBOX_KEY}",
            ).is_not(None)
            if db_context.dialect_name == "sqlite"
            else tasks_table.c.payload[SCHEDULE_AUTOMATION_ADVANCE_OUTBOX_KEY].is_not(
                None
            )
        )
        rows = await db_context.fetch_all(
            select(tasks_table)
            .where(tasks_table.c.status.in_(["done", "failed"]))
            .where(
                tasks_table.c.task_type.in_(
                    ["llm_callback", "script_execution"],
                )
            )
            .where(outbox_exists)
            .order_by(tasks_table.c.created_at.asc())
            .limit(20)
        )
        flushed_count = 0
        for row in rows:
            task = cast("TaskDict", dict(row))
            payload = task.get("payload") or {}
            if SCHEDULE_AUTOMATION_ADVANCE_OUTBOX_KEY not in payload:
                continue
            if await self._flush_schedule_automation_advance_outbox(
                db_context,
                task["task_id"],
            ):
                flushed_count += 1
        return flushed_count

    async def _handle_schedule_automation_task_terminal(
        self,
        db_context: Database,
        task: TaskDict,
    ) -> None:
        """Persist retryable work to advance a terminal schedule automation task."""
        request = self._schedule_automation_advance_request_for_task(task)
        if request is None:
            return
        await self._enqueue_schedule_automation_advance(
            db_context, request, TaskPriority(task["priority"])
        )

    async def handle_schedule_automation_advance(
        self,
        exec_context: ToolExecutionContext,
        payload: ScheduleAutomationAdvancePayload,
    ) -> None:
        """Advance a schedule automation after one run reaches terminal state."""
        automation_id = payload.get("automation_id")
        if not automation_id:
            raise ValueError(
                "schedule_automation_advance payload missing automation_id"
            )
        execution_time = payload.get("execution_time")
        if not execution_time:
            raise ValueError(
                "schedule_automation_advance payload missing execution_time"
            )
        schedule_next = payload.get("schedule_next", True)
        if not isinstance(schedule_next, bool):
            raise ValueError("schedule_automation_advance schedule_next must be bool")

        await exec_context.db_context.schedule_automations.after_task_execution(
            automation_id=int(automation_id),
            execution_time=_parse_payload_datetime(execution_time, "execution_time"),
            timezone=exec_context.timezone,
            schedule_next=schedule_next,
        )
        logger.info(
            f"Advanced schedule automation {automation_id} "
            f"after terminal task {payload.get('source_task_id', 'unknown')}"
        )

    async def _process_task(
        self,
        db_context: Database,
        task: TaskDict,
        wake_up_event: asyncio.Event,
    ) -> ScheduleAutomationAdvanceRequest | None:
        """Handles the execution, completion marking, and recurrence logic for a dequeued task."""
        logger.info(
            f"PROCESS START: Worker {self.worker_id} processing task {task['task_id']} (type: {task['task_type']})"
        )
        handler = self.task_handlers.get(task["task_type"])

        if not handler:
            # This shouldn't happen if dequeue_task respects task_types properly
            logger.error(
                f"PROCESS ERROR: Worker {self.worker_id} dequeued task {task['task_id']} but no handler found for type {task['task_type']}. Marking failed."
            )
            await db_context.tasks.update_status(
                task_id=task["task_id"],
                status="failed",
                error=f"No handler registered for type {task['task_type']}",
            )
            record_task_processed(
                task_type=task["task_type"],
                priority=TaskPriority(task["priority"]).label,
                outcome="failed",
                duration_seconds=None,
            )
            return None  # Stop processing this task

        # Filled in by the handler execution below and read by both the success
        # and the failure path, so a task's duration is what its handler ran for
        # rather than what the surrounding bookkeeping took.
        handler_seconds = 0.0

        with tracer.start_as_current_span(
            f"task.process.{task['task_type']}",
            attributes={
                "task.type": task["task_type"],
                "task.id": str(task["task_id"]),
            },
        ) as span:

            async def process_task() -> ScheduleAutomationAdvanceRequest | None:
                nonlocal handler_seconds
                # --- Create Execution Context ---
                # Extract interface identifiers from payload
                # Need to define these *before* using them in logging etc.
                # payload_dict is guaranteed to be a dict
                payload_dict = task["payload"] or {}
                raw_interface_type: str | None = payload_dict.get("interface_type")
                raw_conversation_id: str | None = payload_dict.get("conversation_id")

                final_interface_type: str
                final_conversation_id: str

                if task["task_type"] == "llm_callback":
                    callback_target_error: str | None = None
                    if not raw_interface_type or not raw_conversation_id:
                        callback_target_error = "Missing interface_type or conversation_id in payload for llm_callback"
                    elif payload_dict.get("new_conversation"):
                        try:
                            assert_new_conversation_allowed(
                                interface_type=raw_interface_type,
                                owner_user_id=payload_dict.get("created_by_user_id"),
                            )
                        except WakeDestinationError as err:
                            callback_target_error = str(err)
                    if callback_target_error is not None:
                        logger.error(
                            f"PROCESS ERROR: Task {task['task_id']} (llm_callback): {callback_target_error}"
                        )
                        await db_context.tasks.update_status(
                            task_id=task["task_id"],
                            status="failed",
                            error=callback_target_error,
                        )
                        record_task_processed(
                            task_type=task["task_type"],
                            priority=TaskPriority(task["priority"]).label,
                            outcome="failed",
                            duration_seconds=None,
                        )
                        return None  # Stop processing
                    assert raw_interface_type and raw_conversation_id
                    final_interface_type = raw_interface_type
                    final_conversation_id = raw_conversation_id
                    home_owner_user_id = payload_dict.get("home_owner_user_id")
                    if payload_dict.get("new_conversation"):
                        final_conversation_id = _new_conversation_id_for_task(
                            task["task_id"]
                        )
                    elif home_owner_user_id:
                        (
                            final_interface_type,
                            final_conversation_id,
                        ) = await resolve_home_target(
                            db_context,
                            self.processing_service.app_config
                            if self.processing_service
                            else None,
                            interface_type=raw_interface_type,
                            conversation_id=raw_conversation_id,
                            home_owner_user_id=home_owner_user_id,
                            now=self.clock.now(),
                        )
                else:
                    # For other task types, provide defaults if None, to satisfy linter if it expects str
                    final_interface_type = (
                        raw_interface_type
                        if raw_interface_type is not None
                        else "unknown_interface"
                    )
                    final_conversation_id = (
                        raw_conversation_id
                        if raw_conversation_id is not None
                        else "unknown_conversation"
                    )

                # Extract user_name from payload if available, else default
                user_name = payload_dict.get("user_name", "TaskWorkerUser")

                exec_context = ToolExecutionContext(
                    # Pass new identifiers
                    interface_type=final_interface_type,
                    conversation_id=final_conversation_id,
                    user_name=user_name,  # Use user_name from payload or default
                    # Derived from the task rather than random: a task is one
                    # logical turn and its retries are further attempts at that
                    # same turn, so a handler can recognise work a previous
                    # attempt already persisted.
                    turn_id=_turn_id_for_task(task["task_id"]),
                    db_context=db_context,
                    task_priority=TaskPriority(task["priority"]),
                    task_attempt=TaskAttempt(
                        retry_count=task.get("retry_count", 0),
                        max_retries=task.get("max_retries", 3),
                    ),
                    # Infrastructure fields (required - no defaults)
                    processing_service=self.processing_service,
                    # No run binding here: a task is not a turn, so a tool that
                    # calls a model gets the profile's default tier.
                    llm_client=self.processing_service.llm_client
                    if self.processing_service
                    else None,
                    clock=self.clock,
                    plugins=self.processing_service.plugins
                    if self.processing_service
                    else None,
                    event_sources=self.event_sources,
                    attachment_registry=self.processing_service.attachment_registry
                    if self.processing_service
                    else None,
                    # Optional fields (with defaults)
                    chat_interface=(
                        self.chat_interfaces.get(
                            final_interface_type, self.chat_interface
                        )
                        if self.chat_interfaces
                        else self.chat_interface
                    ),
                    chat_interfaces=self.chat_interfaces,
                    timezone=self.timezone,
                    processing_profile_id=(
                        self.processing_service.service_config.id
                        if self.processing_service
                        else None
                    ),
                    update_activity_callback=self._update_last_activity,  # Pass activity callback
                    embedding_generator=self.embedding_generator,
                    indexing_source=self.indexing_source,  # Pass the indexing source
                    calendar_config=(
                        self.processing_service.service_config.calendar_config
                        if self.processing_service
                        else None
                    ),
                    visibility_grants=(
                        set(self.processing_service.service_config.visibility_grants)
                        if self.processing_service
                        and self.processing_service.service_config.visibility_grants
                        else None
                    ),
                    default_note_visibility_labels=(
                        self.processing_service.service_config.default_note_visibility_labels
                        if self.processing_service
                        else None
                    ),
                    required_note_visibility_labels=(
                        self.processing_service.service_config.required_note_visibility_labels
                        if self.processing_service
                        else None
                    ),
                    required_note_read_labels=(
                        self.processing_service.service_config.required_note_read_labels
                        if self.processing_service
                        else None
                    ),
                    memory_read=(
                        self.processing_service.service_config.memory_read
                        if self.processing_service
                        else False
                    ),
                    allowed_note_visibility_labels=(
                        self.processing_service.service_config.allowed_note_visibility_labels
                        if self.processing_service
                        else None
                    ),
                    allow_wake_llm=(
                        self.processing_service.service_config.allow_wake_llm
                        if self.processing_service
                        else True
                    ),
                    confirmation_result_waiters=self.confirmation_result_waiters,
                    confirmation_ui_managers=getattr(
                        self,
                        "confirmation_ui_managers",
                        None,
                    ),
                    taint_tracker=InMemoryTurnTaintTracker(),
                    credential_resolvers=(
                        self.processing_service.credential_resolvers
                        if self.processing_service
                        else None
                    ),
                    api_backend=(
                        self.processing_service.api_backend
                        if self.processing_service
                        else None
                    ),
                )
                # --- Execute Handler with Context ---
                logger.debug(
                    f"HANDLER START: Worker {self.worker_id} executing handler for task {task['task_id']} with context."
                )
                # Pass the context and the original payload with timeout. The
                # timeout may be overridden per task type (e.g. delegated runs that
                # park on a human confirmation get a longer budget).
                effective_timeout = self._timeout_for_task_type(task["task_type"])
                handler_started = time.monotonic()
                try:
                    with running_as(
                        self.task_workloads.get(task["task_type"], Workload.INTERACTIVE)
                    ):
                        completion_note = await asyncio.wait_for(
                            handler(exec_context, task["payload"]),
                            timeout=effective_timeout,
                        )
                    logger.debug(
                        f"HANDLER SUCCESS: Worker {self.worker_id} completed handler for task {task['task_id']}"
                    )
                except TimeoutError:
                    logger.error(
                        f"HANDLER TIMEOUT: Task {task['task_id']} (type: {task['task_type']}) timed out after {effective_timeout} seconds"
                    )
                    # Re-raise to trigger retry logic in _handle_task_failure
                    raise
                finally:
                    handler_seconds = time.monotonic() - handler_started

                # Task details for logging
                task_id = task["task_id"]
                original_task_id = task.get(
                    "original_task_id", task_id
                )  # Use task_id if original is missing (first run)
                advance_request = self._schedule_automation_advance_request_for_task(
                    task
                )

                # Mark task as done and handle recurrence atomically
                async def _complete(txn: DatabaseTransaction) -> int | None:
                    """Mark task done and schedule next instance as one unit.

                    If either operation fails partway, both are rolled back. A
                    recurring automation committed as done without a successor
                    never fires again.

                    Returns the document this task left ready, if any. Decided
                    here rather than in the handler because only once its own
                    row is done can the last task of a document see that none
                    remain.
                    """
                    await txn.tasks.update_status(
                        task_id=task_id,
                        status="done",
                        error=completion_note,
                        replace_error=True,
                        payload=self._payload_with_schedule_automation_advance_outbox(
                            task,
                            advance_request,
                        ),
                    )
                    await self._handle_recurrence(txn, task)
                    return await document_ready_after_task_done(
                        txn, task["task_type"], task["payload"]
                    )

                ready_document_id = await db_context.atomic(_complete)
                if ready_document_id is not None and self.indexing_source:
                    # The task is committed done; a failure to announce it must
                    # not send it back through the retry path.
                    try:
                        await emit_document_ready_event(
                            db_context, self.indexing_source, ready_document_id
                        )
                    except Exception:
                        logger.exception(
                            f"Failed to emit DOCUMENT_READY for document {ready_document_id}"
                        )
                record_task_processed(
                    task_type=task["task_type"],
                    priority=TaskPriority(task["priority"]).label,
                    outcome="completed",
                    duration_seconds=handler_seconds,
                )
                span.set_attribute("task.status", "success")
                logger.info(
                    f"PROCESS SUCCESS: Worker {self.worker_id} completed task {task_id} (Original: {original_task_id})"
                )
                return advance_request

            try:
                return await process_task()
            except Exception as handler_exc:
                span.set_status(StatusCode.ERROR, str(handler_exc))
                span.record_exception(handler_exc)
                span.set_attribute("task.status", "error")
                return await self._handle_task_failure(
                    db_context, task, handler_exc, handler_seconds
                )

    async def _handle_task_failure(
        self,
        db_context: Database,
        task: TaskDict,
        handler_exc: Exception,
        handler_seconds: float,
    ) -> ScheduleAutomationAdvanceRequest | None:
        """Handles logging, retries, and marking tasks as failed."""
        current_retry = task.get("retry_count", 0)
        max_retries = task.get("max_retries", 3)  # Use DB default if missing somehow
        # Define interface/conversation ID for logging if available in payload
        payload_dict = task["payload"] or {}
        interface_info = (  # Create helper string for logging
            f" ({payload_dict.get('interface_type', 'unknown_if')}:"
            f"{payload_dict.get('conversation_id', 'unknown_cid')})"
            if payload_dict.get("interface_type")
            else ""
        )
        error_str = "\n".join(traceback.format_exception(handler_exc))
        logger.error(
            f"Worker {self.worker_id} failed task {task['task_id']}{interface_info} (Retry {current_retry}/{max_retries}) due to handler error: {error_str}",
            exc_info=handler_exc,
        )

        can_retry = current_retry < max_retries and not isinstance(
            handler_exc, NonRetryableTaskError
        )

        if can_retry:
            # Calculate exponential backoff with jitter
            backoff_delay = (5 * (2**current_retry)) + random.uniform(0, 2)
            next_attempt_time = self.clock.now() + timedelta(seconds=backoff_delay)
            logger.info(
                f"Scheduling retry {current_retry + 1} for task {task['task_id']} at {next_attempt_time} (delay: {backoff_delay:.2f}s)"
            )
            try:
                await db_context.tasks.reschedule_for_retry(
                    task_id=task["task_id"],
                    next_scheduled_at=next_attempt_time,
                    new_retry_count=current_retry + 1,
                    error=error_str,
                )
            except Exception as reschedule_err:
                # If rescheduling fails, log critical error and mark as failed
                logger.critical(
                    f"CRITICAL: Failed to reschedule task {task['task_id']} for retry after handler error. Marking as failed. Error: {reschedule_err}",
                    exc_info=True,
                )
                advance_request = self._schedule_automation_advance_request_for_task(
                    task
                )
                await db_context.tasks.update_status(
                    task_id=task["task_id"],
                    status="failed",
                    error=f"Handler Error: {error_str}. Reschedule Failed: {reschedule_err}",
                    payload=self._payload_with_schedule_automation_advance_outbox(
                        task,
                        advance_request,
                    ),
                )
                record_task_processed(
                    task_type=task["task_type"],
                    priority=TaskPriority(task["priority"]).label,
                    outcome="failed",
                    duration_seconds=handler_seconds,
                )
                return advance_request
            record_task_processed(
                task_type=task["task_type"],
                priority=TaskPriority(task["priority"]).label,
                outcome="retried",
                duration_seconds=handler_seconds,
            )
            return None
        else:
            if isinstance(handler_exc, NonRetryableTaskError):
                logger.warning(
                    f"Task {task['task_id']} failed with a non-retryable error. Marking as failed."
                )
            else:
                # Handle case where the turn completed but the final assistant message had no content
                logger.warning(
                    f"Task {task['task_id']} reached max retries ({max_retries}). Marking as failed."
                )
            advance_request = self._schedule_automation_advance_request_for_task(task)

            # Mark task as failed and handle recurrence atomically
            async def _fail(txn: DatabaseTransaction) -> None:
                """Mark task failed and schedule next instance as one unit.

                Same atomicity requirement as the success path: a recurring
                automation marked failed without a successor never fires again.
                """
                await txn.tasks.update_status(
                    task_id=task["task_id"],
                    status="failed",
                    error=error_str,
                    payload=self._payload_with_schedule_automation_advance_outbox(
                        task,
                        advance_request,
                    ),
                )
                # Handle recurrence even if task failed (after max retries)
                await self._handle_recurrence(txn, task)

            await db_context.atomic(_fail)
            record_task_processed(
                task_type=task["task_type"],
                priority=TaskPriority(task["priority"]).label,
                outcome="failed",
                duration_seconds=handler_seconds,
            )
            # Notify user about script execution failures
            if task["task_type"] == "script_execution":
                await self._enqueue_script_error_notification(
                    db_context, task, error_str
                )
            # Push-notify the conversation owner that a background task failed.
            await self._notify_task_failure(db_context, task)
            return advance_request

    async def _notify_task_failure(
        self,
        db_context: Database,
        task: TaskDict,
    ) -> None:
        """Push-notify the conversation owner that a task failed after its retries."""
        if self.notification_dispatcher is None:
            return
        payload = task.get("payload") or {}
        conversation_id = payload.get("conversation_id")
        try:
            await notify_conversation(
                self.notification_dispatcher,
                db_context,
                interface_type=payload.get("interface_type"),
                conversation_id=conversation_id,
                title="Task failed",
                body=f"A background task ({task['task_type']}) failed.",
                metadata=NotificationMetadata(
                    category=MESSAGE_CATEGORY,
                    conversation_id=conversation_id,
                ),
            )
        except Exception:
            logger.warning("Failed to send task failure notification", exc_info=True)

    async def _enqueue_script_error_notification(
        self,
        db_context: Database,
        task: TaskDict,
        error_str: str,
    ) -> None:
        """Enqueue an llm_callback task to notify the user about a script failure.

        Only called after a script_execution task exhausts its retries.
        The notification task uses max_retries=1 and its own failure will NOT
        trigger another notification (loop prevention: only script_execution
        failures trigger this).
        """
        payload_dict = task.get("payload") or {}
        config = payload_dict.get("config") or {}

        if config.get("notify_on_failure") is False:
            logger.info(
                f"Skipping error notification for task {task['task_id']} "
                "(notify_on_failure=False)"
            )
            return

        # The notification wakes an LLM with the failed script, error and
        # (untrusted) event data in its prompt, so it must run under the same
        # profile the script was confined to — never the worker's default
        # trusted profile. A profile that is not permitted to wake the LLM at
        # all (allow_wake_llm=False) gets no LLM notification either; the
        # fixed-template push notification in _notify_task_failure still fires.
        script_profile_id = payload_dict.get("processing_profile_id")
        notify_service: ProcessingService | None = self.processing_service
        if (
            script_profile_id
            and self.processing_service
            and script_profile_id != self.processing_service.service_config.id
        ):
            registry = self.processing_service.processing_services_registry
            candidate = registry.get(script_profile_id) if registry else None
            if not isinstance(candidate, ProcessingService):
                logger.warning(
                    "Skipping LLM error notification for task %s: stamped profile "
                    "'%s' cannot be resolved; refusing to notify under the default "
                    "trusted profile.",
                    task["task_id"],
                    script_profile_id,
                )
                return
            notify_service = cast("ProcessingService", candidate)
        if notify_service and not notify_service.service_config.allow_wake_llm:
            logger.info(
                "Skipping LLM error notification for task %s: profile '%s' is not "
                "permitted to wake the LLM (allow_wake_llm=False).",
                task["task_id"],
                script_profile_id or notify_service.service_config.id,
            )
            return

        conversation_id = payload_dict.get("conversation_id", "")
        interface_type = payload_dict.get("interface_type", "telegram")

        # Build informative error context for the LLM
        script_code = payload_dict.get("script_code") or ""
        script_name = payload_dict.get("script_name") or ""
        if not script_code and script_name:
            script_code = f"(stored script: {script_name})"
        script_lines = script_code.strip().splitlines()
        if len(script_lines) > 100:
            script_code = "\n".join(script_lines[:100]) + "\n... (truncated)"

        event_data = payload_dict.get("event_data")
        event_data_str = str(event_data) if event_data else ""
        if len(event_data_str) > 2000:
            event_data_str = event_data_str[:2000] + "... (truncated)"

        automation_id = payload_dict.get("automation_id", "unknown")
        task_name = payload_dict.get("task_name", task["task_id"])
        listener_id = payload_dict.get("listener_id", "")
        retry_count = task.get("retry_count", 0)

        source_label = (
            f"event listener {listener_id}"
            if listener_id
            else f"automation {automation_id}"
        )

        error_lines = error_str.strip().splitlines()
        if len(error_lines) > 50:
            error_str = "\n".join(error_lines[-50:])

        callback_context = (
            f"An automation script has failed after exhausting all retries.\n\n"
            f"**Task:** {task_name}\n"
            f"**Source:** {source_label}\n"
            f"**Retries exhausted:** {retry_count}\n\n"
            f"**Error:**\n```\n{error_str}\n```\n\n"
            f"**Script code:**\n```python\n{script_code}\n```\n\n"
        )
        if event_data_str and event_data_str != "{}":
            callback_context += (
                f"**Triggering event data:**\n```\n{event_data_str}\n```\n\n"
            )
        callback_context += (
            "Please summarize this error for the user and suggest possible fixes. "
            "Do NOT re-run the script."
        )

        notification_task_id = f"script_error_notify_{uuid.uuid4().hex[:8]}"

        # Deliberately left ownerless: this is a read-only "summarize the failure"
        # turn whose prompt embeds the failed script, error, and (untrusted) event
        # data. An owner would make it a deferred-confirmation-capable turn, letting
        # that content drive durable approvals for confirm-gated tools. Ownerless,
        # any confirm-gated call instead reports it cannot be approved.
        notification_payload = LlmCallbackPayload(
            conversation_id=conversation_id,
            interface_type=interface_type,
            callback_context=callback_context,
            scheduling_timestamp=datetime.now(UTC).isoformat(),
            tool_call_review_trigger_type="script_failure",
            tool_call_review_trigger_definition=script_code or None,
            tool_call_review_trigger_payload_present=True,
        )
        # Run the notification turn under the script's own profile so its tool
        # policy and visibility confinement carry over to the woken turn.
        if script_profile_id:
            notification_payload["processing_profile_id"] = script_profile_id
        # The notice lands where the script's own wakes do. Naming the Home's
        # owner here does not make the turn theirs: created_by_user_id stays
        # unset, as above.
        notice_home_owner = home_owner_for(
            payload_dict.get("config") or {}, payload_dict.get("created_by_user_id")
        )
        if notice_home_owner is not None:
            notification_payload["home_owner_user_id"] = notice_home_owner

        try:
            await db_context.tasks.enqueue(
                task_id=notification_task_id,
                task_type="llm_callback",
                payload=notification_payload,
                max_retries_override=1,
                # Named rather than inherited: whatever lane the script ran in,
                # telling the user its automation broke is work someone waits on.
                priority=TaskPriority.INTERACTIVE,
            )
            logger.info(
                f"Enqueued error notification {notification_task_id} "
                f"for failed script task {task['task_id']}"
            )
        except Exception:
            logger.exception(
                f"Failed to enqueue error notification for task {task['task_id']}"
            )

    async def _wait_for_next_poll(self, wake_up_event: asyncio.Event) -> None:
        """Waits for the polling interval or a wake-up event.

        The event is cleared at the top of each loop iteration (before the
        dequeue attempt), NOT here. That ordering avoids a lost-wakeup race: a
        notification that arrives *during* a dequeue that returned nothing (e.g.
        a sibling that just claimed a task and woke us to drain the rest of the
        queue) leaves the event set, so this wait returns immediately instead of
        blocking for the full poll interval.
        """
        try:
            logger.debug(
                f"Worker {self.worker_id}: No tasks found, waiting for event or timeout ({TASK_POLLING_INTERVAL}s)..."
            )

            await asyncio.wait_for(wake_up_event.wait(), timeout=TASK_POLLING_INTERVAL)
            # If wait_for completes without timeout, the event was set
            logger.debug(f"Worker {self.worker_id}: Woken up by event.")
        except TimeoutError:
            # Event didn't fire, timeout reached, proceed to next polling cycle
            logger.debug(
                f"Worker {self.worker_id}: Wait timed out, continuing poll cycle."
            )
            # Continue the loop normally after timeout

    async def run(self, wake_up_event: asyncio.Event | None = None) -> None:
        """Continuously polls for and processes tasks.

        Args:
            wake_up_event: Optional override event (used by tests). If not
                provided, each worker creates its OWN per-instance wake event so
                that one worker clearing its event after a wake does not swallow
                the notification for sibling workers in the pool. The event is
                registered with the storage layer so an enqueued task fans out to
                every worker's event; it is unregistered when the loop exits.
        """
        # Each worker waits on its OWN event. Tests may pass an explicit event;
        # registering it too means enqueue notifications still reach it.
        if wake_up_event is None:
            wake_up_event = asyncio.Event()
        register_worker_wake_event(wake_up_event)
        try:
            await self._run_loop(wake_up_event)
        finally:
            unregister_worker_wake_event(wake_up_event)

    async def _run_loop(self, wake_up_event: asyncio.Event) -> None:
        """The task-processing loop body, run with a registered wake event."""
        logger.info(f"Task worker {self.worker_id} run loop started.")
        # Get task types dequeued by *this specific instance*
        if not self.task_handlers:
            logger.warning(
                f"Task worker {self.worker_id} has no task types to dequeue. Exiting loop."
            )
            return

        while not self.shutdown_event.is_set():  # Use self.shutdown_event

            async def run_iteration() -> None:
                task = None  # Initialize task variable for the outer scope
                # Clear the wake event BEFORE attempting a dequeue. Any
                # notification that arrives after this point (including while the
                # dequeue runs) survives to the next _wait_for_next_poll, so a
                # sibling waking us to drain remaining queued work is never lost.
                wake_up_event.clear()
                # Database context per iteration (starts a transaction)
                if not self.engine:
                    raise RuntimeError("Database engine not initialized")
                engine = self.engine
                # Split task processing into separate transactions for better isolation
                outbox_context = Database(
                    engine=engine,
                )
                drained_count = await self._drain_schedule_automation_advance_outbox(
                    outbox_context
                )
                if drained_count > 0:
                    self._update_last_activity()
                    return

                # Transaction 1: Dequeue task (commits immediately)
                task = None
                dequeue_context = Database(
                    engine=engine,
                )
                logger.debug(
                    "Polling for tasks on DB context: %s",
                    dequeue_context.engine.url,
                )
                try:  # Inner try for dequeue
                    task = await dequeue_context.tasks.dequeue(
                        worker_id=self.worker_id,
                        task_types=self.dequeued_task_types(),
                        current_time=self.clock.now(),  # Pass current time from worker's clock
                        min_priority=self.min_priority,
                    )
                except Exception as e:
                    logger.exception(
                        f"Error during task dequeue for worker {self.worker_id}: {e}"
                    )
                    # Continue to next iteration without processing

                # Process task in separate transaction if one was dequeued
                if task:
                    logger.debug("Dequeued task: %s", task["task_id"])
                    # Claiming a task does not drain the queue: this worker only
                    # claims one task per dequeue, and a sibling that lost a claim
                    # race may be parked. Wake siblings so they re-poll for any
                    # remaining work instead of waiting out the poll interval.
                    notify_other_workers(wake_up_event)
                    self._update_last_activity()  # Update activity when starting task processing

                    async def process_dequeued_task() -> None:
                        # Transaction 2: Process task and update status (commits immediately)
                        process_context = Database(
                            engine=engine,
                        )
                        self.current_task_id = task["task_id"]
                        self.current_task_deadline = self.clock.now() + timedelta(
                            seconds=self._timeout_for_task_type(task["task_type"])
                        )
                        renewer = asyncio.create_task(
                            self._renew_claim_while_running(task["task_id"])
                        )
                        try:
                            advance_request = await self._process_task(
                                process_context, task, wake_up_event
                            )
                        finally:
                            renewer.cancel()
                            with contextlib.suppress(asyncio.CancelledError):
                                await renewer
                            self.current_task_id = None
                            self.current_task_deadline = None
                        if advance_request is not None:
                            advance_context = Database(
                                engine=engine,
                            )
                            await self._flush_schedule_automation_advance_outbox(
                                advance_context, advance_request.source_task_id
                            )
                        self._update_last_activity()  # Update after successful task processing

                    if task["task_type"] in BACKGROUND_TURN_TASK_TYPES:
                        self._launch_turn_task(task, wake_up_event)
                        return
                    try:  # Inner try for task processing
                        await process_dequeued_task()
                    except Exception as e:
                        logger.exception(
                            f"Error during task processing for worker {self.worker_id}: {e}"
                        )
                        # Task processing failed, continue to next iteration
                        await asyncio.sleep(TASK_POLLING_INTERVAL)
                else:
                    # No task found, wait for next poll
                    logger.debug("No tasks found, waiting for next poll")
                    await self._wait_for_next_poll(wake_up_event)
                    self._update_last_activity()  # Update after polling cycle

            try:
                await run_iteration()
            # --- Exception handling for the outer try block (whole loop iteration) ---
            except asyncio.CancelledError:
                logger.info(
                    f"Task worker {self.worker_id} received cancellation signal."
                )
                # If a task was being processed when cancelled, it might remain locked.
                # Rely on lock expiry/manual intervention for now.
                # For simplicity, we just exit.
                break  # Exit the loop cleanly on cancellation
            except Exception as e:
                logger.exception(
                    f"Task worker {self.worker_id} encountered an unexpected error outside DB context: {e}"
                )
                # If an error occurs outside the db_context (e.g., getting context itself), wait before retrying
                await asyncio.sleep(
                    TASK_POLLING_INTERVAL * 2
                )  # Longer sleep after error

        logger.info(f"Task worker {self.worker_id} stopped.")


async def handle_system_event_cleanup(
    exec_context: ToolExecutionContext,
    payload: SystemEventCleanupPayload,
) -> None:
    """
    Task handler for cleaning up old events from the database.
    """
    # cleanup_old_events is now accessed via db_context.events.cleanup_old_events

    # Get retention hours from payload or use default
    retention_hours = payload.get("retention_hours", 48)

    logger.info(f"Starting system event cleanup (retention: {retention_hours} hours)")

    try:
        deleted_count = await exec_context.db_context.events.cleanup_old_events(
            retention_hours
        )

        logger.info(
            f"System event cleanup completed. Deleted {deleted_count} events older than {retention_hours} hours."
        )
    except Exception as e:
        logger.exception(f"Error during system event cleanup: {e}")
        raise


VOICE_SESSION_INSTRUCTION_RETENTION_DAYS = 7
VOICE_SESSION_RECORD_RETENTION_DAYS = 90


async def handle_voice_session_cleanup(
    exec_context: ToolExecutionContext,
    payload: VoiceSessionCleanupPayload,
) -> None:
    """Clear old voice call instructions, then delete old voice call records."""
    now = datetime.now(UTC)
    instruction_days = payload.get(
        "instruction_retention_days", VOICE_SESSION_INSTRUCTION_RETENTION_DAYS
    )
    record_days = payload.get(
        "record_retention_days", VOICE_SESSION_RECORD_RETENTION_DAYS
    )
    cleared, deleted = await exec_context.db_context.voice_sessions.expire_old(
        instruction_cutoff=now - timedelta(days=instruction_days),
        record_cutoff=now - timedelta(days=record_days),
    )
    logger.info(
        "Voice session cleanup: cleared %d instructions older than %d days, "
        "deleted %d records older than %d days.",
        cleared,
        instruction_days,
        deleted,
        record_days,
    )


async def handle_system_error_log_cleanup(
    exec_context: ToolExecutionContext,
    payload: SystemErrorLogCleanupPayload,
) -> None:
    """
    Task handler for cleaning up old error logs from the database.
    """
    # cleanup_old_error_logs is now accessed via db_context.error_logs.cleanup_old

    # Get retention days from payload or use default
    retention_days = payload.get("retention_days", 30)

    logger.info(f"Starting system error log cleanup (retention: {retention_days} days)")

    try:
        deleted_count = await exec_context.db_context.error_logs.delete_old(
            datetime.now(UTC) - timedelta(days=retention_days)
        )

        logger.info(
            f"System error log cleanup completed. Deleted {deleted_count} error logs older than {retention_days} days."
        )
    except Exception as e:
        logger.exception(f"Error during system error log cleanup: {e}")
        raise


async def handle_completed_automation_cleanup(
    exec_context: ToolExecutionContext,
    payload: CompletedAutomationCleanupPayload,
) -> None:
    """Task handler for cleaning up completed one-time automations.

    Deletes one-time event listeners that have been disabled (after firing)
    and are older than the retention period.

    Payload can include:
        retention_hours: Override the default 24-hour retention period
    """
    retention_hours = int(payload.get("retention_hours", 24))

    logger.info(
        f"Starting completed automation cleanup (retention: {retention_hours} hours)"
    )

    try:
        deleted_count = (
            await exec_context.db_context.events.cleanup_completed_one_time_listeners(
                retention_hours
            )
        )

        logger.info(
            f"Completed automation cleanup finished. "
            f"Deleted {deleted_count} completed one-time listeners "
            f"older than {retention_hours} hours."
        )
    except Exception as e:
        logger.exception(f"Error during completed automation cleanup: {e}")
        raise


async def _cleanup_spent_one_shot_schedules(
    db_context: Database,
    *,
    now: datetime,
    grace_hours: int,
    timezone: ZoneInfo,
) -> int:
    """Delete schedule automations whose rule has no occurrence left."""
    spent = await db_context.schedule_automations.list_spent_one_shot_automations(
        now,
        grace_hours=grace_hours,
        timezone=timezone,
    )

    deleted = 0
    for automation in spent:
        if await db_context.schedule_automations.delete(
            automation["id"], automation["conversation_id"]
        ):
            deleted += 1
    return deleted


async def handle_confirmation_expiry(
    exec_context: ToolExecutionContext,
    payload: ConfirmationExpiryPayload,
) -> None:
    """Task handler marking pending confirmation requests past their deadline.

    Each interface expires its own prompt when its wait times out, but a prompt
    whose waiter never got there -- the process restarted, the turn was
    abandoned -- stays ``pending`` forever without this sweep. Resolution
    already refuses a request past ``expires_at``, so this corrects the
    recorded state rather than what a person can still approve.
    """
    _ = payload
    clock = exec_context.clock or SystemClock()
    expired = await exec_context.db_context.confirmation_requests.mark_expired(
        now=clock.now()
    )
    logger.info(f"Confirmation expiry sweep marked {expired} request(s) expired.")


async def handle_stale_automation_cleanup(
    exec_context: ToolExecutionContext,
    payload: StaleAutomationCleanupPayload,
) -> None:
    """Task handler for reaping one-shot automations that can never fire.

    The completed automation cleanup collects one-time listeners that fired.
    This one collects schedule automations still armed for a rule that has no
    occurrence left. Worker completion listeners whose worker can no longer
    report are the AI worker plugin's to collect.

    Payload can include:
        spent_schedule_grace_hours: How long past its last scheduled time a
            schedule automation must be before it is considered spent
            (default: 24)
    """
    spent_schedule_grace_hours = int(payload.get("spent_schedule_grace_hours", 24))
    now = datetime.now(UTC)

    logger.info(
        f"Starting stale automation cleanup "
        f"(spent schedule grace: {spent_schedule_grace_hours}h)"
    )

    try:
        schedules_deleted = await _cleanup_spent_one_shot_schedules(
            exec_context.db_context,
            now=now,
            grace_hours=spent_schedule_grace_hours,
            timezone=exec_context.timezone,
        )
    except Exception as e:
        logger.exception(f"Error during stale automation cleanup: {e}")
        raise

    logger.info(
        f"Stale automation cleanup finished. "
        f"Deleted {schedules_deleted} spent schedule automations."
    )


async def handle_attachment_cleanup(
    exec_context: ToolExecutionContext,
    payload: AttachmentCleanupPayload,
) -> None:
    """Task handler for collecting attachments nothing references.

    An upload commits its row and file before the message that would reference
    it exists, so a send that never persists a message leaves both behind. This
    reaps those rows with their files, then sweeps files that have no row at
    all.

    Payload can include:
        grace_hours: Override the default 24-hour grace period
        limit: Override the default per-pass row limit
    """
    registry = exec_context.attachment_registry
    if registry is None:
        # Returning here would record a successful pass that collected nothing,
        # every day, while files accumulate. The missing registry is a broken
        # worker configuration, so fail and let the task retry surface it.
        raise RuntimeError(
            "Attachment cleanup requires an attachment registry on the "
            "execution context, but none was configured"
        )

    grace_period = timedelta(hours=int(payload.get("grace_hours", 24)))
    limit = int(payload.get("limit", 500))

    logger.info(f"Starting attachment cleanup (grace period: {grace_period})")

    reaped = await registry.reap_unreferenced_attachments(
        exec_context.db_context, grace_period=grace_period, limit=limit
    )
    files_deleted = await registry.cleanup_orphaned_attachments(
        exec_context.db_context, min_age=grace_period
    )

    logger.info(
        f"Attachment cleanup completed. Reaped {reaped} unreferenced "
        f"attachments and deleted {files_deleted} files without a row."
    )


async def _process_script_wake_llm(
    exec_context: ToolExecutionContext,
    wake_contexts: list[WakeRequest],
    # ast-grep-ignore: no-dict-any - Event data from external sources (Home Assistant, webhooks) with arbitrary structure
    event_data: dict[str, Any],
    listener_id: str | None,
    home_owner_user_id: str | None,
    *,
    payload_trusted: bool = False,
) -> None:
    """Process wake_llm calls accumulated during script execution.

    Calls are batched into one wake per destination: those that asked for a new
    conversation share one per thread they name (one fresh conversation for
    those naming none), the rest wake the script's own
    destination -- its owner's Home when its action config names Home, else
    the conversation it was created in.

    A script fired by an event listener wakes under ``event_handler``, as the
    listener's own wake_llm action would: the wake carries the untrusted event
    to a turn that reads it. A listener on a ``trusted_events`` source/server
    (with a recorded creating profile) or a scheduled script wakes under its
    own profile.

    Args:
        exec_context: The execution context with DB access
        wake_contexts: List of wake context dictionaries from script
        event_data: The original event data that triggered the script
        listener_id: ID of the event listener that ran the script
        home_owner_user_id: Whose Home the script's own wakes land in, if any
        payload_trusted: Whether the triggering event came from a trusted event
            source or MCP server.
    """

    # A script running under a confined profile (allow_wake_llm disabled) must
    # not be able to wake at all, whichever profile the wake would run under.
    # Refuse here, mirroring the create_automation/execute_action guard.
    assert_wake_llm_allowed(ActionType.WAKE_LLM, exec_context.allow_wake_llm)
    wake_profile_id = (
        EVENT_HANDLER_PROFILE_ID
        if listener_id
        and not (payload_trusted and exec_context.processing_profile_id is not None)
        else exec_context.processing_profile_id
    )

    to_source = [ctx for ctx in wake_contexts if not ctx.get("new_conversation")]
    to_new = [ctx for ctx in wake_contexts if ctx.get("new_conversation")]
    if to_new:
        # The worker re-checks this when the wake fires, but failing here puts
        # the error on the script run that asked for it. The script's own
        # effects have already happened by now, and no retry can change the
        # destination, so retrying would only repeat them.
        try:
            assert_new_conversation_allowed(
                interface_type=exec_context.interface_type,
                owner_user_id=exec_context.user_id,
            )
        except WakeDestinationError as err:
            raise NonRetryableTaskError(str(err)) from err
    if to_source:
        await _enqueue_script_wake(
            exec_context,
            to_source,
            event_data,
            listener_id,
            wake_profile_id=wake_profile_id,
            new_conversation=False,
            home_owner_user_id=home_owner_user_id,
        )
    # New-conversation wakes that name different threads go to different
    # threads, so each distinct target is its own wake.
    by_thread: dict[str, list[WakeRequest]] = {}
    for ctx in to_new:
        target_key = json.dumps(ctx.get("thread") or {}, sort_keys=True)
        by_thread.setdefault(target_key, []).append(ctx)
    for batch in by_thread.values():
        await _enqueue_script_wake(
            exec_context,
            batch,
            event_data,
            listener_id,
            wake_profile_id=wake_profile_id,
            new_conversation=True,
            home_owner_user_id=None,
        )


async def _enqueue_script_wake(
    exec_context: ToolExecutionContext,
    wake_contexts: list[WakeRequest],
    # ast-grep-ignore: no-dict-any - Event data from external sources (Home Assistant, webhooks) with arbitrary structure
    event_data: dict[str, Any],
    listener_id: str | None,
    *,
    wake_profile_id: str | None,
    new_conversation: bool,
    home_owner_user_id: str | None,
) -> None:
    """Enqueue one llm_callback carrying a batch of a script's wake_llm calls."""
    listener_id = listener_id or "scheduled"

    # Extract attachment IDs from all wake contexts
    all_attachment_ids: list[str] = []
    for ctx in wake_contexts:
        context_dict = ctx.get("context", {})
        attachments = context_dict.get("attachments", [])
        if isinstance(attachments, list):
            all_attachment_ids.extend(attachments)

    # Fetch attachment metadata if any attachments are referenced
    trigger_attachments: list[MessageAttachmentMetadata] | None = None
    if all_attachment_ids:
        # Get attachment registry from execution context
        attachment_registry = getattr(exec_context, "attachment_registry", None)
        if not attachment_registry:
            # Try to get from app state or create if needed
            # For now, skip attachment processing if registry not available
            logger.warning(
                "AttachmentRegistry not available for script wake_llm with attachments"
            )
        else:
            trigger_attachments = []

            for attachment_id in all_attachment_ids:

                async def add_attachment(current_attachment_id: str) -> None:
                    # Get attachment metadata
                    attachment_metadata = await attachment_registry.get_attachment(
                        db_context=exec_context.db_context,
                        attachment_id=current_attachment_id,
                        acting_user_id=exec_context.user_id,
                    )

                    if attachment_metadata:
                        # Determine attachment type from MIME type
                        attachment_type = "document"  # Default fallback
                        mime_type = attachment_metadata.mime_type
                        if mime_type.startswith("image/"):
                            attachment_type = "image"
                        elif mime_type.startswith("audio/"):
                            attachment_type = "audio"
                        elif mime_type.startswith("video/"):
                            attachment_type = "video"
                        elif mime_type.startswith("text/"):
                            attachment_type = "text"
                        elif mime_type in {
                            "application/pdf",
                            "application/msword",
                            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                        }:
                            attachment_type = "document"

                        # Add to trigger_attachments list in expected format
                        trigger_attachments.append(
                            MessageAttachmentMetadata(
                                type=attachment_type,
                                attachment_id=attachment_metadata.attachment_id,
                                url=attachment_metadata.content_url,
                                content_url=attachment_metadata.content_url,
                                mime_type=attachment_metadata.mime_type,
                                description=attachment_metadata.description,
                                filename=attachment_metadata.metadata.get(
                                    "original_filename", "attachment"
                                ),
                                size=attachment_metadata.size,
                            )
                        )
                        logger.debug(
                            f"Added attachment {current_attachment_id} to wake_llm context"
                        )
                    else:
                        logger.warning(
                            f"Attachment {current_attachment_id} not found for script wake_llm"
                        )

                try:
                    await add_attachment(attachment_id)
                except Exception as e:
                    logger.error(
                        f"Error fetching attachment {attachment_id} for script wake_llm: {e}"
                    )
                    # Continue with other attachments

    # Combine all wake contexts into a single message
    combined_context = {
        "source": "script_wake_llm",
        "listener_id": listener_id,
        "accumulated_contexts": wake_contexts,
    }

    # Add event data if any context requested it
    include_event = any(ctx.get("include_event", True) for ctx in wake_contexts)
    if include_event:
        combined_context["event_data"] = event_data

    # Format the wake message (excluding attachments from text since they'll be handled separately)
    wake_message = "Script wake_llm call:\n\n"

    if len(wake_contexts) == 1:
        # Single context - show it directly (filter out attachments from display)
        ctx = wake_contexts[0]
        context_for_display = {
            k: v for k, v in ctx.get("context", {}).items() if k != "attachments"
        }
        if all_attachment_ids:
            context_for_display["attachment_ids"] = all_attachment_ids
        wake_message += json.dumps(context_for_display, indent=2)
    else:
        # Multiple contexts - show them as a list
        wake_message += f"Multiple wake requests ({len(wake_contexts)}):\n"
        for i, ctx in enumerate(wake_contexts, 1):
            context_for_display = {
                k: v for k, v in ctx.get("context", {}).items() if k != "attachments"
            }
            ctx_attachments = ctx.get("context", {}).get("attachments", [])
            if ctx_attachments:
                context_for_display["attachment_ids"] = ctx_attachments
            wake_message += f"\n{i}. {json.dumps(context_for_display, indent=2)}"

    if include_event:
        wake_message += f"\n\nTriggering event:\n{json.dumps(event_data, indent=2)}"

    # Generate unique task ID for the callback
    callback_task_id = f"script_wake_llm_{listener_id}_{uuid.uuid4().hex[:8]}"

    # Get current timestamp for scheduling
    scheduling_timestamp = datetime.now(UTC).isoformat()

    # Enqueue LLM callback task with attachment support
    payload: LlmCallbackPayload = {
        "interface_type": exec_context.interface_type,
        "conversation_id": exec_context.conversation_id,
        "user_name": exec_context.user_name,  # Preserve user_name
        "callback_context": wake_message,
        "scheduling_timestamp": scheduling_timestamp,
        "metadata": combined_context,
        "tool_call_review_trigger_type": "script_wake_llm",
        "tool_call_review_trigger_definition": (
            exec_context.tool_call_review_trigger.definition
            if exec_context.tool_call_review_trigger is not None
            else None
        ),
        "tool_call_review_trigger_payload_present": bool(wake_contexts),
    }
    if exec_context.user_id is not None:
        payload["created_by_user_id"] = exec_context.user_id
    if wake_profile_id is not None:
        payload["processing_profile_id"] = wake_profile_id
    if new_conversation:
        payload["new_conversation"] = True
        # The caller batches by target, so every context here names the same.
        wake_thread = wake_contexts[0].get("thread")
        if wake_thread:
            payload["wake_thread"] = wake_thread
    elif home_owner_user_id is not None:
        payload["home_owner_user_id"] = home_owner_user_id

    # Add attachments to payload if any were found
    if trigger_attachments:
        payload["trigger_attachments"] = trigger_attachments
        logger.info(
            f"Added {len(trigger_attachments)} attachments to wake_llm callback"
        )

    await exec_context.db_context.tasks.enqueue(
        task_id=callback_task_id,
        task_type="llm_callback",
        payload=payload,
        # Waking the assistant is always work somebody is waiting on, and a
        # script run from the API has no task row to inherit a lane from.
        priority=TaskPriority.INTERACTIVE,
    )

    logger.info(
        f"Enqueued LLM callback for script wake_llm from listener {listener_id}"
    )


def _resolve_execution_service(
    exec_context: ToolExecutionContext,
    processing_profile_id: str | None,
) -> ProcessingService | None:
    """Resolve the processing service a task should execute under.

    Used for both script execution (runs under the creating profile) and
    profile-routed wake_llm turns (event-triggered wakes route to ``event_handler``;
    schedule/future-callback wakes carry their originating profile). Tasks with
    no recorded profile, or stamped with the default profile, fall back to the
    default processing service.

    A task explicitly stamped with a non-default profile that can no longer be
    resolved (e.g. the profile was renamed/removed) is **not** downgraded to the
    default: it was stamped for specific tools/visibility, so running it under a
    different policy could change its capabilities or data access. Such cases
    raise so the task fails loudly rather than executing under the wrong profile.
    """
    default_service = exec_context.processing_service
    if (
        default_service is None
        or processing_profile_id is None
        or processing_profile_id == default_service.service_config.id
    ):
        return default_service

    registry = default_service.processing_services_registry
    unresolvable_reason: str | None = None
    candidate: object | None = None
    if registry is None:
        unresolvable_reason = "no processing services registry is available"
    else:
        candidate = registry.get(processing_profile_id)
        if candidate is None:
            unresolvable_reason = "the profile is no longer registered"
        elif getattr(candidate, "kind", None) != "local" or not hasattr(
            candidate, "tools_provider"
        ):
            unresolvable_reason = "the profile is not a local profile"

    if unresolvable_reason is not None:
        raise RuntimeError(
            f"Automation script is stamped with profile '{processing_profile_id}' "
            f"but it cannot be resolved ({unresolvable_reason}); refusing to "
            "downgrade to the default profile and run with different tools or "
            "visibility than the script was validated against."
        )

    return cast("ProcessingService", candidate)


@dataclass(frozen=True, slots=True)
class _SourceTrackingDeferredConfirmation:
    """A deferred confirmation that records each request's source message.

    A delegated turn that is stopped withdraws what it left pending, and finds
    those requests by their source messages.
    """

    deferred: RequestConfirmationCallback
    sources: set[int]

    def is_deferred_confirmation(self) -> bool:
        """Approval runs the call later; it does not resume this turn."""
        return True

    async def __call__(
        self,
        interface_type: str,
        conversation_id: str,
        turn_id: str | None,
        tool_name: str,
        call_id: str,
        tool_args: ToolArguments,
        timeout_seconds: float,
        context: ToolExecutionContext,
    ) -> ConfirmationOutcome:
        """Note the turn's source message, then defer the call."""
        if turn_id is not None:
            source_row = (
                await context.db_context.message_history.get_user_row_by_turn_id(
                    turn_id
                )
            )
            if source_row is not None:
                self.sources.add(source_row["internal_id"])
        return await self.deferred(
            interface_type,
            conversation_id,
            turn_id,
            tool_name,
            call_id,
            tool_args,
            timeout_seconds,
            context,
        )


def build_script_confirmation_callback(
    created_by_user_id: str | None,
) -> RequestConfirmationCallback:
    """Build the confirmation callback used while executing an automation script.

    Scripts run in the task worker with no interactive channel, so a confirm-gated
    tool call is deferred to a durable confirmation addressed to the automation's
    owner. The tool runs later via the confirmation_tool_execution task once the
    user approves. Legacy automations with no recorded owner cannot be approved,
    so the tool is reported as not run.
    """

    return build_deferred_confirmation_callback(
        target_user_id=created_by_user_id,
        source_prefix="From an automation — approve to run:",
        missing_owner_message=lambda tool_name: (
            "This automation has no recorded owner, so the confirm-gated "
            f"tool '{tool_name}' cannot be approved and was not run."
        ),
    )


async def handle_script_execution(
    exec_context: ToolExecutionContext,
    payload: ScriptExecutionPayload,
) -> str | None:
    """
    Task handler for executing scripts triggered by events.

    Executes user-defined scripts in response to events from Home Assistant,
    document indexing, and other sources. Scripts run under the processing
    profile that created the automation (see
    docs/design/automation_provenance.md), so the tools available at execution
    time match those used to validate the script at creation time. Legacy
    automations without a recorded profile fall back to the task worker's
    default profile.

    Args:
        exec_context: Execution context providing access to tools and services
        payload: Task payload containing:
            - script_code: The Python script to execute
            - event_data: Event data to pass to the script
            - config: Optional configuration (timeout, allowed_tools)
            - listener_id: ID of the event listener that triggered this
            - conversation_id: Conversation context for the script

    Returns:
        A note listing the tool calls that returned errors, if any did, so a
        run that finished despite them is distinguishable in its history.

    Raises:
        ScriptTimeoutError: If script execution exceeds the timeout
        ScriptError: If script has syntax errors or runtime errors
    """

    # Extract required fields from payload
    script_code = payload.get("script_code")
    script_name = payload.get("script_name")
    event_data = payload.get("event_data", {})
    config = payload.get("config", {})
    listener_id = payload.get("listener_id")
    conversation_id = payload.get("conversation_id")
    script_source = script_source_label(payload)

    # Resolve script_name to script_code from the scripts repository
    stored_script: ScriptRow | None = None
    if not script_code and script_name:
        db = exec_context.db_context
        stored_script = await db.scripts.get_by_name(script_name)
        if stored_script is None:
            raise ValueError(f"Stored script '{script_name}' not found")
        script_code = stored_script.script_code

        # Validate parameters against stored script schema.
        # Runtime globals (event, conversation_id, etc.) are injected below into
        # script_globals, so they count as satisfied even if not in script_parameters.
        script_parameters = payload.get("script_parameters")
        if stored_script.parameters_schema:
            params = script_parameters or {}
            required = stored_script.parameters_schema.get("required", [])
            if not isinstance(required, list):
                required = []
            for req in required:
                if req in AUTOMATION_RUNTIME_GLOBALS:
                    continue
                if req not in params:
                    raise ValueError(
                        f"Stored script '{script_name}' requires parameter '{req}'"
                    )

        logger.info(f"Resolved script_name '{script_name}' to stored script code")

    # Validate required fields
    if not script_code:
        logger.error(
            f"Invalid payload for script_execution task (missing script_code and script_name): {payload}"
        )
        raise ValueError(
            "Missing required field in payload: script_code or script_name"
        )

    # Resolved from the row already read above, so the provenance covers the
    # exact body about to run rather than whatever a second read would return.
    script_closure = await resolve_script_closure(
        exec_context.db_context, script_code, loaded_root=stored_script
    )
    script_definition_resolution = await resolve_definition_closure(
        exec_context.db_context,
        _script_execution_definition_refs(payload, stored_script=stored_script),
        script_closure=script_closure,
    )

    if listener_id:
        logger.info(
            f"Starting script execution for listener {listener_id} in conversation {conversation_id}"
        )
    else:
        logger.info(
            f"Starting scheduled script execution in conversation {conversation_id}"
        )

    # Resolve the processing profile the script was created under so that the
    # tools available here match those used to validate the script at creation
    # time. Legacy automations (no recorded profile) fall back to the default.
    processing_service = _resolve_execution_service(
        exec_context, payload.get("processing_profile_id")
    )
    tools_provider = None

    if processing_service and hasattr(processing_service, "tools_provider"):
        tools_provider = processing_service.tools_provider
        # Re-point the execution context at the resolved profile so tool policy,
        # visibility grants and note labels all reflect the creating profile.
        # The owner also becomes the acting user, so anything the script itself
        # creates (e.g. via create_automation) inherits the same owner.
        exec_context = replace(
            exec_context,
            processing_service=processing_service,
            processing_profile_id=processing_service.service_config.id,
            user_id=payload.get("created_by_user_id") or exec_context.user_id,
            tools_provider=tools_provider,
            # Carry the resolved profile's infrastructure backends so tools that
            # read them use the creating profile's clients, not the worker
            # default's (mirrors _build_confirmation_execution_context).
            plugins=processing_service.plugins,
            attachment_registry=processing_service.attachment_registry,
            calendar_config=processing_service.service_config.calendar_config,
            visibility_grants=(
                set(processing_service.service_config.visibility_grants)
                if processing_service.service_config.visibility_grants
                else None
            ),
            default_note_visibility_labels=(
                processing_service.service_config.default_note_visibility_labels
            ),
            required_note_visibility_labels=(
                processing_service.service_config.required_note_visibility_labels
            ),
            required_note_read_labels=(
                processing_service.service_config.required_note_read_labels
            ),
            memory_read=processing_service.service_config.memory_read,
            allowed_note_visibility_labels=(
                processing_service.service_config.allowed_note_visibility_labels
            ),
            allow_wake_llm=processing_service.service_config.allow_wake_llm,
            request_confirmation_callback=build_script_confirmation_callback(
                payload.get("created_by_user_id")
            ),
            tool_call_review_trigger=TriggerReviewInput(
                trigger_type="event_script" if listener_id else "scheduled_script",
                active_request_role="system",
                started_by="stored_definition",
                definition=script_code,
                definition_taint_metadata=script_definition_resolution.taint_metadata,
                definition_disposition=script_definition_resolution.disposition,
                definition_artifacts=script_definition_resolution.artifacts,
                # The payload's creator authored the *invocation*. That is the
                # body's author too when the body is inline, but a stored script
                # named by this automation is a separate artifact whose author
                # this firing does not know -- and the rendered definition is
                # that body, so claiming a creator for it would be a guess.
                definition_creator=(
                    None
                    if stored_script is not None
                    else payload.get("created_by_user_id")
                ),
                payload_present=bool(event_data),
            ),
        )
        logger.debug(
            f"Using tools from processing service for script execution: {processing_service.service_config.id}"
        )
    else:
        logger.warning(
            "No processing service available for script execution, tools will be unavailable"
        )

    # The firing starts from its definition's provenance and its event payload,
    # as an LLM callback does, so the policy sees what the script is fed.
    if (
        exec_context.taint_tracker is not None
        and exec_context.tool_call_review_trigger is not None
    ):
        for source in _unattended_trigger_taint_sources(
            payload, exec_context.tool_call_review_trigger
        ):
            exec_context.taint_tracker.add_source(source)

    # Create script engine with configuration
    engine_config = ScriptConfig(
        max_execution_time=config.get("timeout", 600),  # Default 10 minutes
        allowed_tools=config.get("allowed_tools"),  # None means use profile defaults
        deny_all_tools=False,  # Scripts should have tool access
        enable_print=True,  # Allow print() for debugging
        enable_debug=False,  # Could be enabled based on config
    )

    engine = MontyEngine(
        tools_provider=tools_provider,
        config=engine_config,
        default_timezone=exec_context.timezone,
    )

    # Prepare global variables for the script
    script_globals = {
        "event": event_data,
        "conversation_id": conversation_id,
        "listener_id": listener_id,
        "listener_name": config.get("listener_name", ""),
    }
    # Merge script_parameters, but don't overwrite built-in context variables
    script_parameters = payload.get("script_parameters")
    if isinstance(script_parameters, dict):
        for k, v in script_parameters.items():
            if k not in script_globals:
                script_globals[k] = v

    scope = ScriptExecutionScope(
        PreparedScriptInvocation(
            review=ScriptReviewContext(
                source=script_code,
                inputs=dict(script_globals),
                tools=tuple(await tools_provider.get_tool_definitions())
                if tools_provider
                else (),
                external_functions=(
                    "llm",
                    "llm_json",
                    "classify",
                    "classify_yes_no",
                    "wake_llm",
                    "json_*",
                    "time_*",
                    "base64_*",
                    *(
                        keychute_external_function_names(
                            processing_service.app_config.keychute_config
                            if processing_service is not None
                            else None
                        )
                        or []
                    ),
                    *(["attachment_*"] if exec_context.attachment_registry else []),
                ),
                stored_name=script_name,
                definition=script_definition_resolution,
                script_bindings=tuple(
                    binding.to_dict() for binding in script_closure.bindings
                ),
            ),
            globals=dict(script_globals),
        )
    )
    exec_context = replace(exec_context, script_execution=scope)

    if script_definition_resolution.resolved:
        # The definition's creation gate judged this program, so its firing
        # runs as an approved one.
        scope.invocation.approved = True
        scope.invocation.review = replace(
            scope.invocation.review, decision="definition_resolved"
        )
    elif tools_provider is not None:
        authorizer = find_provider_by_type(tools_provider, TaintTrackingToolsProvider)
        if authorizer is not None:
            refusal = await authorizer.review_firing_program(exec_context)
            if refusal is not None:
                logger.warning(
                    "Script for %s (script %s) was not run: %s",
                    script_source,
                    script_name or "inline",
                    refusal,
                )
                await _post_firing_rejection_notice(
                    exec_context,
                    payload,
                    artifact_refs=_script_firing_artifact_refs(
                        payload,
                        stored_script=stored_script,
                        script_closure=script_closure,
                    ),
                    source=script_code,
                    reason=refusal,
                )
                return f"Script was not run: {refusal}"

    if processing_service is not None:
        script_globals = add_keychute_http_api(
            script_globals,
            config=processing_service.app_config.keychute_config,
            script_source=script_code,
            execution_context=exec_context,
        )

    # Execute the script
    async def execute_script() -> str | None:
        logger.debug(
            f"Executing script for {script_source} with event data: {event_data}"
        )

        result = await engine.evaluate_async(
            script_code,
            globals_dict=script_globals,
            execution_context=exec_context,
        )

        logger.info(
            f"Script execution completed successfully for {script_source}. "
            f"Result type: {type(result).__name__}"
        )

        # Log script output if it returned something meaningful
        if result is not None:
            logger.debug(f"Script returned: {result}")

        # Check for any wake_llm calls made during script execution
        if hasattr(engine, "get_pending_wake_contexts"):
            wake_contexts = engine.get_pending_wake_contexts()
            if wake_contexts:
                logger.info(
                    f"Script requested LLM wake with {len(wake_contexts)} context(s)"
                )

                # Process accumulated wake contexts
                await _process_script_wake_llm(
                    exec_context=exec_context,
                    wake_contexts=wake_contexts,
                    event_data=event_data,
                    listener_id=listener_id,
                    home_owner_user_id=home_owner_for(
                        payload.get("config") or {}, exec_context.user_id
                    ),
                    payload_trusted=bool(
                        payload.get("tool_call_review_trigger_payload_trusted")
                    ),
                )

        tool_errors = engine.get_tool_errors()
        if not tool_errors.count:
            return None
        note = tool_errors.summary()
        logger.warning(
            f"Script for {script_source} (script {script_name or 'inline'}) {note}"
        )
        return note

    try:
        return await execute_script()
    except ScriptTimeoutError as e:
        logger.error(
            f"Script timeout for {script_source} after {e.timeout_seconds} seconds: {e}"
        )
        # Re-raise to trigger task retry with exponential backoff
        raise

    except ScriptError as e:
        logger.exception(f"Script error for {script_source}: {e}")
        # Re-raise to trigger task retry
        raise

    except NonRetryableTaskError:
        raise

    except Exception as e:
        # Catch any unexpected errors
        logger.exception(
            f"Unexpected error during script execution for {script_source}: {e}"
        )
        # Wrap in ScriptError for consistent handling
        raise ScriptError(f"Unexpected error: {e}") from e
    finally:
        scope.active = False


def script_source_label(payload: Mapping[str, object]) -> str:
    """Name what fired a script_execution task, for its log lines."""
    if listener_id := payload.get("listener_id"):
        return f"listener {listener_id}"
    automation_id = payload.get("automation_id")
    if automation_id is not None:
        return (
            f"{payload.get('automation_type') or 'unknown'} automation {automation_id}"
        )
    return "an unattributed script run"


def _tool_result_text(result: str | ToolResult) -> str:
    """Return user-facing text for a confirmed tool execution result."""
    if isinstance(result, ToolResult):
        return result.get_text()
    return str(result)


async def _register_confirmation_result_attachments(
    context: ToolExecutionContext,
    request: ConfirmationRequestRow,
    result: str | ToolResult,
) -> list[str] | None:
    """Register tool result attachments for fallback chat delivery."""
    if not isinstance(result, ToolResult) or not result.attachments:
        return None

    attachment_ids: list[str] = []
    for attachment in result.attachments:
        if attachment.attachment_id is not None:
            attachment_ids.append(attachment.attachment_id)
            continue

        if attachment.content is None:
            continue

        if context.attachment_registry is None:
            raise ConfirmationNotificationError(
                f"Confirmation {request['id']} result has attachments but no "
                "attachment registry is available"
            )

        file_extension = get_file_extension_from_mime_type(attachment.mime_type)
        registered_metadata = (
            await context.attachment_registry.store_and_register_tool_attachment(
                file_content=attachment.content,
                filename=f"confirmation_result_{uuid.uuid4()}{file_extension}",
                content_type=attachment.mime_type,
                tool_name=request["tool_name"],
                description=attachment.description
                or f"Output from {request['tool_name']}",
                conversation_id=context.conversation_id,
                metadata={
                    "tool_call_id": request["tool_call_id"] or request["id"],
                    "confirmation_request_id": request["id"],
                    "auto_display": True,
                },
                db_context=context.db_context,
                taint_state=(
                    context.taint_tracker.snapshot()
                    if context.taint_tracker is not None
                    else TurnTaintState.empty()
                ),
            )
        )
        attachment.attachment_id = registered_metadata.attachment_id
        attachment_ids.append(registered_metadata.attachment_id)

    return attachment_ids or None


async def _build_confirmation_execution_context(
    exec_context: ToolExecutionContext,
    request: ConfirmationRequestRow,
    source_row: MessageHistoryRow | None,
    processing_service: ProcessingService,
) -> ToolExecutionContext:
    """Reconstruct the best available context for deferred tool execution.

    Prefers the source message's interface/conversation; confirmations created
    without one (automation scripts) instead carry the origin recorded on the
    request itself, so approved tools act in the requesting conversation rather
    than the worker's placeholder context.
    """
    interface_type = (
        str(source_row["interface_type"])
        if source_row is not None
        else (
            request["origin_interface_type"]
            or request["resolved_via_interface"]
            or exec_context.interface_type
        )
    )
    conversation_id = (
        str(source_row["conversation_id"])
        if source_row is not None
        else request["origin_conversation_id"] or exec_context.conversation_id
    )
    turn_id = (
        str(source_row["turn_id"])
        if source_row is not None and source_row.get("turn_id") is not None
        else exec_context.turn_id
    )
    user_name = exec_context.user_name or str(request["target_user_id"])
    # The profile id must match the service actually used (already resolved from
    # the confirmation's recorded profile or the source message), so tools that
    # read processing_profile_id directly (history filtering, automation
    # stamping) see the same profile their provider belongs to.
    processing_profile_id = processing_service.service_config.id
    if source_row is None and request["origin_conversation_id"] is not None:
        subconversation_id = request["origin_subconversation_id"]
    elif source_row is not None and source_row.get("subconversation_id") is not None:
        subconversation_id = str(source_row["subconversation_id"])
    else:
        subconversation_id = exec_context.subconversation_id

    chat_interface = exec_context.chat_interface
    if exec_context.chat_interfaces is not None:
        chat_interface = exec_context.chat_interfaces.get(
            interface_type, chat_interface
        )

    tools_provider = processing_service.tools_provider
    taint_state = (
        TurnTaintState.from_metadata(request["taint_state_json"], preserve_origin=True)
        if request["taint_state_json"] is not None
        else None
    )
    # Always execute with a real tracker: requests recorded before taint state
    # capture existed start from an explicit empty state rather than running
    # trackerless (which would persist tool results without taint metadata).
    taint_tracker = InMemoryTurnTaintTracker(taint_state)

    confirmation_authorization = ToolConfirmationAuthorization(
        tool_name=request["tool_name"],
        call_id=request["tool_call_id"] or request["id"],
        tool_args=dict(request["tool_args_json"]),
    )

    async def approved_confirmation_callback(
        interface_type: str,
        conversation_id: str,
        turn_id: str | None,
        tool_name: str,
        call_id: str,
        # ast-grep-ignore: no-dict-any - confirmation callback protocol carries arbitrary tool arguments
        tool_args: dict[str, Any],
        timeout_seconds: float,
        context: ToolExecutionContext,
    ) -> ConfirmationOutcome:
        _ = interface_type
        _ = conversation_id
        _ = turn_id
        _ = timeout_seconds
        _ = context

        if (
            not confirmation_authorization.consumed
            and tool_name == confirmation_authorization.tool_name
            and call_id == confirmation_authorization.call_id
            and tool_args == confirmation_authorization.tool_args
        ):
            confirmation_authorization.consumed = True
            return ConfirmationOutcome(kind="approved")

        logger.warning(
            "Approved confirmation %s did not satisfy nested or mismatched "
            "confirmation request for tool %s",
            request["id"],
            tool_name,
        )
        return ConfirmationOutcome(kind="rejected")

    review_authorization = None
    if request["sink_class"] is not None and (
        request["static_policy_reason"] is not None
        or request["taint_policy_reason"] is not None
    ):
        review_authorization = ToolCallReviewAuthorization(
            tool_name=request["tool_name"],
            call_id=request["tool_call_id"] or request["id"],
            tool_args=dict(request["tool_args_json"]),
            sink_class=request["sink_class"],
            static_policy_reason=request["static_policy_reason"],
            taint_policy_reason=request["taint_policy_reason"],
        )

    return ToolExecutionContext(
        interface_type=interface_type,
        conversation_id=conversation_id,
        user_name=user_name,
        user_id=request["target_user_id"],
        turn_id=turn_id,
        db_context=exec_context.db_context,
        processing_service=processing_service,
        # The originating turn's binding is not available here -- this context
        # is rebuilt from a persisted confirmation request -- so a tool that
        # calls a model gets the profile's default tier.
        llm_client=processing_service.llm_client,
        clock=exec_context.clock,
        plugins=processing_service.plugins,
        event_sources=exec_context.event_sources,
        attachment_registry=processing_service.attachment_registry,
        chat_interface=chat_interface,
        chat_interfaces=exec_context.chat_interfaces,
        confirmation_ui_managers=exec_context.confirmation_ui_managers,
        timezone=processing_service.service_config.timezone,
        processing_profile_id=processing_profile_id,
        subconversation_id=subconversation_id,
        request_confirmation_callback=approved_confirmation_callback,
        update_activity_callback=exec_context.update_activity_callback,
        embedding_generator=exec_context.embedding_generator,
        indexing_source=exec_context.indexing_source,
        tools_provider=tools_provider,
        calendar_config=processing_service.service_config.calendar_config,
        visibility_grants=processing_service.service_config.visibility_grants,
        default_note_visibility_labels=(
            processing_service.service_config.default_note_visibility_labels
        ),
        required_note_visibility_labels=(
            processing_service.service_config.required_note_visibility_labels
        ),
        required_note_read_labels=(
            processing_service.service_config.required_note_read_labels
        ),
        memory_read=processing_service.service_config.memory_read,
        allowed_note_visibility_labels=(
            processing_service.service_config.allowed_note_visibility_labels
        ),
        allow_wake_llm=processing_service.service_config.allow_wake_llm,
        note_registry=processing_service.service_config.note_registry,
        confirmation_result_waiters=exec_context.confirmation_result_waiters,
        taint_tracker=taint_tracker,
        taint_policy_snapshot=taint_state,
        tool_call_review_authorization=review_authorization,
        tool_confirmation_authorization=confirmation_authorization,
        credential_resolvers=processing_service.credential_resolvers,
        api_backend=processing_service.api_backend,
    )


def _build_confirmation_notification_context(
    exec_context: ToolExecutionContext,
    request: ConfirmationRequestRow,
    source_row: MessageHistoryRow | None,
) -> ToolExecutionContext:
    """Reconstruct enough context to notify the original conversation."""
    request_taint_state = (
        TurnTaintState.from_metadata(request["taint_state_json"], preserve_origin=True)
        if request["taint_state_json"] is not None
        else None
    )
    notification_context = replace(
        exec_context,
        taint_tracker=InMemoryTurnTaintTracker(request_taint_state),
    )
    if source_row is None:
        return notification_context

    interface_type = str(source_row["interface_type"])
    chat_interface = notification_context.chat_interface
    if notification_context.chat_interfaces is not None:
        chat_interface = notification_context.chat_interfaces.get(
            interface_type,
            chat_interface,
        )

    return replace(
        notification_context,
        interface_type=interface_type,
        conversation_id=str(source_row["conversation_id"]),
        turn_id=(
            str(source_row["turn_id"])
            if source_row.get("turn_id") is not None
            else exec_context.turn_id
        ),
        user_id=request["target_user_id"],
        chat_interface=chat_interface,
        processing_profile_id=(
            str(source_row["processing_profile_id"])
            if source_row.get("processing_profile_id") is not None
            else notification_context.processing_profile_id
        ),
        subconversation_id=(
            str(source_row["subconversation_id"])
            if source_row.get("subconversation_id") is not None
            else notification_context.subconversation_id
        ),
    )


def _get_processing_tools_provider(exec_context: ToolExecutionContext) -> ToolsProvider:
    """Return the current tool provider from the processing service."""
    processing_service = exec_context.processing_service
    if processing_service is None:
        raise RuntimeError("Confirmation execution requires a processing service")
    return processing_service.tools_provider


def _resolve_confirmation_processing_service(
    exec_context: ToolExecutionContext,
    source_row: MessageHistoryRow | None,
    recorded_profile_id: str | None = None,
) -> ProcessingService:
    """Resolve the local processing service that originally created the confirmation.

    Prefers the profile recorded on the confirmation request itself, falling back
    to the source message's profile. Script-originated confirmations have no
    source message row, so the recorded profile is what keeps the deferred
    execution on the automation's creating profile.
    """
    default_processing_service = exec_context.processing_service
    if default_processing_service is None:
        raise RuntimeError("Confirmation execution requires a processing service")

    profile_id = recorded_profile_id
    if profile_id is None and source_row is not None:
        source_profile = source_row.get("processing_profile_id")
        if source_profile is not None:
            profile_id = str(source_profile)
    if profile_id is None or profile_id == default_processing_service.service_config.id:
        return default_processing_service

    registry = default_processing_service.processing_services_registry
    if registry is None:
        raise RuntimeError(
            "Confirmation execution cannot resolve non-default profile "
            f"'{profile_id}' without a processing service registry"
        )

    candidate = registry.get(profile_id)
    if candidate is None:
        raise RuntimeError(
            f"Confirmation execution profile '{profile_id}' is no longer available"
        )
    if getattr(candidate, "kind", None) != "local":
        raise RuntimeError(
            "Confirmation execution requires a local processing profile, got "
            f"'{profile_id}' of kind '{getattr(candidate, 'kind', None)}'"
        )
    if not hasattr(candidate, "tools_provider") or not hasattr(
        candidate, "service_config"
    ):
        raise RuntimeError(
            "Confirmation execution resolved an unsupported local profile object "
            f"for '{profile_id}'"
        )
    return cast("ProcessingService", candidate)


def _resolve_confirmation_result_delivery(
    context: ToolExecutionContext,
    request: ConfirmationRequestRow,
    source_row: MessageHistoryRow | None,
) -> tuple[ChatInterface, str, str | None] | None:
    """Pick where to deliver a confirmation result message.

    Chat/email confirmations thread the result back to the originating
    conversation (replying to the source message). Confirmations created without
    a source message (automation scripts, scheduled callbacks, delegation
    completion wakeups) instead thread the result to the origin conversation
    recorded on the request itself; this needs no source-message row — avoiding a
    cross-transaction foreign-key dependency — and works for any interface, not
    just Telegram. Only when no origin is recorded (or its interface is
    unavailable) does delivery fall back to the target user's primary Telegram
    chat, mirroring how the pending confirmation was delivered. Returns
    ``(chat_interface, conversation_id, reply_to_interface_id)`` or None when no
    deliverable target exists.
    """
    if source_row is not None:
        if context.chat_interface is None:
            return None
        reply_to_interface_id = (
            str(source_row["interface_message_id"])
            if source_row.get("interface_message_id") is not None
            else None
        )
        return context.chat_interface, context.conversation_id, reply_to_interface_id

    origin_interface_type = request["origin_interface_type"]
    origin_conversation_id = request["origin_conversation_id"]
    if (
        origin_interface_type is not None
        and origin_conversation_id is not None
        and context.chat_interfaces is not None
    ):
        origin_interface = context.chat_interfaces.get(origin_interface_type)
        if origin_interface is not None:
            return origin_interface, origin_conversation_id, None

    processing_service = context.processing_service
    if processing_service is None or context.chat_interfaces is None:
        return None
    telegram_interface = context.chat_interfaces.get("telegram")
    if telegram_interface is None:
        return None
    telegram_user_id = UserIdentityResolver(
        processing_service.app_config
    ).get_primary_telegram_user_id(request["target_user_id"])
    if telegram_user_id is None:
        return None
    return telegram_interface, str(telegram_user_id), None


def _confirmation_result_taint_metadata(
    context: ToolExecutionContext,
    request: ConfirmationRequestRow,
) -> TaintMetadata:
    """Return the best available taint state for a confirmed execution result."""
    if context.taint_tracker is not None:
        return context.taint_tracker.snapshot().to_metadata()
    if request["taint_state_json"] is not None:
        return TurnTaintState.from_metadata(
            request["taint_state_json"], preserve_origin=True
        ).to_metadata()
    return unknown_external_taint_metadata(
        "Confirmation result taint unavailable; conservatively treated as "
        "unknown external."
    )


async def _notify_confirmation_execution_result(
    context: ToolExecutionContext,
    request: ConfirmationRequestRow,
    result: str | ToolResult,
    source_row: MessageHistoryRow | None,
    *,
    succeeded: bool = True,
) -> None:
    """Send a deterministic result notification when no live waiter consumes it."""
    delivery = _resolve_confirmation_result_delivery(context, request, source_row)
    if delivery is None:
        logger.info(
            "Confirmation %s completed without a deliverable notification target; "
            "skipping result notification",
            request["id"],
        )
        return

    chat_interface, delivery_conversation_id, reply_to_interface_id = delivery

    async def send_notification() -> None:
        result_text = _tool_result_text(result)
        attachment_ids = await _register_confirmation_result_attachments(
            context,
            request,
            result,
        )

        if succeeded:
            message = (
                "Approved action completed.\n\n"
                f"Tool: {request['tool_name']}\n\n"
                f"Result:\n{result_text}"
            )
        else:
            message = (
                "Approved action failed.\n\n"
                f"Tool: {request['tool_name']}\n\n"
                f"Error:\n{result_text}"
            )
        # The execution context's tracker holds the confirmation's recorded
        # taint state plus the executed tool's result taint.
        result_taint_metadata = _confirmation_result_taint_metadata(context, request)
        await chat_interface.send_message(
            conversation_id=delivery_conversation_id,
            text=message,
            reply_to_interface_id=reply_to_interface_id,
            attachment_ids=attachment_ids,
            on_behalf_of_user_id=context.user_id,
            taint_metadata=result_taint_metadata,
        )

    try:
        await send_notification()
    except ChatDeliveryError as delivery_error:
        raise ConfirmationNotificationError(
            f"Confirmation {request['id']} result notification was not delivered: "
            f"{delivery_error}"
        ) from delivery_error
    except ConfirmationNotificationError:
        raise
    except Exception as exc:
        raise ConfirmationNotificationError(
            f"Confirmation {request['id']} result notification failed"
        ) from exc


async def handle_confirmation_tool_execution(
    exec_context: ToolExecutionContext,
    payload: ConfirmationToolExecutionPayload,
) -> None:
    """Execute the exact tool invocation stored on an approved confirmation."""
    request_id = payload.get("confirmation_request_id")
    if not request_id:
        raise ValueError("Missing confirmation_request_id in task payload")

    request = await exec_context.db_context.confirmation_requests.get(request_id)
    if request is None:
        raise ValueError(f"Confirmation request {request_id} not found")

    if request["status"] != "approved":
        logger.info(
            "Skipping confirmation execution for request %s with status %s",
            request_id,
            request["status"],
        )
        return

    # Persisted args for computer-use actions may carry a Gemini
    # safety_decision that was included for the confirmation prompt; those
    # tool signatures don't accept it, so normalize the request to the
    # executable form up front. This keeps execution and the nested
    # confirmation callback's argument comparison (both read
    # request["tool_args_json"]) consistent. Scoped the same way as
    # ToolExecutor so other tools keep a legitimately-named parameter.
    if request["tool_name"] in COMPUTER_USE_FUNCTION_NAMES:
        executable_args = dict(request["tool_args_json"])
        executable_args.pop("safety_decision", None)
        request["tool_args_json"] = executable_args

    source_row = None
    source_message_internal_id = request["source_message_internal_id"]
    if source_message_internal_id is not None:
        source_row = (
            await exec_context.db_context.message_history.get_row_by_internal_id(
                source_message_internal_id,
            )
        )

    execution_context = _build_confirmation_notification_context(
        exec_context,
        request,
        source_row,
    )

    async def deliver_execution_failure(
        context: ToolExecutionContext,
        error_result: str,
    ) -> None:
        delivered_to_waiter = False
        if context.confirmation_result_waiters is not None:
            delivered_to_waiter = context.confirmation_result_waiters.resolve_failed(
                request_id,
                error_result,
                taint_metadata=_confirmation_result_taint_metadata(context, request),
            )
        if not delivered_to_waiter:
            try:
                await _notify_confirmation_execution_result(
                    context,
                    request,
                    error_result,
                    source_row,
                    succeeded=False,
                )
            except ConfirmationNotificationError as notification_exc:
                logger.exception(
                    "Confirmation %s failed and failure notification could not be sent: %s",
                    request_id,
                    notification_exc,
                )

    async def execute_confirmation() -> str | ToolResult:
        nonlocal execution_context
        processing_service = _resolve_confirmation_processing_service(
            exec_context,
            source_row,
            request.get("processing_profile_id"),
        )
        execution_context = await _build_confirmation_execution_context(
            exec_context,
            request,
            source_row,
            processing_service,
        )
        tools_provider = _get_processing_tools_provider(execution_context)
        call_id = request["tool_call_id"] or request["id"]

        logger.info(
            "Executing approved confirmation %s as tool %s",
            request_id,
            request["tool_name"],
        )
        # Persisted args for computer-use actions may carry a Gemini
        # safety_decision that was included for the confirmation prompt; those
        # tool signatures don't accept it, so strip it before execution
        # (mirrors ToolExecutor, and is scoped the same way so other tools
        # keep a legitimately-named parameter).
        executable_args = dict(request["tool_args_json"])
        if request["tool_name"] in COMPUTER_USE_FUNCTION_NAMES:
            executable_args.pop("safety_decision", None)

        # Not counted here: this reaches the profile's provider, which
        # MeteredToolsProvider wraps, so the execution is counted once there
        # along with every other entry path.
        result = await tools_provider.execute_tool(
            request["tool_name"],
            executable_args,
            execution_context,
            call_id,
        )

        return result

    try:
        result = await execute_confirmation()
    except asyncio.CancelledError:
        current_task = asyncio.current_task()
        if current_task is not None:
            # wait_for() cancels the handler coroutine on timeout. Clear that
            # cancellation while delivering the deterministic failure outcome,
            # then re-raise so the worker still records the task timeout.
            current_task.uncancel()
        try:
            async with asyncio.timeout(CONFIRMATION_CANCELLATION_CLEANUP_TIMEOUT):
                await deliver_execution_failure(
                    execution_context,
                    f"Error executing approved tool '{request['tool_name']}': "
                    "execution was cancelled",
                )
        except TimeoutError:
            logger.warning(
                "Timed out while delivering failure outcome for cancelled "
                "confirmation %s",
                request_id,
            )
        raise
    except Exception as exc:
        error_result = f"Error executing approved tool '{request['tool_name']}': {exc}"
        await deliver_execution_failure(execution_context, error_result)
        raise

    if execution_context.taint_tracker is None:
        raise RuntimeError(
            f"Confirmation {request_id} executed without a taint tracker"
        )
    result_taint_metadata = execution_context.taint_tracker.snapshot().to_metadata()
    if (
        execution_context.confirmation_result_waiters is not None
        and execution_context.confirmation_result_waiters.resolve_completed(
            request_id,
            result,
            taint_metadata=result_taint_metadata,
        )
    ):
        logger.info(
            "Delivered confirmation %s result to live waiter",
            request_id,
        )
        return

    try:
        await _notify_confirmation_execution_result(
            execution_context,
            request,
            result,
            source_row,
        )
    except ConfirmationNotificationError as notification_exc:
        logger.exception(
            "Confirmation %s executed successfully but result notification failed: %s",
            request_id,
            notification_exc,
        )
        raise


async def handle_reindex_document(
    exec_context: ToolExecutionContext,
    payload: ReindexDocumentPayload,
) -> None:
    """
    Task handler for re-indexing a document.
    """
    document_id = payload.get("document_id")
    if not document_id:
        raise ValueError("Missing 'document_id' in reindex_document task payload.")

    db_context = exec_context.db_context
    if not db_context:
        raise ValueError("Missing Database dependency in context.")

    async def _reindex(txn: DatabaseTransaction) -> None:
        """Delete embeddings, read document, and enqueue replacement task atomically.

        A failure after delete but before enqueue strips the document's search
        data with no replacement dispatched.
        """
        # 1. Delete existing embeddings
        await txn.vector.delete_document_embeddings(document_id)

        # 2. Get the document record
        doc_record = await txn.vector.get_document_by_id(document_id)
        if not doc_record:
            raise ValueError(f"Document with ID {document_id} not found.")

        # 3. Enqueue a new processing task for the existing document
        task_payload = {
            "document_id": doc_record.id,
            "url_to_scrape": doc_record.source_uri,
            "doc_metadata": {"force_title_update": True},
        }

        await txn.tasks.enqueue(
            task_id=f"reindex-doc-{doc_record.id}-{uuid.uuid4()}",
            task_type="process_uploaded_document",
            payload=task_payload,
            priority=exec_context.inherited_task_priority(),
        )

    await db_context.atomic(_reindex)


__all__ = [
    "SCHEDULE_AUTOMATION_ADVANCE_TASK_TYPE",
    "TaskWorker",
    "build_script_confirmation_callback",
    "handle_attachment_cleanup",
    "handle_confirmation_expiry",
    "handle_confirmation_tool_execution",
    "handle_llm_callback",
    "handle_log_message",
    "handle_reindex_document",
    "handle_script_execution",
    "handle_stale_automation_cleanup",
    "handle_system_error_log_cleanup",
    "handle_system_event_cleanup",
    "handle_voice_session_cleanup",
]  # Export class and relevant handlers
