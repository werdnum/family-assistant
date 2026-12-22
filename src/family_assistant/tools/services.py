"""Service delegation tools.

This module contains tools for delegating requests to other specialized
assistant profiles (services).
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, TypedDict, cast

from sqlalchemy.exc import IntegrityError

from family_assistant.llm.content_parts import attachment_content, text_content
from family_assistant.llm.model_selection import (
    ModelSelectionRequest,
    ModelTierNotPermitted,
    ResolvedModelSelection,
    resolve_model_selection,
)
from family_assistant.security.taint import (
    SourceTrustTier,
    TaintMetadata,
    TaintSource,
    TaintSourceType,
    TurnTaintState,
    agent_request_source,
    merge_taint_state_into_tracker,
    merge_taint_state_origins,
    unknown_external_taint_metadata,
)
from family_assistant.security.taint_audit import taint_audit_sources
from family_assistant.services.tool_call_review import (
    BrowserBriefReviewMode,
    StoredDefinition,
    ToolCallReviewStatus,
    TriggerReviewInput,
    build_delegation_review_trigger,
    collect_answered_reply,
    collect_earlier_requests,
    earlier_requests_to_json,
    stored_definition_from_json,
    stored_definition_to_json,
)
from family_assistant.storage.delegation_runs import (
    CANCELLABLE_DELEGATION_STATUSES,
    TERMINAL_DELEGATION_STATUSES,
    delegated_subconversation_id,
)
from family_assistant.storage.tasks import TaskPriority
from family_assistant.tools.browser_session import (
    BROWSER_BRIEF_REVIEW_PROFILES,
    browser_scope_key,
    continues_parent_browser_tab,
    delegated_browser_scope,
    initialize_browser_session_review_mode,
    is_browser_scope_unchecked,
    mark_browser_scope_checked,
)
from family_assistant.tools.outcomes import ACTION_DECLINED_PREFIX
from family_assistant.tools.types import (
    ConfirmationOutcome,
    ToolArguments,
    ToolAttachment,
    ToolDefinition,
    ToolResult,
)
from family_assistant.utils.clock import SystemClock

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Sequence
    from datetime import datetime

    from family_assistant.config_models import ToolsConfig
    from family_assistant.llm.content_parts import ContentPartDict
    from family_assistant.processing.protocol import DelegatableService
    from family_assistant.storage.database import (
        Database,
        DatabaseExecutor,
        DatabaseTransaction,
    )
    from family_assistant.storage.repositories.delegation_runs import (
        DelegationRunDict,
        DelegationRunSummary,
        EarlierRequestRecord,
    )
    from family_assistant.tools.types import (
        ToolConfirmationAuthorization,
        ToolExecutionContext,
    )


logger = logging.getLogger(__name__)

# Interfaces whose turns run in a Gemini Live call (app voice and telephony).
LIVE_INTERFACE_TYPES = frozenset({"voice", "telephone"})

DELEGATED_PROFILE_RUN_TASK_TYPE = "delegated_profile_run"


def _delegation_confirmation_outcome_result(
    target_service_id: str,
    outcome: ConfirmationOutcome,
) -> ToolResult:
    """Convert a durable delegation confirmation outcome into a tool result."""
    if outcome.kind == "approved":
        return ToolResult(
            text=(
                f"Error: Confirmation for delegation to service "
                f"'{target_service_id}' was approved but not executed."
            ),
            attachments=None,
        )
    if outcome.kind == "completed":
        if isinstance(outcome.result, ToolResult):
            return outcome.result
        return ToolResult(text=str(outcome.result or ""), attachments=None)
    if outcome.kind == "failed":
        if isinstance(outcome.result, ToolResult):
            return outcome.result
        return ToolResult(
            text=str(
                outcome.result
                or f"Error: Failed to delegate task to service '{target_service_id}'."
            ),
            attachments=None,
        )
    if outcome.kind == "timed_out":
        return ToolResult(
            text=f"Error: Confirmation timed out for delegating to '{target_service_id}'.",
            attachments=None,
        )
    return ToolResult(
        text=f"{ACTION_DECLINED_PREFIX}: delegation to service '{target_service_id}'.",
        attachments=None,
    )


def _now(exec_context: ToolExecutionContext) -> datetime:
    return (exec_context.clock or SystemClock()).now()


def delegation_tools_config(exec_context: ToolExecutionContext) -> ToolsConfig:
    service = exec_context.processing_service
    if service is not None:
        return service.service_config.tools_config
    from family_assistant.config_models import ToolsConfig  # noqa: PLC0415

    return ToolsConfig()


def _resolve_handoff_wait_seconds(
    exec_context: ToolExecutionContext,
    handoff_after_seconds: float | None,
    delivery_hint: Literal["auto", "background"],
) -> float:
    tools_config = delegation_tools_config(exec_context)
    requested_wait = tools_config.delegate_handoff_after_seconds
    if handoff_after_seconds is not None:
        requested_wait = handoff_after_seconds
    if delivery_hint == "background":
        requested_wait = 0.0
    return max(
        0.0, min(float(requested_wait), tools_config.delegate_handoff_max_seconds)
    )


def _delegation_status_poll_seconds(exec_context: ToolExecutionContext) -> float:
    return max(0.05, delegation_tools_config(exec_context).delegate_status_poll_seconds)


def current_taint_metadata(exec_context: ToolExecutionContext) -> TaintMetadata | None:
    if exec_context.taint_tracker is None:
        return None
    return exec_context.taint_tracker.snapshot().to_metadata()


def _taint_sources_from_metadata(
    metadata: TaintMetadata | None,
) -> tuple[TaintSource, ...]:
    if metadata is None:
        return ()
    return TurnTaintState.from_metadata(metadata, preserve_origin=True).sources


async def _delegation_review_trigger(
    exec_context: ToolExecutionContext,
    *,
    definition: str,
) -> TriggerReviewInput:
    """Build the delegated subconversation's trigger from the delegating turn.

    The goal is composed by this turn's model, so it carries this turn's taint
    and renders as trusted intent only when nothing untrusted entered. The
    human request behind it is propagated separately and judged on its own
    provenance, which is what keeps a delegation off a tainted turn reviewable
    rather than blind. Delegating from an unattended turn carries forward only
    what this turn itself inherited: its own rows hold composed text -- a goal,
    a wake's result data, an event payload -- never a human request.

    The turn's rows come from history rather than from
    ``tool_call_review_messages``, which carries prior turns as well: an earlier
    request must not arrive labelled as the one that authorized this delegation.
    """
    started_by_human = exec_context.tool_call_review_trigger is None
    earlier: tuple[tuple[str, TaintMetadata], ...] | None = None
    answered_reply: str | None = None
    if started_by_human and exec_context.turn_id is not None:
        earlier = await collect_earlier_requests(
            exec_context.db_context,
            interface_type=exec_context.interface_type,
            conversation_id=exec_context.conversation_id,
            subconversation_id=exec_context.subconversation_id,
            processing_profile_id=exec_context.processing_profile_id,
            source_turn_id=exec_context.turn_id,
        )
        answered_reply = await collect_answered_reply(
            exec_context.db_context,
            interface_type=exec_context.interface_type,
            conversation_id=exec_context.conversation_id,
            subconversation_id=exec_context.subconversation_id,
            processing_profile_id=exec_context.processing_profile_id,
            source_turn_id=exec_context.turn_id,
        )
    return await build_delegation_review_trigger(
        exec_context.db_context,
        trigger_type="delegation_request",
        active_request_role="user",
        definition=definition,
        definition_taint_metadata=current_taint_metadata(exec_context),
        payload_present=False,
        source_turn_id=exec_context.turn_id,
        # An unattended turn -- a delegated run, a delegation-completion wake, an
        # event, a schedule, a script -- is exactly one carrying a review
        # trigger. An interactive turn carries none, and only it holds a human
        # message.
        source_started_by_human=started_by_human,
        inherited=exec_context.tool_call_review_trigger,
        earlier_requests=earlier,
        answered_reply=answered_reply,
    )


async def _run_review_context(
    exec_context: ToolExecutionContext,
    *,
    user_request: str,
    resume_delegation_id: str | None,
) -> tuple[
    tuple[str, TaintMetadata] | None, StoredDefinition | None, TriggerReviewInput
]:
    """What a queued run's review answers to, resolved while its turn runs.

    The originating request (see :func:`_run_originating_request`), the stored
    definition its chain descends from (see :func:`_run_originating_definition`),
    and the trigger carrying the conversation's earlier requests and the reply
    the request answered, all recorded on the run so the worker reviews against
    what this turn could see.
    """
    trigger = await _delegation_review_trigger(exec_context, definition=user_request)
    prior = (
        await _load_delegation_run(exec_context, resume_delegation_id)
        if resume_delegation_id is not None
        else None
    )
    return (
        _run_originating_request(trigger, prior),
        _run_originating_definition(trigger, prior),
        trigger,
    )


class DelegatedRunReviewRecord(TypedDict):
    """What a queued run's review answers to, as recorded on the run."""

    originating_request: str | None
    originating_request_taint_json: TaintMetadata | None
    earlier_requests_json: list[EarlierRequestRecord] | None
    answered_reply: str | None
    originating_definition_json: dict[str, object] | None


async def delegated_run_review_record(
    exec_context: ToolExecutionContext,
    *,
    request: str,
    resume_delegation_id: str | None = None,
) -> DelegatedRunReviewRecord:
    """The review context every worker-run delegation records when it is created.

    Every creator of a delegation run spreads this into ``create_run``, so a
    run queued by ``start_thread`` or ``post_to_conversation`` is reviewed
    against the same requests as one queued by ``delegate_to_service``.
    """
    originating, definition, trigger = await _run_review_context(
        exec_context,
        user_request=request,
        resume_delegation_id=resume_delegation_id,
    )
    return {
        "originating_request": originating[0] if originating else None,
        "originating_request_taint_json": originating[1] if originating else None,
        "earlier_requests_json": earlier_requests_to_json(trigger.earlier_requests),
        "answered_reply": trigger.answered_reply,
        "originating_definition_json": stored_definition_to_json(definition),
    }


def _run_originating_request(
    trigger: TriggerReviewInput, prior: DelegationRunDict | None
) -> tuple[str, TaintMetadata] | None:
    """The human request a queued run will answer, resolved while its turn runs.

    Resolved now rather than when the worker claims the run, because only the
    live turn knows what it inherited: a completion wake or another delegated
    run holds no human row of its own, and re-reading it later would find
    nothing. A resumed run answers to the request that started the delegation
    as well as to the one that resumed it, so the earlier run's recorded request
    comes first -- but only when the resuming turn's own request qualifies, so a
    resume from an untrusted turn cannot borrow the earlier run's standing.
    """
    text = trigger.originating_request
    metadata = trigger.originating_request_taint_metadata
    if text is None or metadata is None:
        return None
    if prior is None:
        return text, metadata
    prior_text = prior["originating_request"]
    prior_metadata = prior["originating_request_taint_json"]
    if prior_text is None or prior_metadata is None or prior_text == text:
        return text, metadata
    # Joined, the request is only as attributable as its weakest part: a
    # relayed half makes the whole of it the relaying agent's.
    relayed = next(
        (
            candidate
            for candidate in (metadata, prior_metadata)
            if agent_request_source(candidate) is not None
        ),
        None,
    )
    return f"{prior_text}\n\n{text}", relayed or metadata


def _run_originating_definition(
    trigger: TriggerReviewInput, prior: DelegationRunDict | None
) -> StoredDefinition | None:
    """The stored definition a queued run answers to, if its chain has one.

    The resuming turn's own chain comes first. Failing that, a resumed run
    still answers to the definition that started it, but only when the resuming
    turn has a request that qualifies: the same rule by which
    :func:`_run_originating_request` lends the earlier run's request, so a
    resume from an untrusted turn borrows neither.
    """
    if trigger.originating_definition is not None:
        return trigger.originating_definition
    if prior is None or trigger.originating_request is None:
        return None
    return stored_definition_from_json(prior["originating_definition_json"])


def _terminal_delegation_run(run: DelegationRunDict | None) -> bool:
    return run is not None and run["status"] in TERMINAL_DELEGATION_STATUSES


async def _load_delegation_run(
    exec_context: ToolExecutionContext, delegation_id: str
) -> DelegationRunDict | None:
    return await exec_context.db_context.delegation_runs.get_by_delegation_id(
        delegation_id
    )


def _resume_already_in_progress_result(resume_delegation_id: str) -> ToolResult:
    """Error returned when another resume of the same delegation is still running."""
    return ToolResult(
        text=(
            f"Error: Cannot resume delegation '{resume_delegation_id}': a resume of "
            "it is already in progress. Wait for that to finish (you will be "
            "notified) before resuming it again."
        ),
        attachments=None,
    )


def delegation_belongs_to_caller(
    run: DelegationRunDict,
    exec_context: ToolExecutionContext,
    *,
    source_service_id: str | None,
) -> bool:
    """Whether the caller owns this delegated history, including its parent task."""
    return (
        run["conversation_id"] == exec_context.conversation_id
        and run["interface_type"] == exec_context.stored_interface_type()
        and run["user_id"] == exec_context.user_id
        and run["source_profile_id"] == source_service_id
        and run["source_subconversation_id"] == exec_context.subconversation_id
    )


async def _resolve_resume_subconversation(
    exec_context: ToolExecutionContext,
    *,
    resume_delegation_id: str,
    source_service_id: str,
    target_service_id: str,
) -> tuple[str | None, ToolResult | None]:
    """Resolve a resume reference to the subconversation history to continue.

    Returns ``(subconversation_id, None)`` when the prior run can be resumed, or
    ``(None, error_result)`` describing why it cannot. A resumable run must have
    been created by this exact caller — same conversation, interface, user, source
    profile, and source subconversation — and target the same profile, and have
    reached a terminal state. Rationale for each dimension:

    - user: in a shared conversation, resuming another participant's delegation
      would replay their private, account-scoped history under a different caller.
    - source profile: a different, possibly more privileged, profile (e.g. the
      confirm-gated engineer) may have seeded the delegation with context the
      current profile cannot read.
    - source subconversation: one profile can hold several isolated delegated
      histories; matching the caller's ``subconversation_id`` keeps a resume tied
      to the same parent task, so an unrelated sibling task cannot pull in its
      history.
    - target profile: delegated history is scoped by both subconversation and
      profile, so a cross-profile resume would silently load nothing.
    - terminal: an in-flight run cannot be appended to.

    The lookup uses the live database context (as ``get_delegation_status`` does)
    so a prior run committed by an earlier turn is visible. A run that is not the
    caller's own is reported as not found rather than as a permission error, so its
    existence is not disclosed to a caller that may not be entitled to know about
    it.
    """
    prior_run = await exec_context.db_context.delegation_runs.get_by_delegation_id(
        resume_delegation_id
    )
    if prior_run is None or not delegation_belongs_to_caller(
        prior_run, exec_context, source_service_id=source_service_id
    ):
        return None, ToolResult(
            text=(
                f"Error: Cannot resume delegation '{resume_delegation_id}': no such "
                "delegation reference in this conversation. Use list_delegations to "
                "find a valid reference."
            ),
            attachments=None,
        )
    if prior_run["target_service_id"] != target_service_id:
        return None, ToolResult(
            text=(
                f"Error: Cannot resume delegation '{resume_delegation_id}': it was "
                f"delegated to '{prior_run['target_service_id']}', not "
                f"'{target_service_id}'. Resume with the same target_service_id."
            ),
            attachments=None,
        )
    if prior_run["status"] not in TERMINAL_DELEGATION_STATUSES:
        return None, ToolResult(
            text=(
                f"Error: Cannot resume delegation '{resume_delegation_id}': it is "
                f"still {prior_run['status']}. Wait for it to finish (you will be "
                "notified) before resuming it."
            ),
            attachments=None,
        )
    resumed_subconversation_id = delegated_subconversation_id(prior_run)
    # Serialize resumes: two runs sharing a subconversation would interleave
    # messages and tool side effects in the same delegated history. This preflight
    # gives a clean early error for the common sequential case; the unique
    # active-subconversation index is the atomic backstop that closes the
    # check-then-insert race (see the run-creation handling below).
    if await exec_context.db_context.delegation_runs.has_active_run_for_subconversation(
        conversation_id=exec_context.conversation_id,
        subconversation_id=resumed_subconversation_id,
    ):
        return None, _resume_already_in_progress_result(resume_delegation_id)
    return resumed_subconversation_id, None


async def _wait_for_delegation_run(
    exec_context: ToolExecutionContext,
    *,
    delegation_id: str,
    wait_seconds: float,
) -> DelegationRunDict | None:
    if wait_seconds <= 0:
        return await _load_delegation_run(exec_context, delegation_id)

    deadline = asyncio.get_running_loop().time() + wait_seconds
    poll_seconds = _delegation_status_poll_seconds(exec_context)
    while True:
        run = await _load_delegation_run(exec_context, delegation_id)
        if _terminal_delegation_run(run):
            return run

        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            return run
        await asyncio.sleep(min(poll_seconds, remaining))


async def _delegated_attachment_refs(
    exec_context: ToolExecutionContext,
    *,
    target_service_id: str,
    response_attachment_ids: list[str],
) -> list[ToolAttachment] | None:
    if not response_attachment_ids or not exec_context.attachment_registry:
        return None

    try:
        metadata_by_id = await exec_context.attachment_registry.get_attachments(
            exec_context.db_context,
            response_attachment_ids,
            acting_user_id=exec_context.user_id,
        )
    except Exception:
        logger.exception(
            "Error fetching delegated attachment metadata for %s",
            response_attachment_ids,
        )
        metadata_by_id = {}

    delegated_attachments: list[ToolAttachment] = []
    for attachment_id in response_attachment_ids:
        att_metadata = metadata_by_id.get(attachment_id)
        if att_metadata is None:
            logger.warning(
                "Could not fetch metadata for delegated attachment %s",
                attachment_id,
            )
        delegated_attachments.append(
            ToolAttachment(
                mime_type=att_metadata.mime_type
                if att_metadata
                else "application/octet-stream",
                content=None,
                attachment_id=attachment_id,
                description=(att_metadata.description if att_metadata else None)
                or f"Attachment from delegated service '{target_service_id}'",
            )
        )

    logger.info(
        "Propagating %d attachment(s) from delegated service",
        len(delegated_attachments),
    )
    return delegated_attachments


async def _completed_delegation_result(
    exec_context: ToolExecutionContext,
    *,
    target_service_id: str,
    run: DelegationRunDict,
) -> ToolResult:
    final_text_reply = run["result_text"]
    response_attachment_ids = run["result_attachment_ids_json"] or []

    delegated_attachments = await _delegated_attachment_refs(
        exec_context,
        target_service_id=target_service_id,
        response_attachment_ids=response_attachment_ids,
    )

    if not final_text_reply:
        logger.info(
            "Delegated service '%s' returned no textual reply.",
            target_service_id,
        )
        return ToolResult(
            text=f"Service '{target_service_id}' processed the request but provided no textual response.",
            attachments=delegated_attachments,
        )

    return ToolResult(text=final_text_reply, attachments=delegated_attachments)


async def _record_browser_brief_review_audit(
    exec_context: ToolExecutionContext,
    *,
    target_service_id: str,
    subconversation_id: str,
    scope: str,
    mode: BrowserBriefReviewMode,
    status: str,
    reason: str,
    latency_ms: float,
    used_fallback: bool,
    is_resume: bool,
    has_attachments: bool,
) -> None:
    """Persist one audit event for an upfront browser delegation brief review."""
    state = (
        exec_context.taint_tracker.snapshot()
        if exec_context.taint_tracker is not None
        else TurnTaintState.empty()
    )
    await exec_context.db_context.taint_audit_events.add(
        event_id=str(uuid.uuid4()),
        event_type="browser_brief_review",
        conversation_id=exec_context.conversation_id,
        turn_id=exec_context.turn_id,
        processing_profile_id=target_service_id,
        subconversation_id=subconversation_id,
        tool_name="delegate_to_service",
        tool_call_id=exec_context.tool_call_id,
        sink_class=None,
        max_tier=state.max_tier.config_value,
        result_tier=None,
        sources=taint_audit_sources(state),
        requested_outcome="browser_brief_review",
        effective_outcome=mode.value,
        mode=None,
        reason=reason,
        arguments_summary=None,
        artifact_id=None,
        review_verdict=mode.value,
        review_status=status,
        review_latency_ms=float(latency_ms),
        review_context={
            "delegating_contexts": ["browser_brief_review"],
            "allowed_verdicts": [
                BrowserBriefReviewMode.CHECKED.value,
                BrowserBriefReviewMode.UNCHECKED.value,
            ],
            "fallback_verdict": BrowserBriefReviewMode.CHECKED.value,
            "browser_scope": scope,
            "is_resume": is_resume,
            "has_attachments": has_attachments,
            "used_fallback": used_fallback,
            "total_source_count": state.total_source_count,
            "distinct_source_count": state.distinct_source_count,
            "omitted_source_count": state.omitted_source_count,
        },
    )


async def review_browser_delegation_brief(
    exec_context: ToolExecutionContext,
    *,
    target_service: object,
    source_service_id: str | None,
    target_service_id: str,
    subconversation_id: str,
    brief_text: str,
    has_attachments: bool,
    is_resume: bool,
) -> None:
    """Decide upfront whether a delegated browser session runs checked or unchecked.

    Never blocks the delegation and never prompts a human. Fails closed to
    ``checked`` on any missing reviewer, disabled toggle, attachment, error,
    timeout, malformed output, exhausted review budget, or post-restart resume.
    """
    if target_service_id not in BROWSER_BRIEF_REVIEW_PROFILES:
        return
    service_config = getattr(target_service, "service_config", None)
    if getattr(service_config, "include_aggregated_context", False):
        return
    parent_service = getattr(exec_context, "processing_service", None)
    app_config = getattr(parent_service, "app_config", None)
    handoff = getattr(app_config, "browser_handoff_config", None)
    if handoff is not None and target_service_id in handoff.autofill_capable_profiles:
        return

    if await continues_parent_browser_tab(
        exec_context,
        parent_service,
        source_service_id,
        target_service_id,
    ):
        if has_attachments:
            parent_scope = await browser_scope_key(exec_context)
            mark_browser_scope_checked(parent_scope)
        return

    scope = f"{exec_context.conversation_id or 'default'}/{subconversation_id}"

    # Local import: infrastructure imports tool modules transitively.
    from family_assistant.tools.infrastructure import (  # noqa: PLC0415
        TaintTrackingToolsProvider,
        find_provider_by_type,
    )

    target_tools_provider = getattr(target_service, "tools_provider", None)
    taint_provider = (
        find_provider_by_type(target_tools_provider, TaintTrackingToolsProvider)
        if target_tools_provider is not None
        else None
    )
    review_config = taint_provider.review_config if taint_provider is not None else None
    reviewer = taint_provider.tool_call_reviewer if taint_provider is not None else None

    if review_config is not None and not review_config.browser_brief_review_enabled:
        mark_browser_scope_checked(scope)
        await _record_browser_brief_review_audit(
            exec_context,
            target_service_id=target_service_id,
            subconversation_id=subconversation_id,
            scope=scope,
            mode=BrowserBriefReviewMode.CHECKED,
            status=ToolCallReviewStatus.DISABLED_FALLBACK.value,
            reason=(
                "Browser brief review is disabled; browser session runs in "
                "checked mode."
            ),
            latency_ms=0,
            used_fallback=True,
            is_resume=is_resume,
            has_attachments=has_attachments,
        )
        return

    if is_resume and not is_browser_scope_unchecked(scope):
        # Already checked, or the application restarted while history persisted:
        # fail closed without invoking the reviewer.
        mark_browser_scope_checked(scope)
        return

    if has_attachments:
        mark_browser_scope_checked(scope)
        await _record_browser_brief_review_audit(
            exec_context,
            target_service_id=target_service_id,
            subconversation_id=subconversation_id,
            scope=scope,
            mode=BrowserBriefReviewMode.CHECKED,
            status="attachment_forced_checked",
            reason="Delegation carries attachments; browser session runs in checked mode.",
            latency_ms=0,
            used_fallback=False,
            is_resume=is_resume,
            has_attachments=True,
        )
        return

    if reviewer is None:
        mark_browser_scope_checked(scope)
        await _record_browser_brief_review_audit(
            exec_context,
            target_service_id=target_service_id,
            subconversation_id=subconversation_id,
            scope=scope,
            mode=BrowserBriefReviewMode.CHECKED,
            status=ToolCallReviewStatus.DISABLED_FALLBACK.value,
            reason="Tool-call reviewer is not configured; browser session runs in checked mode.",
            latency_ms=0,
            used_fallback=True,
            is_resume=is_resume,
            has_attachments=False,
        )
        return

    budget_exhausted = (
        review_config is not None
        and exec_context.tool_call_review_state.review_count
        >= review_config.max_reviews_per_turn
    )
    if not budget_exhausted:
        exec_context.tool_call_review_state.review_count += 1

    result = await reviewer.review_browser_brief(
        brief_text,
        budget_exhausted=budget_exhausted,
    )
    if is_resume:
        if result.mode is BrowserBriefReviewMode.CHECKED:
            mark_browser_scope_checked(scope)
    else:
        initialize_browser_session_review_mode(scope, result.mode.value)

    await _record_browser_brief_review_audit(
        exec_context,
        target_service_id=target_service_id,
        subconversation_id=subconversation_id,
        scope=scope,
        mode=result.mode,
        status=result.status.value,
        reason=result.reason,
        latency_ms=result.latency_ms,
        used_fallback=result.used_fallback,
        is_resume=is_resume,
        has_attachments=False,
    )


async def _synchronous_delegation_result(
    exec_context: ToolExecutionContext,
    *,
    target_service: Any,  # noqa: ANN401 - target is a registry-resolved processing service
    target_service_id: str,
    content_parts: list[ContentPartDict],
    model_selection: ResolvedModelSelection,
) -> ToolResult:
    """Run a delegated request inline and return its result as a tool result.

    This is the pre-async (synchronous) delegation path, kept behind the
    ``async_delegation_enabled`` flag so async profile delegation can be disabled
    at runtime: the target profile runs in-process within this tool call, with no
    durable delegation run, worker handoff, or completion notification.

    This path always mints a fresh subconversation. Resuming a prior delegation is
    rejected before reaching here (see ``delegate_to_service_tool``) because,
    without a durable run row, it cannot atomically claim the resumed history
    against concurrent runs via the active-subconversation unique index.
    """
    subconversation_id = str(uuid.uuid4())
    logger.info(
        "Delegating request to service profile '%s' synchronously with %d content "
        "parts (subconversation_id=%s)",
        target_service_id,
        len(content_parts),
        subconversation_id,
    )
    # This path mints a subconversation with no delegation-run row, so a child
    # turn cannot find its way back to a parent run. An authenticated-site
    # session therefore has to be handed down explicitly: the semantic-to-visual
    # hop runs here (async handoff is off for that profile), and without this
    # the visual worker would resolve no binding and be handed the
    # conversation's ordinary, unconfined browser instead of the authenticated
    # tab it is supposed to share.
    async with (
        _inherited_authenticated_binding(exec_context, subconversation_id),
        delegated_browser_scope(exec_context, subconversation_id, target_service_id),
    ):
        await review_browser_delegation_brief(
            exec_context,
            target_service=target_service,
            source_service_id=exec_context.processing_profile_id,
            target_service_id=target_service_id,
            subconversation_id=subconversation_id,
            brief_text=delegation_brief_text(content_parts),
            has_attachments=any(part.get("type") != "text" for part in content_parts),
            is_resume=False,
        )
        return await _run_synchronous_delegation(
            exec_context,
            target_service=target_service,
            target_service_id=target_service_id,
            content_parts=content_parts,
            model_selection=model_selection,
            subconversation_id=subconversation_id,
        )


@asynccontextmanager
async def _inherited_authenticated_binding(
    exec_context: ToolExecutionContext, subconversation_id: str
) -> AsyncGenerator[None]:
    """Lend this turn's authenticated session to one inline child turn.

    Bound for the child's lifetime only, and released afterwards, so ownership
    still does not fan out: the child borrows the parent's session and never
    outlives it.
    """
    # Local import: browser_backend imports the tools package transitively.
    from family_assistant.tools.browser_backend import (  # noqa: PLC0415
        bind_authenticated_session,
        release_borrowed_session,
        resolve_authenticated_binding,
    )

    binding = await resolve_authenticated_binding(exec_context)
    if binding is None:
        yield
        return
    bind_authenticated_session(subconversation_id, binding)
    try:
        yield
    finally:
        release_borrowed_session(subconversation_id)


def delegation_brief_text(content_parts: Sequence[ContentPartDict]) -> str:
    """Extract human-readable brief text from delegated content parts."""
    text_parts = [
        text
        for part in content_parts
        if part.get("type") == "text" and isinstance(text := part.get("text"), str)
    ]
    if text_parts:
        return "\n\n".join(text_parts)
    return json.dumps(list(content_parts), sort_keys=True)


async def _run_synchronous_delegation(
    exec_context: ToolExecutionContext,
    *,
    target_service: Any,  # noqa: ANN401 - target is a registry-resolved processing service
    target_service_id: str,
    content_parts: list[ContentPartDict],
    model_selection: ResolvedModelSelection,
    subconversation_id: str,
) -> ToolResult:
    """Run the inline delegated turn and render its result."""
    try:
        result = await target_service.handle_chat_interaction(
            db_context=exec_context.db_context,
            interface_type=exec_context.stored_interface_type(),
            conversation_id=exec_context.conversation_id,
            trigger_content_parts=content_parts,
            trigger_interface_message_id=None,
            user_name=exec_context.user_name,
            # The delegated turn acts for the same person the delegating turn
            # does, as the queued path already records on its run. Without it
            # the target resolves this request's attachments as an anonymous
            # actor, which sees only ownerless ones -- so an owned file is
            # neither described to the target's routing nor injectable.
            user_id=exec_context.user_id,
            replied_to_interface_id=None,
            chat_interface=exec_context.chat_interface,
            chat_interfaces=exec_context.chat_interfaces,
            confirmation_ui_managers=exec_context.confirmation_ui_managers,
            request_confirmation_callback=exec_context.request_confirmation_callback,
            subconversation_id=subconversation_id,
            initial_taint_sources=_taint_sources_from_metadata(
                current_taint_metadata(exec_context)
            ),
            tool_call_review_trigger=await _delegation_review_trigger(
                exec_context,
                definition=delegation_brief_text(content_parts),
            ),
            model_selection=model_selection,
        )
    except Exception as e:
        logger.exception(
            f"Failed to delegate request to service '{target_service_id}': {e}"
        )
        await _merge_delegated_result_taint(
            exec_context,
            target_service_id=target_service_id,
            subconversation_id=subconversation_id,
            parent_taint_metadata=None,
        )
        return ToolResult(
            text=f"Error: Failed to delegate task to service '{target_service_id}'. Details: {e}",
            attachments=None,
        )

    # The delegate was seeded with this turn's taint, so its rows already
    # carry the caller's state.
    await _merge_delegated_result_taint(
        exec_context,
        target_service_id=target_service_id,
        subconversation_id=subconversation_id,
        parent_taint_metadata=None,
    )
    if result.error_traceback:
        logger.error(
            "Delegated service '%s' returned an error: %s",
            target_service_id,
            result.error_traceback,
        )
        detail = (
            short_error_summary(result.error_traceback)
            or "An error occurred during processing."
        )
        return ToolResult(
            text=f"Error from '{target_service_id}' service: {detail}",
            attachments=None,
        )

    final_text_reply = result.text_reply
    delegated_attachments = await _delegated_attachment_refs(
        exec_context,
        target_service_id=target_service_id,
        response_attachment_ids=result.attachment_ids or [],
    )
    if not final_text_reply:
        logger.info(
            "Delegated service '%s' returned no textual reply.",
            target_service_id,
        )
        return ToolResult(
            text=f"Service '{target_service_id}' processed the request but provided no textual response.",
            attachments=delegated_attachments,
        )
    return ToolResult(text=final_text_reply, attachments=delegated_attachments)


async def delegated_result_taint_metadata(
    db_context: DatabaseExecutor,
    *,
    target_service_id: str,
    interface_type: str,
    conversation_id: str,
    subconversation_id: str,
    parent_taint_metadata: TaintMetadata | None,
) -> TaintMetadata:
    """Taint for a delegated turn's *result*, as the caller receives it.

    The delegated turn may have read untrusted content even when the caller was
    trusted, and a trusted delegate returns nothing the caller did not already
    hold, so the result carries the delegate's OWN accumulated taint -- the
    merged stamps of the rows persisted in its subconversation -- with the
    caller's taint folded in (max wins). When the delegate left no stamped row
    behind, the result's provenance is unknown and it is treated as
    unknown_external rather than as the caller's state. That is the normal case
    for a pollable target (a remote A2A agent, an Interactions API agent), whose
    reads happen outside this application, so the source names the target: the
    audit then attributes the taint to that agent rather than to a gap.
    """
    result_metadata = (
        await db_context.message_history.get_merged_taint_metadata_for_subconversation(
            interface_type=interface_type,
            conversation_id=conversation_id,
            subconversation_id=subconversation_id,
        )
    )
    if result_metadata is None:
        merged = TurnTaintState.empty().add_source(
            TaintSource(
                source_type=TaintSourceType.TOOL_OUTPUT,
                source_id=f"delegate_to_service:{target_service_id}",
                tier=SourceTrustTier.UNKNOWN_EXTERNAL,
                labels=frozenset(),
                reason=(
                    f"Result of delegation to '{target_service_id}', which left "
                    "no message history here: its reads happened outside this "
                    "application (a remote or provider-hosted agent) or it failed "
                    "before persisting any. Treated as unknown external."
                ),
            )
        )
    else:
        merged = TurnTaintState.from_metadata(
            result_metadata, preserve_origin=True
        ).with_sensitive_reads_from(result_metadata)

    if parent_taint_metadata is not None:
        merged = merge_taint_state_origins(
            merged,
            TurnTaintState.from_metadata(parent_taint_metadata, preserve_origin=True),
            reason="Parent delegation taint max_tier exceeded retained source summaries.",
        )
    return merged.to_metadata()


async def delegation_run_result_taint_metadata(
    db_context: DatabaseExecutor,
    run: DelegationRunDict,
) -> TaintMetadata:
    """Taint for the result of a durable delegation run."""
    return await delegated_result_taint_metadata(
        db_context,
        target_service_id=run["target_service_id"],
        interface_type=run["interface_type"],
        conversation_id=run["conversation_id"],
        subconversation_id=delegated_subconversation_id(run),
        parent_taint_metadata=run["taint_state_json"],
    )


async def _merge_delegation_runs_taint(
    exec_context: ToolExecutionContext, runs: Iterable[DelegationRunDict]
) -> None:
    """Raise this turn's taint by what each run's summary carries.

    A terminal run's summary carries delegate output (``result_text`` or
    ``error``), so it is graded as its delivered notification is: polling a run
    carries the same taint as being told its result. A queued or running run
    shows only the request, which the caller composed under the taint recorded
    on the run.
    """
    if exec_context.taint_tracker is None:
        return
    for run in runs:
        if run["status"] in TERMINAL_DELEGATION_STATUSES:
            metadata = await delegation_run_result_taint_metadata(
                exec_context.db_context, run
            )
        elif run["taint_state_json"] is not None:
            metadata = run["taint_state_json"]
        else:
            continue
        merge_taint_state_into_tracker(
            exec_context.taint_tracker,
            TurnTaintState.from_metadata(
                metadata, preserve_origin=True
            ).with_sensitive_reads_from(metadata),
        )


async def _merge_delegated_result_taint(
    exec_context: ToolExecutionContext,
    *,
    target_service_id: str,
    subconversation_id: str,
    parent_taint_metadata: TaintMetadata | None,
) -> None:
    """Raise this turn's taint by what the delegate's result carries back."""
    if exec_context.taint_tracker is None:
        return
    metadata = await delegated_result_taint_metadata(
        exec_context.db_context,
        target_service_id=target_service_id,
        interface_type=exec_context.stored_interface_type(),
        conversation_id=exec_context.conversation_id,
        subconversation_id=subconversation_id,
        parent_taint_metadata=parent_taint_metadata,
    )
    merge_taint_state_into_tracker(
        exec_context.taint_tracker,
        TurnTaintState.from_metadata(
            metadata, preserve_origin=True
        ).with_sensitive_reads_from(metadata),
    )


def short_error_summary(error: str | None) -> str | None:
    """Return the last non-blank line of an error, or ``None`` if there is none.

    Delegated-run errors may be full tracebacks or whitespace-only strings; this
    guards against ``IndexError`` from ``splitlines()[-1]`` on blank input.
    """
    if not error:
        return None
    lines = [line for line in error.strip().splitlines() if line.strip()]
    return lines[-1] if lines else None


def _failed_delegation_result(
    *, target_service_id: str, run: DelegationRunDict
) -> ToolResult:
    """Surface a concise failure detail and how to retrieve the full status."""
    detail = short_error_summary(run["error"]) or "An error occurred during processing."
    return ToolResult(
        text=(
            f"Error from '{target_service_id}' service: {detail}\n"
            f"Reference: {run['delegation_id']} "
            "(call get_delegation_status with this reference for full details)."
        ),
        attachments=None,
        data={
            "delegation_id": run["delegation_id"],
            "target_service_id": target_service_id,
            "status": "failed",
            "error": detail,
        },
    )


async def _mark_delegation_delivered_inline(
    exec_context: ToolExecutionContext, *, delegation_id: str
) -> None:
    """Record that a terminal run was delivered to the caller inline.

    The inline result is returned to the model as the tool output rather than
    posted to the conversation, so ``handed_off_at`` stays NULL and the worker's
    handed-off-gated notification is skipped. Marking ``notified_at`` here stops
    the cleanup sweep's ``find_terminal_unnotified`` backstop from re-delivering
    the same result into the conversation once the run ages past its window.
    """
    await exec_context.db_context.delegation_runs.mark_notified(
        delegation_id=delegation_id,
        result_message_internal_id=None,
        notified_at=_now(exec_context),
    )


async def _inline_delegation_result(
    exec_context: ToolExecutionContext,
    *,
    target_service_id: str,
    run: DelegationRunDict | None,
) -> ToolResult | None:
    """Return an inline tool result if the run is terminal, else ``None``."""
    if run is None:
        return None
    if run["status"] == "completed":
        logger.info(
            "Delegated service '%s' completed inline for %s.",
            target_service_id,
            run["delegation_id"],
        )
        result = await _completed_delegation_result(
            exec_context,
            target_service_id=target_service_id,
            run=run,
        )
    elif run["status"] == "failed":
        logger.error(
            "Delegated service '%s' failed inline for %s: %s",
            target_service_id,
            run["delegation_id"],
            run["error"],
        )
        result = _failed_delegation_result(target_service_id=target_service_id, run=run)
    else:
        return None

    await _merge_delegated_result_taint(
        exec_context,
        target_service_id=target_service_id,
        subconversation_id=delegated_subconversation_id(run),
        parent_taint_metadata=run["taint_state_json"],
    )
    await _mark_delegation_delivered_inline(
        exec_context, delegation_id=run["delegation_id"]
    )
    return result


def _delegation_reference_text(
    *,
    delegation_id: str,
    target_service_id: str,
    status: str,
    voice_session: bool = False,
) -> str:
    delivery = (
        "When it finishes, the result will be delivered directly to this call's "
        "Chat conversation. The live voice session will not resume speaking "
        "automatically. Tell the user where to find the result. "
        if voice_session
        else "The result will wake this profile automatically when it finishes, "
        "and your follow-up response will be delivered to the conversation. "
    )
    return (
        "Delegation handed off and is now running in the background.\n"
        f"Reference: {delegation_id}\n"
        f"Target profile: {target_service_id}\n"
        f"Status: {status}\n"
        f"{delivery}You do "
        "NOT need to check on it. Let the user know the work is in progress, "
        "then end your turn. Do not call get_delegation_status in a loop to wait "
        "for it; only look it up if the user later asks for an update or you need "
        "the full error detail for a failed delegation."
    )


_PENDING_DELEGATION_NUDGE = (
    "This delegation is still running. You will be notified automatically in this "
    "conversation when it finishes, so do not poll in a loop — end your turn instead."
)


def _pending_delegation_nudge(origin_interfaces: Iterable[str | None]) -> str:
    origins = set(origin_interfaces)
    if origins == {"voice"}:
        return (
            "This delegation is still running. Its follow-up will appear in this "
            "call's Chat conversation when it finishes. Do not poll in a loop."
        )
    if "voice" in origins:
        return (
            "These delegations are still running. Voice-origin results will appear "
            "directly in this Chat conversation; other results will wake their source "
            "profile. Do not poll in a loop."
        )
    return _PENDING_DELEGATION_NUDGE


def _has_pending_delegation(summaries: Iterable[DelegationRunSummary]) -> bool:
    return any(
        summary["status"] not in TERMINAL_DELEGATION_STATUSES for summary in summaries
    )


def _format_delegation_summary(summary: DelegationRunSummary) -> str:
    return json.dumps(summary, indent=2, default=str)


@dataclass(frozen=True)
class _QueuedDelegation:
    delegation_id: str
    target_service_id: str
    wait_seconds: float
    subconversation_id: str


@dataclass(frozen=True)
class StartedDelegation:
    """A delegated run that exists durably but has not been awaited yet.

    The seam trusted orchestration needs: a caller that must do something with
    the run *between* persisting it and waiting on it -- the authenticated-site
    tool binds its browser session to the run's subconversation there -- cannot
    use `delegate_to_service_tool`, which does both in one call.
    """

    delegation_id: str
    target_service_id: str
    subconversation_id: str
    wait_seconds: float


def resolve_delegation_target(
    exec_context: ToolExecutionContext,
    target_service_id: str,
    *,
    tool_name: str = "delegate_to_service",
) -> tuple[DelegatableService | None, str | None, ToolResult | None]:
    """Resolve the target and enforce its source-profile delegation boundary."""
    processing_service = exec_context.processing_service
    if not processing_service or not processing_service.processing_services_registry:
        logger.error(
            "Processing services registry not available in the current execution context."
        )
        return (
            None,
            None,
            ToolResult(
                text="Error: Service registry is not available to delegate the task.",
                attachments=None,
            ),
        )

    target_service = processing_service.processing_services_registry.get(
        target_service_id
    )
    if not target_service:
        logger.error(
            "Target service profile ID '%s' not found in the registry.",
            target_service_id,
        )
        return (
            None,
            None,
            ToolResult(
                text=f"Error: Target service profile '{target_service_id}' not found.",
                attachments=None,
            ),
        )

    # A delegated turn runs in a subconversation and keeps the telephone
    # interface type, so only the call's own turn is limited; the target it
    # hands off to may delegate onward.
    live_targets = (
        processing_service.app_config.gemini_live_config.tools.delegation_targets
        if exec_context.interface_type in LIVE_INTERFACE_TYPES
        and exec_context.subconversation_id is None
        else None
    )
    if live_targets is not None and target_service_id not in live_targets:
        return (
            None,
            None,
            ToolResult(
                text=(
                    f"Error: A call can delegate only to {', '.join(live_targets)}, "
                    f"not '{target_service_id}'. Delegate to one of those; it can "
                    "hand the work on from there."
                ),
                attachments=None,
            ),
        )

    source_service_id = processing_service.service_config.id
    allowed_sources = getattr(
        target_service.service_config,
        "allowed_delegation_sources",
        None,
    )
    if allowed_sources is not None and source_service_id not in allowed_sources:
        logger.warning(
            "Delegation from '%s' to '%s' blocked by target allowed_delegation_sources.",
            source_service_id,
            target_service_id,
        )
        return (
            None,
            None,
            ToolResult(
                text=(
                    f"Error: Tool '{tool_name}' is not allowed. "
                    f"Profile '{source_service_id}' is not permitted to delegate "
                    f"to '{target_service_id}'."
                ),
                attachments=None,
            ),
        )
    return target_service, source_service_id, None


async def _resolve_requested_subconversation(
    exec_context: ToolExecutionContext,
    *,
    resume_delegation_id: str | None,
    source_service_id: str,
    target_service_id: str,
) -> tuple[str | None, str | None, ToolResult | None]:
    """Normalize a resume reference and validate the history it selects."""
    normalized_delegation_id = (resume_delegation_id or "").strip() or None
    if normalized_delegation_id is None:
        return None, None, None
    subconversation_id, error = await _resolve_resume_subconversation(
        exec_context,
        resume_delegation_id=normalized_delegation_id,
        source_service_id=source_service_id,
        target_service_id=target_service_id,
    )
    return normalized_delegation_id, subconversation_id, error


def _durable_authorization_matches(
    durable_authorization: ToolConfirmationAuthorization | None,
    effective_arguments: dict[str, object],
) -> bool:
    if durable_authorization is None:
        return False
    if durable_authorization.tool_name != "delegate_to_service":
        return False
    if not {"target_service_id", "user_request"}.issubset(
        durable_authorization.tool_args
    ):
        return False

    for key, value in durable_authorization.tool_args.items():
        if key not in effective_arguments:
            return False
        normalized_value = value
        if key == "resume_delegation_id" and isinstance(value, str):
            normalized_value = value.strip() or None
        if normalized_value != effective_arguments[key]:
            return False
    return True


def _confirmation_tool_arguments(
    *,
    target_service_id: str,
    user_request: str,
    confirm_delegation: bool,
    attachment_ids: list[str] | None,
    resume_delegation_id: str | None,
    model_tier: str | None,
) -> ToolArguments:
    arguments: ToolArguments = {
        "target_service_id": target_service_id,
        "user_request": user_request,
        "confirm_delegation": confirm_delegation,
    }
    if attachment_ids is not None:
        arguments["attachment_ids"] = attachment_ids
    if resume_delegation_id is not None:
        arguments["resume_delegation_id"] = resume_delegation_id
    if model_tier is not None:
        # Only when set, so a stored approval from before tier selection still
        # matches a call that names no tier. `_durable_authorization_matches`
        # requires every stored argument to be present and equal in the
        # effective ones, so an approval that carries a tier can only be
        # re-used by a call at that same tier.
        arguments["model_tier"] = model_tier
    return arguments


async def _request_delegation_confirmation(
    exec_context: ToolExecutionContext,
    *,
    target_service_id: str,
    call_id: str,
    tool_args: ToolArguments,
) -> ConfirmationOutcome | ToolResult:
    callback = exec_context.request_confirmation_callback
    assert callback is not None
    try:
        return await callback(
            interface_type=exec_context.interface_type,
            conversation_id=exec_context.conversation_id,
            turn_id=exec_context.turn_id,
            tool_name="delegate_to_service",
            call_id=call_id,
            tool_args=tool_args,
            timeout_seconds=delegation_tools_config(
                exec_context
            ).confirmation_timeout_seconds,
            context=exec_context,
        )
    except TimeoutError:
        logger.warning(
            "Confirmation for delegating to '%s' timed out.", target_service_id
        )
        return ToolResult(
            text=f"Error: Confirmation timed out for delegating to '{target_service_id}'.",
            attachments=None,
        )
    except Exception as error:
        logger.exception(
            "Error during confirmation for delegating to '%s': %s",
            target_service_id,
            error,
        )
        return ToolResult(
            text=f"Error during confirmation for delegating to '{target_service_id}': {error}",
            attachments=None,
        )


async def _confirm_delegation_if_required(
    exec_context: ToolExecutionContext,
    *,
    target_service_id: str,
    user_request: str,
    confirm_delegation: bool,
    attachment_ids: list[str] | None,
    handoff_after_seconds: float | None,
    delivery_hint: Literal["auto", "background"],
    resume_delegation_id: str | None,
    model_tier: str | None,
) -> ToolResult | None:
    """Apply the delegation's durable authorization and confirmation gate."""
    if not confirm_delegation:
        return None

    confirmation_tool_args = _confirmation_tool_arguments(
        target_service_id=target_service_id,
        user_request=user_request,
        confirm_delegation=confirm_delegation,
        attachment_ids=attachment_ids,
        resume_delegation_id=resume_delegation_id,
        model_tier=model_tier,
    )
    durable_authorization = exec_context.tool_confirmation_authorization
    durable_authorization_matches = _durable_authorization_matches(
        durable_authorization,
        {
            "target_service_id": target_service_id,
            "user_request": user_request,
            "confirm_delegation": confirm_delegation,
            "attachment_ids": attachment_ids,
            "handoff_after_seconds": handoff_after_seconds,
            "delivery_hint": delivery_hint,
            "resume_delegation_id": resume_delegation_id,
            "model_tier": model_tier,
        },
    )
    matched_authorization = (
        durable_authorization if durable_authorization_matches else None
    )
    if matched_authorization is not None:
        confirmation_tool_args = dict(matched_authorization.tool_args)
        if matched_authorization.consumed:
            logger.info(
                "Durable approval already satisfied confirmation for exact "
                "delegate_to_service call %s",
                matched_authorization.call_id,
            )
            return None

    callback = exec_context.request_confirmation_callback
    if not callback:
        logger.error(
            "Confirmation required for delegating to '%s', but no confirmation "
            "callback is available. Aborting delegation.",
            target_service_id,
        )
        return ToolResult(
            text=f"Error: Confirmation required to delegate to '{target_service_id}', but no confirmation mechanism is available.",
            attachments=None,
        )

    call_id = (
        matched_authorization.call_id
        if matched_authorization is not None
        else f"delegate_to_service_{uuid.uuid4()}"
    )
    confirmation_outcome = await _request_delegation_confirmation(
        exec_context,
        target_service_id=target_service_id,
        call_id=call_id,
        tool_args=confirmation_tool_args,
    )
    if isinstance(confirmation_outcome, ToolResult):
        return confirmation_outcome
    if confirmation_outcome.kind == "approved":
        return None
    _merge_confirmed_delegation_taint(exec_context, confirmation_outcome)
    return _delegation_confirmation_outcome_result(
        target_service_id,
        confirmation_outcome,
    )


def _merge_confirmed_delegation_taint(
    exec_context: ToolExecutionContext, outcome: ConfirmationOutcome
) -> None:
    """Raise this turn's taint by a delegation that ran after confirmation.

    The confirmation executor records the executed run's taint on the outcome.
    A completed or failed outcome without it carries a delegate's output of
    unknown provenance, so it is treated as unknown_external.
    """
    if exec_context.taint_tracker is None:
        return
    metadata = outcome.taint_metadata
    if metadata is None:
        if outcome.kind not in {"completed", "failed"}:
            return
        metadata = unknown_external_taint_metadata(
            "Confirmed delegation result taint unavailable; conservatively "
            "treated as unknown external."
        )
    merge_taint_state_into_tracker(
        exec_context.taint_tracker,
        TurnTaintState.from_metadata(metadata, preserve_origin=True),
    )


async def delegation_content_parts(
    exec_context: ToolExecutionContext,
    *,
    target_service_id: str,
    user_request: str,
    attachment_ids: list[str] | None,
) -> tuple[list[ContentPartDict], ToolResult | None]:
    """Build delegated content after validating attachment ownership.

    Returns the content parts and any refusal. The parts carry each attachment
    as a reference: what the target's classifier is told about it is resolved
    from that reference on the target's side, alongside every other ingress
    that hands a turn a file it can only name.
    """
    content_parts: list[ContentPartDict] = [text_content(user_request)]
    if not attachment_ids:
        return content_parts, None
    if not exec_context.attachment_registry:
        logger.warning(
            "Attachment IDs provided but AttachmentRegistry not available - ignoring attachments"
        )
        return content_parts, None

    found = await exec_context.attachment_registry.get_attachments(
        exec_context.db_context,
        attachment_ids,
        acting_user_id=exec_context.user_id,
    )
    missing = [
        attachment_id for attachment_id in attachment_ids if attachment_id not in found
    ]
    if missing:
        return (
            content_parts,
            ToolResult(
                text=(
                    f"Error: Cannot delegate to '{target_service_id}': "
                    f"attachment(s) {', '.join(missing)} do not exist or "
                    "belong to another user."
                ),
                attachments=None,
            ),
        )
    content_parts.extend(
        attachment_content(attachment_id) for attachment_id in attachment_ids
    )
    return content_parts, None


async def _synchronous_result_if_required(
    exec_context: ToolExecutionContext,
    *,
    target_service: DelegatableService,
    target_service_id: str,
    content_parts: list[ContentPartDict],
    resume_delegation_id: str | None,
    resumed_subconversation_id: str | None,
    model_selection: ResolvedModelSelection,
) -> ToolResult | None:
    """Run inline when async delivery cannot be used, rejecting unsafe resumes."""
    if not (
        exec_context.in_script
        or not delegation_tools_config(exec_context).async_delegation_enabled
    ):
        return None
    if resumed_subconversation_id is not None:
        return ToolResult(
            text=(
                f"Error: Cannot resume delegation '{resume_delegation_id}' here: "
                "resuming is only supported for asynchronous delegations. This "
                "call runs synchronously (inside a script, or async delegation is "
                "disabled). Start a fresh delegation instead (omit "
                "resume_delegation_id)."
            ),
            attachments=None,
        )
    return await _synchronous_delegation_result(
        exec_context,
        target_service=target_service,
        target_service_id=target_service_id,
        content_parts=content_parts,
        model_selection=model_selection,
    )


async def _enqueue_delegation(
    exec_context: ToolExecutionContext,
    *,
    source_service_id: str,
    target_service_id: str,
    user_request: str,
    content_parts: list[ContentPartDict],
    handoff_after_seconds: float | None,
    delivery_hint: Literal["auto", "background"],
    resume_delegation_id: str | None,
    subconversation_id: str,
    model_selection: ResolvedModelSelection,
    prepare_run: Callable[[DatabaseTransaction, str, str], Awaitable[None]]
    | None = None,
) -> _QueuedDelegation | ToolResult:
    """Atomically persist a delegated run and its task, including resume claims.

    ``subconversation_id`` is allocated by the caller rather than here, because
    the target is routed against the history that id selects before the run
    exists; minting it here would route one history and run another.
    """
    delegation_id = f"delegation_{uuid.uuid4().hex}"
    task_id = f"{DELEGATED_PROFILE_RUN_TASK_TYPE}_{uuid.uuid4().hex}"
    wait_seconds = _resolve_handoff_wait_seconds(
        exec_context,
        handoff_after_seconds,
        delivery_hint,
    )
    taint_state_json = current_taint_metadata(exec_context)
    review_record = await delegated_run_review_record(
        exec_context,
        request=user_request,
        resume_delegation_id=resume_delegation_id,
    )

    logger.info(
        "Enqueuing delegated request to service profile '%s' with %d content parts "
        "(delegation_id=%s, subconversation_id=%s, wait_seconds=%.2f)",
        target_service_id,
        len(content_parts),
        delegation_id,
        subconversation_id,
        wait_seconds,
    )

    async def _enqueue_delegated_run(txn: DatabaseTransaction) -> None:
        await txn.delegation_runs.create_run({
            "delegation_id": delegation_id,
            "task_id": task_id,
            "source_profile_id": source_service_id,
            "target_service_id": target_service_id,
            "interface_type": exec_context.stored_interface_type(),
            "origin_interface_type": exec_context.interface_type,
            "conversation_id": exec_context.conversation_id,
            "user_id": exec_context.user_id,
            "user_name": exec_context.user_name,
            "source_turn_id": exec_context.turn_id,
            "source_subconversation_id": exec_context.subconversation_id,
            "subconversation_id": subconversation_id,
            "request_text": user_request,
            "content_parts_json": content_parts,
            "taint_state_json": taint_state_json,
            # Frozen here rather than re-resolved by the worker: a restart or a
            # configuration deployment between enqueue and execution must not
            # change the models of a run that was already authorized.
            "model_selection_json": model_selection.to_json(),
            **review_record,
        })
        if prepare_run is not None:
            await prepare_run(txn, delegation_id, subconversation_id)
        await txn.tasks.enqueue(
            task_id=task_id,
            task_type=DELEGATED_PROFILE_RUN_TASK_TYPE,
            payload={
                "delegation_id": delegation_id,
                "interface_type": exec_context.stored_interface_type(),
                "conversation_id": exec_context.conversation_id,
                "user_name": exec_context.user_name,
            },
            max_retries_override=1,
            priority=TaskPriority.INTERACTIVE,
        )

    try:
        await exec_context.db_context.atomic(_enqueue_delegated_run)
    except IntegrityError:
        if resume_delegation_id is not None:
            logger.info(
                "Concurrent resume of delegation %s rejected by the unique "
                "active-subconversation constraint (subconversation=%s).",
                resume_delegation_id,
                subconversation_id,
            )
            return _resume_already_in_progress_result(resume_delegation_id)
        logger.exception(
            "Failed to delegate request to service '%s' due to a constraint violation.",
            target_service_id,
        )
        return ToolResult(
            text=f"Error: Failed to delegate task to service '{target_service_id}'.",
            attachments=None,
        )
    except Exception as error:
        logger.exception(
            "Failed to delegate request to service '%s': %s",
            target_service_id,
            error,
        )
        return ToolResult(
            text=f"Error: Failed to delegate task to service '{target_service_id}'. Details: {error}",
            attachments=None,
        )
    return _QueuedDelegation(
        delegation_id=delegation_id,
        target_service_id=target_service_id,
        wait_seconds=wait_seconds,
        subconversation_id=subconversation_id,
    )


async def _await_or_handoff_delegation(
    exec_context: ToolExecutionContext,
    queued: _QueuedDelegation,
) -> ToolResult:
    """Race-safely return a fast result or hand its delivery to the worker."""
    delegation_id = queued.delegation_id

    async def await_inline_result() -> ToolResult | str:
        run = await _wait_for_delegation_run(
            exec_context,
            delegation_id=delegation_id,
            wait_seconds=queued.wait_seconds,
        )
        inline_result = await _inline_delegation_result(
            exec_context,
            target_service_id=queued.target_service_id,
            run=run,
        )
        if inline_result is not None:
            return inline_result

        handed_off = await exec_context.db_context.delegation_runs.mark_handed_off(
            delegation_id,
            _now(exec_context),
        )
        if not handed_off:
            run = await _load_delegation_run(exec_context, delegation_id)
            inline_result = await _inline_delegation_result(
                exec_context,
                target_service_id=queued.target_service_id,
                run=run,
            )
            if inline_result is not None:
                return inline_result
        return run["status"] if run is not None else "queued"

    try:
        inline_outcome = await await_inline_result()
        if isinstance(inline_outcome, ToolResult):
            return inline_outcome
        run_status = inline_outcome
    except Exception:
        logger.exception(
            "Error awaiting inline result for delegation %s; returning async "
            "reference. Claiming the handoff so the worker delivers the result.",
            delegation_id,
        )
        try:
            await exec_context.db_context.delegation_runs.mark_handed_off(
                delegation_id,
                _now(exec_context),
            )
        except Exception:
            logger.exception(
                "Failed to claim handoff for delegation %s after wait error; the "
                "cleanup sweep is the backstop.",
                delegation_id,
            )
        run_status = "running"

    return ToolResult(
        text=_delegation_reference_text(
            delegation_id=delegation_id,
            target_service_id=queued.target_service_id,
            status=run_status,
            voice_session=exec_context.interface_type == "voice",
        ),
        attachments=None,
        data={
            "delegation_id": delegation_id,
            "target_service_id": queued.target_service_id,
            "status": run_status,
        },
    )


# Tool Definitions
SERVICE_TOOLS_DEFINITION: list[ToolDefinition] = [
    {
        "type": "function",
        "function": {
            "name": "delegate_to_service",
            "description": (
                "Delegates a specific user request to another specialized assistant profile (service) "
                "that might have different tools or capabilities. Use this if the main assistant "
                "cannot handle a request directly or if a specialized profile is more appropriate "
                "for the task. The available service profiles and their descriptions are listed in "
                "your system prompt. Profile-to-profile delegation controls are enforced by the "
                "tool policy engine.\n\n"
                "Returns the delegated service's text response, or — when the work runs long — an "
                "async reference ID. When you get a reference outside voice mode, the result "
                "wakes this profile and your follow-up is delivered to the conversation. In "
                "voice mode, the result is posted directly to the saved Chat conversation without "
                "waking this profile. End your turn instead of polling get_delegation_status in "
                "a loop. Errors are "
                "returned as text (and, for failed async runs, a reference ID you can pass to "
                "get_delegation_status for the full detail).\n\n"
                "Each delegation starts a fresh, isolated conversation with the target profile. To "
                "instead continue a previous finished delegation — so the target profile keeps the "
                "context of that earlier exchange — pass its reference ID as resume_delegation_id "
                "(with the same target_service_id). Use list_delegations to find the reference."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "target_service_id": {
                        "type": "string",
                        "description": "The unique ID of the target service profile to delegate the request to (e.g., 'browser_profile').",
                    },
                    "user_request": {
                        "type": "string",
                        "description": "The specific request, question, or prompt to be processed by the target service.",
                    },
                    "confirm_delegation": {
                        "type": "boolean",
                        "description": "Optional. If true, explicitly ask the user for confirmation before delegating the task. Defaults to false. Policy-level confirmation requirements may also apply.",
                        "default": False,
                    },
                    "attachment_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional list of attachment UUIDs to include with the delegated request. These attachments must be accessible in the current conversation and are passed to the target service for processing -- including a service running on a remote agent, which receives the file itself rather than a reference. Files the service produces come back attached to its result, so you can pass them on or work with them by id.",
                    },
                    "handoff_after_seconds": {
                        "type": "number",
                        "description": "Optional. Override how long to wait for an inline result before returning an async reference. Clamped by service configuration.",
                    },
                    "delivery_hint": {
                        "type": "string",
                        "enum": ["auto", "background"],
                        "description": "Optional. Use 'background' to return an async reference immediately; otherwise 'auto' waits briefly for a fast inline result.",
                        "default": "auto",
                    },
                    "resume_delegation_id": {
                        "type": "string",
                        "description": "Optional. Reference ID of a previous finished delegation (from delegate_to_service or list_delegations) to continue instead of starting a fresh conversation. The target profile resumes that delegation's history and retains its context. Must reference a completed or failed delegation to the same target_service_id in this conversation.",
                    },
                    "model_tier": {
                        "type": "string",
                        "description": "Optional. Run the target on a specific model tier or a specific model, as listed with the target profile in your system prompt. Only values listed there are accepted; omit to use the target's default. A specific model has no fallback: if it is unavailable the delegation fails rather than quietly answering with another model, so several delegations to the same profile at different specific models (for example, to compare independent answers) each come from the model named. A tier changes how carefully the target answers, never its tools, access or confirmations. Name a specific model only when the user asks for one, or for a side-by-side of models' answers (delegate the same request once per model, in parallel, and say which answer came from which).",
                    },
                },
                "required": ["target_service_id", "user_request"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_delegation_status",
            "description": (
                "Returns the status and available result for an asynchronous profile delegation reference. "
                "Use this for references returned by delegate_to_service, not for spawn_worker task IDs. "
                "Set peek to true to also look at a run that is still going: for a coding agent, its "
                "latest steps (commands run, their output, its thinking) and the files in its sandbox. "
                "Peek when the user asks what the delegate is doing or a long run needs checking on; "
                "it only looks and cannot steer or stop the run."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "delegation_id": {
                        "type": "string",
                        "description": "The delegation reference ID returned by delegate_to_service, e.g. delegation_abc123.",
                    },
                    "peek": {
                        "type": "boolean",
                        "description": "Also report what a run still in progress has done so far. Takes a few seconds.",
                        "default": False,
                    },
                },
                "required": ["delegation_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_delegations",
            "description": (
                "Lists recent asynchronous profile delegations for the current conversation, "
                "with a short preview of each request and of each completed result. "
                "Call get_delegation_status for a completed run's full result. "
                "This is distinct from list_worker_tasks, which lists spawn_worker jobs."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "status": {
                        "type": "string",
                        "description": "Optional status filter such as queued, running, completed, or failed.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Optional maximum number of delegation runs to return. Defaults to 10.",
                        "default": 10,
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cancel_delegation",
            "description": (
                "Stops an asynchronous profile delegation that is no longer wanted -- a duplicate, "
                "or one the user has called off -- so its result is never delivered. Works on a "
                "delegation that is queued, running a turn here, or running on a remote agent (such "
                "as coder or research). A running turn stops at once. A remote agent is asked to "
                "stop but may still run to the end; its result is ignored either way. Anything "
                "already done stays done. A delegation waiting on delegations of its own cannot be cancelled "
                "until they finish. Use list_delegations to find the reference. This is distinct "
                "from cancel_worker_task, which stops spawn_worker jobs."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "delegation_id": {
                        "type": "string",
                        "description": "The delegation reference ID to cancel, e.g. delegation_abc123.",
                    },
                },
                "required": ["delegation_id"],
            },
        },
    },
]


# Tool Implementations
async def delegate_to_service_tool(
    exec_context: ToolExecutionContext,
    target_service_id: str,
    user_request: str,
    confirm_delegation: bool = False,
    attachment_ids: list[str] | None = None,
    handoff_after_seconds: float | None = None,
    delivery_hint: Literal["auto", "background"] = "auto",
    resume_delegation_id: str | None = None,
    model_tier: str | None = None,
) -> ToolResult:
    """
    Delegates a user request to another specialized assistant profile (service).

    Args:
        exec_context: The execution context
        target_service_id: ID of the target service profile to delegate to
        user_request: The request text to delegate
        confirm_delegation: Whether to ask for user confirmation
        attachment_ids: Optional list of attachment UUIDs to include with the request
        handoff_after_seconds: Optional per-call handoff timeout override
        delivery_hint: Use background to return an async reference immediately
        resume_delegation_id: Optional reference to a prior finished delegation to
            the same target profile. When set, the delegated profile continues that
            delegation's isolated history instead of starting fresh, so it retains
            the earlier exchange's context.
        model_tier: Optional model tier to run the target on. Only tiers the
            target admits without a confirmation are accepted.

    Returns:
        ToolResult with response text from the target service and any attachments it generated
    """
    logger.info(
        f"Executing delegate_to_service_tool: target='{target_service_id}', request='{user_request[:50]}...', confirm={confirm_delegation}"
    )

    target_service, source_service_id, target_error = resolve_delegation_target(
        exec_context,
        target_service_id,
    )
    if target_error is not None:
        return target_error
    target_service = cast("DelegatableService", target_service)
    source_service_id = cast("str", source_service_id)

    # Resolved against the *target's* eligibility, before the confirmation
    # prompt and before any durable run exists: a tier the target does not
    # admit must not become a question put to the user, nor a queued run that
    # fails when a worker picks it up.
    try:
        model_selection = resolve_model_selection(
            target_service.service_config.tier_eligibility,
            ModelSelectionRequest(tier=model_tier, source="model")
            if model_tier is not None
            else None,
            profile_id=target_service.service_config.id,
        )
    except ModelTierNotPermitted as refusal:
        logger.info(
            "Refusing delegation to '%s' at model tier '%s': %s",
            target_service_id,
            model_tier,
            refusal,
        )
        return ToolResult(text=f"Error: {refusal}", attachments=None)

    (
        resume_delegation_id,
        resumed_subconversation_id,
        resume_error,
    ) = await _resolve_requested_subconversation(
        exec_context,
        resume_delegation_id=resume_delegation_id,
        source_service_id=source_service_id,
        target_service_id=target_service_id,
    )
    if resume_error is not None:
        return resume_error

    confirmation_error = await _confirm_delegation_if_required(
        exec_context,
        target_service_id=target_service_id,
        user_request=user_request,
        confirm_delegation=confirm_delegation,
        attachment_ids=attachment_ids,
        handoff_after_seconds=handoff_after_seconds,
        delivery_hint=delivery_hint,
        resume_delegation_id=resume_delegation_id,
        model_tier=model_tier,
    )
    if confirmation_error is not None:
        return confirmation_error

    content_parts, attachment_error = await delegation_content_parts(
        exec_context,
        target_service_id=target_service_id,
        user_request=user_request,
        attachment_ids=attachment_ids,
    )
    if attachment_error is not None:
        return attachment_error

    synchronous_result = await _synchronous_result_if_required(
        exec_context,
        target_service=target_service,
        target_service_id=target_service_id,
        content_parts=content_parts,
        resume_delegation_id=resume_delegation_id,
        resumed_subconversation_id=resumed_subconversation_id,
        model_selection=model_selection,
    )
    if synchronous_result is not None:
        return synchronous_result

    if delivery_hint not in {"auto", "background"}:
        return ToolResult(
            text="Error: delivery_hint must be 'auto' or 'background'.",
            attachments=None,
        )

    # Allocated before routing, not inside the enqueue: the classifier reads
    # the history this id selects, and `None` selects the main conversation
    # rather than nothing -- so a fresh delegation routed under it would be
    # decided on the target's unrelated direct-chat turns and then run on the
    # empty history of a subconversation minted afterwards. One id, allocated
    # once, routed and persisted.
    subconversation_id = resumed_subconversation_id or str(uuid.uuid4())

    # Routed here, before the run row exists, rather than when a worker picks
    # it up: the persisted envelope is the run's authorization, so a run
    # enqueued unrouted reaches the worker with nothing to replay and takes the
    # target's default silently -- while the synchronous path, which routes
    # inside the turn, would have routed the same request.
    model_selection = await target_service.resolve_model_selection_for_run(
        model_selection,
        db_context=exec_context.db_context,
        interface_type=exec_context.stored_interface_type(),
        conversation_id=exec_context.conversation_id,
        subconversation_id=subconversation_id,
        trigger_content_parts=content_parts,
        acting_user_id=exec_context.user_id,
    )

    await review_browser_delegation_brief(
        exec_context,
        target_service=target_service,
        source_service_id=source_service_id,
        target_service_id=target_service_id,
        subconversation_id=subconversation_id,
        brief_text=user_request,
        has_attachments=bool(attachment_ids),
        is_resume=resumed_subconversation_id is not None,
    )

    enqueue_result = await _enqueue_delegation(
        exec_context,
        source_service_id=source_service_id,
        target_service_id=target_service_id,
        user_request=user_request,
        content_parts=content_parts,
        handoff_after_seconds=handoff_after_seconds,
        delivery_hint=delivery_hint,
        resume_delegation_id=resume_delegation_id,
        subconversation_id=subconversation_id,
        model_selection=model_selection,
    )
    if isinstance(enqueue_result, ToolResult):
        return enqueue_result

    return await _await_or_handoff_delegation(exec_context, enqueue_result)


async def start_delegation(
    exec_context: ToolExecutionContext,
    *,
    target_service_id: str,
    user_request: str,
    delivery_hint: Literal["auto", "background"] = "auto",
    resume_delegation_id: str | None = None,
    prepare_run: Callable[[DatabaseTransaction, str, str], Awaitable[None]]
    | None = None,
) -> StartedDelegation | ToolResult:
    """Persist a delegated run without waiting for it.

    For trusted orchestration only: there is no confirmation gate and no
    attachment handling here, because the one caller composes the request text
    itself from configuration. Returns a :class:`ToolResult` describing the
    refusal when the run cannot be created.
    """
    target_service, source_service_id, target_error = resolve_delegation_target(
        exec_context,
        target_service_id,
    )
    if target_error is not None:
        return target_error
    target_service = cast("DelegatableService", target_service)
    source_service_id = cast("str", source_service_id)

    model_selection = resolve_model_selection(
        target_service.service_config.tier_eligibility,
        None,
        profile_id=target_service.service_config.id,
    )

    (
        resume_delegation_id,
        resumed_subconversation_id,
        resume_error,
    ) = await _resolve_requested_subconversation(
        exec_context,
        resume_delegation_id=resume_delegation_id,
        source_service_id=source_service_id,
        target_service_id=target_service_id,
    )
    if resume_error is not None:
        return resume_error

    content_parts: list[ContentPartDict] = [text_content(user_request)]
    subconversation_id = resumed_subconversation_id or str(uuid.uuid4())
    model_selection = await target_service.resolve_model_selection_for_run(
        model_selection,
        db_context=exec_context.db_context,
        interface_type=exec_context.stored_interface_type(),
        conversation_id=exec_context.conversation_id,
        subconversation_id=subconversation_id,
        trigger_content_parts=content_parts,
        acting_user_id=exec_context.user_id,
    )

    await review_browser_delegation_brief(
        exec_context,
        target_service=target_service,
        source_service_id=source_service_id,
        target_service_id=target_service_id,
        subconversation_id=subconversation_id,
        brief_text=user_request,
        has_attachments=False,
        is_resume=resumed_subconversation_id is not None,
    )

    enqueue_result = await _enqueue_delegation(
        exec_context,
        source_service_id=source_service_id,
        target_service_id=target_service_id,
        user_request=user_request,
        content_parts=content_parts,
        handoff_after_seconds=None,
        delivery_hint=delivery_hint,
        resume_delegation_id=resume_delegation_id,
        subconversation_id=subconversation_id,
        model_selection=model_selection,
        prepare_run=prepare_run,
    )
    if isinstance(enqueue_result, ToolResult):
        return enqueue_result
    return StartedDelegation(
        delegation_id=enqueue_result.delegation_id,
        target_service_id=enqueue_result.target_service_id,
        subconversation_id=enqueue_result.subconversation_id,
        wait_seconds=enqueue_result.wait_seconds,
    )


async def await_started_delegation(
    exec_context: ToolExecutionContext, started: StartedDelegation
) -> ToolResult:
    """Wait briefly for a started run, or hand its delivery to the worker."""
    return await _await_or_handoff_delegation(
        exec_context,
        _QueuedDelegation(
            delegation_id=started.delegation_id,
            target_service_id=started.target_service_id,
            wait_seconds=started.wait_seconds,
            subconversation_id=started.subconversation_id,
        ),
    )


_PEEKABLE_STATUSES = frozenset({"awaiting_remote", "running"})


async def _peek_at_delegation(
    exec_context: ToolExecutionContext, run: DelegationRunDict
) -> str:
    """What a delegation still in progress has done so far, or why that is unknown.

    The account is the delegate's own output, so it raises this turn's taint by
    what the run's result would carry, before any of it is returned.
    """
    # Local import: the processing package imports the tools package.
    from family_assistant.processing.protocol import (  # noqa: PLC0415
        DelegationPermanentError,
        DelegationTaskNotFoundError,
        DelegationTransientError,
        PeekableDelegationService,
    )

    if run["status"] not in _PEEKABLE_STATUSES:
        return f"Nothing to peek at: the delegation is {run['status']}."
    remote_task_id = run["remote_task_id"]
    if remote_task_id is None:
        return "Nothing to peek at yet: the run has not reached the agent."
    processing_service = exec_context.processing_service
    registry = (
        processing_service.processing_services_registry
        if processing_service is not None
        else None
    )
    target = registry.get(run["target_service_id"]) if registry else None
    if not isinstance(target, PeekableDelegationService):
        return (
            f"The {run['target_service_id']} profile does not report progress "
            "while it runs."
        )
    try:
        account = await target.peek_async(remote_task_id)
    except (
        DelegationTransientError,
        DelegationPermanentError,
        DelegationTaskNotFoundError,
    ) as exc:
        return f"Could not look at the run just now: {exc}"
    if exec_context.taint_tracker is not None:
        metadata = await delegation_run_result_taint_metadata(
            exec_context.db_context, run
        )
        merge_taint_state_into_tracker(
            exec_context.taint_tracker,
            TurnTaintState.from_metadata(
                metadata, preserve_origin=True
            ).with_sensitive_reads_from(metadata),
        )
    return account


async def get_delegation_status_tool(
    exec_context: ToolExecutionContext,
    delegation_id: str,
    peek: bool = False,
) -> ToolResult:
    """Return status for an asynchronous profile delegation.

    ``peek`` adds a live look at a run still in progress -- its latest steps
    and the files it has written -- for a target that can report them.
    """
    if not delegation_tools_config(exec_context).async_delegation_enabled:
        return ToolResult(
            text=(
                "Async profile delegation is disabled; delegations run synchronously "
                "and return their result directly, so there are no delegation "
                "references to look up."
            ),
            attachments=None,
        )
    run = await exec_context.db_context.delegation_runs.get_by_delegation_id(
        delegation_id
    )
    if run is None or (
        run["conversation_id"] != exec_context.conversation_id
        or run["interface_type"] != exec_context.stored_interface_type()
    ):
        return ToolResult(
            text=f"Error: Delegation '{delegation_id}' not found in this conversation.",
            attachments=None,
        )

    await _merge_delegation_runs_taint(exec_context, [run])
    summary = exec_context.db_context.delegation_runs.summarize_run(
        run, include_result=True
    )
    text = _format_delegation_summary(summary)
    if peek:
        text = (
            f"{text}\n\nLive progress:\n{await _peek_at_delegation(exec_context, run)}"
        )
    if _has_pending_delegation([summary]):
        text = f"{text}\n\n{_pending_delegation_nudge([run['origin_interface_type']])}"
    return ToolResult(
        text=text,
        data=cast("dict[str, Any]", summary),
    )


async def list_delegations_tool(
    exec_context: ToolExecutionContext,
    status: str | None = None,
    limit: int = 10,
) -> ToolResult:
    """List recent asynchronous profile delegations for the current conversation."""
    if not delegation_tools_config(exec_context).async_delegation_enabled:
        return ToolResult(
            text=(
                "Async profile delegation is disabled; delegations run synchronously "
                "and leave no delegation records to list."
            ),
            data=[],
        )
    runs = await exec_context.db_context.delegation_runs.list_for_conversation(
        conversation_id=exec_context.conversation_id,
        interface_type=exec_context.stored_interface_type(),
        status=status,
        limit=limit,
    )
    await _merge_delegation_runs_taint(exec_context, runs)
    summaries = [
        exec_context.db_context.delegation_runs.summarize_run(run, include_result=False)
        for run in runs
    ]
    if not summaries:
        status_text = f" with status '{status}'" if status else ""
        return ToolResult(
            text=f"No delegations found for this conversation{status_text}.",
            data=[],
        )
    text = json.dumps(summaries, indent=2, default=str)
    if any("result_preview" in summary for summary in summaries):
        text = (
            f"{text}\n\nCompleted results are shown as previews; call "
            "get_delegation_status with a delegation_id for the full result."
        )
    if _has_pending_delegation(summaries):
        text = f"{text}\n\n{_pending_delegation_nudge(run['origin_interface_type'] for run in runs if run['status'] not in TERMINAL_DELEGATION_STATUSES)}"
    return ToolResult(
        text=text,
        data=summaries,
    )


async def queue_continuation_if_ready(
    txn: DatabaseTransaction,
    parent: DelegationRunDict,
    now: datetime,
    priority: TaskPriority,
) -> bool:
    """Requeue a waiting run and enqueue its next turn, once its children are done."""
    children = await txn.delegation_runs.list_undelivered_children(parent)
    if any(child["status"] not in TERMINAL_DELEGATION_STATUSES for child in children):
        return False
    if not await txn.delegation_runs.requeue_for_continuation(
        parent["delegation_id"], now
    ):
        return False
    await txn.tasks.enqueue(
        task_id=f"{parent['task_id']}_continue_{uuid.uuid4().hex}",
        task_type=DELEGATED_PROFILE_RUN_TASK_TYPE,
        payload={
            "delegation_id": parent["delegation_id"],
            "interface_type": parent["interface_type"],
            "conversation_id": parent["conversation_id"],
            "user_name": parent["user_name"] or "",
            "continuation": True,
        },
        max_retries_override=1,
        priority=priority,
    )
    logger.info(
        "Delegations started by run %s have finished; queued its next turn.",
        parent["delegation_id"],
    )
    return True


async def continue_waiting_parent(
    db: Database,
    run: DelegationRunDict,
    now: datetime,
    priority: Callable[[], TaskPriority],
) -> bool:
    """Queue the next turn of the run that started ``run``, if it is waiting on it.

    Called whenever a child run finishes, however it finished, so whichever
    finish leaves the parent with nothing outstanding queues its turn; the
    conditional requeue is what makes that happen once. Returns False when
    there is no live parent -- a top-level turn started the run, or the parent
    has already finished -- and the run answers to the person instead.
    ``priority`` is asked for the continuation's lane only when there is a
    parent to continue.
    """
    parent_subconversation_id = run["source_subconversation_id"]
    if parent_subconversation_id is None:
        return False
    parent = await db.delegation_runs.get_active_for_subconversation(
        conversation_id=run["conversation_id"],
        subconversation_id=parent_subconversation_id,
    )
    # A resumed run reuses its history, so a child the earlier run started
    # is not this run's: it predates it, and is delivered the ordinary way.
    if parent is None or run["created_at"] < parent["created_at"]:
        return False

    # Attempted whatever status was read: the requeue is conditioned on the
    # parent waiting, and it waits on a parent parking in the same instant, so
    # one of the two always sees this child finished. A parent still in its
    # turn picks the result up when the turn ends.
    lane = priority()

    async def _requeue(txn: DatabaseTransaction) -> bool:
        return await queue_continuation_if_ready(txn, parent, now, lane)

    await db.atomic(_requeue)
    return True


async def cancel_delegation_tool(
    exec_context: ToolExecutionContext,
    delegation_id: str,
) -> ToolResult:
    """Stop a delegation and drop its result.

    The run is failed first, as a compare-and-set on a cancellable status, so a
    poll or turn that finishes it at the same moment wins or loses cleanly
    rather than both landing. A turn running here is then cancelled, and a
    worker about to start one finds the run no longer ``running``; a provider
    is asked to stop, and only that it was asked is recorded. A top-level run
    is marked delivered on the spot: the caller learns the outcome from this
    result, so no failure notification follows.
    """
    if not delegation_tools_config(exec_context).async_delegation_enabled:
        return ToolResult(
            text=(
                "Async profile delegation is disabled; delegations run synchronously "
                "and there is nothing running in the background to cancel."
            ),
            attachments=None,
        )
    db = exec_context.db_context
    run = await db.delegation_runs.get_by_delegation_id(delegation_id)
    if run is None or (
        run["conversation_id"] != exec_context.conversation_id
        or run["interface_type"] != exec_context.stored_interface_type()
        or run["user_id"] != exec_context.user_id
    ):
        return ToolResult(
            text=f"Error: Delegation '{delegation_id}' not found in this conversation.",
            attachments=None,
        )
    if run["status"] in TERMINAL_DELEGATION_STATUSES:
        return ToolResult(
            text=(
                f"Delegation '{delegation_id}' has already {run['status']}; "
                "there is nothing to cancel."
            ),
            attachments=None,
        )
    if run["authenticated_site_json"] is not None:
        return ToolResult(
            text=(
                f"Error: Delegation '{delegation_id}' is an authenticated-website task, "
                "which holds a signed-in browser session and cannot be cancelled this way."
            ),
            attachments=None,
        )
    if run["run_kind"] == "thread":
        return ToolResult(
            text=(
                f"Error: Delegation '{delegation_id}' runs as a conversation thread; "
                "the user can stop it from the thread itself."
            ),
            attachments=None,
        )
    # A turn with delegations of its own still out -- handed off, or awaited
    # inline -- is still ``running``, and stopping it would leave them to
    # report to nobody.
    if (
        run["status"] not in CANCELLABLE_DELEGATION_STATUSES
        or await db.delegation_runs.has_active_children(run)
    ):
        return ToolResult(
            text=(
                f"Error: Delegation '{delegation_id}' is waiting on delegations of its "
                "own and cannot be cancelled until they finish. Cancel those first, "
                "or check back with get_delegation_status."
            ),
            attachments=None,
        )

    now = _now(exec_context)
    cancelled = await db.delegation_runs.mark_failed(
        delegation_id=delegation_id,
        error="Cancelled at the assistant's request.",
        completed_at=now,
        local_failure_kind="cancelled",
    )
    if cancelled is None:
        current = await db.delegation_runs.get_by_delegation_id(delegation_id)
        current_status = current["status"] if current is not None else "gone"
        return ToolResult(
            text=(
                f"Delegation '{delegation_id}' could not be cancelled: it moved on to "
                f"'{current_status}' while the request was being made. Check it with "
                "get_delegation_status."
            ),
            attachments=None,
        )
    # A run started by another delegation answers to that run, whose next turn
    # must learn the branch was cancelled rather than find it gone -- and must
    # be queued, since no completion of this run is coming to do it. Any other
    # run's outcome is this result, so it is marked delivered; so is a child
    # cancelled by its own parent's turn, which is reading this result now.
    cancelled_by_parent = (
        cancelled["source_subconversation_id"] is not None
        and cancelled["source_subconversation_id"] == exec_context.subconversation_id
    )
    # Outside a task -- a person's own turn -- the cancel is made by someone
    # waiting on the answer.
    if cancelled_by_parent or not await continue_waiting_parent(
        db,
        cancelled,
        now,
        lambda: exec_context.task_priority or TaskPriority.INTERACTIVE,
    ):
        await db.delegation_runs.mark_notified(
            delegation_id=delegation_id,
            result_message_internal_id=None,
            notified_at=now,
        )

    remote_note = ""
    if cancelled["remote_task_id"] is None and run["status"] != "awaiting_remote":
        processing_service = exec_context.processing_service
        delegation_turns = (
            processing_service.delegation_turns
            if processing_service is not None
            else None
        )
        if delegation_turns is not None and delegation_turns.stop(delegation_id):
            remote_note = " Its turn was stopped partway; anything it had already done stays done."
    elif remote_task_id := cancelled["remote_task_id"]:
        remote_note = await _request_remote_cancel(
            exec_context, cancelled, remote_task_id, now
        )
    elif run["status"] == "awaiting_remote":
        remote_note = (
            " Its submission to the remote agent was still in flight, so if that "
            "agent starts the work it will run to the end unobserved."
        )
    return ToolResult(
        text=(
            f"Cancelled delegation '{delegation_id}' to "
            f"'{run['target_service_id']}'. Its result will not be delivered.{remote_note}"
        ),
        data={"delegation_id": delegation_id, "cancelled": True},
    )


async def _request_remote_cancel(
    exec_context: ToolExecutionContext,
    run: DelegationRunDict,
    remote_task_id: str,
    now: datetime,
) -> str:
    """Ask the provider holding a cancelled run to stop it; say what that means.

    The run is already cancelled here whatever the provider does, so the
    caller is told only that the agent was asked and may carry on.
    """
    # Local import: the processing package imports the tools package.
    from family_assistant.processing.protocol import (  # noqa: PLC0415
        PollableDelegationService,
    )

    processing_service = exec_context.processing_service
    registry = (
        processing_service.processing_services_registry
        if processing_service is not None
        else None
    )
    target = registry.get(run["target_service_id"]) if registry else None
    if not isinstance(target, PollableDelegationService):
        return (
            " The remote agent could not be reached to stop it, so it may run to "
            "the end; its result will be ignored."
        )
    # Best-effort by contract: providers log a failed request rather than
    # raise, so whether it reached the agent is not known here.
    await target.cancel_async(remote_task_id)
    await exec_context.db_context.delegation_runs.mark_cancel_requested(
        run["delegation_id"], now=now
    )
    # This cancellation won the terminal CAS and no poll will read the run
    # again, so it owes the run's accounting, as the worker's timeout path
    # does. Probed for the reason the worker gives in
    # ``_terminal_metrics_recorder``.
    record = getattr(target, "record_terminal_metrics", None)
    if record is not None:
        await record(remote_task_id, cancelled=True)
    return (
        " The remote agent was asked to stop; it may still carry on to the end, "
        "but its result will be ignored."
    )
