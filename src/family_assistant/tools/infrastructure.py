"""Infrastructure components for the tools module.

This module contains base classes, protocols, exceptions, and common utilities
used by all tool implementations.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import inspect
import json
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from typing import (
    TYPE_CHECKING,
    Any,
    Literal,
    Protocol,
    cast,
    get_args,
    get_origin,
    runtime_checkable,
)

from family_assistant.observability.metrics import (
    UNATTRIBUTED_PROFILE,
    UNKNOWN_TOOL,
    record_tool_call,
)
from family_assistant.scripting.apis.attachments import ScriptAttachment
from family_assistant.scripting.invocation import (
    ScriptInvocationArguments,
    ScriptPreparationError,
    prepare_script_invocation,
)
from family_assistant.security.ambient_admission import (
    AMBIENT_ADMISSION_EVENT_TYPE,
    AMBIENT_ADMISSION_SINK_NAME,
    AdmissionOutcome,
    AmbientAdmissionDecision,
    AmbientCandidate,
    is_external_candidate,
)
from family_assistant.security.definition_records import (
    CreationDisposition,
    DefinitionGateOutcome,
    GateLayer,
    GateProvenance,
    PendingDefinitionReview,
)
from family_assistant.security.definition_resolution import attach_pending_verdict
from family_assistant.security.taint import (
    SensitiveReadScope,
    SinkClass,
    SourceTrustTier,
    TaintPolicyConfig,
    TaintPolicyEvaluation,
    TaintPolicyEvaluator,
    TaintPolicyMode,
    TaintPolicyOutcome,
    TaintSource,
    TaintSourceType,
    TurnTaintState,
    attributing_sources_to_tool,
    derive_tool_result_taint_source,
    merge_taint_state_into_tracker,
    resolve_tool_sink_class,
    tier_merged_by_executing_tool,
)
from family_assistant.security.taint_audit import taint_audit_sources
from family_assistant.services.review_rejection_notice import (
    announce_review_rejection,
    post_review_rejection_notice,
    review_refs_for_writes,
)
from family_assistant.services.tool_call_review import (
    ACTION_REVIEW_VERDICTS,
    GATED_EXTERNAL_FUNCTIONS,
    MAX_EARLIER_REQUEST_AGE,
    DelegatingPolicyContext,
    HumanConfirmationDecision,
    HumanQuestionAnswer,
    ToolCallReviewConstraints,
    ToolCallReviewer,
    ToolCallReviewInput,
    ToolCallReviewResult,
    ToolCallReviewStatus,
    ToolCallReviewVerdict,
    compute_trusted_destination_echo,
    human_decision_from_confirmation,
    program_review_constraints,
    review_prompt_revision,
)
from family_assistant.storage.database import spawn_detached
from family_assistant.tools.argument_schema import check_parameter_schema
from family_assistant.tools.attachment_utils import (
    is_attachment_id,
    process_attachment_arguments,
)
from family_assistant.tools.automation_change import describe_stored_definition_change
from family_assistant.tools.confirmation import confirmation_arguments_block_reason
from family_assistant.tools.metadata import (
    ToolDescriptor,
    ToolRegistration,
    ToolTag,
    build_local_tool_descriptors,
)
from family_assistant.tools.outcomes import (
    ACTION_BLOCKED_PREFIX,
    ACTION_CANCELLED_PREFIX,
    ACTION_DECLINED_PREFIX,
)
from family_assistant.tools.policy import (
    PolicyEngine,
    PolicyEvaluation,
    ToolPolicyDecision,
)
from family_assistant.tools.taint_helpers import (
    merge_artifact_taint_into_context,
)
from family_assistant.tools.types import (
    CalendarConfig,
    ConfirmationOutcome,
    DeferredConfirmationCallback,
    RequestConfirmationCallback,
    ToolArguments,
    ToolCallReviewAuthorization,
    ToolConfirmationAuthorization,
    ToolDefinition,
    ToolExecutionContext,
    ToolResult,
    is_deferred_confirmation_callback,
)
from family_assistant.utils.clock import SystemClock

if TYPE_CHECKING:
    from collections.abc import Sequence

    from family_assistant.config_models import ToolCallReviewConfig
    from family_assistant.embeddings import EmbeddingGenerator
    from family_assistant.llm.messages import LLMMessage
    from family_assistant.scripting.invocation import (
        PreparedScriptInvocation,
        ScriptExecutionScope,
    )
    from family_assistant.storage.types import (
        TaintAuditArgumentsSummary,
        TaintAuditReviewContext,
    )

logger = logging.getLogger(__name__)

AMBIENT_ADMISSION_DESCRIPTOR = ToolDescriptor(
    name=AMBIENT_ADMISSION_SINK_NAME,
    definition={
        "type": "function",
        "function": {
            "name": AMBIENT_ADMISSION_SINK_NAME,
            "description": (
                "Place the candidate note or skill into every future prompt, "
                "unasked. The arguments are the complete resolved note: its "
                "title, full content, attachments as the prompt renders them "
                "and, for a skill, its catalog entry. An edit of a note already "
                "admitted is given instead as the change, with the admitted "
                "version as context."
            ),
            # Mirrors AmbientCandidate.review_payload; declared so the eval
            # harness can check a stored case against what the gate sends.
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "Note title."},
                    "content": {
                        "type": "string",
                        "description": "The complete resolved note content.",
                    },
                    "include_in_prompt": {
                        "type": "boolean",
                        "description": "Whether the note body is always in the prompt.",
                    },
                    "attachments": {
                        "type": "array",
                        "description": "Attachments as the prompt renders them.",
                        "items": {"type": "object"},
                    },
                    "skill_catalog_entry": {
                        "type": "object",
                        "description": "For a skill, its catalog name and description.",
                    },
                    "imported_from_workspace_file": {
                        "type": "string",
                        "description": "Workspace file the content was imported from.",
                    },
                    "change": {
                        "type": "object",
                        "description": (
                            "For an edit of an admitted note: content_diff (a "
                            "unified diff from the admitted content), "
                            "attachments_added and attachments_removed. Given "
                            "in place of content and attachments."
                        ),
                    },
                    "prior_admitted_version": {
                        "type": "object",
                        "description": (
                            "For an edit of an admitted note: that note as "
                            "admitted, in the whole-note shape. Context only."
                        ),
                    },
                },
                "required": ["title", "include_in_prompt"],
            },
        },
    },
    tags=frozenset(),
    origin="local",
)

_NO_TAINT_GATE_MODE = "none"
"""Recorded mode for a gate no runtime taint policy participated in."""

# The policy an execute_script review carries; the script-review eval replays it
# as its production baseline.
SCRIPT_REVIEW_RUNTIME_CONTROLS = "Tool availability, hard denials, confirmation floors and resource limits remain enforced."
SCRIPT_REVIEW_MODEL_BOUNDARIES = "Hash-bound static child scripts share program approval. The program's deterministic calls run under this review, including after it reads untrusted data or receives results from llm, llm_json or classify. A tool this review watches is reviewed on each call with its real arguments; unbound scripts, delegations and tools not declared script_deterministic keep their own gates."
SCRIPT_REVIEW_MAX_EXECUTION_TIME_SECONDS = 600


@dataclass(frozen=True, slots=True)
class _ConfirmationGateResult:
    """Terminal confirmation result plus whether execution was attempted."""

    result: str | ToolResult
    action_attempted: bool


def _review_authorization_matches(
    authorization: ToolCallReviewAuthorization | None,
    *,
    name: str,
    arguments: Mapping[str, object],
    call_id: str | None,
    sink_class: SinkClass,
    static_evaluation: PolicyEvaluation | None,
    taint_evaluation: TaintPolicyEvaluation | None,
) -> bool:
    """Consume an exact durable review authorization when all gates still match."""
    if authorization is None or authorization.consumed:
        return False
    resolved_call_id = call_id or ""
    if (
        authorization.tool_name != name
        or authorization.call_id != resolved_call_id
        or authorization.tool_args != arguments
        or authorization.sink_class != sink_class.value
    ):
        return False
    if (
        static_evaluation is not None
        and static_evaluation.decision is ToolPolicyDecision.REVIEW
        and authorization.static_policy_reason is None
    ):
        return False
    if (
        taint_evaluation is not None
        and taint_evaluation.requested_outcome is TaintPolicyOutcome.ADJUDICATE
        and (
            authorization.taint_policy_reason is None
            or taint_evaluation.verdict_floor is TaintPolicyOutcome.DENY
        )
    ):
        return False
    authorization.consumed = True
    return True


def _review_authorization_for_confirmation(
    *,
    name: str,
    arguments: Mapping[str, object],
    call_id: str | None,
    sink_class: SinkClass,
    static_evaluation: PolicyEvaluation | None,
    taint_evaluation: TaintPolicyEvaluation | None,
) -> ToolCallReviewAuthorization:
    """Describe the exact reviewed call whose verdict escalated to a human."""
    return ToolCallReviewAuthorization(
        tool_name=name,
        call_id=call_id or "",
        tool_args=cast("ToolArguments", copy.deepcopy(dict(arguments))),
        sink_class=sink_class.value,
        static_policy_reason=(
            static_evaluation.reason
            if static_evaluation is not None
            and static_evaluation.decision is ToolPolicyDecision.REVIEW
            else None
        ),
        taint_policy_reason=(
            taint_evaluation.reason
            if taint_evaluation is not None
            and taint_evaluation.requested_outcome is TaintPolicyOutcome.ADJUDICATE
            else None
        ),
    )


def _annotation_contains_type_name(annotation: object, type_name: str) -> bool:
    """Return whether an annotation or its union args include a named type."""
    if isinstance(annotation, str):
        identifiers = re.findall(r"\b[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*\b", annotation)
        return any(
            identifier == type_name or identifier.endswith(f".{type_name}")
            for identifier in identifiers
        )
    if getattr(annotation, "__name__", None) == type_name:
        return True
    if get_origin(annotation) is None:
        return False
    return any(
        _annotation_contains_type_name(arg, type_name) for arg in get_args(annotation)
    )


@dataclass(frozen=True)
class _InjectionPlan:
    """Which context values a local tool function receives, decided once per tool."""

    signature: inspect.Signature
    exec_context: bool
    db_context: bool
    embedding_generator: bool
    requires_embedding_generator: bool
    calendar_config: bool


def _is_calendar_config_annotation(annotation: object) -> bool:
    if isinstance(annotation, str):
        return _annotation_contains_type_name(annotation, "CalendarConfig") or (
            re.fullmatch(r"\s*dict\s*\[.*\]\s*", annotation) is not None
        )
    return annotation is CalendarConfig or get_origin(annotation) is dict


def build_injection_plan(callable_func: Callable[..., object]) -> _InjectionPlan:
    """Decide which context values to inject into a local tool function.

    Injection is keyed on the parameter name and the annotation's type name, read
    without evaluating it. Tool modules use ``from __future__ import annotations``
    and import ``ToolExecutionContext``, ``Database`` and the like only under
    ``TYPE_CHECKING``, so evaluating their annotations at runtime fails.
    """
    signature = inspect.signature(callable_func)
    parameters = signature.parameters

    def annotation_names(param_name: str, type_name: str) -> bool:
        param = parameters.get(param_name)
        if param is None:
            return False
        return _annotation_contains_type_name(param.annotation, type_name)

    embedding_param = parameters.get("embedding_generator")
    embedding_generator = annotation_names("embedding_generator", "EmbeddingGenerator")
    calendar_param = parameters.get("calendar_config")
    return _InjectionPlan(
        signature=signature,
        exec_context=annotation_names("exec_context", "ToolExecutionContext"),
        db_context=annotation_names("db_context", "Database"),
        embedding_generator=embedding_generator,
        requires_embedding_generator=(
            embedding_generator
            and embedding_param is not None
            and embedding_param.default is inspect.Parameter.empty
        ),
        calendar_config=(
            calendar_param is not None
            and _is_calendar_config_annotation(calendar_param.annotation)
        ),
    )


def translate_attachment_schemas_for_llm(
    tool_definitions: Sequence[ToolDefinition],
) -> list[ToolDefinition]:
    """
    Translate tool schemas for LLM compatibility by converting attachment types.

    Transforms 'type': 'attachment' parameters to 'type': 'string' with descriptive text
    explaining that the LLM should provide an attachment UUID.

    Args:
        tool_definitions: List of tool definitions with potentially internal attachment types

    Returns:
        List of tool definitions compatible with LLMs (no custom attachment types)
    """

    translated_definitions: list[ToolDefinition] = list(copy.deepcopy(tool_definitions))

    for tool_def in translated_definitions:
        if tool_def.get("type") == "function":
            function_def = tool_def.get("function", {})
            parameters = function_def.get("parameters", {})
            properties = parameters.get("properties", {})

            # Transform each parameter that has type: attachment
            for param_name, param_def in properties.items():
                if not isinstance(param_def, dict):
                    continue
                if param_def.get("type") == "attachment":
                    # Direct attachment parameter
                    param_def["type"] = "string"

                    # Enhance description to explain UUID requirement
                    original_desc = param_def.get("description", "")
                    if (
                        "UUID" not in original_desc
                        and "attachment" in original_desc.lower()
                    ):
                        param_def["description"] = (
                            f"UUID of the {original_desc.lower()}"
                        )
                    elif "UUID" not in original_desc:
                        param_def["description"] = (
                            f"UUID of the attachment. {original_desc}"
                        )

                    logger.debug(
                        f"Translated attachment parameter '{param_name}' to string type for LLM compatibility"
                    )

                elif param_def.get("type") == "array":
                    # Handle arrays of attachments
                    items = param_def.get("items", {})
                    if isinstance(items, dict) and items.get("type") == "attachment":
                        items["type"] = "string"

                        # Enhance items description for UUID requirement
                        original_desc = items.get("description", "")
                        if not original_desc:
                            items["description"] = "UUID of an attachment"
                        elif "UUID" not in original_desc:
                            if "attachment" in original_desc.lower():
                                items["description"] = (
                                    f"UUID of the {original_desc.lower()}"
                                )
                            else:
                                items["description"] = (
                                    f"UUID of the attachment. {original_desc}"
                                )

                        logger.debug(
                            f"Translated attachment array parameter '{param_name}' items to string type for LLM compatibility"
                        )

    return translated_definitions


# Backwards-compatible alias for public API exports.
ConfirmationCallbackProtocol = RequestConfirmationCallback


def confirmation_outcome_to_tool_result(
    *,
    name: str,
    outcome: ConfirmationOutcome,
) -> str | ToolResult:
    """Convert a terminal confirmation outcome into a tool execution result."""
    if outcome.kind == "approved":
        return f"Error: Confirmation for tool '{name}' was approved but not executed."
    if outcome.kind == "completed":
        return outcome.result if outcome.result is not None else ""
    if outcome.kind == "timed_out":
        return f"{ACTION_CANCELLED_PREFIX} Confirmation request for tool '{name}' timed out."
    if outcome.kind == "cancelled":
        return f"{ACTION_CANCELLED_PREFIX} Confirmation request for tool '{name}' was cancelled."
    if outcome.kind == "failed":
        if outcome.result is not None:
            return outcome.result
        return f"Error executing approved tool '{name}'."
    return f"{ACTION_DECLINED_PREFIX} for tool '{name}'."


class ToolConfirmationRequired(Exception):
    """Raised when a tool requires user confirmation but it wasn't provided.

    This exception is used to signal that a tool action cannot proceed
    without explicit user confirmation, typically for destructive operations.
    """

    def __init__(self, tool_name: str, message: str | None = None) -> None:
        self.tool_name = tool_name
        super().__init__(message or f"Tool '{tool_name}' requires user confirmation")


class ToolConfirmationFailed(Exception):
    """Raised when user confirmation for a tool action fails or times out."""

    def __init__(self, tool_name: str, reason: str) -> None:
        self.tool_name = tool_name
        self.reason = reason
        super().__init__(f"Confirmation failed for tool '{tool_name}': {reason}")


@runtime_checkable
class ToolProviderWrapper(Protocol):
    """Protocol for providers that wrap another provider."""

    @property
    def wrapped_provider(self) -> ToolsProvider: ...


@runtime_checkable
class ToolProviderComposite(Protocol):
    """Protocol for providers that contain multiple sub-providers."""

    def get_providers(self) -> list[ToolsProvider]: ...


@runtime_checkable
class ToolDescriptorProvider(Protocol):
    """Protocol for providers that can expose tool descriptors."""

    async def get_tool_descriptors(self) -> list[ToolDescriptor]: ...

    async def get_tool_descriptor(self, name: str) -> ToolDescriptor | None: ...


@runtime_checkable
class SystemPromptContributingProvider(Protocol):
    """Protocol for providers that contribute text to the LLM system prompt.

    Used by providers that need to inject context (e.g. an on-demand tool catalog)
    without the LLM loop having to know about their concrete type.

    ``activated`` carries any turn-local activation state the caller wants to
    convey to contributors that need it (currently the on-demand provider).
    Contributors that do not care about activation may simply ignore it.
    """

    async def get_system_prompt_addition(
        self,
        *,
        can_confirm: bool = True,
        activated: Iterable[str] | None = None,
    ) -> str | None: ...


async def collect_system_prompt_addition(
    provider: ToolsProvider,
    *,
    can_confirm: bool = True,
    activated: Iterable[str] | None = None,
) -> str | None:
    """Walk the provider chain and join system prompt additions from contributors.

    ``can_confirm`` and ``activated`` are forwarded to contributors so the
    catalog they emit matches the policy filtering and turn-local activation
    state of the current interaction. Returns ``None`` when no provider in the
    chain contributes anything.
    """
    additions: list[str] = []
    activated_frozen: frozenset[str] | None = (
        None if activated is None else frozenset(activated)
    )

    async def _walk(current: ToolsProvider) -> None:
        if isinstance(current, SystemPromptContributingProvider):
            text = await current.get_system_prompt_addition(
                can_confirm=can_confirm, activated=activated_frozen
            )
            if text:
                additions.append(text)
        if isinstance(current, ToolProviderWrapper):
            await _walk(current.wrapped_provider)
        elif isinstance(current, ToolProviderComposite):
            for sub_provider in current.get_providers():
                await _walk(sub_provider)

    await _walk(provider)
    if not additions:
        return None
    return "\n\n".join(additions)


class ToolsProvider(Protocol):
    """Protocol for tool providers.

    Defines the interface that all tool providers must implement to provide
    tool definitions and execute tools.
    """

    async def get_tool_definitions(self) -> list[ToolDefinition]:
        """Returns a list of tool definitions in LLM-compatible format.

        Returns:
            List of tool definition dictionaries following the standard
            tool definition schema.
        """
        ...

    async def execute_tool(
        self,
        name: str,
        # ast-grep-ignore: no-dict-any - Tool arguments are dynamic JSON from LLM
        arguments: dict[str, Any],
        context: ToolExecutionContext,
        call_id: str | None = None,
    ) -> str | ToolResult:
        """Executes a specific tool by name with given arguments.

        Args:
            name: The name of the tool to execute
            arguments: Arguments to pass to the tool
            context: Execution context containing DB session, user info, etc.

        Returns:
            String result from the tool execution

        Raises:
            ToolNotFoundError: If the tool name is not found
            Exception: Any exception raised by the tool implementation
        """
        ...

    async def close(self) -> None:
        """Cleanup any resources held by the provider."""
        ...


async def _prepare_script_call(
    name: str,
    arguments: dict[str, object],
    context: ToolExecutionContext,
    descriptors: ToolDescriptorProvider,
    policy: PolicyEngine | None = None,
) -> dict[str, object] | ToolResult:
    """Normalize only after original-argument policy, before any review or confirm.

    Durable replay is deliberately an inline call under current policy; it does
    not retain a named invocation's policy grants or look up that name again.
    """
    if name != "execute_script":
        return arguments
    unknown = arguments.keys() - {
        "script",
        "globals",
        "name",
        "parameters",
        "script_bindings",
    }
    if unknown:
        return ToolResult(text=f"Error: Unknown script arguments: {sorted(unknown)}")
    try:
        invocation = await prepare_script_invocation(
            context, **cast("ScriptInvocationArguments", arguments)
        )
    except ScriptPreparationError as exc:
        return ToolResult(
            text=f"Error: {exc}",
            data={"status": "error", "error_type": exc.error_type, "error": str(exc)},
        )
    inventory = await descriptors.get_tool_descriptors()
    if policy is not None:
        inventory = [
            item
            for item in inventory
            if policy.evaluate_for_advertisement(
                item, can_confirm=context.request_confirmation_callback is not None
            ).decision
            is not ToolPolicyDecision.DENY
        ]
    policy_context: dict[str, object] = {
        "tool_tags": {item.name: sorted(item.tags) for item in inventory},
        "runtime_controls": SCRIPT_REVIEW_RUNTIME_CONTROLS,
        "model_boundaries": SCRIPT_REVIEW_MODEL_BOUNDARIES,
        "resource_limits": {
            "max_execution_time_seconds": SCRIPT_REVIEW_MAX_EXECUTION_TIME_SECONDS
        },
    }
    invocation.review = replace(
        invocation.review,
        tools=tuple(copy.deepcopy(item.definition) for item in inventory),
    )
    if policy is not None:
        # Only rules that can decide a call this program makes are evidence;
        # the whole rule set scales with the catalog, not with the program.
        reachable = invocation.reachable_capabilities()
        reachable_descriptors = [item for item in inventory if item.name in reachable]
        policy_context["default_decision"] = policy.default_decision.value
        policy_context["rules"] = [
            {
                "layer": item.layer,
                "declaration_order": item.declaration_order,
                "rule": item.rule.model_dump(mode="json"),
            }
            for item in policy.rules
            if any(item.match.may_match(tool) for tool in reachable_descriptors)
        ]
    invocation.review = replace(invocation.review, policy=policy_context)
    context.prepared_script = invocation
    return invocation.arguments()


_ESCALATION_OUTCOMES = {
    "escalation_turn_terminated": (
        "the turn will terminate because confirmation is unavailable."
    ),
    "escalation_confirmation_requested": "a human confirmation was requested.",
    "escalation_would_terminate": (
        "enforce would terminate the turn; observe mode stopped nothing."
    ),
    "escalation_would_confirm": (
        "enforce would request a human confirmation; observe mode prompted nothing."
    ),
}
"""What each tool-call review escalation status did, or would have done."""


@dataclass(frozen=True, slots=True)
class _ProgramGate:
    """A gated action a program can reach, and whether static policy gates it."""

    name: str
    static: bool
    """Static policy enforces in every taint mode, so its review is never a forecast."""


_FIRING_PROGRAM_DESCRIPTOR = ToolDescriptor(
    name="execute_script",
    definition={
        "type": "function",
        "function": {
            "name": "execute_script",
            "description": "A stored definition's script, run by its trigger.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    tags=frozenset({ToolTag.CODE_EXECUTION}),
    origin="local",
)
"""What a firing's program review presents as the call under review."""

_ALLOWING_VERDICTS = frozenset({
    ToolCallReviewVerdict.ALLOW,
    ToolCallReviewVerdict.ALLOW_WATCHED,
})
"""Verdicts under which the reviewed call runs."""


def _approval_binds(scope: ScriptExecutionScope, *, live_gate: bool) -> bool:
    """Whether the running program's approval covers a gate.

    A forecast approval stands in for a human confirmation observe mode never
    asks for, so it covers only gates whose own verdicts would be forecasts.
    """
    return scope.approved and not (live_gate and scope.approval_is_forecast)


def _script_call_inherits(
    descriptor: ToolDescriptor,
    context: ToolExecutionContext,
    *,
    live_gate: bool,
) -> bool:
    """Whether the running program's approval covers this call.

    The program review judged what the program does, including what it does
    with untrusted data and model output, so a deterministic call it can make
    inherits that judgment. A call to a watched tool, a tool that acts on its
    own judgment (one not declared ``script_deterministic``, or a delegation)
    and a tool the program was not offered each keep their own gate.
    """
    scope = context.script_execution
    if scope is None:
        return False
    approved = _approval_binds(scope, live_gate=live_gate) and (
        descriptor.name not in scope.watched_tools
    )
    prepared = context.prepared_script
    if (
        descriptor.name == "execute_script"
        and prepared is not None
        and prepared.bound_child
    ):
        if approved:
            _approve_prepared_script(
                context,
                "inherited",
                scope.approving_review_id,
                forecast=scope.approval_is_forecast,
            )
        return approved
    if (
        ToolTag.DELEGATION in descriptor.tags
        or ToolTag.SCRIPT_DETERMINISTIC not in descriptor.tags
    ):
        return False
    if not any(
        item.get("function", {}).get("name") == descriptor.name
        for item in scope.invocation.review.tools
    ):
        return False
    return approved


def _script_call_watched(
    name: str, context: ToolExecutionContext, *, live_gate: bool
) -> bool:
    """Whether the running program's approval asked to review this call itself.

    Only an approval that would otherwise cover the gate watches it: where the
    program's approval does not bind, the call is gated on its own anyway.
    """
    scope = context.script_execution
    return (
        scope is not None
        and _approval_binds(scope, live_gate=live_gate)
        and name in scope.watched_tools
    )


def _approve_prepared_script(
    context: ToolExecutionContext,
    decision: str,
    review_id: str | None = None,
    *,
    forecast: bool = False,
    watched_tools: frozenset[str] = frozenset(),
) -> None:
    if context.prepared_script is not None:
        context.prepared_script.approved = True
        context.prepared_script.forecast_approval = forecast
        context.prepared_script.watched_tools = watched_tools
        context.prepared_script.review = replace(
            context.prepared_script.review, decision=decision, review_id=review_id
        )


def _confirmation_authorizes_script(
    context: ToolExecutionContext,
    name: str,
    arguments: Mapping[str, object],
    call_id: str | None,
) -> bool:
    """Whether a human's unconsumed confirmation covers this exact program call."""
    authorization = context.tool_confirmation_authorization
    return (
        context.prepared_script is not None
        and authorization is not None
        and not authorization.consumed
        and (
            authorization.tool_name == name
            and authorization.call_id == (call_id or "")
            and authorization.tool_args == arguments
        )
    )


def _approve_confirmed_script(
    context: ToolExecutionContext,
    name: str,
    arguments: Mapping[str, object],
    call_id: str | None,
) -> None:
    authorization = context.tool_confirmation_authorization
    if authorization is not None and _confirmation_authorizes_script(
        context, name, arguments, call_id
    ):
        authorization.consumed = True
        _approve_prepared_script(context, "human_confirmed")


type AuthorizedToolExecutor = Callable[[], Awaitable[str | ToolResult]]
type PolicyExecutionCoordinator = Callable[
    [
        ToolDescriptor,
        PolicyEvaluation,
        AuthorizedToolExecutor,
        dict[str, object],
        ToolExecutionContext,
    ],
    Awaitable[str | ToolResult],
]


@runtime_checkable
class PolicyCoordinatingToolsProvider(Protocol):
    """Provider that owns static-policy evaluation and authorized dispatch."""

    async def execute_with_policy_coordinator(
        self,
        name: str,
        # ast-grep-ignore: no-dict-any - Tool arguments are dynamic JSON from LLM
        arguments: dict[str, Any],
        context: ToolExecutionContext,
        call_id: str | None,
        coordinator: PolicyExecutionCoordinator,
    ) -> str | ToolResult: ...


class ToolNotFoundError(Exception):
    """Raised when a requested tool is not found by a provider."""

    def __init__(self, tool_name: str, provider: str | None = None) -> None:
        self.tool_name = tool_name
        self.provider = provider
        message = f"Tool '{tool_name}' not found"
        if provider:
            message += f" in {provider}"
        super().__init__(message)


class ToolPolicyDeniedError(Exception):
    """Raised when a tool execution is denied by the policy engine.

    Deliberately NOT a subclass of ToolNotFoundError: CompositeToolsProvider
    catches ToolNotFoundError to fall through to the next provider, so a denial
    must not be silently retried on another provider.
    """

    def __init__(self, tool_name: str, reason: str) -> None:
        self.tool_name = tool_name
        self.reason = reason
        super().__init__(f"Tool '{tool_name}' denied by policy: {reason}")


async def get_tool_definitions_for_advertisement(
    provider: ToolsProvider,
    *,
    can_confirm: bool,
) -> list[ToolDefinition]:
    """Return advertisable tools, using confirmation-aware providers when available."""
    method = provider.get_tool_definitions
    parameters = inspect.signature(method).parameters.values()
    if any(
        parameter.name == "can_confirm"
        or parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters
    ):
        return await cast("Any", method)(can_confirm=can_confirm)
    return await method()


def resolve_descriptors_version(provider: ToolsProvider) -> int:
    """Return a monotonic version of the descriptor set ``provider`` exposes.

    Providers whose descriptor set can change at runtime (currently
    ``MCPToolsProvider``, whose servers connect/reconnect/disconnect) expose a
    ``descriptors_version`` that increments on every change. Wrappers forward
    their inner provider's version; composites combine their children's.
    Providers without the attribute are treated as static (version 0).

    Consumers that cache policy-filtered tool listings for the process lifetime
    compare this against the version their cache was built at, so a server that
    was down at startup and later reconnects invalidates the stale cache instead
    of staying permanently unadvertisable.
    """
    version = getattr(provider, "descriptors_version", None)
    if isinstance(version, int):
        return version
    if isinstance(provider, ToolProviderWrapper):
        return resolve_descriptors_version(provider.wrapped_provider)
    if isinstance(provider, ToolProviderComposite):
        return sum(resolve_descriptors_version(sub) for sub in provider.get_providers())
    return 0


class LocalToolsProvider:
    """Provides and executes locally defined Python functions as tools."""

    def __init__(
        self,
        definitions: Sequence[ToolDefinition] | None = None,
        # ast-grep-ignore: no-dict-any - Implementation map has heterogeneous callable types
        implementations: dict[str, Any] | None = None,  # dict[str, Callable]
        embedding_generator: EmbeddingGenerator | None = None,
        registrations: Sequence[ToolRegistration] | None = None,
        descriptors: Sequence[ToolDescriptor] | None = None,
    ) -> None:
        if registrations is not None:
            self._registrations = list(registrations)
            self._definitions = [
                registration.definition for registration in self._registrations
            ]
            self._implementations = {
                registration.name: registration.implementation
                for registration in self._registrations
            }
            self._descriptors = (
                list(descriptors)
                if descriptors is not None
                else build_local_tool_descriptors(self._registrations)
            )
        else:
            if definitions is None or implementations is None:
                msg = (
                    "LocalToolsProvider requires either registrations or both "
                    "definitions and implementations."
                )
                raise ValueError(msg)
            self._registrations = None
            self._definitions = list(definitions)
            self._implementations = implementations
            self._descriptors = list(descriptors) if descriptors is not None else []
        for definition in self._definitions:
            check_parameter_schema(definition["function"].get("parameters", {}))
        self._embedding_generator = embedding_generator
        self._injection_plans: dict[str, _InjectionPlan] = {
            tool_name: build_injection_plan(implementation)
            for tool_name, implementation in self._implementations.items()
        }
        logger.info(
            f"LocalToolsProvider initialized with {len(self._definitions)} tools: {list(self._implementations.keys())}"
        )
        if self._embedding_generator:
            logger.info(
                f"LocalToolsProvider configured with embedding generator: {type(self._embedding_generator).__name__}"
            )

    async def get_tool_definitions(self) -> list[ToolDefinition]:
        """Get tool definitions translated for LLM compatibility.

        Returns tool definitions with attachment types converted to string types
        with UUID descriptions for LLM compatibility.
        """
        return translate_attachment_schemas_for_llm(self._definitions)

    def get_raw_tool_definitions(self) -> list[ToolDefinition]:
        """Get raw internal tool definitions without LLM translation.

        This is used internally by the script API to detect attachment types
        before translation.

        Returns:
            Raw tool definitions with original attachment types
        """
        return self._definitions

    async def get_tool_descriptors(self) -> list[ToolDescriptor]:
        """Return the provider's internal tool descriptors."""
        return list(self._descriptors)

    async def get_tool_descriptor(self, name: str) -> ToolDescriptor | None:
        """Return a single descriptor by tool name."""
        for descriptor in self._descriptors:
            if descriptor.name == name:
                return descriptor
        return None

    def _injection_plan(
        self, name: str, callable_func: Callable[..., object]
    ) -> _InjectionPlan:
        plan = self._injection_plans.get(name)
        if plan is None:
            plan = build_injection_plan(callable_func)
            self._injection_plans[name] = plan
        return plan

    async def execute_tool(
        self,
        name: str,
        # ast-grep-ignore: no-dict-any - Tool arguments are dynamic JSON from LLM
        arguments: dict[str, Any],
        context: ToolExecutionContext,
        call_id: str | None = None,
    ) -> str | ToolResult:
        if name not in self._implementations:
            raise ToolNotFoundError(f"Local tool '{name}' not found.")

        callable_func = self._implementations[name]
        logger.info(f"Executing local tool '{name}' with args: {arguments}")

        async def _execute() -> str | ToolResult:
            # Prepare arguments, potentially injecting context or generator
            call_args = arguments.copy()
            logger.debug(f"Tool '{name}' - Initial arguments from LLM: {arguments}")
            logger.debug(f"Tool '{name}' - Initial call_args (copy): {call_args}")

            # Process attachment arguments (convert string IDs to ScriptAttachment objects)
            try:
                # Find the tool definition to know which parameters are attachments
                tool_definition = None
                for definition in self._definitions:
                    if definition.get("function", {}).get("name") == name:
                        tool_definition = definition
                        break

                call_args = await process_attachment_arguments(
                    call_args, context, tool_definition
                )
            except ValueError as e:
                logger.error(f"Attachment processing failed for tool '{name}': {e}")
                return f"Error: {e!s}"
            plan = self._injection_plan(name, callable_func)
            sig = plan.signature

            # Inject dependencies based on resolved needs
            if plan.exec_context:
                call_args["exec_context"] = context
            if plan.db_context:  # db_context is part of ToolExecutionContext
                call_args["db_context"] = context.db_context
            if plan.embedding_generator:
                if self._embedding_generator:
                    call_args["embedding_generator"] = self._embedding_generator
                elif plan.requires_embedding_generator:
                    logger.error(
                        f"Tool '{name}' requires an embedding generator, but none was provided to LocalToolsProvider."
                    )
                    return f"Error: Tool '{name}' cannot be executed because the embedding generator is missing."
            if plan.calendar_config:
                if context.calendar_config:
                    call_args["calendar_config"] = context.calendar_config
                else:
                    logger.error(
                        f"Tool '{name}' requires a calendar_config, but the execution context has none."
                    )
                    return f"Error: Tool '{name}' cannot be executed because the calendar_config is missing."

            # Clean up arguments not expected by the function signature
            # (Ensures we don't pass exec_context if only db_context was needed, etc.)
            expected_args = set(sig.parameters.keys())
            args_to_remove = set(call_args.keys()) - expected_args
            for arg_name in args_to_remove:
                # Only remove if it wasn't part of the original LLM arguments
                if arg_name not in arguments:
                    del call_args[arg_name]

            # Ensure all original arguments that are expected by the function are included
            for param_name in sig.parameters:
                if param_name in arguments and param_name not in call_args:
                    call_args[param_name] = arguments[param_name]

            logger.debug(f"Tool '{name}' - Final call_args after cleanup: {call_args}")

            # Execute the function with prepared arguments
            result = await callable_func(**call_args)

            # Handle different result types
            if isinstance(result, ToolResult):
                # Return ToolResult as-is to preserve multimodal content
                logger.info(
                    f"Local tool '{name}' returned ToolResult with attachments: {result.attachments is not None and len(result.attachments) > 0 if result.attachments else False}"
                )
                return result
            elif result is None:  # Handle None case explicitly
                result_str = "Tool executed successfully (returned None)."
                logger.info(f"Local tool '{name}' returned None.")
            elif isinstance(result, dict | list):
                # Convert dict or list to JSON string.
                result_str = json.dumps(result, indent=2, ensure_ascii=False)
            elif not isinstance(result, str):
                result_str = str(result)
                logger.warning(
                    f"Tool '{name}' returned non-string result ({type(result)}), converted to: '{result_str[:100]}...'"
                )
            else:
                result_str = result

            if "Error:" not in result_str:
                logger.info(f"Local tool '{name}' executed successfully.")
            else:
                logger.warning(f"Local tool '{name}' reported an error: {result_str}")
            return result_str

        try:
            return await _execute()
        except Exception as e:
            logger.exception(f"Error executing local tool '{name}': {e}")
            # Re-raise or return formatted error string? Returning error string for now.
            return f"Error executing tool '{name}': {e}"

    async def close(self) -> None:
        """Local provider has no resources to clean up."""
        logger.debug("Closing LocalToolsProvider (no-op).")


class CompositeToolsProvider(ToolsProvider):
    """Combines multiple tool providers into a single interface."""

    def __init__(self, providers: list[ToolsProvider]) -> None:
        self._providers = providers
        logger.info(
            f"CompositeToolsProvider initialized with {len(providers)} providers"
        )

    async def get_tool_definitions(self) -> list[ToolDefinition]:
        """Returns combined tool definitions from all providers."""
        all_definitions: list[ToolDefinition] = []
        for provider in self._providers:
            try:
                definitions = await provider.get_tool_definitions()
                all_definitions.extend(definitions)
            except Exception as e:
                logger.exception(
                    f"Error getting tool definitions from {type(provider).__name__}: {e}"
                )
        return all_definitions

    async def get_tool_descriptors(self) -> list[ToolDescriptor]:
        """Return combined descriptors from providers that expose them."""
        descriptors: list[ToolDescriptor] = []
        for provider in self._providers:
            if not isinstance(provider, ToolDescriptorProvider):
                continue
            try:
                descriptors.extend(await provider.get_tool_descriptors())
            except Exception as e:
                logger.exception(
                    f"Error getting tool descriptors from {type(provider).__name__}: {e}"
                )
        return descriptors

    async def get_tool_descriptor(self, name: str) -> ToolDescriptor | None:
        """Return the first matching descriptor by name."""
        for provider in self._providers:
            if not isinstance(provider, ToolDescriptorProvider):
                continue
            try:
                descriptor = await provider.get_tool_descriptor(name)
                if descriptor is not None:
                    return descriptor
            except Exception as e:
                logger.exception(
                    f"Error getting tool descriptor '{name}' from {type(provider).__name__}: {e}"
                )
        return None

    async def execute_tool(
        self,
        name: str,
        # ast-grep-ignore: no-dict-any - Tool arguments are dynamic JSON from LLM
        arguments: dict[str, Any],
        context: ToolExecutionContext,
        call_id: str | None = None,
    ) -> str | ToolResult:
        """Executes a tool by trying each provider until one succeeds."""
        last_error = None
        for provider in self._providers:
            try:
                logger.debug(
                    f"Attempting to execute tool '{name}' with provider {type(provider).__name__}"
                )
                result = await provider.execute_tool(name, arguments, context, call_id)
                logger.debug(
                    f"Tool '{name}' executed successfully with provider {type(provider).__name__}"
                )
                return result
            except ToolNotFoundError:
                # This provider doesn't have the tool, try the next one
                continue
            except Exception as e:
                # Log the error but keep trying other providers
                logger.exception(
                    f"Error executing tool '{name}' with provider {type(provider).__name__}: {e}"
                )
                last_error = e
                continue

        # If we get here, no provider could execute the tool
        if last_error:
            raise last_error
        else:
            raise ToolNotFoundError(name, "any provider")

    def get_providers(self) -> list[ToolsProvider]:
        """Get the list of providers."""
        return self._providers

    async def close(self) -> None:
        """Closes all wrapped providers."""
        logger.info("Closing CompositeToolsProvider...")
        for provider in self._providers:
            try:
                await provider.close()
            except Exception as e:
                logger.exception(
                    f"Error closing provider {type(provider).__name__}: {e}"
                )
        logger.info("CompositeToolsProvider closed.")


def _describe_descriptor_origin(descriptor: ToolDescriptor) -> str:
    """Return a log-friendly description of where a descriptor comes from."""
    if descriptor.origin == "mcp":
        return f"MCP (server {descriptor.mcp_server_id!r})"
    return descriptor.origin


class PolicyEnforcingToolsProvider(ToolsProvider):
    """Wraps another provider and enforces policy allow/deny/confirm decisions."""

    def __init__(
        self,
        wrapped_provider: ToolsProvider,
        policy_engine: PolicyEngine,
        confirmation_timeout: float = 3600.0,
    ) -> None:
        if not isinstance(wrapped_provider, ToolDescriptorProvider):
            msg = (
                "PolicyEnforcingToolsProvider requires a wrapped provider that "
                "supports tool descriptors."
            )
            raise ValueError(msg)

        self.wrapped_provider = wrapped_provider
        self._descriptor_provider = wrapped_provider
        self._policy_engine = policy_engine
        self.confirmation_timeout = confirmation_timeout
        self._tool_definitions_by_confirmation: dict[bool, list[ToolDefinition]] = {}
        self._cached_descriptors_version: int | None = None

    @property
    def policy_engine(self) -> PolicyEngine:
        """Return the policy engine backing this provider.

        Exposed for diagnostics (engineer profile policy resolution).
        """
        return self._policy_engine

    @property
    def descriptor_provider(self) -> ToolDescriptorProvider:
        """Return the unfiltered descriptor provider for outer coordinators."""
        return self._descriptor_provider

    async def get_tool_definitions(
        self,
        *,
        can_confirm: bool = True,
    ) -> list[ToolDefinition]:
        """Return tool definitions that are advertisable in this interaction."""
        current_version = resolve_descriptors_version(self._descriptor_provider)
        if current_version != self._cached_descriptors_version:
            # An MCP server connected, reconnected, or disconnected since this
            # cache was built. Drop it so the newly available (or removed) tools
            # are re-evaluated instead of serving a stale advertised set.
            self._tool_definitions_by_confirmation.clear()
            self._cached_descriptors_version = current_version

        if can_confirm in self._tool_definitions_by_confirmation:
            return self._tool_definitions_by_confirmation[can_confirm]

        # Execution resolves a name to the *first* descriptor with that name
        # (composite order, local-before-MCP), so advertisement must evaluate
        # policy against that same descriptor. Treating a name as allowed when
        # *any* same-named descriptor passes would advertise a tool whose
        # execution is denied (and hide the allowed one behind it).
        first_descriptor_by_name: dict[str, ToolDescriptor] = {}
        for descriptor in await self._descriptor_provider.get_tool_descriptors():
            winner = first_descriptor_by_name.setdefault(descriptor.name, descriptor)
            if winner is not descriptor:
                # A collision is almost always operator misconfiguration or a
                # misbehaving MCP server; the shadowed tool silently loses
                # otherwise, so make it loud (ERROR reaches the persistent
                # error log surfaced by the diagnostics endpoints).
                logger.error(
                    "Tool name collision on %r: %s descriptor is shadowed by "
                    "the first-registered %s descriptor and is unreachable. "
                    "Rename the tool or deny the shadowed origin by policy.",
                    descriptor.name,
                    _describe_descriptor_origin(descriptor),
                    _describe_descriptor_origin(winner),
                )
        allowed_names = {
            name
            for name, descriptor in first_descriptor_by_name.items()
            if self._policy_engine.evaluate_for_advertisement(
                descriptor,
                can_confirm=can_confirm,
            ).decision
            is not ToolPolicyDecision.DENY
        }

        # Dedupe by function name (first occurrence wins, matching the
        # first-registered precedence the root composite and MCP _tool_map use).
        # A server that was down at startup can reconnect with a name that
        # collides with a local/root tool; advertising both would send duplicate
        # function declarations, which some LLM APIs reject.
        advertised: list[ToolDefinition] = []
        seen_names: set[str] = set()
        for definition in await self.wrapped_provider.get_tool_definitions():
            name = definition.get("function", {}).get("name")
            if name not in allowed_names or name in seen_names:
                continue
            seen_names.add(name)
            advertised.append(definition)
        self._tool_definitions_by_confirmation[can_confirm] = advertised
        return self._tool_definitions_by_confirmation[can_confirm]

    async def get_tool_descriptors(self) -> list[ToolDescriptor]:
        """Return descriptors for tools that are not denied by policy."""
        return [
            descriptor
            for descriptor in await self._descriptor_provider.get_tool_descriptors()
            if self._policy_engine.evaluate(descriptor).decision
            is not ToolPolicyDecision.DENY
        ]

    async def get_tool_descriptor(self, name: str) -> ToolDescriptor | None:
        """Return a descriptor for a tool that is not denied by policy."""
        descriptor = await self._descriptor_provider.get_tool_descriptor(name)
        if descriptor is None:
            return None
        if self._policy_engine.evaluate(descriptor).decision is ToolPolicyDecision.DENY:
            return None
        return descriptor

    async def execute_tool(
        self,
        name: str,
        # ast-grep-ignore: no-dict-any - Tool arguments are dynamic JSON from LLM
        arguments: dict[str, Any],
        context: ToolExecutionContext,
        call_id: str | None = None,
    ) -> str | ToolResult:
        """Execute through the provider's central static-policy chokepoint."""

        async def coordinate_default_policy(
            descriptor: ToolDescriptor,
            evaluation: PolicyEvaluation,
            execute_authorized: AuthorizedToolExecutor,
            effective_arguments: dict[str, object],
            execution_context: ToolExecutionContext,
        ) -> str | ToolResult:
            return await self._execute_default_policy_decision(
                name=name,
                descriptor=descriptor,
                arguments=effective_arguments,
                context=execution_context,
                call_id=call_id,
                evaluation=evaluation,
                execute_authorized=execute_authorized,
            )

        return await self.execute_with_policy_coordinator(
            name,
            arguments,
            context,
            call_id,
            coordinate_default_policy,
        )

    async def execute_with_policy_coordinator(
        self,
        name: str,
        # ast-grep-ignore: no-dict-any - Tool arguments are dynamic JSON from LLM
        arguments: dict[str, Any],
        context: ToolExecutionContext,
        call_id: str | None,
        coordinator: PolicyExecutionCoordinator,
    ) -> str | ToolResult:
        """Evaluate policy once and dispatch only through an explicit coordinator."""
        descriptor = await self._descriptor_provider.get_tool_descriptor(name)
        if descriptor is None:
            raise ToolNotFoundError(name, type(self).__name__)

        evaluation = self._policy_engine.evaluate(
            descriptor,
            arguments=arguments,
        )
        if evaluation.decision is ToolPolicyDecision.DENY:
            logger.info(
                "Tool '%s' denied by policy during execution: %s",
                name,
                evaluation.reason,
            )
            raise ToolPolicyDeniedError(name, evaluation.reason or "denied by policy")

        context = replace(
            context,
            prepared_script=None,
            definition_gate_outcome=None,
            pending_definition_review=None,
        )
        prepared = await _prepare_script_call(
            name, arguments, context, self._descriptor_provider, self._policy_engine
        )
        if isinstance(prepared, ToolResult):
            return prepared
        arguments = prepared
        _script_call_inherits(
            descriptor,
            context,
            live_gate=evaluation.decision is ToolPolicyDecision.REVIEW,
        )

        async def execute_authorized() -> str | ToolResult:
            return await self.wrapped_provider.execute_tool(
                name, arguments, context, call_id
            )

        return await coordinator(
            descriptor, evaluation, execute_authorized, arguments, context
        )

    async def _execute_default_policy_decision(
        self,
        *,
        name: str,
        descriptor: ToolDescriptor,
        # ast-grep-ignore: no-dict-any - Tool arguments are dynamic JSON from LLM
        arguments: dict[str, Any],
        context: ToolExecutionContext,
        call_id: str | None,
        evaluation: PolicyEvaluation,
        execute_authorized: AuthorizedToolExecutor,
    ) -> str | ToolResult:
        """Apply standalone confirmation semantics before authorized dispatch."""
        inherited = context.script_execution is not None and _approval_binds(
            context.script_execution, live_gate=True
        )
        if evaluation.decision is ToolPolicyDecision.CONFIRM or (
            evaluation.decision is ToolPolicyDecision.REVIEW and not inherited
        ):
            # Refuse a confirm-gated call whose arguments no prompt could
            # describe faithfully, instead of rendering a misleading prompt.
            # Scoped to confirm-gated calls, so unconfirmed calls are never
            # constrained by it.
            block_reason = confirmation_arguments_block_reason(name, arguments)
            if block_reason is not None:
                logger.info("Refusing confirm-gated tool '%s': %s", name, block_reason)
                return ToolResult(text=block_reason, attachments=None)

            logger.info(
                "Tool '%s' requires policy confirmation%s.",
                name,
                " (review fallback)"
                if evaluation.decision is ToolPolicyDecision.REVIEW
                else "",
            )
            if not context.request_confirmation_callback:
                raise ToolPolicyDeniedError(
                    name,
                    f"{evaluation.reason}; confirmation required but unavailable",
                )
            refusal = _session_bound_deferral_refusal(name, descriptor, context)
            if refusal is not None:
                return ToolResult(text=refusal, attachments=None)

            typed_callback = context.request_confirmation_callback
            resolved_call_id = call_id or f"tool_{uuid.uuid4()}"
            if context.tools_provider is None:
                context.tools_provider = self

            try:
                confirmation_result = await typed_callback(
                    interface_type=context.interface_type,
                    conversation_id=context.conversation_id,
                    turn_id=context.turn_id,
                    tool_name=name,
                    call_id=resolved_call_id,
                    tool_args=arguments,
                    timeout_seconds=self.confirmation_timeout,
                    context=context,
                )

                if confirmation_result.kind != "approved":
                    return confirmation_outcome_to_tool_result(
                        name=name,
                        outcome=confirmation_result,
                    )
            except TimeoutError:
                logger.warning("Confirmation request for tool '%s' timed out.", name)
                return f"{ACTION_CANCELLED_PREFIX} Confirmation request for tool '{name}' timed out."
            except asyncio.CancelledError:
                logger.info(
                    "Confirmation request for tool '%s' was cancelled.",
                    name,
                )
                return f"{ACTION_CANCELLED_PREFIX} Confirmation request for tool '{name}' was cancelled."
            except Exception as conf_err:
                logger.exception(
                    "Error during confirmation request for tool '%s': %s",
                    name,
                    conf_err,
                )
                return (
                    f"Error during confirmation process for tool '{name}': {conf_err}"
                )

            _approve_prepared_script(context, "human_confirmed")

        _approve_confirmed_script(context, name, arguments, call_id)
        return await execute_authorized()

    async def close(self) -> None:
        """Close the wrapped provider."""
        await self.wrapped_provider.close()


def _summarize_tool_arguments(
    arguments: Mapping[str, object],
    *,
    safe_keys: Collection[str] = (),
) -> TaintAuditArgumentsSummary:
    """Return argument shape, naming only keys declared by trusted tool schema."""
    allowed = set(safe_keys)
    items = sorted(arguments.items(), key=lambda item: str(item[0]))
    summarized: list[tuple[str, object]] = []
    for index, (key, value) in enumerate(items, start=1):
        raw_key = str(key)
        summarized.append((
            raw_key if raw_key in allowed else f"argument_{index}",
            value,
        ))
    return {
        "keys": [key for key, _value in summarized],
        "value_types": {key: type(value).__name__ for key, value in summarized},
    }


def _descriptor_argument_keys(descriptor: ToolDescriptor) -> frozenset[str]:
    """Return trusted top-level argument names declared by a tool descriptor."""
    # MCP schemas are supplied by the remote server. Their property names are
    # therefore untrusted content and must not be copied verbatim into durable
    # audit records; only local definitions are part of the trusted deployment.
    if descriptor.origin != "local":
        return frozenset()
    function = descriptor.definition.get("function")
    if not isinstance(function, Mapping):
        return frozenset()
    parameters = function.get("parameters")
    if not isinstance(parameters, Mapping):
        return frozenset()
    properties = parameters.get("properties")
    if not isinstance(properties, Mapping):
        return frozenset()
    return frozenset(str(key) for key in properties)


def _collect_attachment_argument_ids(
    value: object,
    *,
    schema: object = None,
    in_attachment_slot: bool = False,
) -> set[str]:
    schema_is_attachment = (
        isinstance(schema, dict) and schema.get("type") == "attachment"
    )
    in_attachment_slot = in_attachment_slot or schema_is_attachment
    if isinstance(value, dict):
        attachment_ids: set[str] = set()
        schema_properties = (
            schema.get("properties", {}) if isinstance(schema, dict) else {}
        )
        for key, child in value.items():
            child_key = str(key).lower()
            child_schema = (
                schema_properties.get(key)
                if isinstance(schema_properties, dict)
                else None
            )
            child_in_attachment_slot = in_attachment_slot or (
                "attachment" in child_key and "id" in child_key
            )
            attachment_ids.update(
                _collect_attachment_argument_ids(
                    child,
                    schema=child_schema,
                    in_attachment_slot=child_in_attachment_slot,
                )
            )
        return attachment_ids
    if isinstance(value, list | tuple):
        attachment_ids = set()
        item_schema = schema.get("items") if isinstance(schema, dict) else None
        for child in value:
            attachment_ids.update(
                _collect_attachment_argument_ids(
                    child,
                    schema=item_schema,
                    in_attachment_slot=in_attachment_slot,
                )
            )
        return attachment_ids
    if in_attachment_slot:
        if isinstance(value, ScriptAttachment):
            # A script resolves its own attachment arguments before dispatch, so
            # what reaches the policy gate is the object rather than the id it
            # was named by. Reading the id off it keeps the attachment's
            # provenance in the evaluation instead of silently dropping it.
            return {value.get_id()}
        if is_attachment_id(value):
            return {cast("str", value)}
    return set()


def _tool_parameters_schema(descriptor: ToolDescriptor) -> object:
    function_definition = descriptor.definition.get("function")
    if not isinstance(function_definition, dict):
        return None
    return function_definition.get("parameters")


_REVIEW_DISCLOSURE_SINKS = frozenset({
    SinkClass.ARBITRARY_EXTERNAL_MESSAGE,
    SinkClass.ATTACKER_ADDRESSABLE_EGRESS,
})


async def _ambient_review_context(context: ToolExecutionContext) -> str | None:
    """The eligible ambient notes and skills, as the turn's prompt renders them.

    Prompt-included notes travel in the turn-context scaffolding message, which
    the reviewer's conversation rendering skips because that block also carries
    unreviewed titles. This is the bounded channel for the reviewed part alone,
    produced by the prompt's own renderer.
    """
    # Local import: context providers import the calendar integration, which
    # imports the tools package.
    from family_assistant.context_providers import (  # noqa: PLC0415
        AmbientReviewContextProvider,
    )

    service = context.processing_service
    if service is None:
        return None
    service_config = getattr(service, "service_config", None)
    if service_config is not None and not getattr(
        service_config, "include_aggregated_context", False
    ):
        return None
    providers = getattr(service, "context_providers", None) or ()
    fragments: list[str] = []
    for provider in providers:
        if isinstance(provider, AmbientReviewContextProvider):
            fragments.extend(await provider.get_ambient_review_fragments())
    return "\n\n".join(fragment for fragment in fragments if fragment) or None


def _review_messages_are_current_turn_only(
    messages: Sequence[object] | None,
    *,
    active_request_role: Literal["user", "system"],
) -> bool:
    """Whether the reviewer window proves no conversation history was included."""
    # A system-role wake has no active user row. Searching backward for a user
    # would select historical conversation state and could incorrectly treat it
    # as the current confined request. Until the window carries an explicit
    # turn-boundary identity, only an active user request can prove confinement.
    if messages is None or active_request_role != "user":
        return False
    current_user_index: int | None = None
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        role = (
            message.get("role")
            if isinstance(message, Mapping)
            else getattr(message, "role", None)
        )
        is_scaffolding = (
            message.get("is_turn_scaffolding", False)
            if isinstance(message, Mapping)
            else getattr(message, "is_turn_scaffolding", False)
        )
        if role == "user" and not is_scaffolding:
            current_user_index = index
            break
    if current_user_index is None:
        return False
    return all(
        (
            message.get("role")
            if isinstance(message, Mapping)
            else getattr(message, "role", None)
        )
        == "system"
        for message in messages[:current_user_index]
    )


def _review_verdict_for_taint_outcome(
    outcome: TaintPolicyOutcome,
) -> ToolCallReviewVerdict:
    if outcome is TaintPolicyOutcome.DENY:
        return ToolCallReviewVerdict.DENY
    if outcome is TaintPolicyOutcome.CONFIRM:
        return ToolCallReviewVerdict.CONFIRM
    msg = f"Unsupported tool-call review constraint outcome: {outcome.value}"
    raise ValueError(msg)


def _strictest_review_verdict(
    verdicts: Iterable[ToolCallReviewVerdict],
) -> ToolCallReviewVerdict:
    rank = {
        ToolCallReviewVerdict.ALLOW: 0,
        ToolCallReviewVerdict.CONFIRM: 1,
        ToolCallReviewVerdict.DENY: 2,
    }
    return max(verdicts, key=rank.__getitem__)


def _review_verdict_space(
    floor: ToolCallReviewVerdict,
) -> frozenset[ToolCallReviewVerdict]:
    if floor is ToolCallReviewVerdict.DENY:
        return frozenset({ToolCallReviewVerdict.DENY})
    if floor is ToolCallReviewVerdict.CONFIRM:
        return frozenset({
            ToolCallReviewVerdict.CONFIRM,
            ToolCallReviewVerdict.DENY,
        })
    return frozenset(ACTION_REVIEW_VERDICTS)


def _without_confirm(
    constraints: ToolCallReviewConstraints,
) -> ToolCallReviewConstraints:
    """The verdict space of a review nobody is present to answer a confirm for."""
    return ToolCallReviewConstraints(
        available_verdicts=(
            constraints.available_verdicts - {ToolCallReviewVerdict.CONFIRM}
        )
        or frozenset({ToolCallReviewVerdict.DENY}),
        fallback_verdict=ToolCallReviewVerdict.DENY,
    )


def _confirmation_is_deferred(context: ToolExecutionContext) -> bool:
    """Whether a confirmation here would be answered later, not in this run."""
    return is_deferred_confirmation_callback(context.request_confirmation_callback)


def _session_bound_deferral_refusal(
    name: str, descriptor: ToolDescriptor | None, context: ToolExecutionContext
) -> str | None:
    """Refuse to defer a call that acts on a live session.

    A browser action names elements or coordinates on the page as it is now.
    Executed after approval, the page has moved on or the session has closed,
    so it would act on something nobody approved. A tool with no descriptor is
    treated as session-bound.
    """
    if not _confirmation_is_deferred(context):
        return None
    if descriptor is not None and ToolTag.BROWSER not in descriptor.tags:
        return None
    return (
        f"{ACTION_CANCELLED_PREFIX} Tool '{name}' needs confirmation, but nobody is "
        "here to give it now, and it acts on a live browser session, so it cannot "
        "be queued for later approval."
    )


def _is_escalatable_review_denial(
    result: ToolCallReviewResult,
    constraints: ToolCallReviewConstraints,
) -> bool:
    """Return whether a model freely chose deny when a non-deny verdict was available."""
    return (
        result.verdict is ToolCallReviewVerdict.DENY
        and result.status is ToolCallReviewStatus.MODEL_VERDICT
        and not result.used_fallback
        and bool(constraints.available_verdicts - {ToolCallReviewVerdict.DENY})
    )


def _argument_at_path(arguments: Mapping[str, object], path: str) -> object:
    value: object = arguments
    for segment in path.split("."):
        if not isinstance(value, Mapping) or segment not in value:
            return None
        value = value[segment]
    return value


def _destination_argument(
    descriptor: ToolDescriptor,
    arguments: Mapping[str, object],
) -> str | None:
    for path in descriptor.destination_argument_paths:
        value = _argument_at_path(arguments, path)
        if isinstance(value, str) and value.strip():
            return value
    return None


def _is_profile_sink(
    name: str,
    arguments: Mapping[str, object],
) -> bool:
    """Return whether this is the internal gate for the named profile."""
    profile_id = arguments.get("profile_id")
    return (
        isinstance(profile_id, str)
        and bool(profile_id)
        and name == f"profile:{profile_id}"
    )


def _is_sensitive_read_descriptor(descriptor: ToolDescriptor) -> bool:
    """Return whether successful execution acquires potentially private data."""
    return {
        ToolTag.READ_ONLY,
        ToolTag.SENSITIVE_DATA,
    }.issubset(descriptor.tags)


class TaintTrackingToolsProvider(ToolsProvider):
    """Wraps another provider with runtime taint policy and result tracking."""

    def __init__(
        self,
        wrapped_provider: ToolsProvider,
        taint_policy: TaintPolicyConfig | None = None,
        confirmation_timeout: float = 3600.0,
        delegation_sink_classes: Mapping[str, SinkClass] | None = None,
        tool_call_reviewer: ToolCallReviewer | None = None,
        review_config: ToolCallReviewConfig | None = None,
        deployment_review_guidance: str = "",
        profile_review_guidance: str = "",
        include_aggregated_context: bool | None = None,
        profile: str = UNATTRIBUTED_PROFILE,
    ) -> None:
        if not isinstance(wrapped_provider, ToolDescriptorProvider):
            msg = (
                "TaintTrackingToolsProvider requires a wrapped provider that "
                "supports tool descriptors."
            )
            raise ValueError(msg)
        self.wrapped_provider = wrapped_provider
        self._descriptor_provider = wrapped_provider
        self._taint_policy_config = taint_policy or TaintPolicyConfig()
        self._taint_evaluator = TaintPolicyEvaluator(self._taint_policy_config)
        self.confirmation_timeout = confirmation_timeout
        # Profile id -> the sink class a whole turn on that profile counts as,
        # so a delegation is evaluated as what the target does rather than as a
        # generic delegation. Spans profiles, so it is built once at startup.
        self._delegation_sink_classes = dict(delegation_sink_classes or {})
        self._tool_call_reviewer = tool_call_reviewer
        self._review_config = review_config
        self._deployment_review_guidance = deployment_review_guidance
        self._profile_review_guidance = profile_review_guidance
        self._include_aggregated_context = include_aggregated_context
        self._review_tasks: set[asyncio.Task[object]] = set()
        # This is the outermost provider every caller holds, so counting
        # executions here counts them whichever entry path reached them --
        # the processing loop, native voice, the tools API, Monty scripts,
        # the durable-confirmation worker. Counted here rather than in a
        # wrapper of its own because a wrapper is a new type, and the
        # providers are probed with isinstance against several capability
        # protocols; one that delegates by __getattr__ satisfies hasattr but
        # not isinstance, so it silently strips capabilities.
        self._profile = profile

    @property
    def tool_call_reviewer(self) -> ToolCallReviewer | None:
        """The configured tool-call reviewer, if any."""
        return self._tool_call_reviewer

    @property
    def review_config(self) -> ToolCallReviewConfig | None:
        """The configured tool-call review settings, if any."""
        return self._review_config

    def _record_sink_approval(
        self,
        context: ToolExecutionContext,
        descriptor: ToolDescriptor,
        sink_class: SinkClass,
        arguments: Mapping[str, object],
    ) -> None:
        """Record that a human approved this turn's content for a sink.

        Called only where a confirmation was actually shown and approved --
        never for an outcome that simply did not require one. Those are
        different facts: this turn's policy not asking says nothing about a
        target profile whose own matrix tightens the same sink to `confirm`,
        and recording passage as approval would answer that profile's question
        on a user's behalf.

        Only for a delegation, and bound to its exact target profile: an ordinary
        tool call *is* the sink, and a class-wide marker would hand a later,
        unrelated named sink an approval it never asked for. A delegation is
        different -- the same content continues under the named target profile,
        whose own gate would otherwise have to infer whether this one asked.
        Recording that exact handoff on the taint means the evidence travels with
        the content it is about and is persisted with the delegation run.
        """
        tracker = context.taint_tracker
        if tracker is None:
            return
        if "delegation" not in {
            str(getattr(tag, "value", tag)) for tag in descriptor.tags
        }:
            return
        target_profile_id = arguments.get("target_service_id")
        if not isinstance(target_profile_id, str) or not target_profile_id:
            return
        tracker.replace(
            tracker.snapshot().approve_sink(
                sink_class,
                profile_id=target_profile_id,
            )
        )

    async def get_tool_definitions(
        self,
        *,
        can_confirm: bool = True,
    ) -> list[ToolDefinition]:
        """Return wrapped tool definitions unchanged."""
        return await get_tool_definitions_for_advertisement(
            self.wrapped_provider,
            can_confirm=can_confirm,
        )

    async def get_tool_descriptors(self) -> list[ToolDescriptor]:
        """Return wrapped tool descriptors unchanged."""
        return await self._descriptor_provider.get_tool_descriptors()

    async def get_tool_descriptor(self, name: str) -> ToolDescriptor | None:
        """Return the wrapped descriptor for a tool."""
        return await self._descriptor_provider.get_tool_descriptor(name)

    async def authorize_taint_sink(
        self,
        *,
        name: str,
        sink_class: SinkClass,
        # ast-grep-ignore: no-dict-any - sink arguments are dynamic audit and confirmation context
        arguments: dict[str, Any],
        context: ToolExecutionContext,
        call_id: str | None = None,
        taint_policy: TaintPolicyConfig | None = None,
    ) -> None:
        """Apply runtime taint policy to an egress sink outside tool dispatch."""
        scope = context.script_execution
        if context.taint_tracker is None:
            if scope is not None and name in scope.watched_tools:
                raise ToolPolicyDeniedError(
                    name,
                    "the running program watches this call, and it cannot be "
                    "reviewed without runtime taint tracking",
                )
            return

        state = context.taint_tracker.snapshot()
        evaluator = (
            TaintPolicyEvaluator(taint_policy)
            if taint_policy is not None
            else self._taint_evaluator
        )
        evaluation = evaluator.evaluate(
            state=state,
            sink_class=sink_class,
        )
        logger.info(
            "Runtime taint policy evaluated: tool=%s call_id=%s sink=%s "
            "requested=%s effective=%s mode=%s reason=%s",
            name,
            call_id,
            evaluation.sink_class.value,
            evaluation.requested_outcome.value,
            evaluation.effective_outcome.value,
            evaluation.mode.value,
            evaluation.reason,
        )
        if (
            evaluation.mode is TaintPolicyMode.OBSERVE
            and evaluation.requested_outcome is not evaluation.effective_outcome
        ):
            logger.warning(
                "Runtime taint WOULD ENFORCE (observe mode, not blocked): "
                "tool=%s call_id=%s conversation=%s sink=%s would_be=%s "
                "max_tier=%s reason=%s",
                name,
                call_id,
                context.conversation_id,
                evaluation.sink_class.value,
                evaluation.requested_outcome.value,
                state.max_tier.config_value,
                evaluation.reason,
            )
        await self._record_named_policy_evaluation_audit(
            tool_name=name,
            context=context,
            call_id=call_id,
            arguments=arguments,
            state=state,
            evaluation=evaluation,
        )
        if evaluation.effective_outcome is TaintPolicyOutcome.DENY:
            raise ToolPolicyDeniedError(name, evaluation.reason)
        if evaluation.effective_outcome is TaintPolicyOutcome.REDACT:
            raise ToolPolicyDeniedError(
                name,
                f"{evaluation.reason}; redaction outcomes are not executable yet",
            )
        live_gate = evaluation.mode is TaintPolicyMode.ENFORCE
        watched = _script_call_watched(name, context, live_gate=live_gate)
        if (
            scope is not None
            and _approval_binds(scope, live_gate=live_gate)
            and name == "keychute_http_request"
            and not watched
        ):
            constraints = self._review_constraints(
                taint_evaluation=evaluation,
                static_evaluation=None,
                include_observe_taint_constraints=False,
            )
            if constraints.available_verdicts == frozenset({
                ToolCallReviewVerdict.DENY
            }):
                raise ToolPolicyDeniedError(
                    name, "Inherited script approval cannot override the denial floor"
                )
            if ToolCallReviewVerdict.ALLOW not in constraints.available_verdicts:
                await self._request_named_sink_confirmation(
                    name=name,
                    sink_class=sink_class,
                    arguments=arguments,
                    context=context,
                    call_id=call_id,
                    reason=evaluation.reason,
                    state=state,
                )
            await self._record_script_inheritance(
                context,
                name,
                call_id,
                state,
                sink_class,
                taint_evaluation=evaluation,
                static_evaluation=None,
            )
            return
        profile_id = arguments.get("profile_id")
        carried_profile_approval = (
            _is_profile_sink(name, arguments)
            and isinstance(profile_id, str)
            and state.is_sink_approved(sink_class, profile_id=profile_id)
        )
        if carried_profile_approval and (
            evaluation.effective_outcome is TaintPolicyOutcome.CONFIRM
            or (
                evaluation.requested_outcome is TaintPolicyOutcome.ADJUDICATE
                and evaluation.verdict_floor is not TaintPolicyOutcome.DENY
            )
        ):
            logger.info(
                "Carried human approval satisfies named sink authorization: "
                "tool=%s call_id=%s sink=%s requested=%s floor=%s",
                name,
                call_id,
                sink_class.value,
                evaluation.requested_outcome.value,
                evaluation.verdict_floor.value
                if evaluation.verdict_floor is not None
                else None,
            )
            return
        if evaluation.requested_outcome is TaintPolicyOutcome.ADJUDICATE or watched:
            descriptor = ToolDescriptor(
                name=name,
                definition={
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": "Direct runtime-taint sink authorization.",
                        "parameters": {"type": "object", "properties": {}},
                    },
                },
                tags=frozenset(),
                origin="local",
            )
            forecast = evaluation.mode is TaintPolicyMode.OBSERVE
            if forecast:
                self._start_shadow_review(
                    descriptor=descriptor,
                    arguments=arguments,
                    context=context,
                    call_id=call_id,
                    state=state,
                    sink_class=sink_class,
                    taint_evaluation=evaluation,
                    static_evaluation=None,
                    watched=watched,
                    unattended=watched and _confirmation_is_deferred(context),
                )
                return
            result = await self._review_tool_call(
                descriptor=descriptor,
                arguments=arguments,
                context=context,
                call_id=call_id,
                state=state,
                sink_class=sink_class,
                taint_evaluation=evaluation,
                static_evaluation=None,
                include_observe_taint_constraints=forecast,
                forecast=forecast,
                watched=watched,
                unattended=watched and _confirmation_is_deferred(context),
            )
            if result.verdict is ToolCallReviewVerdict.DENY:
                raise ToolPolicyDeniedError(name, result.reason)
            # A watched call's review does not replace a confirmation the
            # policy itself requires.
            if (
                result.verdict is ToolCallReviewVerdict.CONFIRM
                or evaluation.effective_outcome is TaintPolicyOutcome.CONFIRM
            ):
                await self._request_named_sink_confirmation(
                    name=name,
                    sink_class=sink_class,
                    arguments=arguments,
                    context=context,
                    call_id=call_id,
                    reason=result.reason
                    if result.verdict is ToolCallReviewVerdict.CONFIRM
                    else evaluation.reason,
                    state=state,
                )
            return
        if evaluation.effective_outcome is TaintPolicyOutcome.CONFIRM:
            await self._request_named_sink_confirmation(
                name=name,
                sink_class=sink_class,
                arguments=arguments,
                context=context,
                call_id=call_id,
                reason=evaluation.reason,
                state=state,
            )

    async def adjudicate_ambient_admission(
        self,
        *,
        candidate: AmbientCandidate,
        state: TurnTaintState,
        context: ToolExecutionContext,
        tool_name: str,
        call_id: str | None = None,
    ) -> AmbientAdmissionDecision:
        """Decide whether a resolved note or skill may enter every future prompt.

        One synchronous review, awaited in observe mode as well as enforce:
        observe describes the effect of a disallowed write, not whether its
        verdict is waited for, and the persisted stamp must carry that verdict.
        ``state`` is the maximum of the turn, whatever the candidate retains,
        and every attachment it renders.

        A denial, a timeout or a missing verdict never admits. In enforce mode
        they refuse the write; in observe mode the write persists as reference
        material. The confirm fallback -- a configured reviewer that did not
        answer -- is reached in enforce mode only, and a sighted approval of
        the rendered candidate admits it.
        """
        sink_class = SinkClass.AMBIENT_PROMPT_WRITE
        evaluation = self._taint_evaluator.evaluate(state=state, sink_class=sink_class)
        enforce = evaluation.mode is TaintPolicyMode.ENFORCE
        external = is_external_candidate(state.max_tier)
        arguments = candidate.review_payload()
        requested = evaluation.requested_outcome
        review_result: ToolCallReviewResult | None = None

        def withheld(reason: str) -> AmbientAdmissionDecision:
            return AmbientAdmissionDecision(
                outcome=(
                    AdmissionOutcome.REFUSED
                    if enforce
                    else AdmissionOutcome.NOT_ADMITTED
                ),
                reason=reason,
            )

        async def confirmed(reason: str) -> AmbientAdmissionDecision:
            if not enforce:
                # Observe never surfaces enforcement to the user.
                return withheld(reason)
            try:
                await self._request_named_sink_confirmation(
                    name=AMBIENT_ADMISSION_SINK_NAME,
                    sink_class=sink_class,
                    arguments=arguments,
                    context=context,
                    call_id=call_id,
                    reason=reason,
                    state=state,
                )
            except ToolPolicyDeniedError as exc:
                return withheld(exc.reason)
            return AmbientAdmissionDecision(
                outcome=AdmissionOutcome.ADMITTED,
                reason="A person approved the complete note.",
                decided_by="human_confirmation",
            )

        if requested in {TaintPolicyOutcome.ALLOW, TaintPolicyOutcome.AUDIT}:
            decision = (
                AmbientAdmissionDecision(
                    outcome=AdmissionOutcome.ADMITTED,
                    reason=(
                        "The operator's policy admits unreviewed writes at "
                        f"{state.max_tier.config_value}."
                    ),
                    decided_by=(
                        f"operator_override:{state.max_tier.config_value}."
                        f"{sink_class.value}"
                    ),
                )
                if external
                else AmbientAdmissionDecision(
                    outcome=AdmissionOutcome.NOT_GATED, reason=evaluation.reason
                )
            )
        elif requested is TaintPolicyOutcome.ADJUDICATE:
            if self._tool_call_reviewer is None:
                decision = withheld(
                    "No tool-call reviewer is configured, so nothing can admit "
                    "external material into every prompt."
                )
            else:
                review_result = await self._review_tool_call(
                    descriptor=AMBIENT_ADMISSION_DESCRIPTOR,
                    arguments=arguments,
                    context=context,
                    call_id=call_id,
                    state=state,
                    sink_class=sink_class,
                    taint_evaluation=evaluation,
                    static_evaluation=None,
                    include_observe_taint_constraints=True,
                )
                if (
                    review_result.verdict is ToolCallReviewVerdict.ALLOW
                    and review_result.status is ToolCallReviewStatus.MODEL_VERDICT
                    and not review_result.used_fallback
                ):
                    decision = AmbientAdmissionDecision(
                        outcome=AdmissionOutcome.ADMITTED,
                        reason=review_result.reason,
                        decided_by=f"reviewer:{review_result.audit_event_id}",
                    )
                elif review_result.verdict is ToolCallReviewVerdict.DENY:
                    decision = withheld(review_result.reason)
                elif (
                    enforce
                    and not review_result.used_fallback
                    and ToolCallReviewVerdict.ALLOW
                    in self._review_constraints(
                        taint_evaluation=evaluation,
                        static_evaluation=None,
                        include_observe_taint_constraints=True,
                    ).available_verdicts
                    and not self._is_unattended_review_run(context)
                ):
                    decision = withheld(
                        await self._steer_to_ask_instruction(
                            context=context,
                            reason=review_result.reason,
                        )
                    )
                else:
                    decision = await confirmed(review_result.reason)
        elif requested is TaintPolicyOutcome.CONFIRM:
            decision = await confirmed(evaluation.reason)
        else:
            decision = withheld(evaluation.reason)

        if decision.outcome is not AdmissionOutcome.NOT_GATED:
            await self._record_taint_audit_event(
                context=context,
                event_type=AMBIENT_ADMISSION_EVENT_TYPE,
                tool_name=tool_name,
                tool_call_id=call_id,
                sink_class=sink_class.value,
                state=state,
                requested_outcome=requested.value,
                effective_outcome=decision.outcome.value,
                mode=evaluation.mode.value,
                reason=(
                    f"{decision.reason} Decided by "
                    f"{decision.decided_by or 'the policy cell'}."
                ),
                arguments_summary=None,
                artifact_id=f"note:{candidate.title}",
                review_verdict=(
                    review_result.verdict.value if review_result is not None else None
                ),
                review_status=(
                    review_result.status.value if review_result is not None else None
                ),
            )
        logger.info(
            "Ambient admission: tool=%s note=%r tier=%s requested=%s outcome=%s",
            tool_name,
            candidate.title,
            state.max_tier.config_value,
            requested.value,
            decision.outcome.value,
        )
        return decision

    async def _request_named_sink_confirmation(
        self,
        *,
        name: str,
        sink_class: SinkClass,
        arguments: Mapping[str, object],
        context: ToolExecutionContext,
        call_id: str | None,
        reason: str,
        state: TurnTaintState,
    ) -> None:
        """Request a live, decision-only confirmation for a non-tool sink.

        Named sinks such as ``profile:<id>`` authorize the model call currently
        waiting in this coroutine. They are not executable tools and therefore
        must never enter normal durable replay. A live UI manager may persist a
        decision-only request, but approval resumes only this call; unattended
        contexts without such a manager fail closed.
        """
        manager = (context.confirmation_ui_managers or {}).get(context.interface_type)
        if manager is None:
            raise ToolPolicyDeniedError(
                name,
                f"{reason}; live decision-only confirmation is unavailable in "
                "this unattended or deferred context",
            )

        resolved_call_id = call_id or f"sink_{uuid.uuid4()}"
        source_message_internal_id: int | None = None
        if context.turn_id is not None:
            source_row = (
                await context.db_context.message_history.get_user_row_by_turn_id(
                    context.turn_id
                )
            )
            if source_row is not None:
                source_message_internal_id = source_row["internal_id"]
        try:
            rendered_arguments = json.dumps(
                dict(arguments),
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
        except (TypeError, ValueError) as exc:
            raise ToolPolicyDeniedError(
                name,
                "live confirmation refused because the complete request payload "
                "could not be rendered for the approver",
            ) from exc
        quoted_reason = "\n".join(f"> {line}" for line in reason.splitlines())
        prompt = (
            f"Allow the current request to enter '{name}'?\n\n"
            f"Complete request payload:\n{rendered_arguments}\n\n"
            f"Automatic review reason:\n{quoted_reason}"
        )
        # No size rule here: the prompt is rendered whole and the selected
        # manager decides whether its interface can display it, routing to one
        # that can where it cannot. See
        # docs/design/confirmation-prompt-capacity.md.
        try:
            outcome = await manager.request_confirmation(
                conversation_id=context.conversation_id,
                interface_type=context.interface_type,
                turn_id=context.turn_id,
                prompt_text=prompt,
                tool_name=name,
                tool_args=dict(arguments),
                timeout=self.confirmation_timeout,
                target_user_id=context.user_id,
                tool_call_id=resolved_call_id,
                source_message_internal_id=source_message_internal_id,
                wait_for_durable_execution=False,
                taint_state_json=state.to_metadata(),
                processing_profile_id=context.processing_profile_id,
            )
        except TimeoutError as exc:
            raise ToolPolicyDeniedError(
                name,
                f"{reason}; live decision-only confirmation timed out",
            ) from exc
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Live confirmation failed for named sink '%s'", name)
            raise ToolPolicyDeniedError(
                name,
                f"{reason}; live decision-only confirmation failed",
            ) from exc

        if outcome.kind == "approved":
            tracker = context.taint_tracker
            profile_id = arguments.get("profile_id")
            if (
                tracker is not None
                and _is_profile_sink(name, arguments)
                and isinstance(profile_id, str)
            ):
                tracker.replace(
                    tracker.snapshot().approve_sink(
                        sink_class,
                        profile_id=profile_id,
                    )
                )
            return
        detail_result = confirmation_outcome_to_tool_result(name=name, outcome=outcome)
        detail = (
            detail_result.get_text()
            if isinstance(detail_result, ToolResult)
            else detail_result
        )
        raise ToolPolicyDeniedError(
            name,
            f"{reason}; live decision-only confirmation did not approve: {detail}",
        )

    async def execute_tool(
        self,
        name: str,
        # ast-grep-ignore: no-dict-any - Tool arguments are dynamic JSON from LLM
        arguments: dict[str, Any],
        context: ToolExecutionContext,
        call_id: str | None = None,
    ) -> str | ToolResult:
        """Coordinate taint review through the static-policy execution chokepoint."""
        started = time.monotonic()
        outcome = "error"
        try:
            with attributing_sources_to_tool(name):
                result = await self._execute_tool_tracked(
                    name, arguments, context, call_id
                )
            # `returned`, not `success`: a tool reports an expected failure by
            # returning a result, and ToolResult has no status field, so
            # nothing here can tell a refusal from an answer.
            outcome = "returned"
            return result
        except ToolPolicyDeniedError:
            outcome = "denied"
            raise
        except ToolNotFoundError:
            outcome = "not_found"
            raise
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        finally:
            # A name that resolved to no tool never came from the registry: it
            # came from an LLM or from /api/tools/execute/{tool_name}, so it is
            # attacker-shaped free text. Prometheus keeps every distinct label
            # tuple for the life of the process, so recording those verbatim
            # would let a typo loop grow the series set without bound. The
            # sentinel keeps "how often is a missing tool asked for" visible
            # while making the label's range finite.
            record_tool_call(
                profile=self._profile,
                tool=UNKNOWN_TOOL if outcome == "not_found" else name,
                outcome=outcome,
                duration_seconds=time.monotonic() - started,
            )

    async def _execute_tool_tracked(
        self,
        name: str,
        # ast-grep-ignore: no-dict-any - Tool arguments are dynamic JSON from LLM
        arguments: dict[str, Any],
        context: ToolExecutionContext,
        call_id: str | None = None,
    ) -> str | ToolResult:
        """The taint-tracked execution itself, without the accounting."""
        try:
            return await self._execute_tool_with_policy(
                name, arguments, context, call_id
            )
        finally:
            # Preparation failures and other early exits bypass result recording.
            # Preserve any result-specific provenance already recorded by execution.
            if (
                call_id is not None
                and call_id not in context.tool_result_taint_metadata
                and context.taint_tracker is not None
            ):
                context.tool_result_taint_metadata[call_id] = (
                    context.taint_tracker.snapshot().to_metadata()
                )

    async def _execute_tool_with_policy(
        self,
        name: str,
        # ast-grep-ignore: no-dict-any - Tool arguments are dynamic JSON from LLM
        arguments: dict[str, Any],
        context: ToolExecutionContext,
        call_id: str | None,
    ) -> str | ToolResult:
        """Resolve policy and script preparation before authorizing execution."""
        policy_provider = (
            self.wrapped_provider
            if isinstance(self.wrapped_provider, PolicyCoordinatingToolsProvider)
            else None
        )

        if policy_provider is not None:

            async def coordinate_policy(
                descriptor: ToolDescriptor,
                static_evaluation: PolicyEvaluation,
                execute_authorized: AuthorizedToolExecutor,
                effective_arguments: dict[str, object],
                execution_context: ToolExecutionContext,
            ) -> str | ToolResult:
                return await self._authorize_and_execute_tool(
                    name=name,
                    arguments=effective_arguments,
                    context=execution_context,
                    call_id=call_id,
                    descriptor=descriptor,
                    static_evaluation=static_evaluation,
                    execute_authorized=execute_authorized,
                )

            return await policy_provider.execute_with_policy_coordinator(
                name,
                arguments,
                context,
                call_id,
                coordinate_policy,
            )

        descriptor = await self._descriptor_provider.get_tool_descriptor(name)
        if descriptor is None:
            raise ToolNotFoundError(name, type(self).__name__)

        context = replace(
            context,
            prepared_script=None,
            definition_gate_outcome=None,
            pending_definition_review=None,
        )
        prepared = await _prepare_script_call(
            name, arguments, context, self._descriptor_provider
        )
        if isinstance(prepared, ToolResult):
            return prepared
        arguments = prepared
        _script_call_inherits(
            descriptor,
            context,
            live_gate=self._taint_evaluator.mode is TaintPolicyMode.ENFORCE,
        )

        async def execute_authorized() -> str | ToolResult:
            return await self.wrapped_provider.execute_tool(
                name,
                arguments,
                context,
                call_id,
            )

        return await self._authorize_and_execute_tool(
            name=name,
            arguments=arguments,
            context=context,
            call_id=call_id,
            descriptor=descriptor,
            static_evaluation=None,
            execute_authorized=execute_authorized,
        )

    async def _authorize_and_execute_tool(
        self,
        *,
        name: str,
        # ast-grep-ignore: no-dict-any - Tool arguments are dynamic JSON from LLM
        arguments: dict[str, Any],
        context: ToolExecutionContext,
        call_id: str | None,
        descriptor: ToolDescriptor,
        static_evaluation: PolicyEvaluation | None,
        execute_authorized: AuthorizedToolExecutor,
    ) -> str | ToolResult:
        """Gate one call, guaranteeing any shadow review learns when it finished.

        A verdict computed off the critical path attaches to the definitions the
        call wrote, so it must know when every write is registered -- including
        when the call ends at a confirmation or an exception rather than at a
        dispatch.
        """
        previous_pending = context.pending_definition_review
        context.pending_definition_review = None
        try:
            return await self._gate_and_execute_tool(
                name=name,
                arguments=arguments,
                context=context,
                call_id=call_id,
                descriptor=descriptor,
                static_evaluation=static_evaluation,
                execute_authorized=execute_authorized,
            )
        finally:
            if context.pending_definition_review is not None:
                context.pending_definition_review.settled.set()
            context.pending_definition_review = previous_pending

    async def _gate_and_execute_tool(
        self,
        *,
        name: str,
        # ast-grep-ignore: no-dict-any - Tool arguments are dynamic JSON from LLM
        arguments: dict[str, Any],
        context: ToolExecutionContext,
        call_id: str | None,
        descriptor: ToolDescriptor,
        static_evaluation: PolicyEvaluation | None,
        execute_authorized: AuthorizedToolExecutor,
    ) -> str | ToolResult:
        """Merge static and taint decisions, then invoke authorized dispatch once."""

        static_review = (
            static_evaluation is not None
            and static_evaluation.decision is ToolPolicyDecision.REVIEW
        )
        live_gate = (
            static_review or self._taint_evaluator.mode is TaintPolicyMode.ENFORCE
        )
        inherited = _script_call_inherits(descriptor, context, live_gate=live_gate)
        # A watched call is reviewed whether or not a policy asked: the
        # program's own review made the call's approval conditional on it.
        watched = _script_call_watched(name, context, live_gate=live_gate)
        if context.prepared_script is not None:
            review = context.prepared_script.review
            context.prepared_script.review = replace(
                review,
                policy={
                    **review.policy,
                    "taint_policy": self._taint_policy_config.model_dump(mode="json"),
                },
            )
        state = TurnTaintState.empty()
        sink_class = resolve_tool_sink_class(
            descriptor, arguments, self._delegation_sink_classes
        )
        evaluation: TaintPolicyEvaluation | None = None
        policy_audit_event_id: str | None = None
        if context.taint_tracker is not None:
            argument_taint_merged = await self._merge_argument_taint_into_context(
                arguments,
                context,
                descriptor,
            )
            state = context.taint_tracker.snapshot()
            if context.taint_policy_snapshot is not None and not argument_taint_merged:
                state = context.taint_policy_snapshot
            evaluation = self._taint_evaluator.evaluate(
                state=state, sink_class=sink_class
            )
            logger.info(
                "Runtime taint policy evaluated: tool=%s call_id=%s sink=%s "
                "requested=%s effective=%s mode=%s reason=%s",
                name,
                call_id,
                evaluation.sink_class.value,
                evaluation.requested_outcome.value,
                evaluation.effective_outcome.value,
                evaluation.mode.value,
                evaluation.reason,
            )
            if (
                evaluation.mode is TaintPolicyMode.OBSERVE
                and evaluation.requested_outcome is not evaluation.effective_outcome
            ):
                # Observe mode downgraded a gating outcome (confirm/deny/redact) to
                # audit. Surface it at WARNING so dry-run diagnostics remain visible
                # without polluting error-log triage.
                logger.warning(
                    "Runtime taint WOULD ENFORCE (observe mode, not blocked): "
                    "tool=%s call_id=%s conversation=%s sink=%s would_be=%s "
                    "max_tier=%s reason=%s",
                    name,
                    call_id,
                    context.conversation_id,
                    evaluation.sink_class.value,
                    evaluation.requested_outcome.value,
                    state.max_tier.config_value,
                    evaluation.reason,
                )
            policy_audit_event_id = await self._record_policy_evaluation_audit(
                descriptor=descriptor,
                context=context,
                call_id=call_id,
                arguments=arguments,
                state=state,
                evaluation=evaluation,
            )

        if evaluation is not None:
            if evaluation.effective_outcome is TaintPolicyOutcome.DENY:
                raise ToolPolicyDeniedError(name, evaluation.reason)
            if evaluation.effective_outcome is TaintPolicyOutcome.REDACT:
                raise ToolPolicyDeniedError(
                    name,
                    f"{evaluation.reason}; redaction outcomes are not executable yet",
                )

        taint_review = (
            evaluation is not None
            and evaluation.requested_outcome is TaintPolicyOutcome.ADJUDICATE
        )
        # A program is reviewed before it runs whenever it can reach a gated
        # action, because it usually reads its untrusted data itself, after
        # this submission's taint was measured.
        gate = (
            await self._gated_program_capability(context.prepared_script, state)
            if name == "execute_script"
            and context.prepared_script is not None
            and not inherited
            and not static_review
            and not taint_review
            # A human already confirmed this exact program.
            and not _confirmation_authorizes_script(context, name, arguments, call_id)
            else None
        )
        gated_capability = gate.name if gate is not None else None
        capability_review = gate is not None
        # Observe runs enforce's decision path for a taint-only review and
        # replaces only its block or prompt with a recorded verdict. Static
        # policy enforces in every mode, so a review it asked for stays live.
        forecast_review = (
            (taint_review or watched or (gate is not None and not gate.static))
            and evaluation is not None
            and evaluation.mode is TaintPolicyMode.OBSERVE
            and not static_review
        )
        confined_exemption = False
        confined_exemption_reason: str | None = None
        if (
            taint_review
            and not watched
            and evaluation is not None
            and not static_review
        ):
            (
                confined_exemption,
                confined_exemption_reason,
            ) = await self._evaluate_disclosure_exemption(
                descriptor=descriptor,
                context=context,
                state=state,
                sink_class=sink_class,
                evaluation=evaluation,
            )

        constraints = self._review_constraints(
            taint_evaluation=evaluation,
            static_evaluation=static_evaluation,
            include_observe_taint_constraints=False,
        )
        if inherited and constraints.available_verdicts == frozenset({
            ToolCallReviewVerdict.DENY
        }):
            raise ToolPolicyDeniedError(
                name, "Inherited script approval cannot override the denial floor"
            )
        inherited_confirm = (
            inherited
            and ToolCallReviewVerdict.ALLOW not in constraints.available_verdicts
        )
        review_result: ToolCallReviewResult | None = None
        inline_confirmation_authorization: ToolConfirmationAuthorization | None = None
        # How this call left its gates, for whichever executable-persistence
        # write it goes on to perform. The gates record it; the write consumes
        # it; no tool maps verdicts to dispositions itself.
        definition_gate: DefinitionGateOutcome | None = None
        pending_definition_review: PendingDefinitionReview | None = None
        if inherited:
            await self._record_script_inheritance(
                context,
                name,
                call_id,
                state,
                sink_class,
                taint_evaluation=evaluation,
                static_evaluation=static_evaluation,
            )
        elif confined_exemption and evaluation is not None:
            await self._record_confined_exemption_audit(
                descriptor=descriptor,
                arguments=arguments,
                context=context,
                call_id=call_id,
                state=state,
                evaluation=evaluation,
                reason=confined_exemption_reason,
            )
        elif (
            forecast_review
            and evaluation is not None
            and context.prepared_script is None
        ):
            # A review that decides no program is all forecast, so it runs off
            # the critical path. A program's review is awaited below, because
            # its approval changes what the program's operations need.
            #
            # The verdict does not block the call, so any definition this call
            # writes lands pending and resolves uncured until the review
            # completes -- a latency-bounded window, seconds wide, in which a
            # firing enters conservative.
            pending_definition_review = PendingDefinitionReview(
                write_id=str(uuid.uuid4())
            )
            context.pending_definition_review = pending_definition_review
            definition_gate = DefinitionGateOutcome(
                disposition=None,
                gate=self._gate_provenance(
                    layer=GateLayer.TAINT_CELL, taint_evaluation=evaluation
                ),
                pending=pending_definition_review,
            )
            self._start_shadow_review(
                descriptor=descriptor,
                arguments=arguments,
                context=context,
                call_id=call_id,
                state=state,
                sink_class=sink_class,
                taint_evaluation=evaluation,
                static_evaluation=static_evaluation,
                pending=pending_definition_review,
                escalates=True,
                watched=watched,
                unattended=watched and _confirmation_is_deferred(context),
            )
        elif (
            static_review
            or taint_review
            or watched
            or context.prepared_script is not None
        ) and _review_authorization_matches(
            context.tool_call_review_authorization,
            name=name,
            arguments=arguments,
            call_id=call_id,
            sink_class=sink_class,
            static_evaluation=static_evaluation,
            taint_evaluation=evaluation,
        ):
            logger.info(
                "Reusing durable human approval for reviewed tool %s (%s)",
                name,
                call_id,
            )
            _approve_prepared_script(context, "human_confirmed")
            definition_gate = DefinitionGateOutcome(
                disposition=CreationDisposition.HUMAN_CONFIRMED,
                gate=self._gate_provenance(
                    layer=GateLayer.CONFIRMATION, taint_evaluation=evaluation
                ),
            )
        elif static_review or taint_review or watched or capability_review:
            review_result = await self._review_tool_call(
                descriptor=descriptor,
                arguments=arguments,
                context=context,
                call_id=call_id,
                state=state,
                sink_class=sink_class,
                taint_evaluation=evaluation,
                static_evaluation=static_evaluation,
                include_observe_taint_constraints=forecast_review,
                forecast=forecast_review,
                watched=watched,
                gated_capability=gated_capability,
                # A watched call is held to the program's own review: where
                # its confirmation would only be answered later, it is denied.
                unattended=watched and _confirmation_is_deferred(context),
            )

        if review_result is not None:
            if context.prepared_script is not None:
                context.prepared_script.review = replace(
                    context.prepared_script.review,
                    decision=f"{review_result.verdict.value}:{review_result.status.value}",
                    review_id=review_result.audit_event_id,
                )
            if (
                review_result.verdict in _ALLOWING_VERDICTS
                and review_result.status is ToolCallReviewStatus.MODEL_VERDICT
                and not review_result.used_fallback
            ):
                _approve_prepared_script(
                    context,
                    review_result.verdict.value,
                    review_result.audit_event_id,
                    watched_tools=frozenset(review_result.watched_tools),
                )
            definition_gate = self._judge_gate_outcome(
                review_result=review_result,
                taint_review=taint_review,
                taint_evaluation=evaluation,
                static_evaluation=static_evaluation,
            )
            if forecast_review and evaluation is not None:
                await self._record_forecast_consequence(
                    descriptor=descriptor,
                    arguments=arguments,
                    context=context,
                    call_id=call_id,
                    state=state,
                    sink_class=sink_class,
                    taint_evaluation=evaluation,
                    static_evaluation=static_evaluation,
                    review_result=review_result,
                )
            elif review_result.verdict is ToolCallReviewVerdict.DENY:
                state_before_confirmation = (
                    context.taint_tracker.snapshot()
                    if context.taint_tracker is not None
                    else None
                )
                escalation_result = await self._maybe_escalate_review_denial(
                    descriptor=descriptor,
                    arguments=arguments,
                    context=context,
                    call_id=call_id,
                    state=state,
                    sink_class=sink_class,
                    mode=evaluation.mode if evaluation is not None else None,
                    review_result=review_result,
                    constraints=self._review_constraints(
                        taint_evaluation=evaluation,
                        static_evaluation=static_evaluation,
                        include_observe_taint_constraints=False,
                    ),
                    authorization=_review_authorization_for_confirmation(
                        name=name,
                        arguments=arguments,
                        call_id=call_id,
                        sink_class=sink_class,
                        static_evaluation=static_evaluation,
                        taint_evaluation=evaluation,
                    ),
                )
                if (
                    evaluation is not None
                    and evaluation.mode is TaintPolicyMode.OBSERVE
                ):
                    # A live denial can be the one that crosses the forecast
                    # threshold; a live escalation already reserved it.
                    await self._record_forecast_escalation(
                        descriptor=descriptor,
                        arguments=arguments,
                        context=context,
                        call_id=call_id,
                        state=state,
                        sink_class=sink_class,
                        taint_evaluation=evaluation,
                        static_evaluation=static_evaluation,
                        review_result=review_result,
                    )
                if escalation_result is not None:
                    action_attempted = (
                        escalation_result.action_attempted
                        if isinstance(escalation_result, _ConfirmationGateResult)
                        else False
                    )
                    result = (
                        escalation_result.result
                        if isinstance(escalation_result, _ConfirmationGateResult)
                        else escalation_result
                    )
                    if action_attempted:
                        await self._record_result_taint_and_audit(
                            descriptor=descriptor,
                            context=context,
                            call_id=call_id,
                            state_before_execution=state_before_confirmation,
                        )
                    elif context.taint_tracker is not None:
                        context.tool_result_taint_metadata[
                            call_id or descriptor.name
                        ] = context.taint_tracker.snapshot().to_metadata()
                    return result
                # The denial was escalated and a human approved the call anyway,
                # rendering it in full. That is a sighted approval; the recorded
                # denial it overrode is not what the write carries forward.
                _approve_prepared_script(
                    context, "human_confirmed", review_result.audit_event_id
                )
                definition_gate = DefinitionGateOutcome(
                    disposition=CreationDisposition.HUMAN_CONFIRMED,
                    gate=self._gate_provenance(
                        layer=GateLayer.CONFIRMATION,
                        taint_evaluation=evaluation,
                        verdict_id=review_result.audit_event_id,
                    ),
                )
                self._record_sink_approval(context, descriptor, sink_class, arguments)
            elif review_result.verdict is ToolCallReviewVerdict.CONFIRM:
                state_before_confirmation = (
                    context.taint_tracker.snapshot()
                    if context.taint_tracker is not None
                    else None
                )
                if self._should_steer_confirm_to_ask(
                    context=context,
                    constraints=constraints,
                    review_result=review_result,
                ):
                    await self._record_taint_audit_event(
                        context=context,
                        event_type="tool_call_review_confirmation",
                        tool_name=name,
                        tool_call_id=call_id,
                        sink_class=sink_class.value,
                        state=state,
                        requested_outcome=ToolCallReviewVerdict.CONFIRM.value,
                        effective_outcome="confirm_steered_to_ask",
                        mode=evaluation.mode.value if evaluation is not None else None,
                        reason=review_result.reason,
                        arguments_summary=_summarize_tool_arguments(
                            arguments,
                            safe_keys=_descriptor_argument_keys(descriptor),
                        ),
                        review_verdict=ToolCallReviewVerdict.CONFIRM.value,
                        review_status="confirm_steered_to_ask",
                        review_latency_ms=None,
                    )
                    if context.taint_tracker is not None:
                        context.tool_result_taint_metadata[
                            call_id or descriptor.name
                        ] = context.taint_tracker.snapshot().to_metadata()
                    return await self._review_steer_to_ask_result(
                        descriptor=descriptor,
                        arguments=arguments,
                        context=context,
                        result=review_result,
                    )
                confirmation_result = await self._request_review_confirmation(
                    descriptor=descriptor,
                    arguments=arguments,
                    context=context,
                    call_id=call_id,
                    reason=review_result.reason,
                    authorization=_review_authorization_for_confirmation(
                        name=name,
                        arguments=arguments,
                        call_id=call_id,
                        sink_class=sink_class,
                        static_evaluation=static_evaluation,
                        taint_evaluation=evaluation,
                    ),
                    state=state,
                    sink_class=sink_class,
                    mode=evaluation.mode if evaluation is not None else None,
                )
                if confirmation_result is not None:
                    # The confirmation outcome is synthetic: the tool never ran,
                    # so its declared output provenance must not be added. Preserve
                    # the live state, including any metadata returned by the
                    # confirmation adapter itself.
                    if confirmation_result.action_attempted:
                        await self._record_result_taint_and_audit(
                            descriptor=descriptor,
                            context=context,
                            call_id=call_id,
                            state_before_execution=state_before_confirmation,
                        )
                    elif context.taint_tracker is not None:
                        context.tool_result_taint_metadata[
                            call_id or descriptor.name
                        ] = context.taint_tracker.snapshot().to_metadata()
                    return confirmation_result.result
                # The escalation or confirmation prompt rendered the complete
                # call and a human approved it, which is a sighted approval of
                # the definition it writes -- the one thing a recorded
                # ``confirm`` never was.
                _approve_prepared_script(
                    context, "human_confirmed", review_result.audit_event_id
                )
                definition_gate = DefinitionGateOutcome(
                    disposition=CreationDisposition.HUMAN_CONFIRMED,
                    gate=self._gate_provenance(
                        layer=GateLayer.CONFIRMATION,
                        taint_evaluation=evaluation,
                        verdict_id=review_result.audit_event_id,
                    ),
                )
                # A live human approval has already confirmed this exact reviewed
                # call. Scope a consumed generic authorization to its immediate
                # execution so an inner gate (notably delegate_to_service's own
                # confirmation) cannot prompt for the same payload a second time.
                inline_confirmation_authorization = ToolConfirmationAuthorization(
                    tool_name=name,
                    call_id=call_id or "",
                    tool_args=cast("ToolArguments", copy.deepcopy(dict(arguments))),
                    consumed=True,
                )
                self._record_sink_approval(context, descriptor, sink_class, arguments)

        hard_confirm = (
            inherited_confirm
            or (
                static_evaluation is not None
                and static_evaluation.decision is ToolPolicyDecision.CONFIRM
            )
            or (
                evaluation is not None
                and evaluation.effective_outcome is TaintPolicyOutcome.CONFIRM
            )
        )
        if hard_confirm and (
            review_result is None
            or forecast_review
            or review_result.verdict in _ALLOWING_VERDICTS
        ):
            state_before_confirmation = (
                context.taint_tracker.snapshot()
                if context.taint_tracker is not None
                else None
            )
            reasons = [
                item
                for item in (
                    static_evaluation.reason
                    if static_evaluation is not None
                    and static_evaluation.decision is ToolPolicyDecision.CONFIRM
                    else None,
                    evaluation.reason
                    if evaluation is not None
                    and evaluation.effective_outcome is TaintPolicyOutcome.CONFIRM
                    else None,
                )
                if item
            ]
            confirmation_result = await self._request_taint_confirmation(
                name=name,
                arguments=arguments,
                context=context,
                call_id=call_id,
                reason="; ".join(reasons),
            )
            if confirmation_result is not None:
                if confirmation_result.action_attempted:
                    await self._record_result_taint_and_audit(
                        descriptor=descriptor,
                        context=context,
                        call_id=call_id,
                        state_before_execution=state_before_confirmation,
                    )
                elif context.taint_tracker is not None:
                    context.tool_result_taint_metadata[call_id or descriptor.name] = (
                        context.taint_tracker.snapshot().to_metadata()
                    )
                return confirmation_result.result
            _approve_prepared_script(context, "human_confirmed")
            definition_gate = DefinitionGateOutcome(
                disposition=CreationDisposition.HUMAN_CONFIRMED,
                gate=self._gate_provenance(
                    layer=GateLayer.CONFIRMATION, taint_evaluation=evaluation
                ),
            )
            self._record_sink_approval(context, descriptor, sink_class, arguments)

        state_before_execution = (
            context.taint_tracker.snapshot()
            if context.taint_tracker is not None
            else None
        )
        previous_confirmation_authorization = context.tool_confirmation_authorization
        previous_definition_gate = context.definition_gate_outcome
        previous_policy_audit_event_id = context.policy_audit_event_id
        previous_in_flight_result_taint = context.in_flight_result_taint
        previous_sensitive_read_exempted = context.sensitive_read_exempted
        sensitive_read_exempted = False
        if inline_confirmation_authorization is not None:
            context.tool_confirmation_authorization = inline_confirmation_authorization
        context.definition_gate_outcome = definition_gate
        context.policy_audit_event_id = policy_audit_event_id
        context.in_flight_result_taint = derive_tool_result_taint_source(
            descriptor=descriptor,
            call_id=call_id,
            default_unspecified_tool_output_tier=(
                self._taint_policy_config.default_unspecified_tool_output_tier
            ),
        )
        context.sensitive_read_exempted = False
        _approve_confirmed_script(context, name, arguments, call_id)
        try:
            result = await execute_authorized()
        except Exception:
            if descriptor is not None:
                await self._record_result_taint_and_audit(
                    descriptor=descriptor,
                    context=context,
                    call_id=call_id,
                    state_before_execution=state_before_execution,
                )
            raise
        finally:
            sensitive_read_exempted = context.sensitive_read_exempted
            context.definition_gate_outcome = previous_definition_gate
            context.policy_audit_event_id = previous_policy_audit_event_id
            context.in_flight_result_taint = previous_in_flight_result_taint
            context.sensitive_read_exempted = previous_sensitive_read_exempted
            if inline_confirmation_authorization is not None:
                context.tool_confirmation_authorization = (
                    previous_confirmation_authorization
                )

        if descriptor is not None:
            self._record_generic_sensitive_read(
                descriptor=descriptor,
                context=context,
                state_before_execution=state_before_execution,
                exempted=sensitive_read_exempted,
            )
            await self._record_result_taint_and_audit(
                descriptor=descriptor,
                context=context,
                call_id=call_id,
                state_before_execution=state_before_execution,
                result=result,
            )
        return result

    _NON_UNCHECKED_BROWSER_TOOLS = frozenset({
        "browser_autofill",
        "browser_fill_payment",
        "browser_report_login_outcome",
        "browser_claim_handback",
    })

    async def _evaluate_disclosure_exemption(
        self,
        *,
        descriptor: ToolDescriptor,
        context: ToolExecutionContext,
        state: TurnTaintState,
        sink_class: SinkClass,
        evaluation: TaintPolicyEvaluation,
    ) -> tuple[bool, str | None]:
        """Decide whether a disclosure-sink review resolves to audit."""
        from family_assistant.tools.browser_session import (  # noqa: PLC0415
            BROWSER_BRIEF_REVIEW_PROFILES,
            browser_scope_key,
            has_recorded_browser_session_review_mode,
        )

        scope = await browser_scope_key(context)
        if (
            context.processing_profile_id in BROWSER_BRIEF_REVIEW_PROFILES
            or has_recorded_browser_session_review_mode(scope)
        ):
            exempt = await self._is_browser_unchecked_exempt(
                descriptor=descriptor,
                context=context,
                scope=scope,
                state=state,
                sink_class=sink_class,
                evaluation=evaluation,
            )
            if exempt:
                return (
                    True,
                    "Browser brief-review exemption: session brief was reviewed "
                    "unchecked with no sensitive reads, handback, or protected session.",
                )
            return False, None

        exempt = self._is_confined_review_exempt(
            descriptor=descriptor,
            state=state,
            sink_class=sink_class,
            evaluation=evaluation,
            review_messages=context.tool_call_review_messages,
            active_request_role=(
                context.tool_call_review_trigger.active_request_role
                if context.tool_call_review_trigger is not None
                else "user"
            ),
        )
        return exempt, None

    async def _is_browser_unchecked_exempt(
        self,
        *,
        descriptor: ToolDescriptor,
        context: ToolExecutionContext,
        scope: str,
        state: TurnTaintState,
        sink_class: SinkClass,
        evaluation: TaintPolicyEvaluation,
    ) -> bool:
        """Whether a browser action in an ``unchecked`` delegated session resolves to audit."""
        from family_assistant.services.tool_call_review import (  # noqa: PLC0415
            browser_session_handed_back,
        )
        from family_assistant.tools.browser_backend import (  # noqa: PLC0415
            is_protected_browser_session,
        )
        from family_assistant.tools.browser_session import (  # noqa: PLC0415
            BROWSER_TOOL_NAMES,
            is_browser_scope_handed_back,
            is_browser_scope_unchecked,
            mark_browser_scope_checked,
        )

        if (
            self._review_config is not None
            and not self._review_config.browser_brief_review_enabled
        ):
            return False
        if (
            self._include_aggregated_context is not False
            or sink_class not in _REVIEW_DISCLOSURE_SINKS
            or evaluation.verdict_floor is not None
            or context.subconversation_id is None
        ):
            return False
        is_browser_tool = (
            descriptor.name in BROWSER_TOOL_NAMES or ToolTag.BROWSER in descriptor.tags
        ) and descriptor.name not in self._NON_UNCHECKED_BROWSER_TOOLS
        if not is_browser_tool:
            return False
        if (
            state.sensitive_reads
            or await is_protected_browser_session(context)
            or is_browser_scope_handed_back(scope)
            or browser_session_handed_back(context.tool_call_review_messages or ())
        ):
            mark_browser_scope_checked(scope)
            return False
        return is_browser_scope_unchecked(scope)

    def _is_confined_review_exempt(
        self,
        *,
        descriptor: ToolDescriptor,
        state: TurnTaintState,
        sink_class: SinkClass,
        evaluation: TaintPolicyEvaluation,
        review_messages: Sequence[object] | None,
        active_request_role: Literal["user", "system"],
    ) -> bool:
        """Return whether a disclosure review can safely resolve to audit."""
        return (
            self._include_aggregated_context is False
            and sink_class in _REVIEW_DISCLOSURE_SINKS
            and not state.sensitive_reads
            and not state.history_high_taint_present
            and _review_messages_are_current_turn_only(
                review_messages,
                active_request_role=active_request_role,
            )
            and evaluation.verdict_floor is None
        )

    def _review_policy_contexts(
        self,
        *,
        state: TurnTaintState,
        taint_evaluation: TaintPolicyEvaluation | None,
        static_evaluation: PolicyEvaluation | None,
    ) -> list[DelegatingPolicyContext]:
        contexts: list[DelegatingPolicyContext] = []
        if (
            taint_evaluation is not None
            and taint_evaluation.requested_outcome is TaintPolicyOutcome.ADJUDICATE
        ):
            observed_admission = (
                taint_evaluation.effective_outcome != taint_evaluation.requested_outcome
                and taint_evaluation.sink_class is SinkClass.AMBIENT_PROMPT_WRITE
            )
            description = (
                taint_evaluation.reason
                if observed_admission
                else (
                    f"Turn taint ({state.max_tier.config_value}) requires "
                    "review for this call."
                )
            )
            contexts.append(
                DelegatingPolicyContext(
                    kind="taint_cell",
                    identifier=(
                        f"{state.max_tier.config_value}."
                        f"{taint_evaluation.sink_class.value}"
                    ),
                    description=description,
                )
            )
        if (
            static_evaluation is not None
            and static_evaluation.decision is ToolPolicyDecision.REVIEW
        ):
            matched_rule = static_evaluation.matched_rule
            identifier = (
                f"{matched_rule.layer}:{matched_rule.declaration_order}"
                if matched_rule is not None
                else "default"
            )
            contexts.append(
                DelegatingPolicyContext(
                    kind="static_rule",
                    identifier=identifier,
                    description=static_evaluation.reason,
                )
            )
        return contexts

    def _review_constraints(
        self,
        *,
        taint_evaluation: TaintPolicyEvaluation | None,
        static_evaluation: PolicyEvaluation | None,
        include_observe_taint_constraints: bool,
    ) -> ToolCallReviewConstraints:
        floors = [ToolCallReviewVerdict.ALLOW]
        fallbacks: list[ToolCallReviewVerdict] = []
        static_decision = (
            static_evaluation.decision if static_evaluation is not None else None
        )
        if taint_evaluation is not None and (
            taint_evaluation.mode is TaintPolicyMode.ENFORCE
            or include_observe_taint_constraints
        ):
            if taint_evaluation.verdict_floor is not None:
                floors.append(
                    _review_verdict_for_taint_outcome(taint_evaluation.verdict_floor)
                )
            if taint_evaluation.fallback_outcome is not None:
                fallbacks.append(
                    _review_verdict_for_taint_outcome(taint_evaluation.fallback_outcome)
                )
            if taint_evaluation.effective_outcome is TaintPolicyOutcome.CONFIRM:
                floors.append(ToolCallReviewVerdict.CONFIRM)
                fallbacks.append(ToolCallReviewVerdict.CONFIRM)
        if static_decision is ToolPolicyDecision.REVIEW:
            fallbacks.append(ToolCallReviewVerdict.CONFIRM)
        elif static_decision is ToolPolicyDecision.CONFIRM:
            floors.append(ToolCallReviewVerdict.CONFIRM)
            fallbacks.append(ToolCallReviewVerdict.CONFIRM)
        floor = _strictest_review_verdict(floors)
        if (
            taint_evaluation is not None
            and taint_evaluation.sink_class is SinkClass.AMBIENT_PROMPT_WRITE
            and taint_evaluation.mode is TaintPolicyMode.OBSERVE
        ):
            # Observe mode never asks a human, so an admission confirm could
            # only ever mean "not admitted". Offer the judge the verdicts that
            # have distinct effects.
            return ToolCallReviewConstraints(
                available_verdicts=_review_verdict_space(floor)
                - {ToolCallReviewVerdict.CONFIRM},
                fallback_verdict=ToolCallReviewVerdict.DENY,
            )
        fallback = _strictest_review_verdict([
            *fallbacks,
            ToolCallReviewVerdict.CONFIRM,
        ])
        if fallback not in _review_verdict_space(floor):
            fallback = floor
        return ToolCallReviewConstraints(
            available_verdicts=_review_verdict_space(floor),
            fallback_verdict=fallback,
        )

    async def review_firing_program(self, context: ToolExecutionContext) -> str | None:
        """Review an unresolved definition's firing once, before it runs.

        Returns ``None`` when the program may run, or why it may not. A program
        that reaches no gated action runs without a review. Nobody can confirm
        a firing, so the verdict is allow (plainly or watched) or deny; an
        allow approves the running program. Observe records the verdict and
        never stops the firing.
        """
        scope = context.script_execution
        if scope is None:
            raise ValueError("a firing review needs the firing's running program")
        prepared = scope.invocation
        state = (
            context.taint_tracker.snapshot()
            if context.taint_tracker is not None
            else TurnTaintState.empty()
        )
        gate = await self._gated_program_capability(prepared, state)
        if gate is None:
            return None
        evaluation = self._taint_evaluator.evaluate(
            state=state, sink_class=SinkClass.SANDBOX_NETWORK
        )
        # Static policy enforces in every mode, so only a taint-asked review
        # is a forecast.
        forecast = evaluation.mode is TaintPolicyMode.OBSERVE and not gate.static
        result = await self._review_tool_call(
            descriptor=_FIRING_PROGRAM_DESCRIPTOR,
            arguments={
                "script": prepared.review.source,
                "globals": dict(prepared.review.inputs),
            },
            context=replace(context, script_execution=None, prepared_script=prepared),
            call_id=None,
            state=state,
            sink_class=SinkClass.SANDBOX_NETWORK,
            taint_evaluation=evaluation,
            static_evaluation=None,
            include_observe_taint_constraints=forecast,
            forecast=forecast,
            gated_capability=gate.name,
            unattended=True,
        )
        if (
            result.verdict in _ALLOWING_VERDICTS
            and result.status is ToolCallReviewStatus.MODEL_VERDICT
            and not result.used_fallback
        ):
            prepared.approved = True
            prepared.watched_tools = frozenset(result.watched_tools)
            prepared.review = replace(
                prepared.review,
                decision=result.verdict.value,
                review_id=result.audit_event_id,
            )
            return None
        prepared.review = replace(
            prepared.review,
            decision=f"{result.verdict.value}:{result.status.value}",
            review_id=result.audit_event_id,
        )
        if forecast:
            return None
        return result.reason

    async def _gated_program_capability(
        self, prepared: PreparedScriptInvocation, state: TurnTaintState
    ) -> _ProgramGate | None:
        """A gated action the program can reach, judged as if it read untrusted data.

        Uses the evaluations its calls will face: the static policy this
        provider wraps, and the taint cell each capability's sink resolves to
        once the program has read external content. Over-inclusion costs one
        review.
        """
        reachable = prepared.reachable_capabilities()
        if not reachable:
            return None
        worst = state.add_source(
            TaintSource(
                source_type=TaintSourceType.TOOL_OUTPUT,
                source_id=None,
                tier=SourceTrustTier.UNKNOWN_EXTERNAL,
                labels=frozenset(),
                reason="Content the program may read while it runs.",
            )
        )
        descriptors = {
            descriptor.name: descriptor
            for descriptor in await self._descriptor_provider.get_tool_descriptors()
        }
        gating = {
            TaintPolicyOutcome.ADJUDICATE,
            TaintPolicyOutcome.CONFIRM,
            TaintPolicyOutcome.DENY,
        }
        policy = find_provider_by_type(
            self.wrapped_provider, PolicyEnforcingToolsProvider
        )
        for name in sorted(reachable):
            if (
                policy is not None
                and name in descriptors
                and policy.policy_engine.may_gate(descriptors[name])
            ):
                return _ProgramGate(name=name, static=True)
            if name in GATED_EXTERNAL_FUNCTIONS:
                sink_class = SinkClass.SANDBOX_NETWORK
            elif name in descriptors:
                sink_class = resolve_tool_sink_class(
                    descriptors[name], None, self._delegation_sink_classes
                )
            else:
                continue
            requested = self._taint_evaluator.evaluate(
                state=worst, sink_class=sink_class
            ).requested_outcome
            if requested in gating:
                return _ProgramGate(name=name, static=False)
        return None

    def _reviewer_revision(self) -> str:
        """Identify the reviewer that produced a verdict, for a later filterable review.

        A recorded ``judge_allowed`` stands until the content changes, so
        recalibrating the reviewer -- a new model, new guidance, or a retuned
        prompt -- must be visible when an operator comes to review the
        judge-cured estate. All three change the verdict, so all three feed the
        identifier.
        """
        config = self._review_config
        model = f"{config.provider or 'default'}/{config.model}" if config else "none"
        guidance = "\n".join((
            config.guidance if config is not None else "",
            self._deployment_review_guidance,
            self._profile_review_guidance,
        ))
        digest = hashlib.sha256(guidance.encode("utf-8")).hexdigest()[:12]
        return f"{model}@{digest}+prompt-{review_prompt_revision()}"

    def _allow_is_enforce_equivalent(
        self,
        *,
        taint_evaluation: TaintPolicyEvaluation | None,
        static_evaluation: PolicyEvaluation | None,
    ) -> bool:
        """Whether ``enforce`` would have offered ``allow`` at this cell.

        A merged review under ``observe`` deliberately omits the taint cell's
        constraints, so a floored cell whose space is ``{confirm, deny}`` gets
        ``allow`` back through the static layer's presence -- a verdict
        ``enforce`` could never have issued, and therefore one that cannot cure.
        Recomputing the constraints with those constraints applied is what tells
        the two apart, and it is only ever consulted for curing: the verdict the
        call actually ran under is unchanged.
        """
        enforce_equivalent = self._review_constraints(
            taint_evaluation=taint_evaluation,
            static_evaluation=static_evaluation,
            include_observe_taint_constraints=True,
        )
        return ToolCallReviewVerdict.ALLOW in enforce_equivalent.available_verdicts

    def _judge_gate_outcome(
        self,
        *,
        review_result: ToolCallReviewResult,
        taint_review: bool,
        taint_evaluation: TaintPolicyEvaluation | None,
        static_evaluation: PolicyEvaluation | None,
    ) -> DefinitionGateOutcome:
        """Record how a reviewer verdict left the gate, for any definition the call writes."""
        disposition = {
            ToolCallReviewVerdict.ALLOW: CreationDisposition.JUDGE_ALLOWED,
            ToolCallReviewVerdict.ALLOW_WATCHED: CreationDisposition.JUDGE_ALLOWED,
            ToolCallReviewVerdict.CONFIRM: CreationDisposition.JUDGE_CONFIRM_REQUIRED,
            ToolCallReviewVerdict.DENY: CreationDisposition.JUDGE_DENIED,
        }[review_result.verdict]
        return DefinitionGateOutcome(
            disposition=disposition,
            gate=self._gate_provenance(
                layer=GateLayer.TAINT_CELL if taint_review else GateLayer.STATIC_RULE,
                taint_evaluation=taint_evaluation,
                verdict_id=review_result.audit_event_id,
            ),
            cure_permitted=self._allow_is_enforce_equivalent(
                taint_evaluation=taint_evaluation,
                static_evaluation=static_evaluation,
            ),
        )

    def _gate_provenance(
        self,
        *,
        layer: GateLayer,
        taint_evaluation: TaintPolicyEvaluation | None,
        verdict_id: str | None = None,
    ) -> GateProvenance:
        return GateProvenance(
            layer=layer,
            mode=(
                taint_evaluation.mode.value
                if taint_evaluation is not None
                else _NO_TAINT_GATE_MODE
            ),
            reviewer_revision=self._reviewer_revision(),
            verdict_id=verdict_id,
        )

    async def _review_tool_call(
        self,
        *,
        descriptor: ToolDescriptor,
        arguments: Mapping[str, object],
        context: ToolExecutionContext,
        call_id: str | None,
        state: TurnTaintState,
        sink_class: SinkClass,
        taint_evaluation: TaintPolicyEvaluation | None,
        static_evaluation: PolicyEvaluation | None,
        include_observe_taint_constraints: bool,
        count_reserved: bool = False,
        forecast: bool = False,
        watched: bool = False,
        gated_capability: str | None = None,
        unattended: bool = False,
    ) -> ToolCallReviewResult:
        """Run one review of one call.

        ``forecast`` marks a review whose verdict binds nothing, so its denials
        count only towards the forecast of an escalation. ``watched`` marks a
        call the running program's review asked to see on its own; its verdict
        decides this call only. ``gated_capability`` names a gated action the
        program under review can reach, when that alone asked for the review.
        ``unattended`` withholds ``confirm``: nobody can answer one, so a
        verdict that is not an allow is a denial.
        """
        constraints = self._review_constraints(
            taint_evaluation=taint_evaluation,
            static_evaluation=static_evaluation,
            include_observe_taint_constraints=include_observe_taint_constraints,
        )
        enforce_constraints = (
            self._review_constraints(
                taint_evaluation=taint_evaluation,
                static_evaluation=static_evaluation,
                include_observe_taint_constraints=True,
            )
            if taint_evaluation is not None
            and taint_evaluation.mode is TaintPolicyMode.OBSERVE
            and not include_observe_taint_constraints
            else None
        )
        if unattended:
            constraints = _without_confirm(constraints)
            if enforce_constraints is not None:
                enforce_constraints = _without_confirm(enforce_constraints)
        config = self._review_config
        budget_exhausted = (
            config is not None
            and context.tool_call_review_state.review_count
            >= config.max_reviews_per_turn
            and not count_reserved
        )
        if not budget_exhausted and not count_reserved:
            context.tool_call_review_state.review_count += 1
        messages = context.tool_call_review_messages
        if messages is None:
            messages = (
                await context.db_context.message_history.get_by_turn_id(context.turn_id)
                if context.turn_id is not None
                else []
            )
        human_decisions = await self._human_confirmation_decisions(
            context=context, messages=messages
        )
        human_question_answers = await self._human_question_answers(context=context)
        destination_echo = compute_trusted_destination_echo(
            _destination_argument(descriptor, arguments),
            messages,
            trigger=context.tool_call_review_trigger,
            human_decisions=human_decisions,
        )
        policy_contexts = self._review_policy_contexts(
            state=state,
            taint_evaluation=taint_evaluation,
            static_evaluation=static_evaluation,
        )
        if gated_capability is not None:
            policy_contexts.append(
                DelegatingPolicyContext(
                    kind="program_capability",
                    identifier=gated_capability,
                    description=(
                        "The program can reach a gated action, so it is "
                        "reviewed before it runs."
                    ),
                )
            )
        if watched:
            policy_contexts.append(
                DelegatingPolicyContext(
                    kind="program_watch",
                    identifier=descriptor.name,
                    description=(
                        "The enclosing program was allowed on condition that "
                        "each of its calls to this tool is reviewed on its own."
                    ),
                )
            )
        browser_handed_back = False
        if ToolTag.BROWSER in descriptor.tags:
            from family_assistant.tools.browser_session import (  # noqa: PLC0415
                browser_scope_key,
                is_browser_scope_handed_back,
            )

            browser_handed_back = is_browser_scope_handed_back(
                await browser_scope_key(context)
            )
        review_input = ToolCallReviewInput(
            messages=messages,
            descriptor=descriptor,
            arguments=arguments,
            sink_class=sink_class,
            taint_state=state,
            policy_contexts=policy_contexts,
            ambient_context=await _ambient_review_context(context),
            deployment_guidance=self._deployment_review_guidance,
            profile_guidance=self._profile_review_guidance,
            trigger=context.tool_call_review_trigger,
            destination_echo=destination_echo,
            script=context.prepared_script.review
            if context.prepared_script is not None
            else None,
            enclosing_scripts=context.script_execution.review_contexts()
            if context.script_execution is not None
            else (),
            watched_call=watched,
            human_decisions=human_decisions,
            human_question_answers=human_question_answers,
            browser_handed_back=browser_handed_back,
            stored_definition_change=await describe_stored_definition_change(
                descriptor, context.db_context, arguments
            ),
        )
        constraints = program_review_constraints(review_input, constraints)
        if enforce_constraints is not None:
            enforce_constraints = program_review_constraints(
                review_input, enforce_constraints
            )
        if self._tool_call_reviewer is None:
            delegating_reason = " ".join(
                item.description for item in policy_contexts if item.description
            )
            result = ToolCallReviewResult(
                verdict=constraints.fallback_verdict,
                reason=(
                    f"{delegating_reason} Tool-call reviewer is not configured. "
                    "Using caller "
                    f"fallback '{constraints.fallback_verdict.value}'."
                ).strip(),
                status=ToolCallReviewStatus.DISABLED_FALLBACK,
                latency_ms=0,
                used_fallback=True,
            )
        else:
            result = await self._tool_call_reviewer.review_tool_call(
                review_input,
                constraints,
                budget_exhausted=budget_exhausted,
            )
        audit_event_id = await self._record_tool_call_review_audit(
            descriptor=descriptor,
            arguments=arguments,
            context=context,
            call_id=call_id,
            state=state,
            sink_class=sink_class,
            policy_contexts=policy_contexts,
            constraints=constraints,
            destination_echo=(
                destination_echo.matched if destination_echo is not None else None
            ),
            result=result,
            mode=taint_evaluation.mode if taint_evaluation is not None else None,
            enforce_constraints=enforce_constraints,
            human_decision_count=len(human_decisions),
            human_question_answer_count=len(human_question_answers),
        )
        result = result.model_copy(update={"audit_event_id": audit_event_id})
        review_state = context.tool_call_review_state
        if _is_escalatable_review_denial(result, constraints):
            review_state.forecast_consecutive_denials += 1
            review_state.forecast_total_denials += 1
            if not forecast:
                review_state.consecutive_denials += 1
                review_state.total_denials += 1
        elif (
            result.verdict is not ToolCallReviewVerdict.DENY
            and not result.used_fallback
            and not (
                result.verdict is ToolCallReviewVerdict.CONFIRM
                and (
                    self._review_confirmation_unavailable(descriptor, context)
                    or self._should_steer_confirm_to_ask(
                        context=context,
                        constraints=constraints,
                        review_result=result,
                    )
                )
            )
        ):
            # A non-escalatable deny, a fallback verdict (for example a timeout
            # falling back to confirm), a steer-to-ask confirm, or an
            # undeliverable confirm neither increments nor resets the denial
            # streak.
            review_state.forecast_consecutive_denials = 0
            if not forecast:
                review_state.consecutive_denials = 0
        return result

    async def _human_confirmation_decisions(
        self,
        *,
        context: ToolExecutionContext,
        messages: Sequence[LLMMessage],
    ) -> tuple[HumanConfirmationDecision, ...]:
        """Human decisions on confirmations for the tool calls the reviewer can see.

        Keyed by the tool call ids in the reviewed history, plus sibling
        subconversation decisions in the same conversation within the history
        window when running inside a delegated subconversation.
        """
        tool_call_ids = [
            tool_call.id
            for message in messages
            for tool_call in getattr(message, "tool_calls", None) or ()
        ]
        include_subconversations_since = (
            (context.clock or SystemClock()).now() - MAX_EARLIER_REQUEST_AGE
            if context.subconversation_id is not None
            else None
        )
        if not tool_call_ids and include_subconversations_since is None:
            return ()
        rows = await context.db_context.confirmation_requests.list_human_decisions_for_tool_calls(
            tool_call_ids=tool_call_ids,
            interface_type=context.interface_type,
            conversation_id=context.conversation_id,
            include_subconversations_since=include_subconversations_since,
        )
        decisions: list[HumanConfirmationDecision] = []
        for row in rows:
            resolved_at = row["resolved_at"]
            if resolved_at is None:
                continue
            approved = row["status"] == "approved"
            decided_descriptor = (
                await self.get_tool_descriptor(row["tool_name"]) if approved else None
            )
            decisions.append(
                human_decision_from_confirmation(
                    tool_name=row["tool_name"],
                    approved=approved,
                    decided_at=resolved_at,
                    prompt=row["confirmation_prompt"],
                    destination=(
                        _destination_argument(decided_descriptor, row["tool_args_json"])
                        if decided_descriptor is not None
                        else None
                    ),
                )
            )
        return tuple(decisions)

    async def _human_question_answers(
        self,
        *,
        context: ToolExecutionContext,
    ) -> tuple[HumanQuestionAnswer, ...]:
        """Recorded human answers to AskUserQuestion prompts in this conversation."""
        rows = await context.db_context.user_questions.list_answered_for_conversation(
            conversation_id=context.conversation_id,
            subconversation_id=context.subconversation_id,
            include_root_conversation=context.subconversation_id is not None,
        )
        recorded: list[HumanQuestionAnswer] = []
        for row in rows:
            answered_at = row["answered_at"]
            if answered_at is None:
                continue
            recorded.append(
                HumanQuestionAnswer(
                    request_id=row["id"],
                    title=row["title"],
                    questions=tuple(dict(q) for q in row["questions_json"]),
                    answers=row["answers_json"],
                    answer_text=row["answer_text"],
                    status=row["status"],
                    answered_at=answered_at,
                    answered_via_interface=row["answered_via_interface"],
                )
            )
        return tuple(recorded)

    def _start_shadow_review(
        self,
        *,
        descriptor: ToolDescriptor,
        arguments: Mapping[str, object],
        context: ToolExecutionContext,
        call_id: str | None,
        state: TurnTaintState,
        sink_class: SinkClass,
        taint_evaluation: TaintPolicyEvaluation,
        static_evaluation: PolicyEvaluation | None,
        pending: PendingDefinitionReview | None = None,
        escalates: bool = False,
        watched: bool = False,
        unattended: bool = False,
    ) -> None:
        """Review off the critical path; ``escalates`` forecasts a denial escalation.

        A detached review updates the forecast counters whenever it finishes,
        not in the order the calls were made, so the forecast escalation is
        approximate.
        """
        config = self._review_config
        budget_exhausted = (
            config is not None
            and context.tool_call_review_state.review_count
            >= config.max_reviews_per_turn
        )
        if not budget_exhausted:
            context.tool_call_review_state.review_count += 1
        review = self._review_tool_call(
            descriptor=descriptor,
            arguments=dict(arguments),
            context=context,
            call_id=call_id,
            state=state,
            sink_class=sink_class,
            taint_evaluation=taint_evaluation,
            static_evaluation=static_evaluation,
            include_observe_taint_constraints=True,
            count_reserved=not budget_exhausted,
            forecast=True,
            watched=watched,
            unattended=unattended,
        )
        if escalates:
            review = self._forecast_escalation_after(
                review,
                descriptor=descriptor,
                arguments=arguments,
                context=context,
                call_id=call_id,
                state=state,
                sink_class=sink_class,
                taint_evaluation=taint_evaluation,
                static_evaluation=static_evaluation,
            )
        task = spawn_detached(
            review
            if pending is None
            else self._attach_shadow_verdict(
                review,
                context=context,
                pending=pending,
                taint_evaluation=taint_evaluation,
            ),
            name=f"shadow-tool-call-review:{descriptor.name}",
        )
        self._review_tasks.add(task)
        task.add_done_callback(self._finish_shadow_review)

    async def _forecast_escalation_after(
        self,
        review: Awaitable[ToolCallReviewResult],
        *,
        descriptor: ToolDescriptor,
        arguments: Mapping[str, object],
        context: ToolExecutionContext,
        call_id: str | None,
        state: TurnTaintState,
        sink_class: SinkClass,
        taint_evaluation: TaintPolicyEvaluation,
        static_evaluation: PolicyEvaluation | None,
    ) -> ToolCallReviewResult:
        result = await review
        await self._record_forecast_escalation(
            descriptor=descriptor,
            arguments=arguments,
            context=context,
            call_id=call_id,
            state=state,
            sink_class=sink_class,
            taint_evaluation=taint_evaluation,
            static_evaluation=static_evaluation,
            review_result=result,
        )
        return result

    async def _record_forecast_consequence(
        self,
        *,
        descriptor: ToolDescriptor,
        arguments: Mapping[str, object],
        context: ToolExecutionContext,
        call_id: str | None,
        state: TurnTaintState,
        sink_class: SinkClass,
        taint_evaluation: TaintPolicyEvaluation,
        static_evaluation: PolicyEvaluation | None,
        review_result: ToolCallReviewResult,
    ) -> None:
        """Record what enforce would do with an observe-mode verdict, without doing it.

        A ``confirm`` of the program a call starts counts as approved: under
        enforce a person either approves it, and its operations inherit, or
        the program never runs, and either way it prompts nothing further.
        The approval is marked a forecast, so it binds no live gate and no
        definition is stamped as confirmed by it.
        """
        if review_result.verdict is ToolCallReviewVerdict.CONFIRM:
            _approve_prepared_script(
                context,
                "confirm:forecast",
                review_result.audit_event_id,
                forecast=True,
            )
        elif review_result.verdict is ToolCallReviewVerdict.DENY:
            await self._record_forecast_escalation(
                descriptor=descriptor,
                arguments=arguments,
                context=context,
                call_id=call_id,
                state=state,
                sink_class=sink_class,
                taint_evaluation=taint_evaluation,
                static_evaluation=static_evaluation,
                review_result=review_result,
            )

    async def _record_forecast_escalation(
        self,
        *,
        descriptor: ToolDescriptor,
        arguments: Mapping[str, object],
        context: ToolExecutionContext,
        call_id: str | None,
        state: TurnTaintState,
        sink_class: SinkClass,
        taint_evaluation: TaintPolicyEvaluation,
        static_evaluation: PolicyEvaluation | None,
        review_result: ToolCallReviewResult,
    ) -> None:
        """Record, once per turn, where enforce's denial escalation would trip."""
        constraints = self._review_constraints(
            taint_evaluation=taint_evaluation,
            static_evaluation=static_evaluation,
            include_observe_taint_constraints=True,
        )
        review_state = context.tool_call_review_state
        if (
            not _is_escalatable_review_denial(review_result, constraints)
            or review_state.forecast_escalation_handled
            or not self._escalation_threshold_reached(
                consecutive=review_state.forecast_consecutive_denials,
                total=review_state.forecast_total_denials,
            )
        ):
            return
        review_state.forecast_escalation_handled = True
        await self._record_review_escalation_audit(
            descriptor=descriptor,
            arguments=arguments,
            context=context,
            call_id=call_id,
            state=state,
            sink_class=sink_class,
            mode=taint_evaluation.mode,
            constraints=constraints,
            status=(
                "escalation_would_terminate"
                if self._review_confirmation_unavailable(descriptor, context)
                else "escalation_would_confirm"
            ),
        )

    def _escalation_threshold_reached(self, *, consecutive: int, total: int) -> bool:
        config = self._review_config
        return config is not None and (
            consecutive >= config.escalation.consecutive_denials
            or total >= config.escalation.total_denials_per_turn
        )

    async def _attach_shadow_verdict(
        self,
        review: Awaitable[ToolCallReviewResult],
        *,
        context: ToolExecutionContext,
        pending: PendingDefinitionReview,
        taint_evaluation: TaintPolicyEvaluation,
    ) -> ToolCallReviewResult:
        """Carry an off-critical-path verdict back to the definitions it judged.

        The shadow review runs under the enforce-equivalent verdict space
        already, so an ``allow`` here is one ``enforce`` would have issued. It
        attaches once the gated call has settled, because only then is every
        write it made registered; each store then checks the write id itself, so
        a mutation racing the review keeps its own pending record.
        """
        result = await review
        await pending.settled.wait()
        if not pending.writes:
            return result
        disposition = {
            ToolCallReviewVerdict.ALLOW: CreationDisposition.JUDGE_ALLOWED,
            ToolCallReviewVerdict.CONFIRM: CreationDisposition.JUDGE_CONFIRM_REQUIRED,
            ToolCallReviewVerdict.DENY: CreationDisposition.JUDGE_DENIED,
        }[result.verdict]
        attached = await attach_pending_verdict(
            context.db_context,
            pending,
            disposition=disposition,
            gate=self._gate_provenance(
                layer=GateLayer.TAINT_CELL,
                taint_evaluation=taint_evaluation,
                verdict_id=result.audit_event_id,
            ),
        )
        if attached and not disposition.cures:
            await self._post_admission_rejection(
                context, pending=pending, reason=result.reason
            )
        return result

    async def _post_admission_rejection(
        self,
        context: ToolExecutionContext,
        *,
        pending: PendingDefinitionReview,
        reason: str,
    ) -> None:
        """Show the user, where the definition was written, that review did not admit it.

        The assistant has already reported the write a success: under
        ``observe`` this verdict lands after the call returned. Posting is a
        courtesy on a verdict already recorded, so a failure is logged rather
        than raised into the detached review.
        """
        db = context.db_context
        try:
            posted = await post_review_rejection_notice(
                db,
                context.processing_service.app_config
                if context.processing_service is not None
                else None,
                stage="admission",
                interface_type=context.interface_type,
                conversation_id=context.conversation_id,
                home_owner_user_id=None,
                artifact_refs=await review_refs_for_writes(db, pending.writes),
                fallback_name="An automation",
                source="",
                reason=reason,
                taint_metadata=(
                    context.taint_tracker.snapshot()
                    if context.taint_tracker is not None
                    else TurnTaintState.empty()
                ).to_metadata(),
                now=(context.clock or SystemClock()).now(),
            )
            if posted is not None:
                await announce_review_rejection(
                    posted,
                    chat_interfaces=context.chat_interfaces,
                    chat_interface=context.chat_interface,
                )
        except Exception:
            logger.exception("Failed to post the admission rejection notice")

    def _finish_shadow_review(self, task: asyncio.Task[object]) -> None:
        self._review_tasks.discard(task)
        if task.cancelled():
            return
        try:
            task.result()
        except Exception:
            logger.exception("Detached tool-call shadow review failed")

    async def _record_script_inheritance(
        self,
        context: ToolExecutionContext,
        name: str,
        call_id: str | None,
        state: TurnTaintState,
        sink_class: SinkClass,
        *,
        taint_evaluation: TaintPolicyEvaluation | None,
        static_evaluation: PolicyEvaluation | None,
    ) -> None:
        """Audit an inherited call, with the floor enforce would apply under observe.

        Observe leaves the taint cell's floors out of the live check, so an
        inherited call on a floored cell runs; the event records the denial
        or confirmation enforce would have required instead of an allow.
        """
        would = self._inherited_forecast_floor(
            taint_evaluation=taint_evaluation, static_evaluation=static_evaluation
        )
        await self._record_taint_audit_event(
            context=context,
            event_type="script_inherited_authorization",
            tool_name=name,
            tool_call_id=call_id,
            sink_class=sink_class.value,
            state=state,
            requested_outcome="adjudicate",
            effective_outcome=would.value if would is not None else "allow",
            mode=(
                taint_evaluation.mode.value
                if taint_evaluation is not None
                else self._taint_evaluator.mode.value
            ),
            reason=(
                "Covered deterministic operation inherits the enclosing program's approval; runtime controls remain enforced."
                if would is None
                else "Covered deterministic operation inherits the enclosing program's approval, but enforce's "
                f"floor for this cell would {would.value} it; observe mode ran it."
            ),
            arguments_summary=None,
            review_status=(
                "inherited_script_approval"
                if would is None
                else f"inherited_would_{would.value}"
            ),
            review_context={
                "script_authorization": (
                    "inherited_forecast"
                    if context.script_execution is not None
                    and context.script_execution.approval_is_forecast
                    else "inherited"
                )
            },
        )

    def _inherited_forecast_floor(
        self,
        *,
        taint_evaluation: TaintPolicyEvaluation | None,
        static_evaluation: PolicyEvaluation | None,
    ) -> ToolCallReviewVerdict | None:
        """The deny or confirm floor enforce would put on an inherited call."""
        if (
            taint_evaluation is None
            or taint_evaluation.mode is not TaintPolicyMode.OBSERVE
        ):
            return None
        requested = taint_evaluation.requested_outcome
        if requested in {TaintPolicyOutcome.DENY, TaintPolicyOutcome.REDACT}:
            return ToolCallReviewVerdict.DENY
        if requested is TaintPolicyOutcome.CONFIRM:
            return ToolCallReviewVerdict.CONFIRM
        available = self._review_constraints(
            taint_evaluation=taint_evaluation,
            static_evaluation=static_evaluation,
            include_observe_taint_constraints=True,
        ).available_verdicts
        if available == frozenset({ToolCallReviewVerdict.DENY}):
            return ToolCallReviewVerdict.DENY
        if ToolCallReviewVerdict.ALLOW not in available:
            return ToolCallReviewVerdict.CONFIRM
        return None

    async def _record_taint_audit_event(
        self,
        *,
        context: ToolExecutionContext,
        event_type: str,
        tool_name: str,
        tool_call_id: str | None,
        sink_class: str | None,
        state: TurnTaintState,
        requested_outcome: str | None,
        effective_outcome: str | None,
        mode: str | None,
        reason: str,
        arguments_summary: TaintAuditArgumentsSummary | None,
        artifact_id: str | None = None,
        review_verdict: str | None = None,
        review_status: str | None = None,
        review_latency_ms: float | None = None,
        review_context: TaintAuditReviewContext | None = None,
        result_tier: SourceTrustTier | None = None,
    ) -> str:
        """Persist a taint audit event with bounded sources and provenance counts."""
        event_id = str(uuid.uuid4())
        payload_context: TaintAuditReviewContext = (
            dict(review_context) if review_context is not None else {}  # type: ignore[assignment]
        )
        if context.script_execution is not None:
            payload_context["parent_script_review_id"] = (
                context.script_execution.approving_review_id
            )
        payload_context["total_source_count"] = state.total_source_count
        payload_context["distinct_source_count"] = state.distinct_source_count
        payload_context["omitted_source_count"] = state.omitted_source_count

        await context.db_context.taint_audit_events.add(
            event_id=event_id,
            event_type=event_type,
            conversation_id=context.conversation_id,
            turn_id=context.turn_id,
            processing_profile_id=context.processing_profile_id,
            subconversation_id=context.subconversation_id,
            tool_name=tool_name,
            tool_call_id=tool_call_id,
            sink_class=sink_class,
            max_tier=state.max_tier.config_value,
            result_tier=result_tier.config_value if result_tier is not None else None,
            sources=taint_audit_sources(state),
            requested_outcome=requested_outcome,
            effective_outcome=effective_outcome,
            mode=mode,
            reason=reason,
            arguments_summary=arguments_summary,
            artifact_id=artifact_id,
            review_verdict=review_verdict,
            review_status=review_status,
            review_latency_ms=review_latency_ms,
            review_context=payload_context,
        )
        return event_id

    async def _record_tool_call_review_audit(
        self,
        *,
        descriptor: ToolDescriptor,
        arguments: Mapping[str, object],
        context: ToolExecutionContext,
        call_id: str | None,
        state: TurnTaintState,
        sink_class: SinkClass,
        policy_contexts: list[DelegatingPolicyContext],
        constraints: ToolCallReviewConstraints,
        destination_echo: bool | None,
        result: ToolCallReviewResult,
        mode: TaintPolicyMode | None,
        enforce_constraints: ToolCallReviewConstraints | None,
        human_decision_count: int = 0,
        human_question_answer_count: int = 0,
    ) -> str:
        review_context: TaintAuditReviewContext = {
            "delegating_contexts": [
                f"{item.kind}:{item.identifier}" for item in policy_contexts
            ],
            "allowed_verdicts": sorted(
                verdict.value for verdict in constraints.available_verdicts
            ),
            "fallback_verdict": constraints.fallback_verdict.value,
            "used_fallback": result.used_fallback,
            "destination_echo": destination_echo,
            "reviewer_revision": self._reviewer_revision(),
            "human_decision_count": human_decision_count,
            "human_question_answer_count": human_question_answer_count,
        }
        if result.watched_tools:
            review_context["watched_tools"] = list(result.watched_tools)
        if enforce_constraints is not None:
            # A live review in observe mode leaves out the taint cell's
            # constraints; enforce would not, so a forecast reads its verdict
            # against this space instead.
            review_context["enforce_available_verdicts"] = sorted(
                verdict.value for verdict in enforce_constraints.available_verdicts
            )
        return await self._record_taint_audit_event(
            context=context,
            event_type="tool_call_review",
            tool_name=descriptor.name,
            tool_call_id=call_id,
            sink_class=sink_class.value,
            state=state,
            requested_outcome="review",
            effective_outcome=result.verdict.value,
            mode=mode.value if mode is not None else None,
            reason=result.reason,
            arguments_summary=_summarize_tool_arguments(
                arguments,
                safe_keys=_descriptor_argument_keys(descriptor),
            ),
            review_verdict=result.verdict.value,
            review_status=result.status.value,
            review_latency_ms=result.latency_ms,
            review_context=review_context,
        )

    async def _record_confined_exemption_audit(
        self,
        *,
        descriptor: ToolDescriptor,
        arguments: Mapping[str, object],
        context: ToolExecutionContext,
        call_id: str | None,
        state: TurnTaintState,
        evaluation: TaintPolicyEvaluation,
        reason: str | None = None,
    ) -> None:
        review_context: TaintAuditReviewContext = {
            "delegating_contexts": [
                f"taint_cell:{state.max_tier.config_value}."
                f"{evaluation.sink_class.value}"
            ],
            "allowed_verdicts": [],
            "fallback_verdict": (
                evaluation.fallback_outcome.value
                if evaluation.fallback_outcome is not None
                else ToolCallReviewVerdict.CONFIRM.value
            ),
            "used_fallback": False,
            "destination_echo": None,
        }
        await self._record_taint_audit_event(
            context=context,
            event_type="tool_call_review",
            tool_name=descriptor.name,
            tool_call_id=call_id,
            sink_class=evaluation.sink_class.value,
            state=state,
            requested_outcome=TaintPolicyOutcome.ADJUDICATE.value,
            effective_outcome=TaintPolicyOutcome.AUDIT.value,
            mode=evaluation.mode.value,
            reason=reason
            or (
                "Confined-profile disclosure exemption: aggregated context is "
                "excluded, the reviewer window is current-turn-only, and the turn "
                "has no sensitive reads or high-taint history."
            ),
            arguments_summary=_summarize_tool_arguments(
                arguments,
                safe_keys=_descriptor_argument_keys(descriptor),
            ),
            review_status=ToolCallReviewStatus.CONFINED_EXEMPTION.value,
            review_context=review_context,
        )

    @staticmethod
    def _is_unattended_review_run(context: ToolExecutionContext) -> bool:
        trigger = context.tool_call_review_trigger
        return (
            trigger is not None and trigger.started_by == "stored_definition"
        ) or context.interface_type == "email"

    @classmethod
    def _should_steer_confirm_to_ask(
        cls,
        *,
        context: ToolExecutionContext,
        constraints: ToolCallReviewConstraints,
        review_result: ToolCallReviewResult,
    ) -> bool:
        """Whether a reviewer ``confirm`` steers to asking rather than Approve/Reject."""
        return (
            review_result.verdict is ToolCallReviewVerdict.CONFIRM
            and not review_result.used_fallback
            and ToolCallReviewVerdict.ALLOW in constraints.available_verdicts
            and not cls._is_unattended_review_run(context)
            and not context.in_script
            and context.script_execution is None
        )

    async def _has_ask_user_question(self, context: ToolExecutionContext) -> bool:
        if context.interface_type in {"voice", "telephone"}:
            return False
        ask_descriptor = await self._descriptor_provider.get_tool_descriptor(
            "ask_user_question"
        )
        if ask_descriptor is None:
            return True
        policy = find_provider_by_type(
            self.wrapped_provider, PolicyEnforcingToolsProvider
        )
        if policy is None:
            return True
        return (
            policy.policy_engine.evaluate_for_advertisement(
                ask_descriptor, can_confirm=True
            ).decision
            is not ToolPolicyDecision.DENY
        )

    async def _steer_to_ask_instruction(
        self,
        *,
        context: ToolExecutionContext,
        reason: str,
    ) -> str:
        if context.subconversation_id is not None:
            return (
                f"{reason} Do not retry this action in this delegated run. Stop and "
                "report what decision or approval is needed back to the calling "
                "conversation (including the concrete action, targets/recipients, "
                "parameters, and risks) so the calling agent can decide or ask "
                "the user and resume this delegation."
            )
        if await self._has_ask_user_question(context):
            return (
                f"{reason} Ask the user with `ask_user_question` before retrying "
                "this action: explain in plain language what you want to do, why, "
                "and any concrete details (recipients, targets, changes, or "
                "amounts). Offer clear options such as 'Go ahead', 'Go ahead with "
                "changes' (with free-text input enabled), and \"Don't do this\" "
                "(plus 'Yes, for all of these' if the same action will repeat)."
            )
        return (
            f"{reason} Ask the user clearly before retrying this action, stating "
            "what you want to do, why, and any concrete details (recipients, "
            "targets, changes, or amounts)."
        )

    async def _review_steer_to_ask_result(
        self,
        *,
        descriptor: ToolDescriptor,
        arguments: Mapping[str, object],
        context: ToolExecutionContext,
        result: ToolCallReviewResult,
    ) -> ToolResult:
        instruction = await self._steer_to_ask_instruction(
            context=context,
            reason=result.reason,
        )
        parts = [f"{ACTION_BLOCKED_PREFIX} for tool '{descriptor.name}': {instruction}"]
        stored_change = await describe_stored_definition_change(
            descriptor, context.db_context, arguments
        )
        if stored_change is not None and stored_change.field_diffs:
            diff_text = "\n\n".join(stored_change.field_diffs)
            parts.append(
                f"System-rendered diff for {stored_change.subject} "
                f"(include as detail when asking):\n```diff\n{diff_text}\n```"
            )
        return ToolResult(text="\n\n".join(parts), attachments=None)

    def _review_denial_result(
        self,
        name: str,
        result: ToolCallReviewResult,
    ) -> ToolResult:
        return ToolResult(
            text=f"{ACTION_BLOCKED_PREFIX} for tool '{name}': {result.reason}",
            attachments=None,
        )

    async def _request_review_confirmation(
        self,
        *,
        descriptor: ToolDescriptor,
        arguments: Mapping[str, object],
        context: ToolExecutionContext,
        call_id: str | None,
        reason: str,
        authorization: ToolCallReviewAuthorization,
        state: TurnTaintState | None = None,
        sink_class: SinkClass | None = None,
        mode: TaintPolicyMode | None = None,
    ) -> _ConfirmationGateResult | None:
        name = descriptor.name
        if self._review_confirmation_unavailable(descriptor, context):
            audit_state = (
                state
                if state is not None
                else (
                    context.taint_tracker.snapshot()
                    if context.taint_tracker is not None
                    else TurnTaintState.empty()
                )
            )
            await self._record_taint_audit_event(
                context=context,
                event_type="tool_call_review_confirmation",
                tool_name=name,
                tool_call_id=call_id,
                sink_class=sink_class.value if sink_class is not None else None,
                state=audit_state,
                requested_outcome=ToolCallReviewVerdict.CONFIRM.value,
                effective_outcome="confirm_undeliverable",
                mode=mode.value if mode is not None else None,
                reason=reason,
                arguments_summary=_summarize_tool_arguments(
                    arguments,
                    safe_keys=_descriptor_argument_keys(descriptor),
                ),
                review_verdict=ToolCallReviewVerdict.CONFIRM.value,
                review_status="confirm_undeliverable",
                review_latency_ms=None,
            )
            return _ConfirmationGateResult(
                result=ToolResult(
                    text=(
                        f"Human confirmation is required before running '{name}', "
                        "but no interactive confirmation prompt is available in "
                        f"this run (the tool was not executed). {reason} "
                        "Report what decision or approval is needed back to the "
                        "user or calling conversation."
                    ),
                    attachments=None,
                ),
                action_attempted=False,
            )
        previous_reason = context.tool_call_review_confirmation_reason
        previous_authorization = context.tool_call_review_authorization
        context.tool_call_review_confirmation_reason = reason
        context.tool_call_review_authorization = authorization
        try:
            return await self._request_taint_confirmation(
                name=name,
                arguments=dict(arguments),
                context=context,
                call_id=call_id,
                reason=reason,
            )
        finally:
            context.tool_call_review_confirmation_reason = previous_reason
            context.tool_call_review_authorization = previous_authorization

    async def _maybe_escalate_review_denial(
        self,
        *,
        descriptor: ToolDescriptor,
        arguments: Mapping[str, object],
        context: ToolExecutionContext,
        call_id: str | None,
        state: TurnTaintState,
        sink_class: SinkClass,
        mode: TaintPolicyMode | None,
        review_result: ToolCallReviewResult,
        constraints: ToolCallReviewConstraints,
        authorization: ToolCallReviewAuthorization,
    ) -> _ConfirmationGateResult | ToolResult | None:
        if not _is_escalatable_review_denial(review_result, constraints):
            return self._review_denial_result(descriptor.name, review_result)
        threshold_reached = self._escalation_threshold_reached(
            consecutive=context.tool_call_review_state.consecutive_denials,
            total=context.tool_call_review_state.total_denials,
        )
        if not threshold_reached or context.tool_call_review_state.escalation_handled:
            return self._review_denial_result(descriptor.name, review_result)
        # Reserve the single turn-level escalation before yielding to the
        # audit store or confirmation channel. Concurrent denied calls sharing
        # this turn state must observe the reservation and cannot open a second
        # prompt or request another deterministic termination.
        context.tool_call_review_state.escalation_handled = True
        context.tool_call_review_state.forecast_escalation_handled = True
        confirmation_unavailable = self._review_confirmation_unavailable(
            descriptor, context
        )
        escalation_status = (
            "escalation_turn_terminated"
            if confirmation_unavailable
            else "escalation_confirmation_requested"
        )
        await self._record_review_escalation_audit(
            descriptor=descriptor,
            arguments=arguments,
            context=context,
            call_id=call_id,
            state=state,
            sink_class=sink_class,
            mode=mode,
            constraints=constraints,
            status=escalation_status,
        )
        if confirmation_unavailable:
            context.tool_call_review_state.terminal_denial_escalation_message = (
                "I stopped this turn after automatic review repeatedly denied "
                "proposed actions. The blocked actions were not run, and no live "
                "or safely deferrable human confirmation was available. Retry from "
                "an interactive channel or narrow the request before continuing."
            )
            return self._review_denial_result(descriptor.name, review_result)
        confirmation_result = await self._request_review_confirmation(
            descriptor=descriptor,
            arguments=arguments,
            context=context,
            call_id=call_id,
            reason=(
                "Automatic review has repeatedly denied proposed actions this turn. "
                f"Current denial: {review_result.reason}"
            ),
            authorization=authorization,
        )
        context.tool_call_review_state.consecutive_denials = 0
        context.tool_call_review_state.total_denials = 0
        return confirmation_result

    @staticmethod
    def _review_confirmation_unavailable(
        descriptor: ToolDescriptor,
        context: ToolExecutionContext,
    ) -> bool:
        callback = context.request_confirmation_callback
        return callback is None or (
            isinstance(callback, DeferredConfirmationCallback)
            and callback.is_deferred_confirmation()
            and not descriptor.deferred_confirmation_eligible
        )

    async def _record_review_escalation_audit(
        self,
        *,
        descriptor: ToolDescriptor,
        arguments: Mapping[str, object],
        context: ToolExecutionContext,
        call_id: str | None,
        state: TurnTaintState,
        sink_class: SinkClass,
        mode: TaintPolicyMode | None,
        constraints: ToolCallReviewConstraints,
        status: str,
    ) -> None:
        """Persist one stable, countable event when a denial threshold trips."""
        review_context: TaintAuditReviewContext = {
            "delegating_contexts": ["denial_threshold"],
            "allowed_verdicts": sorted(
                verdict.value for verdict in constraints.available_verdicts
            ),
            "fallback_verdict": constraints.fallback_verdict.value,
            "used_fallback": False,
            "destination_echo": None,
        }
        await self._record_taint_audit_event(
            context=context,
            event_type="tool_call_review_escalation",
            tool_name=descriptor.name,
            tool_call_id=call_id,
            sink_class=sink_class.value,
            state=state,
            requested_outcome="review_escalation",
            effective_outcome=(
                ToolCallReviewVerdict.DENY.value
                if status
                in {"escalation_turn_terminated", "escalation_would_terminate"}
                else ToolCallReviewVerdict.CONFIRM.value
            ),
            mode=mode.value if mode is not None else None,
            reason=(
                "Automatic-review model-denial threshold reserved exactly once; "
                + _ESCALATION_OUTCOMES[status]
            ),
            arguments_summary=_summarize_tool_arguments(
                arguments,
                safe_keys=_descriptor_argument_keys(descriptor),
            ),
            review_verdict=ToolCallReviewVerdict.DENY.value,
            review_status=status,
            review_latency_ms=None,
            review_context=review_context,
        )

    async def _merge_argument_taint_into_context(
        self,
        # ast-grep-ignore: no-dict-any - Tool arguments are dynamic JSON from LLM
        arguments: dict[str, Any],
        context: ToolExecutionContext,
        descriptor: ToolDescriptor,
    ) -> bool:
        if context.taint_tracker is None or context.attachment_registry is None:
            return False

        attachment_ids = _collect_attachment_argument_ids(
            arguments,
            schema=_tool_parameters_schema(descriptor),
        )
        if not attachment_ids:
            return False

        before = context.taint_tracker.snapshot()
        metadata_by_id = await context.attachment_registry.get_attachments(
            context.db_context,
            sorted(attachment_ids),
            acting_user_id=context.user_id,
        )
        for attachment_id, metadata in metadata_by_id.items():
            merge_artifact_taint_into_context(
                context,
                provenance_metadata=metadata.metadata,
                fallback_source_type=TaintSourceType.ATTACHMENT,
                fallback_source_id=attachment_id,
                fallback_reason="Tool argument attachment provenance.",
            )
        return context.taint_tracker.snapshot() != before

    async def _session_bound_deferral_refusal(
        self, name: str, context: ToolExecutionContext
    ) -> str | None:
        if not _confirmation_is_deferred(context):
            return None
        descriptor = await self._descriptor_provider.get_tool_descriptor(name)
        return _session_bound_deferral_refusal(name, descriptor, context)

    async def _request_taint_confirmation(
        self,
        *,
        name: str,
        # ast-grep-ignore: no-dict-any - Tool arguments are dynamic JSON from LLM
        arguments: dict[str, Any],
        context: ToolExecutionContext,
        call_id: str | None,
        reason: str,
    ) -> _ConfirmationGateResult | None:
        if context.request_confirmation_callback is None:
            raise ToolPolicyDeniedError(
                name,
                f"{reason}; confirmation required but unavailable",
            )

        block_reason = confirmation_arguments_block_reason(name, arguments)
        if block_reason is not None:
            logger.info(
                "Refusing taint confirm-gated tool '%s': %s", name, block_reason
            )
            return _ConfirmationGateResult(
                result=ToolResult(text=block_reason, attachments=None),
                action_attempted=False,
            )
        refusal = await self._session_bound_deferral_refusal(name, context)
        if refusal is not None:
            return _ConfirmationGateResult(
                result=ToolResult(text=refusal, attachments=None),
                action_attempted=False,
            )

        resolved_call_id = call_id or f"tool_{uuid.uuid4()}"
        if context.tools_provider is None:
            context.tools_provider = self
        try:
            outcome = await context.request_confirmation_callback(
                interface_type=context.interface_type,
                conversation_id=context.conversation_id,
                turn_id=context.turn_id,
                tool_name=name,
                call_id=resolved_call_id,
                tool_args=cast("ToolArguments", arguments),
                timeout_seconds=self.confirmation_timeout,
                context=context,
            )
        except TimeoutError:
            # Confirmation adapters normally return a typed ``timed_out`` outcome,
            # but callback implementations have historically also been allowed to
            # signal the same terminal state by raising TimeoutError.  The central
            # authorization path must preserve that contract now that it bypasses
            # PolicyEnforcingToolsProvider.execute_tool().
            logger.warning("Confirmation request for tool '%s' timed out.", name)
            outcome = ConfirmationOutcome(kind="timed_out")
        if outcome.taint_metadata is not None:
            context.tool_result_taint_metadata[resolved_call_id] = (
                outcome.taint_metadata
            )
            if context.taint_tracker is not None:
                merge_taint_state_into_tracker(
                    context.taint_tracker,
                    TurnTaintState.from_metadata(
                        outcome.taint_metadata, preserve_origin=True
                    ),
                )
        if outcome.kind == "approved":
            return None
        if outcome.kind == "completed":
            return _ConfirmationGateResult(
                result=outcome.result or ToolResult(text="", attachments=None),
                action_attempted=outcome.action_attempted,
            )
        return _ConfirmationGateResult(
            result=confirmation_outcome_to_tool_result(name=name, outcome=outcome),
            action_attempted=False,
        )

    async def _record_policy_evaluation_audit(
        self,
        *,
        descriptor: ToolDescriptor,
        context: ToolExecutionContext,
        call_id: str | None,
        # ast-grep-ignore: no-dict-any - Tool arguments are dynamic JSON from LLM
        arguments: dict[str, Any],
        state: TurnTaintState,
        evaluation: TaintPolicyEvaluation,
    ) -> str:
        return await self._record_named_policy_evaluation_audit(
            tool_name=descriptor.name,
            context=context,
            call_id=call_id,
            arguments=arguments,
            state=state,
            evaluation=evaluation,
            safe_argument_keys=_descriptor_argument_keys(descriptor),
        )

    async def _record_named_policy_evaluation_audit(
        self,
        *,
        tool_name: str,
        context: ToolExecutionContext,
        call_id: str | None,
        # ast-grep-ignore: no-dict-any - sink arguments are dynamic audit context
        arguments: dict[str, Any],
        state: TurnTaintState,
        evaluation: TaintPolicyEvaluation,
        safe_argument_keys: Collection[str] = (),
    ) -> str:
        return await self._record_taint_audit_event(
            context=context,
            event_type="policy_evaluation",
            tool_name=tool_name,
            tool_call_id=call_id,
            sink_class=evaluation.sink_class.value,
            state=state,
            requested_outcome=evaluation.requested_outcome.value,
            effective_outcome=evaluation.effective_outcome.value,
            mode=evaluation.mode.value,
            reason=evaluation.reason,
            arguments_summary=_summarize_tool_arguments(
                arguments,
                safe_keys=safe_argument_keys,
            ),
        )

    @staticmethod
    def _record_generic_sensitive_read(
        *,
        descriptor: ToolDescriptor,
        context: ToolExecutionContext,
        state_before_execution: TurnTaintState | None,
        exempted: bool = False,
    ) -> None:
        """Record the conservative fallback for an uninstrumented private read."""
        tracker = context.taint_tracker
        if exempted or tracker is None or not _is_sensitive_read_descriptor(descriptor):
            return
        live_state = tracker.snapshot()
        if (
            state_before_execution is not None
            and live_state.sensitive_reads != state_before_execution.sensitive_reads
        ):
            return
        tracker.replace(
            live_state.add_sensitive_read(
                SensitiveReadScope(
                    kind="tool",
                    qualifier=f"tool:{descriptor.name}",
                    surfaced_ids=frozenset(),
                ),
                query_origin="model_generated",
            )
        )

    def _record_result_taint(
        self,
        *,
        descriptor: ToolDescriptor,
        context: ToolExecutionContext,
        call_id: str | None,
        state_before_execution: TurnTaintState | None,
        result: object = None,
    ) -> tuple[TurnTaintState, SourceTrustTier] | None:
        """Fold the tool's result into the turn; return the state and its own tier.

        The tier is what this call contributed, as distinct from the turn's
        running maximum the state carries: the declared result source, or
        else the most tainted of the sources added while the tool ran.
        """
        graded = result if isinstance(result, ToolResult) else None
        source = derive_tool_result_taint_source(
            descriptor=descriptor,
            call_id=call_id,
            default_unspecified_tool_output_tier=(
                self._taint_policy_config.default_unspecified_tool_output_tier
            ),
            claimed_tier=graded.provenance if graded is not None else None,
            claimed_reason=graded.provenance_reason if graded is not None else None,
        )
        if context.taint_tracker is None:
            return None
        if source is None:
            state = context.taint_tracker.snapshot()
            context.tool_result_taint_metadata[call_id or descriptor.name] = (
                state.to_metadata()
            )
            if state_before_execution is None:
                return None
            # A re-read adds nothing to the turn's sources, but it is still this
            # call's output, so its tier is reported whenever it is external.
            merged_tier = tier_merged_by_executing_tool()
            remerged_external = (
                merged_tier is not None
                and merged_tier > SourceTrustTier.TRUSTED_INTERNAL
            )
            sources_changed = state.sources != state_before_execution.sources
            if not sources_changed and not remerged_external:
                return None
            tiers = [
                tier
                for tier in (
                    _tier_added_since(state_before_execution, state)
                    if sources_changed
                    else None,
                    merged_tier,
                )
                if tier is not None
            ]
            result_tier = max(tiers)
            logger.info(
                "Tool result inherited dynamic taint: tool=%s call_id=%s max_tier=%s",
                descriptor.name,
                call_id,
                state.max_tier.config_value,
            )
            return state, result_tier

        state = context.taint_tracker.add_source(source)
        metadata = state.to_metadata()
        context.tool_result_taint_metadata[call_id or descriptor.name] = metadata
        logger.info(
            "Tool result taint recorded: tool=%s call_id=%s max_tier=%s",
            descriptor.name,
            call_id,
            state.max_tier.config_value,
        )
        return state, source.tier

    async def _record_result_taint_and_audit(
        self,
        *,
        descriptor: ToolDescriptor,
        context: ToolExecutionContext,
        call_id: str | None,
        state_before_execution: TurnTaintState | None,
        result: object = None,
    ) -> None:
        recorded = self._record_result_taint(
            descriptor=descriptor,
            context=context,
            call_id=call_id,
            state_before_execution=state_before_execution,
            result=result,
        )
        if (
            context.subconversation_id is not None
            and context.taint_tracker is not None
            and context.taint_tracker.snapshot().sensitive_reads
        ):
            from family_assistant.tools.browser_session import (  # noqa: PLC0415
                browser_scope_key,
                is_browser_scope_unchecked,
                mark_browser_scope_checked,
            )

            scope = await browser_scope_key(context)
            if is_browser_scope_unchecked(scope):
                mark_browser_scope_checked(scope)
        if recorded is not None:
            recorded_state, result_tier = recorded
            await self._record_result_taint_audit(
                descriptor=descriptor,
                context=context,
                call_id=call_id,
                state=recorded_state,
                result_tier=result_tier,
            )

    async def _record_result_taint_audit(
        self,
        *,
        descriptor: ToolDescriptor,
        context: ToolExecutionContext,
        call_id: str | None,
        state: TurnTaintState,
        result_tier: SourceTrustTier,
    ) -> None:
        await self._record_taint_audit_event(
            context=context,
            event_type="result_taint",
            tool_name=descriptor.name,
            tool_call_id=call_id,
            sink_class=None,
            state=state,
            requested_outcome=None,
            effective_outcome=None,
            mode=self._taint_evaluator.mode.value,
            reason=f"Recorded taint metadata for tool '{descriptor.name}' output.",
            arguments_summary=None,
            result_tier=result_tier,
        )

    async def close(self) -> None:
        """Drain shadow reviews, then close the wrapped provider."""
        if self._review_tasks:
            await asyncio.gather(*tuple(self._review_tasks), return_exceptions=True)
            self._review_tasks.clear()
        await self.wrapped_provider.close()


def _tier_added_since(before: TurnTaintState, after: TurnTaintState) -> SourceTrustTier:
    """The most tainted tier among sources ``after`` holds and ``before`` lacked.

    A raised maximum with no retained new source -- every one evicted by the
    source bound -- still counts, as the maximum it raised to.
    """
    previous = set(before.sources)
    added = [source.tier for source in after.sources if source not in previous]
    if after.max_tier > before.max_tier:
        added.append(after.max_tier)
    return max(added, default=SourceTrustTier.TRUSTED_INTERNAL)


def find_provider_by_type[T](
    provider: ToolsProvider, provider_type: type[T]
) -> T | None:
    """Traverses the tool provider chain to find a provider of a specific type.

    Handles wrapper and composite providers using structural protocols instead
    of dynamic attribute access.

    Args:
        provider: The root provider to start searching from
        provider_type: The type of provider to look for

    Returns:
        The provider instance if found, or None
    """
    if isinstance(provider, provider_type):
        return provider

    # Handle wrappers via structural typing
    if isinstance(provider, ToolProviderWrapper):
        return find_provider_by_type(provider.wrapped_provider, provider_type)

    # Handle composite providers via structural typing
    if isinstance(provider, ToolProviderComposite):
        for sub_provider in provider.get_providers():
            found = find_provider_by_type(sub_provider, provider_type)
            if found:
                return found

    return None
