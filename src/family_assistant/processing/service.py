from __future__ import annotations

import logging
import re
import traceback
import uuid
from collections import Counter
from dataclasses import dataclass, replace
from string import Formatter
from typing import TYPE_CHECKING, Literal

from opentelemetry import trace
from opentelemetry.trace import StatusCode

from family_assistant.llm import LLMInterface, LLMStreamEvent
from family_assistant.llm.base import LLMProviderError
from family_assistant.llm.call_context import CallAttribution, attributed_call
from family_assistant.llm.experiments import assign_arm
from family_assistant.llm.messages import (
    AssistantMessage,
    ContentPartDict,
    ErrorMessage,
    LLMMessage,
    MessageAttachmentMetadata,
    MessageReasoningInfo,
    SystemMessage,
    ToolMessage,
    UserMessage,
)
from family_assistant.llm.model_routing import ROUTER_CALL_SELECTION
from family_assistant.llm.model_selection import (
    ModelSelectionRequest,
    ModelTierClientMissing,
    ModelTierEligibility,
    ModelTierNotPermitted,
    ModelTierOption,
    ResolvedModelSelection,
    model_selection_from_reasoning,
    resolve_model_selection,
    stamp_model_selection,
)
from family_assistant.observability.metrics import record_model_routing
from family_assistant.processing.history_compaction import (
    HISTORY_TOOL_NAME,
    MEDIA_TOOL_NAMES,
    CompactionCapabilities,
    is_consequential,
    without_bound_thinking,
)
from family_assistant.processing.history_window import (
    HistoryLimits,
    HistoryWindow,
    HistoryWindowLoader,
    messages_size,
)
from family_assistant.processing.protocol import TaintedSinkRefusedError
from family_assistant.security.taint import (
    TaintPolicyConfig,
    TaintPolicyEvaluator,
    TaintPolicyOutcome,
    TurnTaintState,
    merge_history_taint,
    sources_explaining_state,
)
from family_assistant.storage.delegation_runs import (
    delegation_wake_instruction,
    is_delegation_wake_trigger,
)
from family_assistant.storage.history_compaction import HistoryScope
from family_assistant.threads.echo import announce_home_change, echo_finished_turn
from family_assistant.tools.live_meta import LiveMetaToolsProvider
from family_assistant.tools.on_demand import OnDemandToolsView
from family_assistant.utils.clock import Clock, SystemClock
from family_assistant.utils.text_normalization import normalize_latex_to_unicode

from .attachments import AttachmentProcessor
from .context import ContextPreparer
from .household_context import render_household_context_section
from .llm_loop import LLMStreamingLoop, collect_turn
from .message_time import MESSAGE_TIME_GUIDANCE
from .tool_execution import ToolExecutor
from .types import (
    ChatInteractionResult,
    ProcessingServiceConfig,
    RequestConfirmationCallback,
)
from .utils import (
    _user_friendly_error_message,
    format_attachment_metadata_block,
    inject_metadata_into_user_message,
    merge_attachment_metadata,
)

if TYPE_CHECKING:
    from collections.abc import (
        AsyncGenerator,
        AsyncIterator,
        Awaitable,
        Callable,
        Collection,
        Mapping,
        Sequence,
    )
    from datetime import datetime

    from family_assistant.config_models import AppConfig
    from family_assistant.context_providers import ContextProvider
    from family_assistant.interfaces import ChatInterface
    from family_assistant.llm.model_routing import RoutingDecision, TierRouter
    from family_assistant.llm.model_selection import RoutingOutcome
    from family_assistant.llm.typesafe import JevClient
    from family_assistant.memory.review_context import MemoryReviewContext
    from family_assistant.plugins.runtime import ProfilePlugins
    from family_assistant.processing.claude_agent_loop import ClaudeAgentLoop
    from family_assistant.processing.delegation_turns import RunningDelegationTurns
    from family_assistant.processing.history_relevance import TurnRelevance
    from family_assistant.processing.protocol import DelegatableService
    from family_assistant.processing.types import (
        ContextLengthCompactor,
        MidTurnInputProvider,
    )
    from family_assistant.security.taint import (
        TaintMetadata,
        TaintSource,
        TurnTaintTracker,
    )
    from family_assistant.services.api_backend import ApiBackend
    from family_assistant.services.attachment_registry import (
        AttachmentMetadata,
        AttachmentRegistry,
    )
    from family_assistant.services.browser_live_view import BrowserLiveViewPublisher
    from family_assistant.services.oauth_credentials import OAuthCredentialResolver
    from family_assistant.services.tool_call_review import TriggerReviewInput
    from family_assistant.storage.database import Database
    from family_assistant.telegram.protocols import ConfirmationUIManager
    from family_assistant.threads.echo import HomeActivityPublisher
    from family_assistant.tools.infrastructure import ToolsProvider
    from family_assistant.tools.types import EventSourcesById

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)

# How the current time is spelled where it is stated outright rather than
# stamped on a message: Live API sessions and single-shot agent submissions.
DEFAULT_TIME_FORMAT = "%Y-%m-%d %H:%M:%S %Z"

# Stand-in result for a tool call whose real result was never recorded, so the
# history stays representable to providers that require every call to be
# answered. Worded for the model: it says what is and is not known, because the
# tool may well have run to completion after the turn that called it went away.
ABANDONED_TOOL_CALL_RESULT = (
    "Error: no result was recorded for this tool call. The turn that made it "
    "ended before the tool returned, so whether it took effect is unknown. "
    "Re-run it if you need the result, and check for side effects first if "
    "re-running it would not be safe to do twice."
)


def _probabilities(
    decision: RoutingDecision,
) -> tuple[tuple[str, float], ...] | None:
    if decision.probabilities is None:
        return None
    return tuple(sorted(decision.probabilities.items()))


@dataclass(slots=True)
class _WindowSlot:
    """Where the history window sits in a request, as it is compacted."""

    start: int
    length: int


def _taint_metadata_from_sources(
    sources: Sequence[TaintSource] | None,
) -> TaintMetadata:
    state = TurnTaintState.empty()
    for source in sources or ():
        state = state.add_source(source)
    return state.to_metadata()


def _is_turn_closing_assistant_message(message: LLMMessage) -> bool:
    """Whether this assistant message ends the turn rather than a tool round.

    The LLM loop emits one ``done`` event per iteration and every one of them
    repeats the turn's pending attachment ids, so the ids alone do not identify
    the row that closes the turn: an ``attach_to_response`` followed by another
    tool call would record the same reference on both assistant rows, which is
    the duplicate the reader would then render twice. Only the reply that stops
    calling tools is terminal.
    """
    return isinstance(message, AssistantMessage) and not message.tool_calls


def _tool_row_attachment_ids(message: LLMMessage) -> set[str]:
    """Attachment ids a tool result records on its own history row."""
    if not isinstance(message, ToolMessage) or not message.attachments:
        return set()
    return {
        attachment_id
        for attachment in message.attachments
        if (attachment_id := attachment.get("attachment_id"))
    }


def _delegation_presets(eligibility: ModelTierEligibility) -> list[ModelTierOption]:
    """Exact-model presets a target admits beyond its own tiers."""
    tier_ids = {option.id for option in eligibility.auto_options} | {
        eligibility.default_tier
    }
    return [option for option in eligibility.delegation if option.id not in tier_ids]


def _selectable_tier_lines(
    eligibility: ModelTierEligibility,
    shared_presets: tuple[str, ...] = (),
) -> list[str]:
    """Catalog lines naming the tiers a delegating model may ask a target for.

    Only what a delegating model is admitted to is advertised: a tier the
    target admits from a user but not from another profile would be a
    suggestion the model can only be refused for taking. Exact-model presets
    are listed apart from capability tiers, because choosing one is choosing a
    specific model rather than how much reasoning the request deserves. A
    target with nothing beyond its default gets no lines at all. A target whose
    presets are exactly ``shared_presets`` points at the catalog's one listing
    of them rather than repeating it.
    """
    tiers = [
        option
        for option in eligibility.auto_options
        if option.id != eligibility.default_tier
    ]
    presets = _delegation_presets(eligibility)
    lines: list[str] = []
    if tiers:
        lines.append("  Optional `model_tier` values for this profile:")
        lines.extend(_tier_option_line(option) for option in tiers)
    if presets and tuple(option.id for option in presets) == shared_presets:
        lines.append("  Can also be run on any of the specific models listed above.")
    elif presets:
        lines.append(
            "  Specific models this profile can be run on (pass as `model_tier`):"
        )
        lines.extend(_tier_option_line(option) for option in presets)
    return lines


def _tier_option_line(option: ModelTierOption) -> str:
    return f"  - {option.id} ({option.label})" + (
        f": {option.description}" if option.description else ""
    )


def _attachment_summary(
    attachments: Sequence[MessageAttachmentMetadata] | None,
) -> list[str]:
    """What the Auto classifier is told about a turn's attachments.

    Names and types only. The classifier is deciding how much reasoning the
    request deserves, and a file's contents cannot make that decision better --
    while sending them would put a document the user uploaded through a second
    model on every turn, for nothing.
    """
    return [
        f"{attachment.get('filename') or 'attachment'} "
        f"({attachment.get('mime_type') or 'unknown type'})"
        for attachment in attachments or ()
    ]


def _referenced_attachment_metadata(
    attachment_id: str,
    metadata: AttachmentMetadata,
) -> MessageAttachmentMetadata:
    """Describe an attachment a turn carries only as a content-part reference."""
    filename = metadata.metadata.get("original_filename")
    return MessageAttachmentMetadata(
        type="attachment_reference",
        attachment_id=attachment_id,
        mime_type=metadata.mime_type,
        filename=filename if isinstance(filename, str) and filename else "attachment",
    )


def _response_attachment_references(
    response_attachment_ids: Sequence[str] | None,
    *,
    recorded_on_tool_rows: Collection[str],
) -> list[MessageAttachmentMetadata] | None:
    """Attachment references to store on the assistant row that ends a turn.

    A turn's response attachments are otherwise only announced live (the web
    stream's per-file events, a Telegram media send), so a client loading the
    conversation afterwards has no way to know the reply carried them. Recording
    them as references keeps them in history; the read path resolves each id to
    its mime type and URL.

    Ids a tool result already recorded on its own row are skipped: both rows are
    visible to clients, so listing the attachment on each would show it twice.
    """
    references = [
        MessageAttachmentMetadata(
            type="attachment_reference",
            attachment_id=attachment_id,
        )
        for attachment_id in response_attachment_ids or ()
        if attachment_id not in recorded_on_tool_rows
    ]
    return references or None


class ProcessingService:
    """
    Encapsulates the logic for preparing context, processing messages,
    interacting with the LLM, and handling tool calls.
    """

    kind: Literal["local"] = "local"

    def __init__(
        self,
        llm_client: LLMInterface,
        tools_provider: ToolsProvider,
        service_config: ProcessingServiceConfig,
        context_providers: list[ContextProvider],
        server_url: str | None,
        app_config: AppConfig,
        clock: Clock | None = None,
        attachment_registry: AttachmentRegistry | None = None,
        event_sources: EventSourcesById | None = None,
        processing_services_registry: Mapping[str, DelegatableService] | None = None,
        plugins: ProfilePlugins | None = None,
        on_demand_view: OnDemandToolsView | None = None,
        credential_resolvers: Mapping[str, OAuthCredentialResolver] | None = None,
        api_backend: ApiBackend | None = None,
        taint_policy: TaintPolicyConfig | None = None,
        tier_llm_clients: Mapping[str, LLMInterface] | None = None,
        model_router: TierRouter | None = None,
        turn_relevance: TurnRelevance | None = None,
        jev_client: JevClient | None = None,
        home_activity_publisher: HomeActivityPublisher | None = None,
        browser_live_view_publisher: BrowserLiveViewPublisher | None = None,
        delegation_turns: RunningDelegationTurns | None = None,
    ) -> None:
        """Build a profile's service.

        ``llm_client`` serves a run that selects no tier, and is the client for
        the profile's own ``model_tier`` where it has one. ``tier_llm_clients``
        holds one client per tier the profile may be run on, built once at
        startup: a run binds to one of them for its whole duration rather than
        rebinding shared state, so two conversations at different tiers cannot
        take each other's models.

        ``model_router`` is the deployment's single Auto classifier, shared by
        every profile that opts into routing. ``None`` -- which is every
        deployment with ``model_routing.mode: off``, and every service a test
        builds directly -- means no turn here is ever routed.

        ``turn_relevance`` ranks the window's turns at a compaction event; with
        none, compaction proceeds oldest-first. ``jev_client`` is the
        deployment's TypeSafe client, which scripts' ``classify()`` calls; with
        none, those calls raise.

        ``home_activity_publisher`` is the live stream open clients follow,
        told when a turn here echoes a finished thread into its Home.

        ``delegation_turns`` is the deployment's one registry of running
        delegated turns, shared by every profile so a turn running under one
        can be stopped from another; with none, a running turn cannot be
        stopped mid-turn.
        """
        self.jev_client = jev_client
        self.home_activity_publisher = home_activity_publisher
        self.browser_live_view_publisher = browser_live_view_publisher
        self.delegation_turns = delegation_turns
        self._llm_client = llm_client
        self._tier_llm_clients: dict[str, LLMInterface] = dict(tier_llm_clients or {})
        self._model_router = model_router
        self.tools_provider = tools_provider
        self.on_demand_view = on_demand_view
        self._live_tools_provider: ToolsProvider | None = None
        self.service_config = service_config
        self.context_providers = context_providers
        self.server_url = server_url or "http://localhost:8000"
        self.app_config = app_config
        self.clock = clock if clock is not None else SystemClock()
        self._attachment_registry = attachment_registry
        self.processing_services_registry = processing_services_registry
        self.plugins = plugins
        self.event_sources = event_sources
        self.credential_resolvers = credential_resolvers
        self.api_backend = api_backend
        # Only read by a subclass whose profile declares a `taint_sink_class`;
        # an ordinary profile is not a sink in its own right and evaluates
        # taint per tool, inside the tools provider.
        self.taint_policy = taint_policy or TaintPolicyConfig()

        # Compose helpers. None of them holds a client: the run's client is
        # passed to the calls that need one, so which model a turn talks to is
        # a property of that turn rather than of the shared service.
        self.attachment_processor = AttachmentProcessor(
            attachment_registry, app_config, self.clock
        )
        self.context_preparer = ContextPreparer(
            context_providers, service_config, self.clock
        )
        self.history_loader = HistoryWindowLoader(
            render=self.context_preparer.format_history,
            timezone=service_config.timezone,
            capabilities=self._compaction_capabilities,
            relevance=turn_relevance,
        )
        self.tool_executor = ToolExecutor(
            tools_provider,
            service_config,
            self.attachment_processor,
            attachment_registry,
            self.clock,
            credential_resolvers=credential_resolvers,
            api_backend=api_backend,
        )
        self.llm_loop = LLMStreamingLoop(
            service_config,
            app_config,
            self.tool_executor,
            self.attachment_processor,
        )
        # Runs the turns whose tier's runtime is claude_code, where the
        # deployment provides a subscription token; set by the assistant at
        # startup. Every other turn runs on llm_loop.
        self.claude_agent_loop: ClaudeAgentLoop | None = None

    def sink_refusal_reason(
        self,
        state: TurnTaintState,
    ) -> str | None:
        """Refusal text when a turn's taint bars this profile's declared sink.

        A profile whose whole turn is a privileged operation -- an agent that
        runs code in a sandbox -- declares a ``taint_sink_class``, and the turn
        is then evaluated the way the equivalent *tool* already is. Returns
        ``None`` (proceed) for a profile that declares no sink, which is every
        ordinary profile.

        Called from ``LLMStreamingLoop.run_stream`` with the turn's *complete*
        state: the prompt's own sources, the aggregated context's, and the
        history's, merged. Evaluating only the trigger's sources would miss a
        trusted prompt that pulls in an email-derived attachment or tainted
        history -- the sandbox would then execute exactly the content this
        exists to keep out.

        A ``confirm`` outcome is permitted only when an approval for this sink
        travelled with the taint -- recorded by whichever gate actually put the
        question to a user (today, ``delegate_to_service``'s). Reading the
        approval off the state means this gate never has to infer, from the
        shape of the call path, whether somebody was asked. ``deny`` is refused
        regardless: it is never confirmable, so no approval for it can exist.
        """
        sink_class = self.service_config.taint_sink_class
        if sink_class is None:
            return None

        evaluation = TaintPolicyEvaluator(self.taint_policy).evaluate(
            state=state, sink_class=sink_class
        )
        logger.info(
            "Profile sink taint policy evaluated: profile=%s sink=%s requested=%s "
            "effective=%s mode=%s max_tier=%s approved=%s",
            self.service_config.id,
            evaluation.sink_class.value,
            evaluation.requested_outcome.value,
            evaluation.effective_outcome.value,
            evaluation.mode.value,
            state.max_tier.config_value,
            sorted(state.approved_sinks),
        )
        permitted = {TaintPolicyOutcome.ALLOW, TaintPolicyOutcome.AUDIT}
        if state.is_sink_approved(sink_class, profile_id=self.service_config.id):
            permitted |= {TaintPolicyOutcome.CONFIRM}
            if evaluation.verdict_floor is not TaintPolicyOutcome.DENY:
                # A human approval carried with this exact turn already answers
                # a confirmable adjudication. A deny floor remains absolute.
                permitted |= {TaintPolicyOutcome.ADJUDICATE}
        if evaluation.effective_outcome in permitted:
            return None

        return (
            f"Profile '{self.service_config.id}' refused this request: it runs "
            f"code in a sandbox ({sink_class.value}), and the request carries "
            f"{state.max_tier.config_value} content, which the runtime taint "
            f"policy resolves to '{evaluation.effective_outcome.value}'. "
            "Content derived from email, web pages or other untrusted sources "
            "cannot direct a code-execution agent. Ask the user to make the "
            "request themselves if it is genuinely wanted."
        )

    @property
    def llm_client(self) -> LLMInterface:
        """The client this profile's DEFAULT tier is served by.

        Not the running turn's client: a turn binds to the client its resolved
        tier names, which is passed down the call it belongs to. Reaching for
        this from inside a turn attributes spend to a tier the turn is not
        running at.
        """
        return self._llm_client

    def resolve_model_selection(
        self,
        request: ModelSelectionRequest | None,
    ) -> ResolvedModelSelection:
        """Admit a tier request for this profile, or raise.

        The entry surfaces call this: a slash command, the web selector, the
        delegation tool's target. Every one of them resolves before the turn is
        prepared, so a refusal is an answer about the request rather than a
        failure part-way through it.
        """
        return resolve_model_selection(
            self.service_config.tier_eligibility,
            request,
            profile_id=self.service_config.id,
        )

    async def conversation_model_selection(
        self,
        db_context: Database,
        *,
        conversation_id: str,
        subconversation_id: str | None,
    ) -> ResolvedModelSelection | None:
        """The tier a person chose for this conversation, still in force.

        A tier choice is sticky: it holds for every later turn that names none,
        until the person chooses again. Switching models turn by turn throws
        away the provider's prompt cache each way, so a choice that lapsed
        after one message would make the conversation pay full prefill on the
        turn after it as well as on the turn itself.

        Read back from the conversation's latest recorded selection rather than
        stored apart from it, so there is no second record to drift from what
        the turns actually ran at. Only a person's choice carries forward: a
        delegating model's or Auto's is about the turn it was made for.
        Choosing the profile's default tier is the way back, so a selection
        naming it ends the stickiness rather than continuing it.

        The carried choice is admitted again, as the person's: a profile that
        no longer allows the tier gets its default, logged, rather than a
        refusal for a request nobody made on this turn.

        Home is the exception: it is everlasting, so a sticky tier would apply
        to every later quick question. A tier chosen there is for its turn only.
        """
        default_tier = self.service_config.tier_eligibility.default_tier
        if default_tier is None:
            return None
        if subconversation_id is None and await db_context.conversation_threads.is_home(
            conversation_id
        ):
            return None
        reasoning = (
            await db_context.message_history.get_latest_model_selection_reasoning(
                conversation_id,
                subconversation_id=subconversation_id,
                processing_profile_id=self.service_config.id,
            )
        )
        previous = model_selection_from_reasoning(reasoning)
        if previous is None:
            return None
        # An experiment covering the person's tier ran an arm instead, and kept
        # what they chose in ``requested``.
        chosen = {"user": previous.tier, "experiment": previous.requested}.get(
            previous.source
        )
        if chosen is None or chosen == default_tier:
            return None
        try:
            return self.resolve_model_selection(
                ModelSelectionRequest(tier=chosen, source="user")
            )
        except ModelTierNotPermitted:
            logger.info(
                "Conversation %s was on model tier '%s', which profile '%s' no "
                "longer allows; continuing on its default.",
                conversation_id,
                chosen,
                self.service_config.id,
            )
            return None

    async def _experiment_selection(
        self,
        db_context: Database,
        selection: ResolvedModelSelection | None,
        *,
        conversation_id: str,
        subconversation_id: str | None,
    ) -> ResolvedModelSelection | None:
        """The arm of a live experiment this turn is assigned to, if enrolled.

        *selection* is the tier the turn would otherwise run on, chosen by a
        person (explicitly or sticky), by a delegating model, or by nobody. An
        experiment naming that tier swaps it for an arm, and a person's choice
        is kept in ``requested`` so it stays sticky; an experiment naming no
        tiers only takes turns nobody chose for. Frozen envelopes and Auto are
        not enrolled. The arm is drawn per conversation so its turns share one
        model and its prompt cache; Home never ends, so it is drawn per day. A
        delegated run is drawn per subconversation, which is the history it
        extends.
        """
        default_tier = self.service_config.tier_eligibility.default_tier
        current = selection or ResolvedModelSelection.unselected(default_tier)
        if (
            default_tier is None
            or current.frozen
            or current.source not in {"default", "user", "model"}
        ):
            return None
        experiment = self.app_config.experiment_for_turn(
            self.service_config.id,
            tier=current.tier,
            chosen=current.source != "default",
        )
        if experiment is None:
            return None
        unit = subconversation_id or conversation_id
        if subconversation_id is None and await db_context.conversation_threads.is_home(
            conversation_id
        ):
            today = self.clock.now().astimezone(self.service_config.timezone).date()
            unit = f"{conversation_id}:{today.isoformat()}"
        arm = assign_arm(experiment.id, unit, experiment.arms)
        admitted = self.resolve_model_selection(
            ModelSelectionRequest(tier=arm, source="experiment")
        )
        return replace(
            admitted,
            requested=current.tier if current.source == "user" else None,
            experiment_id=experiment.id,
        )

    def _run_binding(
        self, selection: ResolvedModelSelection | None
    ) -> tuple[ResolvedModelSelection, LLMInterface]:
        """Bind a run to the envelope frozen for it and the client serving it.

        This is also where a queued run's envelope is revalidated: it was
        resolved at enqueue time and the deployment may have moved underneath
        it, so the tier has to still have a client. Re-resolving it from scratch
        would be worse -- a deployment that narrowed the eligibility lists would
        silently downgrade a run somebody already authorized.

        ``tier is None`` is a profile pinned to an inline model, which has no
        map to look anything up in.
        """
        resolved = selection or ResolvedModelSelection.unselected(
            self.service_config.tier_eligibility.default_tier
        )
        tier = resolved.tier
        if tier is None:
            return resolved, self._llm_client
        client = self._tier_llm_clients.get(tier)
        if client is None:
            # Not a refusal: the gate already admitted this tier, so a missing
            # client is a deployment that built fewer clients than it admits
            # tiers. Surfacing it as a refusal would tell a user to choose
            # differently about a defect only an operator can fix.
            msg = (
                f"Profile '{self.service_config.id}' admits model tier '{tier}' "
                "but has no client built for it. Clients here: "
                f"{', '.join(sorted(self._tier_llm_clients)) or '(none)'}."
            )
            raise ModelTierClientMissing(msg)
        return resolved, client

    async def _bind_run(
        self,
        db_context: Database,
        selection: ResolvedModelSelection | None,
        *,
        interface_type: str,
        conversation_id: str,
        subconversation_id: str | None,
        trigger_content_parts: list[ContentPartDict],
        trigger_attachments: list[MessageAttachmentMetadata] | None,
        acting_user_id: str | None,
        trigger_is_internal: bool,
        trigger_role: Literal["user", "system"],
        exclude_turn_id: str | None = None,
    ) -> tuple[ResolvedModelSelection, LLMInterface]:
        """Settle which models this turn runs on, Auto routing included.

        The one place a turn's tier is decided, and it is decided once: the
        result is frozen for the run, so a tool loop's later iterations cannot
        drift onto another model with different tool representation and
        attachment handling.

        It is also where "somebody asked for this" is decided, from the two
        flags a turn already carries to be persisted correctly: a wake the
        application composed is a system-role trigger, an internal one, or
        both. Reading them here rather than trusting each worker path to also
        pass a frozen envelope is what keeps a new wake from being routed by
        having forgotten something.

        A turn that names no tier continues the conversation's sticky choice,
        wakes included: they extend the same history, so running them at
        another tier would cost the cache the choice exists to keep. A frozen
        envelope is a queued run's own authorization and is left alone. A live
        experiment covering the tier settled so far then swaps it for an arm.
        """
        if selection is None or (
            selection.source == "default" and not selection.frozen
        ):
            selection = (
                await self.conversation_model_selection(
                    db_context,
                    conversation_id=conversation_id,
                    subconversation_id=subconversation_id,
                )
                or selection
            )
        selection = (
            await self._experiment_selection(
                db_context,
                selection,
                conversation_id=conversation_id,
                subconversation_id=subconversation_id,
            )
            or selection
        )
        routed = await self._auto_routed_selection(
            db_context,
            selection,
            interface_type=interface_type,
            conversation_id=conversation_id,
            subconversation_id=subconversation_id,
            trigger_content_parts=trigger_content_parts,
            trigger_attachments=trigger_attachments,
            acting_user_id=acting_user_id,
            trigger_is_authored_request=(
                trigger_role == "user" and not trigger_is_internal
            ),
            exclude_turn_id=exclude_turn_id,
        )
        return self._run_binding(routed if routed is not None else selection)

    async def resolve_model_selection_for_run(
        self,
        selection: ResolvedModelSelection,
        *,
        db_context: Database,
        interface_type: str,
        conversation_id: str,
        subconversation_id: str | None,
        trigger_content_parts: list[ContentPartDict],
        acting_user_id: str | None,
    ) -> ResolvedModelSelection:
        """Route *selection* now, for a run that will execute later.

        A queued run's envelope is its authorization, and it is persisted so a
        restart or a deployment cannot change the models underneath it. Routing
        has to happen on the same side of that persistence: a run enqueued
        unrouted reaches the worker with nothing to replay, and would silently
        take the target's default while the synchronous path routed the same
        request. Called by ``delegate_to_service`` before the run row exists.

        ``subconversation_id`` is the one the run will execute under, which the
        caller therefore allocates before calling: a fresh delegation reads the
        empty history of its own new subconversation, a resumed one reads the
        history it is continuing. Passing ``None`` would not mean "no history"
        -- it selects the main conversation.

        A live experiment is applied here too, for the same reason: the run's
        arm has to be in the envelope that is persisted.
        """
        enrolled = await self._experiment_selection(
            db_context,
            selection,
            conversation_id=conversation_id,
            subconversation_id=subconversation_id,
        )
        if enrolled is not None:
            return enrolled
        routed = await self._auto_routed_selection(
            db_context,
            selection,
            interface_type=interface_type,
            conversation_id=conversation_id,
            subconversation_id=subconversation_id,
            trigger_content_parts=trigger_content_parts,
            # A queued run's files reach it as content-part references, which
            # is what the classifier's own resolution reads.
            trigger_attachments=None,
            acting_user_id=acting_user_id,
            # A delegation is a request a model wrote, and each agent boundary
            # resolves its own tier: the run this routes for executes on a
            # request, not on a wake the application composed for it.
            trigger_is_authored_request=True,
            exclude_turn_id=None,
        )
        return routed if routed is not None else selection

    @property
    def effective_model_selection(self) -> Literal["explicit", "auto"]:
        """What this deployment will actually do with a request naming no tier.

        A profile configured ``auto`` under ``model_routing.mode: shadow`` still
        runs every request on its configured tier, so a surface that advertised
        Auto there would offer a control that changes nothing.
        """
        if (
            self.service_config.model_selection == "auto"
            and self.app_config.model_routing.mode == "active"
        ):
            return "auto"
        return "explicit"

    def _should_auto_route(
        self,
        selection: ResolvedModelSelection | None,
        *,
        trigger_is_authored_request: bool,
    ) -> bool:
        """Whether Auto gets to decide this turn's tier.

        A run nobody wrote a request for is never routed. Reminders, scheduled
        and event wakes, and the turn that tells a profile its delegation came
        back all run on trigger text the application composed, and a classifier
        weighing that is grading our own prose: it would spend a model call to
        decide how hard a wake notice is. Those runs take the profile's
        configured tier, which is the design's recorded simplification.

        An explicit selection bypasses routing entirely -- a person or a
        delegating model has already answered the question the classifier
        exists to answer, and asking it again would be spending a model call to
        second-guess an authorization. A delegation that named no tier is not
        an explicit selection and *is* routed: the target profile decides its
        own tier at each agent boundary.

        A frozen envelope is not routed either, and that is a property of the
        envelope rather than of the caller: everything read back from storage
        arrives frozen, so no call site has to remember to say so.

        Whether the deployment routes at all is asked once, at startup, by
        there being a router to route with. ``model_routing.mode`` is not
        re-read here: two places encoding "routing is off" is two places to
        disagree.
        """
        return (
            trigger_is_authored_request
            and self._model_router is not None
            and self.service_config.model_selection == "auto"
            and (
                selection is None
                or (selection.source == "default" and not selection.frozen)
            )
        )

    async def _auto_routed_selection(
        self,
        db_context: Database,
        selection: ResolvedModelSelection | None,
        *,
        interface_type: str,
        conversation_id: str,
        subconversation_id: str | None,
        trigger_content_parts: list[ContentPartDict],
        trigger_attachments: list[MessageAttachmentMetadata] | None,
        acting_user_id: str | None,
        trigger_is_authored_request: bool,
        exclude_turn_id: str | None,
    ) -> ResolvedModelSelection | None:
        """The envelope Auto produced for this turn, or ``None`` if it did not run.

        In ``shadow`` mode the resolved tier is unchanged and the decision is
        recorded beside it as ``would_choose``: the point of shadow mode is to
        collect what Auto would have done while the deployment keeps running on
        what it already trusted. In ``active`` mode a decision resolves through
        the same admission gate every other selection passes, and a failed
        outcome resolves to the tier the run already had with the outcome on
        the envelope -- never silently.
        """
        router = self._model_router
        if router is None or not self._should_auto_route(
            selection, trigger_is_authored_request=trigger_is_authored_request
        ):
            return None

        eligibility = self.service_config.tier_eligibility
        decision = await self._classify(
            router,
            db_context,
            interface_type=interface_type,
            conversation_id=conversation_id,
            subconversation_id=subconversation_id,
            trigger_content_parts=trigger_content_parts,
            trigger_attachments=trigger_attachments,
            acting_user_id=acting_user_id,
            exclude_turn_id=exclude_turn_id,
        )

        # The envelope the run arrived with, not a fresh default: a caller that
        # already resolved "no tier named" against this profile's eligibility
        # has said something, and substituting a default here would discard the
        # provenance it recorded.
        base = (
            selection
            if selection is not None
            else ResolvedModelSelection.unselected(eligibility.default_tier)
        )
        mode = self.app_config.model_routing.mode
        outcome = decision.outcome
        recorded_tier: str | None = None
        if mode == "shadow":
            recorded_tier = decision.tier
            routed = replace(
                base,
                routing_outcome=outcome,
                routing_would_choose=decision.tier,
                classifier_model=decision.classifier_model,
                routing_probabilities=_probabilities(decision),
            )
        elif decision.tier is None:
            routed = replace(
                base,
                routing_outcome=outcome,
                classifier_model=decision.classifier_model,
            )
        else:
            routed, outcome, recorded_tier = self._admit_routed_tier(
                base, decision.tier, classifier_model=decision.classifier_model
            )
            routed = replace(routed, routing_probabilities=_probabilities(decision))

        record_model_routing(
            profile=self.service_config.id,
            mode=mode,
            outcome=outcome,
            tier=recorded_tier,
            latency_seconds=decision.latency_ms / 1000,
        )
        return routed

    def _admit_routed_tier(
        self,
        base: ResolvedModelSelection,
        tier: str,
        *,
        classifier_model: str,
    ) -> tuple[ResolvedModelSelection, RoutingOutcome, str | None]:
        """Put an active-mode decision through the shared admission gate.

        The gate can refuse -- the eligibility the classifier was offered and
        the eligibility the gate enforces are the same list, but a profile
        reconfigured between the two would not be -- and a refusal here is a
        classification this deployment cannot use, which is what ``invalid``
        means. The run continues on the tier it already had.

        ``requested`` is cleared: nobody asked for this tier. The source says
        Auto, and a turn detail rendering "requested to resolved" must show
        ``Auto -> Deep`` rather than a ``deep`` nobody typed.
        """
        try:
            chosen = resolve_model_selection(
                self.service_config.tier_eligibility,
                ModelSelectionRequest(tier=tier, source="auto"),
                profile_id=self.service_config.id,
            )
        except ModelTierNotPermitted:
            logger.warning(
                "Model routing chose tier '%s', which profile '%s' does not "
                "admit from Auto; the run continues on its configured tier.",
                tier,
                self.service_config.id,
            )
            return (
                replace(
                    base, routing_outcome="invalid", classifier_model=classifier_model
                ),
                "invalid",
                None,
            )
        return (
            replace(
                chosen,
                requested=None,
                routing_outcome="decided",
                classifier_model=classifier_model,
            ),
            "decided",
            tier,
        )

    async def _classify(
        self,
        router: TierRouter,
        db_context: Database,
        *,
        interface_type: str,
        conversation_id: str,
        subconversation_id: str | None,
        trigger_content_parts: list[ContentPartDict],
        trigger_attachments: list[MessageAttachmentMetadata] | None,
        acting_user_id: str | None,
        exclude_turn_id: str | None,
    ) -> RoutingDecision:
        """Ask the classifier, attributed to the profile it is deciding for.

        The spend is this profile's -- it is what routing that profile's turn
        costs -- but it is not spend at the tier the turn will run at, so it
        carries its own label. Established here rather than inside the router
        because the router serves every profile and knows none of them.
        """
        history = await self._routing_history(
            db_context,
            router,
            interface_type=interface_type,
            conversation_id=conversation_id,
            subconversation_id=subconversation_id,
            exclude_turn_id=exclude_turn_id,
        )
        attachments = await self._described_trigger_attachments(
            db_context,
            trigger_content_parts=trigger_content_parts,
            trigger_attachments=trigger_attachments,
            acting_user_id=acting_user_id,
        )
        attribution = CallAttribution(
            profile_id=self.service_config.id,
            model_selection=ROUTER_CALL_SELECTION,
        )
        with attributed_call(attribution):
            return await router.route(
                eligibility=self.service_config.tier_eligibility,
                guidance=self.service_config.auto_routing_guidance,
                history=history,
                request_text=self._extract_user_content_for_history(
                    trigger_content_parts
                ),
                attachment_summary=_attachment_summary(attachments),
            )

    async def _described_trigger_attachments(
        self,
        db_context: Database,
        *,
        trigger_content_parts: list[ContentPartDict],
        trigger_attachments: list[MessageAttachmentMetadata] | None,
        acting_user_id: str | None,
    ) -> list[MessageAttachmentMetadata]:
        """This turn's files, named and typed, however they arrived.

        Only some ingresses describe a turn's attachments. The rest reference
        them: a content part carrying an attachment id and nothing readable is
        what a delegated request, an inbound A2A message and an injected
        artifact all look like. Both are "analyze this", and neither says what
        "this" is until the reference is resolved, so it is resolved here --
        once, for whatever reaches the classifier -- rather than at each
        ingress, where the next one added would arrive undescribed.

        One bounded lookup, for the ids nothing has already described, and only
        for metadata: name and type are what a tier decision can use, and
        reading contents would put every uploaded document through a second
        model for nothing.
        """
        described_ids = {
            attachment.get("attachment_id") for attachment in trigger_attachments or ()
        }
        referenced_ids = [
            part["attachment_id"]
            for part in trigger_content_parts
            if part["type"] == "attachment"
            and part["attachment_id"] not in described_ids
        ]
        registry = self._attachment_registry
        if not referenced_ids or registry is None:
            return list(trigger_attachments or ())
        found = await registry.get_attachments(
            db_context, referenced_ids, acting_user_id=acting_user_id
        )
        return merge_attachment_metadata(
            trigger_attachments,
            [
                _referenced_attachment_metadata(attachment_id, found[attachment_id])
                for attachment_id in referenced_ids
                if attachment_id in found
            ],
        )

    async def _routing_history(
        self,
        db_context: Database,
        router: TierRouter,
        *,
        interface_type: str,
        conversation_id: str,
        subconversation_id: str | None,
        exclude_turn_id: str | None,
    ) -> list[LLMMessage]:
        """The recent conversation the classifier is shown.

        The classifier's own message count, but the interface's configured age:
        a message old enough that the turn itself will not see it is not
        context for what is being asked now, on any surface.

        A count of zero means no history, and is read as such rather than
        passed down -- the repository treats a falsy limit as "no limit", which
        would hand the classifier the whole window instead of none of it.
        """
        if router.history_messages <= 0:
            return []
        history_max_age = self.context_preparer.get_history_limits(
            interface_type
        ).max_age
        return await db_context.message_history.get_recent(
            interface_type=interface_type,
            conversation_id=conversation_id,
            limit=router.history_messages,
            max_age=history_max_age,
            processing_profile_id=self.service_config.id,
            subconversation_id=subconversation_id,
            current_time=self.clock.now(),
            # The streaming web path commits the prompt before the producer
            # runs, so without this the classifier reads the request twice --
            # once as history, once as the request it is judging -- and a
            # repeated request is not the same evidence as a fresh one.
            exclude_turn_id=exclude_turn_id,
        )

    @property
    def attachment_registry(self) -> AttachmentRegistry | None:
        return self._attachment_registry

    @attachment_registry.setter
    def attachment_registry(self, value: AttachmentRegistry | None) -> None:
        self._attachment_registry = value
        self.attachment_processor.attachment_registry = value
        self.tool_executor.attachment_registry = value

    async def _resolve_thread_root_id(
        self,
        db_context: Database,
        interface_type: str,
        replied_to_interface_id: str | None,
    ) -> int | None:
        """Resolve the thread root ID when the user replied to an existing message."""
        if replied_to_interface_id is None:
            return None

        replied_to_msg_row = await db_context.message_history.get_row_by_interface_id(
            interface_type=interface_type,
            interface_message_id=replied_to_interface_id,
        )
        if replied_to_msg_row:
            thread_root_id = replied_to_msg_row.get(
                "thread_root_id"
            ) or replied_to_msg_row.get("internal_id")
            logger.info(
                "Received reply to interface message %s. Thread root ID: %s",
                replied_to_interface_id,
                thread_root_id,
            )
            return thread_root_id

        logger.warning(
            "Replied-to interface message %s not found. Creating new thread.",
            replied_to_interface_id,
        )
        return None

    def _extract_user_content_for_history(
        self, trigger_content_parts: list[ContentPartDict]
    ) -> str:
        """Extract a concise text value for message-history storage."""
        if not trigger_content_parts:
            return ""

        first_text_part = next(
            (
                part.get("text")
                for part in trigger_content_parts
                if part.get("type") == "text"
            ),
            None,
        )
        if first_text_part:
            return str(first_text_part)
        if trigger_content_parts[0].get("type") == "image_url":
            return "[Media Attached]"
        return ""

    async def load_history_window(
        self,
        db_context: Database,
        *,
        interface_type: str,
        conversation_id: str,
        subconversation_id: str | None,
        active_turn_id: str | None,
        thread_root_id: int | None = None,
        referenced_row_ids: Sequence[int] = (),
        context_length_target: int | None = None,
        record: bool = True,
        request_text: str | None = None,
    ) -> HistoryWindow:
        """The history window a request on this conversation is built from.

        The one loader for every path that needs to know what is in the prompt,
        the turn itself and the web producer's taint alike. A reader that only
        needs to know what the window holds passes ``record=False``, so it
        sees the compaction a turn would run without running it.
        """
        return await self.history_loader.load(
            db_context,
            scope=HistoryScope(
                interface_type=interface_type,
                conversation_id=conversation_id,
                processing_profile_id=self.service_config.id,
                subconversation_id=subconversation_id,
            ),
            limits=await self._history_limits(
                db_context,
                interface_type=interface_type,
                conversation_id=conversation_id,
                subconversation_id=subconversation_id,
            ),
            now=self.clock.now(),
            active_turn_id=active_turn_id,
            thread_root_id=thread_root_id,
            referenced_row_ids=referenced_row_ids,
            context_length_target=context_length_target,
            record=record,
            request_text=request_text,
        )

    async def _history_limits(
        self,
        db_context: Database,
        *,
        interface_type: str,
        conversation_id: str,
        subconversation_id: str | None,
    ) -> HistoryLimits:
        """This profile's history limits here, or Home's in a thread it keeps none in.

        A profile that keeps no history (``event_handler``) does so because a
        shared conversation would mix unrelated events into each turn. A thread
        holds one piece of work, so its own history is safe to show, and
        without it a reply in the thread could not see what it answers.
        """
        limits = self.context_preparer.get_history_limits(interface_type)
        if (
            limits.budget_chars > 0
            or limits.min_turns > 0
            or subconversation_id is not None
            or not self.app_config.conversation_threads.enabled
            or await db_context.conversation_threads.get_thread(conversation_id) is None
        ):
            return limits
        home_service = (
            self
            if self.service_config.id == self.app_config.default_service_profile_id
            else (self.processing_services_registry or {}).get(
                self.app_config.default_service_profile_id
            )
        )
        if not isinstance(home_service, ProcessingService):
            raise RuntimeError(
                f"Home's profile {self.app_config.default_service_profile_id!r} is "
                "not a local profile, so a thread on a profile that keeps no "
                "history has no history limits to use."
            )
        return home_service.context_preparer.get_history_limits(interface_type)

    async def _compaction_capabilities(self) -> CompactionCapabilities:
        """Which references this profile can follow, for compacted turns."""
        from family_assistant.tools.infrastructure import (  # noqa: PLC0415
            ToolDescriptorProvider,
            get_tool_definitions_for_advertisement,
        )

        advertised = await get_tool_definitions_for_advertisement(
            self.tools_provider, can_confirm=True
        )
        names = {
            definition.get("function", {}).get("name") for definition in advertised
        }
        descriptors = (
            await self.tools_provider.get_tool_descriptors()
            if isinstance(self.tools_provider, ToolDescriptorProvider)
            else []
        )
        return CompactionCapabilities(
            history_tool=HISTORY_TOOL_NAME in names,
            media_tool=not names.isdisjoint(MEDIA_TOOL_NAMES),
            consequential_tools=frozenset(
                descriptor.name
                for descriptor in descriptors
                if is_consequential(descriptor.tags)
            ),
        )

    async def _window_references(
        self,
        db_context: Database,
        *,
        interface_type: str,
        replied_to_interface_id: str | None,
        thread_root_id_for_turn: int | None,
        pinned_history_message_ids: Sequence[int],
    ) -> tuple[int | None, list[int]]:
        """The thread a reply points at, and the rows the turn names explicitly.

        A reply to a thread brings the thread's turns, and the message replied
        to, into the window; pinned rows come in the same way.
        """
        referenced_row_ids = list(pinned_history_message_ids)
        if not (replied_to_interface_id and thread_root_id_for_turn):
            return None, referenced_row_ids
        replied_to_row = await db_context.message_history.get_row_by_interface_id(
            interface_type=interface_type,
            interface_message_id=replied_to_interface_id,
        )
        if replied_to_row is not None:
            referenced_row_ids.append(replied_to_row["internal_id"])
        return thread_root_id_for_turn, referenced_row_ids

    async def _build_initial_messages_for_llm(
        self,
        db_context: Database,
        interface_type: str,
        conversation_id: str,
        window_thread_root_id: int | None,
        subconversation_id: str | None,
        *,
        acting_user_id: str | None,
        turn_id: str,
        resume: bool = False,
        referenced_row_ids: Sequence[int] = (),
    ) -> tuple[list[LLMMessage], list[LLMMessage], str, LLMMessage | None]:
        """Load the history window and the turn's own rows for LLM processing.

        Returns the window's messages, then the turn's own -- its prompt and,
        when ``resume`` continues an interrupted run, every row that run
        produced, replayed whole after the window. The last element is that
        turn's opening message on a resume, so the caller can put the turn's
        scaffolding back beside it.

        A reply to a thread brings the thread's turns, and the message replied
        to, into the window; pinned rows come in the same way.
        """
        window = await self.load_history_window(
            db_context,
            interface_type=interface_type,
            conversation_id=conversation_id,
            subconversation_id=subconversation_id,
            active_turn_id=turn_id,
            thread_root_id=window_thread_root_id,
            referenced_row_ids=referenced_row_ids,
        )
        logger.debug(
            "History window: %d turns, %d messages, %d active-turn messages.",
            len(window.turns),
            len(window.messages),
            len(window.active_messages),
        )
        resumed_turn_opening = (
            window.active_messages[0] if resume and window.active_messages else None
        )

        thread_attachments_context = ""
        if window_thread_root_id is not None:
            thread_attachments_context = (
                await self.attachment_processor.extract_conversation_context(
                    db_context,
                    conversation_id,
                    self.service_config.history_max_age_hours,
                    self.service_config.prompts,
                    acting_user_id=acting_user_id,
                )
            )
            if thread_attachments_context:
                logger.debug(
                    "Extracted attachment context from thread messages for LLM."
                )

        return (
            window.messages,
            window.active_messages,
            thread_attachments_context,
            resumed_turn_opening,
        )

    @staticmethod
    def _prune_leading_invalid_messages(messages_for_llm: list[LLMMessage]) -> int:
        """Remove leading tool messages/tool-calling assistant messages."""
        pruned_count = 0
        while messages_for_llm:
            first_msg = messages_for_llm[0]
            is_tool_msg = isinstance(first_msg, ToolMessage)
            is_assistant_with_tools = (
                isinstance(first_msg, AssistantMessage) and first_msg.tool_calls
            )
            if is_tool_msg or is_assistant_with_tools:
                messages_for_llm.pop(0)
                pruned_count += 1
            else:
                break
        return pruned_count

    @staticmethod
    def _repair_unmatched_tool_calls(
        messages_for_llm: list[LLMMessage],
    ) -> tuple[int, int]:
        """Pair every tool call left in the history with exactly one result.

        History can contain an assistant tool call whose result was never
        written: a turn that is interrupted while a tool is still running
        persists the call as soon as the model emits it, and the result only
        lands when the tool finishes. A client that starts a second turn on
        that conversation meanwhile replays the gap, which providers that
        validate the pairing reject outright — OpenAI's Responses API fails the
        whole request with "No tool output found for function call".

        Synthesize a placeholder result for each unmatched call so the model
        can see that the call was abandoned rather than silently losing it, and
        drop tool results whose call is missing, which cannot be represented at
        all. Truncation of the history window is handled before this by
        :meth:`_prune_leading_invalid_messages`, so an unmatched call reaching
        here really is an abandoned one and not merely a call whose result fell
        outside the window.

        Every surviving result is emitted directly after its calling assistant
        message, even if history stored it further down. The incident this
        repairs produces exactly that separation — the rival turn persists its
        prompt while the slow tool is still running, so the rows land as
        ``assistant(call) → user(rival prompt) → tool(result)`` — and a provider
        that wants the results attached to the calling turn rejects it. Moving
        the result keeps the real output (the model can use it) instead of
        discarding it for a placeholder; the cost is that the intervening
        message now sorts after a result it was originally typed before.

        Returns the (synthesized, dropped) counts.
        """
        # A result only answers its call if the call came first, so both facts
        # have to be known before any message can be classified: which results
        # are usable, and therefore which calls still need one.
        seen_call_ids: set[str] = set()
        # call id -> its result, hoisted out of the stream so it can be re-emitted
        # at the call site. Only the first result for a call is kept; a duplicate
        # cannot be represented and is dropped like an orphan.
        results_by_call_id: dict[str, ToolMessage] = {}
        dropped = 0
        for message in messages_for_llm:
            if not isinstance(message, ToolMessage):
                if isinstance(message, AssistantMessage) and message.tool_calls:
                    seen_call_ids.update(
                        tool_call.id for tool_call in message.tool_calls
                    )
                continue
            if (
                message.tool_call_id not in seen_call_ids
                or message.tool_call_id in results_by_call_id
            ):
                dropped += 1
                continue
            results_by_call_id[message.tool_call_id] = message

        repaired: list[LLMMessage] = []
        synthesized = 0
        for message in messages_for_llm:
            if isinstance(message, ToolMessage):
                # Emitted at its call site below, or already counted as dropped.
                continue
            repaired.append(message)
            if not isinstance(message, AssistantMessage) or not message.tool_calls:
                continue
            for tool_call in message.tool_calls:
                answer = results_by_call_id.get(tool_call.id)
                if answer is not None:
                    repaired.append(answer)
                    continue
                repaired.append(
                    ToolMessage(
                        tool_call_id=tool_call.id,
                        name=tool_call.function.name,
                        content=ABANDONED_TOOL_CALL_RESULT,
                    )
                )
                synthesized += 1
        messages_for_llm[:] = repaired
        return synthesized, dropped

    @staticmethod
    async def _completed_tool_rounds(db_context: Database, turn_id: str) -> int:
        """How many loop iterations an interrupted turn already spent on tools."""
        return sum(
            1
            for message in await db_context.message_history.get_by_turn_id(turn_id)
            if isinstance(message, AssistantMessage) and message.tool_calls
        )

    @staticmethod
    def _index_after(messages_for_llm: list[LLMMessage], anchor: LLMMessage) -> int:
        """Position just after ``anchor`` (by identity), or the end if absent."""
        for index, message in enumerate(messages_for_llm):
            if message is anchor:
                return index + 1
        return len(messages_for_llm)

    def render_available_service_profiles(
        self, *, only: Collection[str] | None = None
    ) -> str:
        """Render the catalog of delegatable service profiles.

        Sourced from the live processing-services registry so it reflects the
        operator's configured profiles (including custom ones). Returns an empty
        string when no registry is available. *only* narrows it to those ids.
        """
        if not self.processing_services_registry:
            return ""
        # A target that refuses this profile as a source is not a target: listing
        # it only invites a delegation the tool is certain to reject.
        source_id = self.service_config.id
        registry = {
            profile_id: service
            for profile_id, service in self.processing_services_registry.items()
            if (only is None or profile_id in only)
            and (
                (
                    allowed := getattr(
                        service.service_config, "allowed_delegation_sources", None
                    )
                )
                is None
                or source_id in allowed
            )
        }
        if not registry:
            return ""
        # Presets usually come from default_profile_settings, so most targets
        # admit the same ones: list that set once instead of under each.
        preset_sets = Counter(
            tuple(_delegation_presets(service.service_config.tier_eligibility))
            for service in registry.values()
        )
        preset_sets.pop((), None)
        shared: tuple[ModelTierOption, ...] = ()
        if preset_sets:
            most_common, count = preset_sets.most_common(1)[0]
            if count > 1:
                shared = most_common
        lines: list[str] = []
        if shared:
            lines.append(
                "Specific models a profile marked below can be run on "
                "(pass as `model_tier`):"
            )
            lines.extend(_tier_option_line(option) for option in shared)
        shared_ids = tuple(option.id for option in shared)
        for profile_id, service in registry.items():
            description = (
                service.service_config.description or "No description available."
            )
            lines.append(f"- ID: {profile_id}, Description: {description}")
            lines.extend(
                _selectable_tier_lines(
                    service.service_config.tier_eligibility, shared_ids
                )
            )
        return "\n".join(lines)

    @property
    def live_tools_provider(self) -> ToolsProvider:
        """Tools provider for a Live (voice) session.

        A Live session's tool declarations are frozen at session setup, so the
        activation mechanism the LLM loop uses cannot reach an on-demand tool
        there. This provider declares the eager tools plus ``search_tools`` and
        ``call_tool``, and dispatches the latter back through the profile's
        ordinary chain so policy, taint and review still apply. A profile with
        nothing on-demand has nothing to disclose progressively and gets the
        ordinary provider.

        See docs/design/voice-mode-on-demand-tools.md.
        """
        if self._live_tools_provider is None:
            view = self._live_on_demand_view()
            if view is None:
                return self.tools_provider
            self._live_tools_provider = LiveMetaToolsProvider(
                view,
                excluded_tool_names=frozenset(
                    self.app_config.gemini_live_config.tools.excluded_tools
                ),
            )
        return self._live_tools_provider

    def _live_on_demand_view(self) -> OnDemandToolsView | None:
        """The profile's on-demand view, widened by the Live-only on-demand list."""
        voice_on_demand = set(self.app_config.gemini_live_config.tools.on_demand_tools)
        if not voice_on_demand:
            return self.on_demand_view
        if self.on_demand_view is None:
            return OnDemandToolsView(self.tools_provider, voice_on_demand)
        return OnDemandToolsView(
            self.on_demand_view.wrapped_provider,
            set(self.on_demand_view.on_demand_tool_names) | voice_on_demand,
            set(self.on_demand_view.on_demand_mcp_server_ids),
        )

    async def delegation_catalog_addition(
        self, *, only: Collection[str] | None = None
    ) -> str:
        """Return a system-prompt section listing delegation targets, or "".

        This used to live in the delegate_to_service schema. It is now appended
        to the rendered system prompt independently of the per-profile prompt
        template, so every profile that actually advertises delegate_to_service
        gets the catalog (some shipped profiles override system_prompt and would
        otherwise miss it). Returns "" when the profile cannot delegate or the
        registry is empty.
        """
        catalog = self.render_available_service_profiles(only=only)
        if not catalog:
            return ""
        from family_assistant.tools.infrastructure import (  # noqa: PLC0415
            get_tool_definitions_for_advertisement,
        )

        advertised = await get_tool_definitions_for_advertisement(
            self.tools_provider, can_confirm=True
        )
        advertised_names = {
            definition.get("function", {}).get("name") for definition in advertised
        }
        if "delegate_to_service" not in advertised_names:
            return ""
        return (
            "## Service profiles you can delegate to\n"
            "Use `delegate_to_service` with one of these IDs as `target_service_id`:\n"
            f"{catalog}"
        )

    async def authenticated_site_catalog_addition(
        self, *, user_name: str, user_id: str | None
    ) -> str:
        """List only sites this caller may ask this profile to use."""
        if (
            self.app_config is None
            or not self.app_config.browser_handoff_config.enabled
        ):
            return ""
        sites = [
            f"- `{site_id}`: {site.display_name}"
            for site_id, site in sorted(self.app_config.authenticated_sites.items())
            if site.authorizes_caller(
                profile_id=self.service_config.id, user_name=user_name, user_id=user_id
            )
        ]
        if not sites:
            return ""
        from family_assistant.tools.infrastructure import (  # noqa: PLC0415
            get_tool_definitions_for_advertisement,
        )

        advertised = await get_tool_definitions_for_advertisement(
            self.tools_provider, can_confirm=True
        )
        if not any(
            definition.get("function", {}).get("name") == "run_authenticated_site_task"
            for definition in advertised
        ):
            return ""
        return (
            "## Authenticated websites available to you\nUse run_authenticated_site_task with these site IDs:\n"
            + "\n".join(sites)
        )

    def validate_system_prompt_renders(self) -> None:
        """Render the system prompt once, raising ValueError if the template is bad.

        Called at startup so an operator template that still asks for a removed
        placeholder fails the boot rather than the first conversation to reach
        this profile. The user name is the only per-conversation input and any
        value exercises the same code path, so a stand-in is enough.
        """
        self.format_system_prompt(user_name="startup validation")

    @staticmethod
    def _build_system_message(content: str) -> SystemMessage:
        """Wrap a rendered system prompt, marking the whole of it cacheable.

        The prompt carries no per-request material -- the clock is stamped on
        each user message, and what changes minute to minute is reached through
        tools -- so all of it is stable across a conversation's requests and the
        cache breakpoint sits at its end.
        """
        return SystemMessage(content=content, stable_prefix_len=len(content) or None)

    def local_now(self) -> datetime:
        """Now, in the profile's timezone.

        Public because the surfaces that state the time outright -- the two Live
        API paths and single-shot agent submissions -- must not work it out for
        themselves. It reads the injected clock, so a test that pins the clock
        pins these too.
        """
        return self.clock.now().astimezone(self.service_config.timezone)

    def current_time_str(self) -> str:
        """Now, in the profile's timezone, in the machine-readable form."""
        return self.local_now().strftime(DEFAULT_TIME_FORMAT)

    async def build_system_prompt(
        self, *, user_name: str, user_id: str | None
    ) -> tuple[str, tuple[TaintSource, ...]]:
        """The full system prompt a turn sends, and the taint its content carries.

        The template, then the catalogs derived from config, then the household
        context from the context providers -- in that order because each changes
        less often than the next. Rebuilt every request, it comes out
        byte-identical until a note, skill or config value it reads is written.

        A profile opts in to the household's own data by setting
        ``include_aggregated_context``. Most shipped profiles do not, and the
        taint that comes with the context is gated with it: a profile that never
        receives the context was never exposed to it.
        """
        prompt = self.format_system_prompt(user_name=user_name)
        delegation_addition = await self.delegation_catalog_addition()
        if delegation_addition:
            prompt = f"{prompt}\n\n{delegation_addition}".strip()
        site_catalog = await self.authenticated_site_catalog_addition(
            user_name=user_name, user_id=user_id
        )
        if site_catalog:
            prompt = f"{prompt}\n\n{site_catalog}".strip()

        taint_sources: tuple[TaintSource, ...] = ()
        if self.service_config.include_aggregated_context:
            household = render_household_context_section(
                await self.context_preparer.aggregate_context(user_id)
            )
            if household:
                prompt = f"{prompt}\n\n{household}".strip()
            taint_sources = (
                await self.context_preparer.aggregate_context_taint_sources()
            )
        return prompt, taint_sources

    def format_system_prompt(self, *, user_name: str) -> str:
        """Render the system prompt template with strict placeholder validation.

        ``current_time`` and ``aggregated_other_context`` are deliberately absent
        from ``format_args``: the time is stamped on each user message and the
        household context is appended by ``build_system_prompt``, and a template
        still asking for them would reintroduce per-request interpolation. Leaving
        them out turns that into the unknown-placeholder error below, which
        ``validate_system_prompt_renders`` surfaces at startup.
        """
        system_prompt_template = self.service_config.prompts.get(
            "system_prompt",
            "You are a helpful assistant.",
        )
        system_prompt_docs = self.service_config.prompts.get("system_prompt_docs", "")
        format_args = {
            "user_name": user_name,
            "server_url": self.server_url,
            "profile_id": self.service_config.id,
        }

        formatter = Formatter()
        escaped_template_parts: list[str] = []
        unknown_placeholders: set[str] = set()
        simple_placeholder_pattern = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")

        for literal_text, field_name, format_spec, conversion in formatter.parse(
            system_prompt_template
        ):
            escaped_template_parts.append(
                literal_text.replace("{", "{{").replace("}", "}}")
            )
            if field_name is None:
                continue

            if (
                simple_placeholder_pattern.fullmatch(field_name)
                and not format_spec
                and conversion is None
            ):
                if field_name not in format_args:
                    unknown_placeholders.add(field_name)
                    continue
                escaped_template_parts.append(f"{{{field_name}}}")
                continue

            literal_field = "{" + field_name
            if conversion is not None:
                literal_field += f"!{conversion}"
            if format_spec:
                literal_field += f":{format_spec}"
            literal_field += "}"
            escaped_template_parts.append(
                literal_field.replace("{", "{{").replace("}", "}}")
            )

        if unknown_placeholders:
            unknown_placeholder_list = ", ".join(sorted(unknown_placeholders))
            raise ValueError(
                "System prompt template contains unknown placeholders: "
                f"{unknown_placeholder_list}. Escape literal braces with '{{' and '}}'."
            )
        escaped_template = "".join(escaped_template_parts)

        try:
            final_system_prompt = escaped_template.format_map(format_args).strip()
        except ValueError as exc:
            raise ValueError(f"Failed to format system prompt template: {exc}") from exc

        if isinstance(system_prompt_docs, str) and system_prompt_docs.strip():
            if final_system_prompt:
                final_system_prompt = (
                    f"{final_system_prompt}\n{system_prompt_docs}".strip()
                )
            else:
                final_system_prompt = system_prompt_docs.strip()

        # Appended here rather than written into each profile's template, since
        # every profile's user messages carry the stamp it describes.
        final_system_prompt = (
            f"{final_system_prompt}\n\n{MESSAGE_TIME_GUIDANCE}".strip()
        )

        return self.context_preparer.prepend_profile_preamble(final_system_prompt)

    @staticmethod
    def _inject_trigger_attachment_metadata(
        messages_for_llm: list[LLMMessage],
        trigger_attachments: list[MessageAttachmentMetadata] | None,
        target: LLMMessage | None = None,
    ) -> None:
        """Inject trigger-attachment metadata into the latest trigger message.

        ``target`` names the trigger explicitly where it is not the latest
        message: a resumed turn's opening prompt can be followed by steering
        messages it accepted later.
        """
        if not trigger_attachments:
            return

        metadata_text = format_attachment_metadata_block(trigger_attachments)
        if not metadata_text:
            return

        if isinstance(target, UserMessage):
            inject_metadata_into_user_message(target, metadata_text)
            return

        for i in range(len(messages_for_llm) - 1, -1, -1):
            msg = messages_for_llm[i]
            if isinstance(msg, UserMessage):
                inject_metadata_into_user_message(msg, metadata_text)
                return
            if isinstance(msg, SystemMessage):
                msg.content = f"{msg.content}\n\n{metadata_text}"
                return

    async def _echo_if_thread_finished(
        self,
        db_context: Database,
        *,
        conversation_id: str,
        subconversation_id: str | None,
        turn_id: str,
        user_id: str | None,
    ) -> None:
        """Echo a thread's outcome into its Home if this turn finished the thread.

        Called as every turn ends, which is what makes the echo independent of
        which surface or task ran the turn (see ``threads.echo``). ``user_id``
        is the login the turn ran as, which open clients may be subscribed
        under rather than the canonical owner.
        """
        if subconversation_id is not None or not (
            self.app_config.conversation_threads.enabled
        ):
            return
        echo = await echo_finished_turn(
            db_context,
            conversation_id=conversation_id,
            turn_id=turn_id,
            home_profile=self._home_profile_config(),
            now=self.clock.now(),
        )
        if echo is not None:
            await announce_home_change(
                self.home_activity_publisher,
                home_conversation_id=echo.home_conversation_id,
                # The login the turn ran as, which is what its owner's
                # activity stream subscribes under.
                user_id=user_id or echo.owner_user_id,
                reason="thread_echo",
            )

    def _home_profile_config(self) -> ProcessingServiceConfig:
        """The profile Home runs on, which an echo is stamped with."""
        home_profile_id = self.app_config.default_service_profile_id
        if self.service_config.id == home_profile_id:
            return self.service_config
        home_service = (self.processing_services_registry or {}).get(home_profile_id)
        home_config = getattr(home_service, "service_config", None)
        if not isinstance(home_config, ProcessingServiceConfig):
            raise RuntimeError(
                f"Home's profile {home_profile_id!r} is not a local profile, so a "
                "finished thread cannot be echoed into Home."
            )
        return home_config

    async def _save_history_message(
        self,
        db_context: Database,
        *,
        message: LLMMessage,
        interface_type: str,
        conversation_id: str,
        turn_id: str,
        thread_root_id: int | None,
        timestamp: datetime | None = None,
        interface_message_id: str | None = None,
        subconversation_id: str | None = None,
        user_id: str | None = None,
        reasoning_info: MessageReasoningInfo | None = None,
        attachments: list[MessageAttachmentMetadata] | None = None,
        is_internal: bool = False,
    ) -> int | None:
        """Persist a history message.

        A user message that already carries its send time (a mid-turn update,
        shown to the model stamped before it is saved) is saved with that time,
        so the stamp rendered from the row later matches what the model saw.
        """
        if timestamp is None and isinstance(message, UserMessage):
            timestamp = message.sent_at
        message_timestamp = timestamp if timestamp is not None else self.clock.now()

        return await db_context.message_history.add_message(
            message=message,
            interface_type=interface_type,
            conversation_id=conversation_id,
            interface_message_id=interface_message_id,
            turn_id=turn_id,
            thread_root_id=thread_root_id,
            timestamp=message_timestamp,
            processing_profile_id=self.service_config.id,
            subconversation_id=subconversation_id,
            user_id=user_id,
            reasoning_info=reasoning_info,
            attachments=attachments,
            is_internal=is_internal,
        )

    async def _persist_error_history_message(
        self,
        db_context: Database,
        *,
        error_message: str,
        error_traceback: str,
        interface_type: str,
        conversation_id: str,
        turn_id: str,
        thread_root_id: int | None,
        subconversation_id: str | None,
        user_id: str | None,
        model_selection: ResolvedModelSelection | None,
    ) -> int | None:
        """Persist a processing error message, stamped with the run's tier.

        The tier fields go on the error row for the same reason they go on a
        reply: this row is what the turn produced. Without them the persisted
        record of a routed turn would exist only for turns that succeeded, so
        the shadow evaluation would read ``would_choose`` against a population
        with every failure removed from it -- and a tier that fails more often
        would look better for it.
        """
        reasoning_info: MessageReasoningInfo = {}
        stamp_model_selection(reasoning_info, model_selection)
        try:
            return await self._save_history_message(
                db_context,
                message=ErrorMessage(
                    content=error_message,
                    error_traceback=error_traceback,
                ),
                interface_type=interface_type,
                conversation_id=conversation_id,
                interface_message_id=None,
                turn_id=turn_id,
                thread_root_id=thread_root_id,
                subconversation_id=subconversation_id,
                user_id=user_id,
                reasoning_info=reasoning_info or None,
            )
        except Exception:
            logger.exception("Failed to save error message to history")
            return None

    async def _prepare_turn_messages_for_llm(
        self,
        db_context: Database,
        *,
        interface_type: str,
        conversation_id: str,
        trigger_content_parts: list[ContentPartDict],
        trigger_interface_message_id: str | None,
        user_name: str,
        turn_id: str,
        user_id: str | None,
        replied_to_interface_id: str | None,
        trigger_attachments: list[MessageAttachmentMetadata] | None,
        subconversation_id: str | None,
        llm_client: LLMInterface,
        thread_root_id: int | None = None,
        trigger_is_internal: bool = False,
        pinned_history_message_ids: list[int] | None = None,
        trigger_role: Literal["user", "system"] = "user",
        reuse_existing_user_row: bool = False,
        initial_taint_sources: Sequence[TaintSource] | None = None,
        resume: bool = False,
    ) -> tuple[
        int | None,
        list[LLMMessage],
        tuple[TaintSource, ...],
        ContextLengthCompactor,
        str | None,
    ]:
        """Build the full pre-LLM turn state shared by sync and streaming flows.

        The fifth element is an instruction to send after the conversation on
        every request of this turn, and on no later turn's (see
        ``trailing_instruction`` on the loop).

        ``resume`` continues a turn whose earlier run was interrupted: its user
        row and every row it produced are already in history, so nothing is
        inserted, and per-turn material goes back where the original run had it
        -- after the turn's prompt, not after its trailing tool results.
        """
        thread_root_id_for_turn = thread_root_id
        if thread_root_id_for_turn is None:
            thread_root_id_for_turn = await self._resolve_thread_root_id(
                db_context=db_context,
                interface_type=interface_type,
                replied_to_interface_id=replied_to_interface_id,
            )
        user_content_for_history = self._extract_user_content_for_history(
            trigger_content_parts
        )
        actual_interface_message_id = trigger_interface_message_id or f"temp_{turn_id}"

        trigger_message: LLMMessage
        trigger_taint_metadata = _taint_metadata_from_sources(initial_taint_sources)
        if trigger_role == "system":
            trigger_message = SystemMessage(content=user_content_for_history)
        else:
            trigger_message = UserMessage(
                content=user_content_for_history,
                taint_metadata=trigger_taint_metadata,
                authorship_taint_metadata=trigger_taint_metadata,
            )
        # When the caller already persisted this turn's user message, reuse it
        # instead of inserting a duplicate. The web endpoint does this before
        # launching the (cancellable) producer task, so a Stop that cancels the
        # producer before it runs still leaves the prompt durable. Only the web
        # path sets this; other callers insert here as usual, so we avoid an extra
        # read on their (often single-connection SQLite) db_context.
        #
        # A resumed system-triggered turn (a delegation wake) finds its trigger
        # the same way. Its caller persists the turn's data row before the
        # trigger, so a run cut off between the two leaves no trigger behind;
        # that one is saved now, which is all the original run would have done.
        existing_user_row = (
            await db_context.message_history.get_first_row_by_turn_id(
                turn_id, role=trigger_role
            )
            if resume or (reuse_existing_user_row and trigger_role == "user")
            else None
        )
        if resume and existing_user_row is None and trigger_role == "user":
            raise RuntimeError(
                f"Cannot resume turn {turn_id}: its user message is not in history"
            )
        if existing_user_row is not None:
            saved_user_msg_record = existing_user_row["internal_id"]
        else:
            saved_user_msg_record = await self._save_history_message(
                db_context,
                message=trigger_message,
                interface_type=interface_type,
                conversation_id=conversation_id,
                interface_message_id=actual_interface_message_id,
                turn_id=turn_id,
                thread_root_id=thread_root_id_for_turn,
                timestamp=self.clock.now(),
                attachments=trigger_attachments,
                subconversation_id=subconversation_id,
                user_id=user_id,
                is_internal=trigger_is_internal,
            )
        if saved_user_msg_record is not None and thread_root_id_for_turn is None:
            thread_root_id_for_turn = saved_user_msg_record
            logger.info("Established new thread_root_id: %s", thread_root_id_for_turn)

        (
            window_thread_root_id,
            window_referenced_row_ids,
        ) = await self._window_references(
            db_context,
            interface_type=interface_type,
            replied_to_interface_id=replied_to_interface_id,
            thread_root_id_for_turn=thread_root_id_for_turn,
            pinned_history_message_ids=pinned_history_message_ids or (),
        )
        (
            window_messages,
            active_messages,
            thread_attachments_context,
            resumed_turn_opening,
        ) = await self._build_initial_messages_for_llm(
            db_context=db_context,
            interface_type=interface_type,
            conversation_id=conversation_id,
            window_thread_root_id=window_thread_root_id,
            subconversation_id=subconversation_id,
            acting_user_id=user_id,
            turn_id=turn_id,
            resume=resume,
            referenced_row_ids=window_referenced_row_ids,
        )
        window_messages = self._repaired_window(window_messages, conversation_id)
        synthesized, dropped = self._repair_unmatched_tool_calls(active_messages)
        if synthesized or dropped:
            logger.warning(
                "Repaired unmatched tool calls in LLM history for conversation %s: "
                "%d abandoned call(s) given a placeholder result, %d orphaned "
                "result(s) dropped.",
                conversation_id,
                synthesized,
                dropped,
            )

        messages_for_llm = [*window_messages, *active_messages]
        final_system_prompt, context_taint_sources = await self.build_system_prompt(
            user_name=user_name, user_id=user_id
        )
        if final_system_prompt:
            messages_for_llm.insert(0, self._build_system_message(final_system_prompt))
        window_slot = _WindowSlot(
            start=1 if final_system_prompt else 0, length=len(window_messages)
        )

        processed_content_parts = await self.attachment_processor.process_content_parts(
            db_context,
            conversation_id,
            trigger_content_parts,
            acting_user_id=user_id,
            llm_client=llm_client,
        )
        # Injected attachments are listed alongside the trigger's own: a
        # delegated profile receives its attachments only as injections, and
        # without their ids in the block it can see the image but cannot name
        # it to transform_image or any other attachment-taking tool.
        turn_attachments = merge_attachment_metadata(
            trigger_attachments, processed_content_parts.attachments
        )
        trailing_instruction: str | None = None
        if trigger_role == "system" and is_delegation_wake_trigger(
            user_content_for_history
        ):
            # The wake's row is in the history as every later turn will replay
            # it, so its prefix stays cached across that boundary; what makes
            # this turn the one that acts on it is sent after the conversation
            # instead. The attachment block goes there too, since writing it
            # into the row would change the row on this turn only.
            trailing_instruction = delegation_wake_instruction(user_content_for_history)
            metadata_text = format_attachment_metadata_block(turn_attachments)
            if metadata_text:
                trailing_instruction = f"{trailing_instruction}\n\n{metadata_text}"
        else:
            # Before the injection messages are appended, so the block lands on
            # the trigger rather than on the newest injection. An injection
            # built by a provider adapter can carry its payload in `parts`,
            # which is what that provider renders -- text appended to `content`
            # there is dropped on the floor.
            self._inject_trigger_attachment_metadata(
                messages_for_llm=messages_for_llm,
                target=resumed_turn_opening,
                trigger_attachments=turn_attachments,
            )
        # On a resume they go beside the prompt they belong to, ahead of the
        # rows the interrupted run produced, as the original run had them.
        if resumed_turn_opening is not None:
            injection_at = self._index_after(messages_for_llm, resumed_turn_opening)
            messages_for_llm[injection_at:injection_at] = (
                processed_content_parts.messages
            )
        else:
            messages_for_llm.extend(processed_content_parts.messages)
        # A reply to a thread carries a summary of the thread's attachments. It is
        # rebuilt rather than persisted, which is acceptable only because such a
        # turn already replaces the history with the whole thread, so its prompt
        # differs from its neighbours' regardless. Last, and after the
        # attachment-metadata injection above, which scans back for the newest
        # user message and would otherwise land on this one.
        if (
            thread_attachments_context
            and self.service_config.include_aggregated_context
        ):
            thread_context_message = UserMessage(
                content=thread_attachments_context, is_turn_scaffolding=True
            )
            if resumed_turn_opening is not None:
                messages_for_llm.insert(
                    self._index_after(messages_for_llm, resumed_turn_opening)
                    + len(processed_content_parts.messages),
                    thread_context_message,
                )
            else:
                messages_for_llm.append(thread_context_message)
        typed_messages_for_llm = await self.attachment_processor.convert_message_urls(
            db_context, messages_for_llm, acting_user_id=user_id
        )
        if resume:
            # The replayed rows are in the prompt like history, but they are
            # this turn's own: what they introduced stays introduced.
            context_taint_sources = (
                *context_taint_sources,
                *sources_explaining_state(
                    merge_history_taint(
                        await db_context.message_history.get_by_turn_id(turn_id),
                        preserve_origin=True,
                    ),
                    reason="Taint accumulated by the interrupted run of this turn.",
                ),
            )

        async def compact_for_context_length(
            messages: list[LLMMessage],
        ) -> list[LLMMessage] | None:
            """The request with its history compacted to half its size, or None.

            The emergency compaction event: the provider rejected the prompt as
            too long, so the window is decided again, through the same
            renderer, at a smaller target. The turn's own messages are kept;
            their bound thinking is stripped if the window changed under them.
            """
            end = window_slot.start + window_slot.length
            old_window = messages[window_slot.start : end]
            if not old_window:
                return None
            window = await self.load_history_window(
                db_context,
                interface_type=interface_type,
                conversation_id=conversation_id,
                subconversation_id=subconversation_id,
                active_turn_id=turn_id,
                thread_root_id=window_thread_root_id,
                referenced_row_ids=window_referenced_row_ids,
                context_length_target=messages_size(old_window) // 2,
            )
            new_window = await self.attachment_processor.convert_message_urls(
                db_context,
                self._repaired_window(window.messages, conversation_id),
                acting_user_id=user_id,
            )
            if messages_size(new_window) >= messages_size(old_window):
                return None
            window_slot.length = len(new_window)
            return [
                *messages[: window_slot.start],
                *new_window,
                *(without_bound_thinking(message) for message in messages[end:]),
            ]

        return (
            thread_root_id_for_turn,
            typed_messages_for_llm,
            context_taint_sources,
            compact_for_context_length,
            trailing_instruction,
        )

    def _repaired_window(
        self, window_messages: list[LLMMessage], conversation_id: str
    ) -> list[LLMMessage]:
        """The window with any dangling tool call or result made valid."""
        repaired = list(window_messages)
        pruned_count = self._prune_leading_invalid_messages(repaired)
        if pruned_count > 0:
            logger.warning("Pruned %d leading messages from LLM history.", pruned_count)
        synthesized, dropped = self._repair_unmatched_tool_calls(repaired)
        if synthesized or dropped:
            logger.warning(
                "Repaired unmatched tool calls in LLM history for conversation %s: "
                "%d abandoned call(s) given a placeholder result, %d orphaned "
                "result(s) dropped.",
                conversation_id,
                synthesized,
                dropped,
            )
        return repaired

    async def process_message(
        self,
        db_context: Database,
        messages: list[LLMMessage],
        interface_type: str,
        conversation_id: str,
        user_name: str,
        turn_id: str,
        chat_interface: ChatInterface | None,
        llm_client: LLMInterface,
        model_selection: ResolvedModelSelection,
        user_id: str | None = None,
        chat_interfaces: dict[str, ChatInterface] | None = None,
        confirmation_ui_managers: dict[str, ConfirmationUIManager] | None = None,
        request_confirmation_callback: RequestConfirmationCallback | None = None,
        subconversation_id: str | None = None,
        mid_turn_input_provider: MidTurnInputProvider | None = None,
        initial_taint_sources: Sequence[TaintSource] | None = None,
        taint_tracker: TurnTaintTracker | None = None,
        tool_call_review_trigger: TriggerReviewInput | None = None,
        memory_review: MemoryReviewContext | None = None,
        allow_quiet_end: bool = False,
        context_length_compactor: ContextLengthCompactor | None = None,
    ) -> tuple[list[LLMMessage], MessageReasoningInfo | None, list[str] | None]:
        """
        Non-streaming version of process_message that uses the streaming generator internally.

        The run's binding is a parameter rather than a default, because the only
        default available here is the shared one -- and a caller that omitted it
        would silently run the profile's own model while the envelope said
        otherwise.

        Returns:
            A tuple containing:
            - A list of all typed LLMMessage objects generated during this turn.
            - A dictionary containing reasoning/usage info from the final LLM call (or None).
            - A list of attachment IDs to send with the response (or None).
        """
        return await collect_turn(
            self.process_message_stream(
                db_context=db_context,
                messages=messages,
                interface_type=interface_type,
                conversation_id=conversation_id,
                user_name=user_name,
                turn_id=turn_id,
                chat_interface=chat_interface,
                llm_client=llm_client,
                model_selection=model_selection,
                user_id=user_id,
                chat_interfaces=chat_interfaces,
                confirmation_ui_managers=confirmation_ui_managers,
                request_confirmation_callback=request_confirmation_callback,
                subconversation_id=subconversation_id,
                mid_turn_input_provider=mid_turn_input_provider,
                initial_taint_sources=initial_taint_sources,
                taint_tracker=taint_tracker,
                tool_call_review_trigger=tool_call_review_trigger,
                memory_review=memory_review,
                allow_quiet_end=allow_quiet_end,
                context_length_compactor=context_length_compactor,
            )
        )

    async def process_message_stream(
        self,
        db_context: Database,
        messages: list[LLMMessage],
        interface_type: str,
        conversation_id: str,
        user_name: str,
        turn_id: str,
        chat_interface: ChatInterface | None,
        llm_client: LLMInterface,
        model_selection: ResolvedModelSelection,
        user_id: str | None = None,
        chat_interfaces: dict[str, ChatInterface] | None = None,
        confirmation_ui_managers: dict[str, ConfirmationUIManager] | None = None,
        request_confirmation_callback: RequestConfirmationCallback | None = None,
        subconversation_id: str | None = None,
        mid_turn_input_provider: MidTurnInputProvider | None = None,
        initial_taint_sources: Sequence[TaintSource] | None = None,
        taint_tracker: TurnTaintTracker | None = None,
        tool_call_review_trigger: TriggerReviewInput | None = None,
        memory_review: MemoryReviewContext | None = None,
        allow_quiet_end: bool = False,
        completed_iterations: int = 0,
        context_length_compactor: ContextLengthCompactor | None = None,
        trailing_instruction: str | None = None,
    ) -> AsyncIterator[tuple[LLMStreamEvent, LLMMessage | None]]:
        """
        Streaming version of process_message that yields LLMStreamEvent objects as they are generated.

        Yields tuples of (event, message) where:
        - event: The LLMStreamEvent object
        - message: The typed LLMMessage to be saved to history (for assistant/tool messages)

        This generator handles the same logic as process_message but yields events incrementally.
        """

        def start(
            loop: LLMStreamingLoop,
        ) -> AsyncIterator[tuple[LLMStreamEvent, LLMMessage | None]]:
            return loop.run_stream(
                db_context=db_context,
                messages=messages,
                interface_type=interface_type,
                conversation_id=conversation_id,
                user_name=user_name,
                turn_id=turn_id,
                chat_interface=chat_interface,
                llm_client=llm_client,
                model_selection=model_selection,
                user_id=user_id,
                chat_interfaces=chat_interfaces,
                confirmation_ui_managers=confirmation_ui_managers,
                request_confirmation_callback=request_confirmation_callback,
                subconversation_id=subconversation_id,
                processing_service=self,
                plugins=self.plugins,
                event_sources=self.event_sources,
                mid_turn_input_provider=mid_turn_input_provider,
                initial_taint_sources=initial_taint_sources,
                taint_tracker=taint_tracker,
                tool_call_review_trigger=tool_call_review_trigger,
                memory_review=memory_review,
                allow_quiet_end=allow_quiet_end,
                completed_iterations=completed_iterations,
                context_length_compactor=context_length_compactor,
                trailing_instruction=trailing_instruction,
            )

        async for item in self._run_turn_on_its_runtime(model_selection, start):
            yield item

    async def _run_turn_on_its_runtime(
        self,
        model_selection: ResolvedModelSelection,
        start: Callable[
            [LLMStreamingLoop], AsyncIterator[tuple[LLMStreamEvent, LLMMessage | None]]
        ],
    ) -> AsyncIterator[tuple[LLMStreamEvent, LLMMessage | None]]:
        """Run a turn on the loop its tier's runtime names.

        A turn on a claude_code tier runs in a Claude Code session. If the
        session fails before producing anything -- the subscription's window is
        exhausted, the token is rejected, the CLI will not start -- nothing has
        been shown, saved or executed, so the turn runs on the tier's API chain
        instead. Once it has produced output, a failure is the turn's: running
        it again could repeat a tool call that already took effect.
        """
        agent = self.claude_agent_loop
        if agent is None or model_selection.tier not in agent.models:
            async for item in start(self.llm_loop):
                yield item
            return
        produced = False
        session = start(agent)
        try:
            async for item in session:
                produced = True
                yield item
        except LLMProviderError as exc:
            if produced:
                raise
            logger.warning(
                "Profile '%s': Claude Code session on tier '%s' failed before "
                "producing anything (%s); running the turn on the tier's API "
                "chain.",
                self.service_config.id,
                model_selection.tier,
                exc,
            )
        else:
            return
        async for item in start(self.llm_loop):
            yield item

    async def handle_chat_interaction(
        self,
        db_context: Database,
        interface_type: str,
        conversation_id: str,
        trigger_content_parts: list[ContentPartDict],
        trigger_interface_message_id: str | None,
        user_name: str,
        user_id: str | None = None,
        replied_to_interface_id: str | None = None,
        chat_interface: ChatInterface | None = None,
        chat_interfaces: dict[str, ChatInterface] | None = None,
        confirmation_ui_managers: dict[str, ConfirmationUIManager] | None = None,
        request_confirmation_callback: RequestConfirmationCallback | None = None,
        trigger_attachments: list[MessageAttachmentMetadata] | None = None,
        subconversation_id: str | None = None,
        mid_turn_input_provider: MidTurnInputProvider | None = None,
        turn_id: str | None = None,
        thread_root_id: int | None = None,
        trigger_is_internal: bool = False,
        pinned_history_message_ids: list[int] | None = None,
        trigger_role: Literal["user", "system"] = "user",
        reuse_existing_user_row: bool = False,
        initial_taint_sources: Sequence[TaintSource] | None = None,
        tool_call_review_trigger: TriggerReviewInput | None = None,
        model_selection: ResolvedModelSelection | None = None,
        memory_review: MemoryReviewContext | None = None,
        allow_quiet_end: bool = False,
        resume: bool = False,
        on_stream_event: Callable[[LLMStreamEvent], Awaitable[None]] | None = None,
    ) -> ChatInteractionResult:
        """
        Handles a complete chat interaction from user input to final response.

        This method orchestrates the entire conversation flow:
        1. Context aggregation (messages, attachments, calendar, etc.)
        2. LLM processing with tool execution
        3. Message saving and final response extraction
        4. Error handling and recovery

        Args:
            db_context: Database context for operations
            interface_type: Type of interface (e.g., "telegram", "web")
            conversation_id: Unique conversation identifier
            trigger_content_parts: User's message content parts
            trigger_interface_message_id: Interface-specific message ID
            user_name: Name of the user
            user_id: User identifier
            replied_to_interface_id: ID of message being replied to
            chat_interface: Interface for sending messages
            chat_interfaces: All registered chat interfaces
            confirmation_ui_managers: Confirmation UI managers by interface
            request_confirmation_callback: Callback for tool confirmations
            trigger_attachments: Attachments from the user
            subconversation_id: Subconversation identifier
            thread_root_id: Existing message-history row to use as this turn's thread root
            trigger_is_internal: Hide the trigger row from user-facing history.
            pinned_history_message_ids: Message rows that must be present even if
                normal history limits would exclude them.
            model_selection: The tier this run is bound to. A frozen envelope --
                everything read back from storage -- is taken as settled; an
                absent or unfrozen default-sourced one may be routed by Auto.
            allow_quiet_end: Offer the model ``end_turn_quietly``. Pass it only
                for a turn nobody is owed a reply on; see ``quiet_turn``.
            resume: Continue an interrupted turn from the rows it already
                persisted (see ``_prepare_turn_messages_for_llm``).
            on_stream_event: Called with each event the loop produces, after
                any message it carries is saved, so a caller can show the turn
                live while it runs. A ``user_input`` event therefore reaches it
                only once the steering message is durable, which is what a
                client's echo of that message promises.

        Returns:
            ChatInteractionResult containing:
            - text_reply: Final LLM content to send to user (str; empty if no text)
            - assistant_message_internal_id: Internal message ID of assistant's response (int | None)
            - reasoning_info: Final reasoning information (dict | None)
            - error_traceback: Processing error traceback if any (str | None)
            - attachment_ids: Response attachment IDs (list[str] | None)
        """

        if turn_id is None:
            turn_id = str(uuid.uuid4())
        logger.info(
            f"Starting handle_chat_interaction for conversation {conversation_id}, turn {turn_id}"
        )

        # Bound before any model-dependent preparation: attachment injection is
        # built by the primary adapter, so the binding has to exist before the
        # turn's messages do.
        resolved_selection, run_llm_client = await self._bind_run(
            db_context,
            model_selection,
            interface_type=interface_type,
            conversation_id=conversation_id,
            subconversation_id=subconversation_id,
            trigger_content_parts=trigger_content_parts,
            trigger_attachments=trigger_attachments,
            acting_user_id=user_id,
            trigger_is_internal=trigger_is_internal,
            trigger_role=trigger_role,
            exclude_turn_id=turn_id if reuse_existing_user_row or resume else None,
        )

        thread_root_id_for_turn: int | None = None

        async def interaction_success() -> ChatInteractionResult:
            nonlocal thread_root_id_for_turn
            # --- 1-2. Persist user trigger + build LLM-ready messages ---
            (
                thread_root_id_for_turn,
                typed_messages_for_llm,
                context_taint_sources,
                compact_for_context_length,
                trailing_instruction,
            ) = await self._prepare_turn_messages_for_llm(
                db_context,
                interface_type=interface_type,
                conversation_id=conversation_id,
                trigger_content_parts=trigger_content_parts,
                trigger_interface_message_id=trigger_interface_message_id,
                user_name=user_name,
                turn_id=turn_id,
                user_id=user_id,
                replied_to_interface_id=replied_to_interface_id,
                trigger_attachments=trigger_attachments,
                subconversation_id=subconversation_id,
                thread_root_id=thread_root_id,
                trigger_is_internal=trigger_is_internal,
                pinned_history_message_ids=pinned_history_message_ids,
                trigger_role=trigger_role,
                reuse_existing_user_row=reuse_existing_user_row,
                initial_taint_sources=initial_taint_sources,
                llm_client=run_llm_client,
                resume=resume,
            )

            # --- 3-4. Run the loop, saving each message as it is produced ---
            # Saved as they arrive rather than once the loop returns, exactly as
            # the streaming path does: under commit-as-you-go a turn's tool
            # effects are durable the moment they happen, so its rows must be
            # too -- a turn interrupted partway (a restart, a cancelled task)
            # is then something history can explain and a resume can continue.
            completed_iterations = (
                await self._completed_tool_rounds(db_context, turn_id) if resume else 0
            )
            final_reasoning_info: MessageReasoningInfo | None = None
            response_attachment_ids: list[str] | None = None
            final_text_reply = ""
            final_assistant_message_internal_id = None
            ended_quietly = False
            # Ids already recorded on a tool row of this turn, so the closing
            # assistant row doesn't repeat them.
            recorded_on_tool_rows: set[str] = set()
            async for event, turn_msg in self.process_message_stream(
                context_length_compactor=compact_for_context_length,
                trailing_instruction=trailing_instruction,
                db_context=db_context,
                messages=typed_messages_for_llm,
                interface_type=interface_type,
                conversation_id=conversation_id,
                user_name=user_name,
                user_id=user_id,
                turn_id=turn_id,
                chat_interface=chat_interface,
                llm_client=run_llm_client,
                model_selection=resolved_selection,
                chat_interfaces=chat_interfaces,
                confirmation_ui_managers=confirmation_ui_managers,
                request_confirmation_callback=request_confirmation_callback,
                subconversation_id=subconversation_id,
                mid_turn_input_provider=mid_turn_input_provider,
                initial_taint_sources=(
                    *context_taint_sources,
                    *(initial_taint_sources or ()),
                ),
                tool_call_review_trigger=tool_call_review_trigger,
                memory_review=memory_review,
                allow_quiet_end=allow_quiet_end,
                completed_iterations=completed_iterations,
            ):
                if event.metadata:
                    if "reasoning_info" in event.metadata:
                        final_reasoning_info = event.metadata["reasoning_info"]
                    if "attachment_ids" in event.metadata:
                        response_attachment_ids = event.metadata["attachment_ids"]
                if turn_msg is None:
                    if on_stream_event is not None:
                        await on_stream_event(event)
                    continue

                if (
                    isinstance(turn_msg, AssistantMessage)
                    and turn_msg.content
                    and not turn_msg.tool_calls
                ):
                    # Skip messages that carry tool calls: their content may be
                    # cryptographically tied to a Google thought signature (see
                    # ContextPreparer.format_history) and rewriting it would
                    # break replay continuity.
                    turn_msg.content = normalize_latex_to_unicode(turn_msg.content)
                recorded_on_tool_rows |= _tool_row_attachment_ids(turn_msg)
                saved_turn_msg_record = await self._save_history_message(
                    db_context,
                    message=turn_msg,
                    interface_type=interface_type,
                    conversation_id=conversation_id,
                    turn_id=turn_id,
                    thread_root_id=thread_root_id_for_turn,
                    subconversation_id=subconversation_id,
                    user_id=user_id,
                    # Each assistant message carries the call that produced it.
                    # Falling back to the turn's last call would attribute one
                    # call's tokens to every iteration of a tool loop.
                    reasoning_info=(
                        turn_msg.reasoning_info
                        if isinstance(turn_msg, AssistantMessage)
                        else None
                    ),
                    # The turn's closing assistant message arrives on the same
                    # event as its response attachment ids.
                    attachments=(
                        _response_attachment_references(
                            event.metadata.get("attachment_ids"),
                            recorded_on_tool_rows=recorded_on_tool_rows,
                        )
                        if _is_turn_closing_assistant_message(turn_msg)
                        and event.metadata
                        else None
                    ),
                    is_internal=(
                        isinstance(turn_msg, AssistantMessage)
                        and turn_msg.ended_quietly
                    ),
                )

                if on_stream_event is not None:
                    await on_stream_event(event)

                if isinstance(turn_msg, AssistantMessage) and turn_msg.ended_quietly:
                    ended_quietly = True
                    final_text_reply = ""
                    final_assistant_message_internal_id = saved_turn_msg_record
                elif isinstance(turn_msg, AssistantMessage) and turn_msg.content:
                    final_text_reply = turn_msg.content
                    if saved_turn_msg_record is not None:
                        final_assistant_message_internal_id = saved_turn_msg_record

            await self._echo_if_thread_finished(
                db_context,
                conversation_id=conversation_id,
                subconversation_id=subconversation_id,
                turn_id=turn_id,
                user_id=user_id,
            )
            if ended_quietly:
                return ChatInteractionResult.quiet(
                    assistant_message_internal_id=final_assistant_message_internal_id,
                    reasoning_info=final_reasoning_info,
                )
            return ChatInteractionResult.success(
                text_reply=final_text_reply,
                assistant_message_internal_id=final_assistant_message_internal_id,
                reasoning_info=final_reasoning_info,
                attachment_ids=response_attachment_ids,
            )

        try:
            return await interaction_success()
        except TaintedSinkRefusedError as refusal:
            # A policy decision, not a fault: render the reason and skip the
            # error-history row and traceback the generic handler would write.
            logger.warning(
                "Runtime taint policy refused a turn on profile '%s': %s",
                self.service_config.id,
                refusal,
            )
            return ChatInteractionResult.error(
                text_reply=str(refusal),
                error_traceback=f"Runtime taint policy refused the turn: {refusal}",
            )
        except Exception as exc:
            logger.exception(
                f"Error in handle_chat_interaction for conversation {conversation_id}, turn {turn_id}"
            )
            processing_error_traceback = traceback.format_exc()

            error_message = _user_friendly_error_message(exc)
            error_message_internal_id = await self._persist_error_history_message(
                db_context,
                error_message=error_message,
                error_traceback=processing_error_traceback,
                interface_type=interface_type,
                conversation_id=conversation_id,
                turn_id=turn_id,
                thread_root_id=thread_root_id_for_turn,
                subconversation_id=subconversation_id,
                user_id=user_id,
                model_selection=resolved_selection,
            )

            return ChatInteractionResult.error(
                text_reply=error_message,
                error_traceback=processing_error_traceback,
                assistant_message_internal_id=error_message_internal_id,
            )

    async def handle_chat_interaction_stream(
        self,
        db_context: Database,
        interface_type: str,
        conversation_id: str,
        trigger_content_parts: list[ContentPartDict],
        trigger_interface_message_id: str | None,
        user_name: str,
        user_id: str | None = None,
        replied_to_interface_id: str | None = None,
        chat_interface: ChatInterface | None = None,
        chat_interfaces: dict[str, ChatInterface] | None = None,
        confirmation_ui_managers: dict[str, ConfirmationUIManager] | None = None,
        request_confirmation_callback: RequestConfirmationCallback | None = None,
        trigger_attachments: list[MessageAttachmentMetadata] | None = None,
        subconversation_id: str | None = None,
        mid_turn_input_provider: MidTurnInputProvider | None = None,
        turn_id: str | None = None,
        reuse_existing_user_row: bool = False,
        initial_taint_sources: Sequence[TaintSource] | None = None,
        taint_tracker: TurnTaintTracker | None = None,
        tool_call_review_trigger: TriggerReviewInput | None = None,
        model_selection: ResolvedModelSelection | None = None,
        resume: bool = False,
    ) -> AsyncIterator[LLMStreamEvent]:
        """
        Streaming version of handle_chat_interaction.

        Yields LLMStreamEvent objects as the interaction progresses, providing
        real-time updates on text generation, tool calls, and tool results.

        Args:
            Same as handle_chat_interaction, plus ``resume`` to continue an
            interrupted turn from the rows it already persisted (see
            ``_prepare_turn_messages_for_llm``).

        Yields:
            LLMStreamEvent objects representing different stages of processing
        """
        if turn_id is None:
            turn_id = str(uuid.uuid4())

        # Before the span, and before any model-dependent preparation: the
        # binding has to exist before the turn's messages do.
        resolved_selection, run_llm_client = await self._bind_run(
            db_context,
            model_selection,
            interface_type=interface_type,
            conversation_id=conversation_id,
            subconversation_id=subconversation_id,
            trigger_content_parts=trigger_content_parts,
            trigger_attachments=trigger_attachments,
            acting_user_id=user_id,
            # The streaming path serves surfaces a person types at, and has no
            # system-role or internal-trigger variant to distinguish: every
            # turn that reaches it is somebody's own request.
            trigger_is_internal=False,
            trigger_role="user",
            exclude_turn_id=turn_id if reuse_existing_user_row or resume else None,
        )

        span = tracer.start_span(
            "conversation.process",
            attributes={
                "conversation.interface": interface_type,
                "conversation.id": conversation_id,
                "conversation.user": user_name,
            },
        )
        if subconversation_id:
            span.set_attribute("conversation.subconversation_id", subconversation_id)
        logger.info(
            f"Starting streaming chat interaction. Turn ID: {turn_id}, "
            f"Interface: {interface_type}, Conversation: {conversation_id}, "
            f"User: {user_name}, Content parts: {len(trigger_content_parts)}"
        )

        for i, part in enumerate(trigger_content_parts):
            logger.info(
                f"Processing content part {i}: type={part.get('type')}, size={len(str(part))}"
            )

        thread_root_id_for_turn: int | None = None

        async def interaction_events() -> AsyncGenerator[LLMStreamEvent]:
            nonlocal thread_root_id_for_turn
            # --- 1-2. Persist user trigger + build LLM-ready messages ---
            (
                thread_root_id_for_turn,
                typed_messages_for_llm,
                context_taint_sources,
                compact_for_context_length,
                trailing_instruction,
            ) = await self._prepare_turn_messages_for_llm(
                db_context,
                interface_type=interface_type,
                conversation_id=conversation_id,
                trigger_content_parts=trigger_content_parts,
                trigger_interface_message_id=trigger_interface_message_id,
                user_name=user_name,
                turn_id=turn_id,
                user_id=user_id,
                replied_to_interface_id=replied_to_interface_id,
                trigger_attachments=trigger_attachments,
                subconversation_id=subconversation_id,
                reuse_existing_user_row=reuse_existing_user_row,
                llm_client=run_llm_client,
                resume=resume,
            )

            # --- 3. Stream LLM Processing ---
            completed_iterations = (
                await self._completed_tool_rounds(db_context, turn_id) if resume else 0
            )
            # Ids already recorded on a tool row of this turn, so the
            # closing assistant row doesn't repeat them.
            recorded_on_tool_rows: set[str] = set()
            async for event, stream_msg in self.process_message_stream(
                context_length_compactor=compact_for_context_length,
                trailing_instruction=trailing_instruction,
                db_context=db_context,
                messages=typed_messages_for_llm,
                interface_type=interface_type,
                conversation_id=conversation_id,
                user_name=user_name,
                user_id=user_id,
                turn_id=turn_id,
                chat_interface=chat_interface,
                llm_client=run_llm_client,
                model_selection=resolved_selection,
                chat_interfaces=chat_interfaces,
                confirmation_ui_managers=confirmation_ui_managers,
                request_confirmation_callback=request_confirmation_callback,
                subconversation_id=subconversation_id,
                mid_turn_input_provider=mid_turn_input_provider,
                initial_taint_sources=(
                    *context_taint_sources,
                    *(initial_taint_sources or ()),
                ),
                taint_tracker=taint_tracker,
                tool_call_review_trigger=tool_call_review_trigger,
                completed_iterations=completed_iterations,
            ):
                # A ``user_input`` echo is the client's proof that its
                # steering message was delivered: seeing one is what
                # stops it tracking the message for recovery. Publishing
                # it before the row is written would let a failed write
                # clear the client's only copy -- the message would exist
                # nowhere, having been neither persisted nor acted on. So
                # this one event is published after its save; everything
                # else streams first, since the reply should not wait on
                # a database round trip.
                publish_after_save = event.type == "user_input"
                if not publish_after_save:
                    yield event

                # Save messages as they're generated
                if stream_msg is not None:
                    if (
                        isinstance(stream_msg, AssistantMessage)
                        and stream_msg.content
                        and not stream_msg.tool_calls
                    ):
                        # Skip messages that carry tool calls: see
                        # the matching branch in
                        # handle_chat_interaction for the
                        # thought-signature rationale.
                        stream_msg.content = normalize_latex_to_unicode(
                            stream_msg.content
                        )
                    recorded_on_tool_rows |= _tool_row_attachment_ids(stream_msg)
                    # Every assistant message in the turn carries its
                    # own call's usage and timing, not just the one that
                    # closes it -- the intermediate iterations of a tool
                    # loop are calls too, and used to save nothing.
                    reasoning_info_for_stream = (
                        stream_msg.reasoning_info
                        if isinstance(stream_msg, AssistantMessage)
                        else None
                    )
                    # The turn's closing assistant message arrives on the
                    # same event as its response attachment ids, so this
                    # is where they get recorded.
                    response_attachments = (
                        _response_attachment_references(
                            event.metadata.get("attachment_ids"),
                            recorded_on_tool_rows=recorded_on_tool_rows,
                        )
                        if _is_turn_closing_assistant_message(stream_msg)
                        and event.metadata
                        else None
                    )
                    await self._save_history_message(
                        db_context,
                        message=stream_msg,
                        interface_type=interface_type,
                        conversation_id=conversation_id,
                        turn_id=turn_id,
                        thread_root_id=thread_root_id_for_turn,
                        subconversation_id=subconversation_id,
                        user_id=user_id,
                        reasoning_info=reasoning_info_for_stream,
                        attachments=response_attachments,
                    )

                if publish_after_save:
                    yield event

            await self._echo_if_thread_finished(
                db_context,
                conversation_id=conversation_id,
                subconversation_id=subconversation_id,
                turn_id=turn_id,
                user_id=user_id,
            )

        events = interaction_events()

        async def traced_events() -> AsyncGenerator[LLMStreamEvent]:
            while True:
                try:
                    with trace.use_span(span, end_on_exit=False):
                        stream_event = await anext(events)
                except StopAsyncIteration:
                    return
                yield stream_event

        traced_iterator = traced_events()
        try:
            async for stream_event in traced_iterator:
                yield stream_event
        except TaintedSinkRefusedError as refusal:
            with trace.use_span(span, end_on_exit=False):
                logger.warning(
                    "Runtime taint policy refused a turn on profile '%s': %s",
                    self.service_config.id,
                    refusal,
                )
                refusal_event = LLMStreamEvent(
                    type="error",
                    error=str(refusal),
                    metadata={"error_id": str(uuid.uuid4())},
                )
            yield refusal_event
        except Exception as e:
            with trace.use_span(span, end_on_exit=False):
                span.set_status(StatusCode.ERROR, str(e))
                span.record_exception(e)
                logger.exception(f"Error in streaming chat interaction: {e}")
                processing_error_traceback = traceback.format_exc()
                error_message = _user_friendly_error_message(e)
                await self._persist_error_history_message(
                    db_context,
                    error_message=error_message,
                    error_traceback=processing_error_traceback,
                    interface_type=interface_type,
                    conversation_id=conversation_id,
                    turn_id=turn_id,
                    thread_root_id=thread_root_id_for_turn,
                    subconversation_id=subconversation_id,
                    user_id=user_id,
                    model_selection=resolved_selection,
                )
                error_event = LLMStreamEvent(
                    type="error",
                    error=error_message,
                    metadata={"error_id": str(uuid.uuid4())},
                )
            yield error_event
        finally:
            try:
                await traced_iterator.aclose()
            finally:
                try:
                    await events.aclose()
                finally:
                    span.end()
