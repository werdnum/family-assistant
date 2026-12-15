from __future__ import annotations

import logging
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Literal, Protocol

from family_assistant.delegation_security import DelegationSecurityLevel
from family_assistant.llm.model_selection import ModelTierEligibility
from family_assistant.tools.types import (
    RequestConfirmationCallback as ToolRequestConfirmationCallback,
)

if TYPE_CHECKING:
    from zoneinfo import ZoneInfo

    from family_assistant.config_models import ToolsConfig
    from family_assistant.llm import LLMStreamEvent
    from family_assistant.llm.messages import (
        LLMMessage,
        MessageReasoningInfo,
        ToolMessage,
    )
    from family_assistant.security.taint import SinkClass
    from family_assistant.skills.registry import NoteRegistry
    from family_assistant.tools.types import CalendarConfig

logger = logging.getLogger(__name__)

# Backwards-compatible export for processing-layer imports.
RequestConfirmationCallback = ToolRequestConfirmationCallback


@dataclass(frozen=True)
class MidTurnUserInput:
    """User guidance received while an assistant turn is already running."""

    content: str
    interface_message_id: str | None = None
    user_name: str | None = None


class MidTurnInputProvider(Protocol):
    """Supplies user messages that should steer the next LLM iteration."""

    async def drain_pending_mid_turn_inputs(self) -> list[MidTurnUserInput]:
        """Return and consume pending mid-turn user inputs."""
        ...

    def should_interrupt(self) -> bool:
        """Return whether the active turn should halt before more work starts."""
        ...

    @property
    def suspend_requested(self) -> bool:
        """Whether the halt is a graceful shutdown, to be resumed elsewhere."""
        ...


class ChatInteractionStatus(Enum):
    """Outcome status for ProcessingService.handle_chat_interaction."""

    SUCCESS = "success"
    ERROR = "error"


class ContextPreparerConfig(Protocol):
    """Config surface required by ContextPreparer."""

    id: str
    description: str
    timezone: ZoneInfo
    history_compact_at_tokens: int
    history_compact_to_tokens: int | None
    history_min_turns: int
    history_max_age_hours: float
    web_history_compact_at_tokens: int | None
    web_history_compact_to_tokens: int | None
    web_history_min_turns: int | None
    web_history_max_age_hours: float | None
    history_idle_gap_minutes: float | None
    web_history_idle_gap_minutes: float | None


class ToolExecutorConfig(Protocol):
    """Config surface required by ToolExecutor."""

    timezone: ZoneInfo
    id: str
    tools_config: ToolsConfig
    visibility_grants: set[str] | None
    required_note_read_labels: list[str] | None
    default_note_visibility_labels: list[str] | None
    required_note_visibility_labels: list[str] | None
    allowed_note_visibility_labels: list[str] | None
    allow_wake_llm: bool
    memory_read: bool
    note_registry: NoteRegistry | None
    calendar_config: CalendarConfig | None


class ContextLengthCompactor(Protocol):
    """Compacts the history window of a request a provider rejected as too long.

    Returns the request to retry, or ``None`` when its history cannot get any
    smaller. Built per turn by ProcessingService, which knows where the window
    sits in the request and how to decide it again.
    """

    async def __call__(
        self, messages: list[LLMMessage], /
    ) -> list[LLMMessage] | None: ...


class LLMStreamingLoopConfig(Protocol):
    """Config surface required by LLMStreamingLoop."""

    id: str
    max_iterations: int
    tools_config: ToolsConfig


@dataclass
class ChatInteractionResult:
    """Result of a chat interaction from ProcessingService.handle_chat_interaction."""

    status: ChatInteractionStatus
    text_reply: str = ""
    assistant_message_internal_id: int | None = None
    reasoning_info: MessageReasoningInfo | None = None
    error_traceback: str | None = None
    attachment_ids: list[str] | None = None
    # The model ended the turn with end_turn_quietly: there is deliberately
    # nothing to deliver, which is different from a turn that produced no reply.
    ended_quietly: bool = False

    def __post_init__(self) -> None:
        """Enforce a consistent success/error contract."""
        if self.status == ChatInteractionStatus.SUCCESS:
            if self.error_traceback is not None:
                raise ValueError(
                    "ChatInteractionResult(status='success') cannot include error_traceback"
                )
            if self.ended_quietly and (self.text_reply or self.attachment_ids):
                raise ValueError(
                    "A quiet ChatInteractionResult cannot carry a reply to deliver"
                )
            return

        if self.ended_quietly:
            raise ValueError("ChatInteractionResult(status='error') cannot be quiet")

        if self.status != ChatInteractionStatus.ERROR:
            raise ValueError(f"Invalid status: {self.status!r}")

        if self.error_traceback is None:
            raise ValueError(
                "ChatInteractionResult(status='error') requires error_traceback"
            )
        if not self.text_reply:
            raise ValueError(
                "ChatInteractionResult(status='error') requires non-empty user-facing text_reply"
            )
        if self.reasoning_info is not None:
            raise ValueError(
                "ChatInteractionResult(status='error') cannot include reasoning_info"
            )
        if self.attachment_ids is not None:
            raise ValueError(
                "ChatInteractionResult(status='error') cannot include attachment_ids"
            )

    @classmethod
    def success(
        cls,
        *,
        text_reply: str = "",
        assistant_message_internal_id: int | None = None,
        reasoning_info: MessageReasoningInfo | None = None,
        attachment_ids: list[str] | None = None,
    ) -> ChatInteractionResult:
        """Create a successful chat interaction result."""
        return cls(
            status=ChatInteractionStatus.SUCCESS,
            text_reply=text_reply,
            assistant_message_internal_id=assistant_message_internal_id,
            reasoning_info=reasoning_info,
            error_traceback=None,
            attachment_ids=attachment_ids,
        )

    @classmethod
    def quiet(
        cls,
        *,
        assistant_message_internal_id: int | None,
        reasoning_info: MessageReasoningInfo | None = None,
    ) -> ChatInteractionResult:
        """A successful turn the model ended without messaging the user."""
        return cls(
            status=ChatInteractionStatus.SUCCESS,
            assistant_message_internal_id=assistant_message_internal_id,
            reasoning_info=reasoning_info,
            ended_quietly=True,
        )

    @classmethod
    def error(
        cls,
        *,
        text_reply: str,
        error_traceback: str,
        assistant_message_internal_id: int | None = None,
    ) -> ChatInteractionResult:
        """Create an error chat interaction result."""
        return cls(
            status=ChatInteractionStatus.ERROR,
            text_reply=text_reply,
            assistant_message_internal_id=assistant_message_internal_id,
            reasoning_info=None,
            error_traceback=error_traceback,
            attachment_ids=None,
        )

    @property
    def has_error(self) -> bool:
        """Check if this result represents an error."""
        return self.status == ChatInteractionStatus.ERROR


@dataclass
class ToolExecutionResult:
    """Result of executing a single tool call."""

    stream_event: LLMStreamEvent
    llm_message: ToolMessage
    auto_attachment_ids: list[str] | None = None  # list of attachment IDs
    explicit_attachment_ids: list[str] | None = None
    # Oversized results auto-converted to attachments. Recorded for the model
    # (which is told the IDs in the tool result) but never queued for display:
    # from the user's perspective these are working data, not a deliverable.
    large_result_attachment_ids: list[str] | None = None
    # Structured payload emitted when ask_user_question persists a pending question.
    asked_user_question: dict[str, object] | None = None
    asked_user_question_plain_text: str | None = None
    # One-tap follow-up chips queued by suggest_responses for the turn's reply.
    suggested_responses: list[str] | None = None

    def apply_attachment_updates(self, pending_attachment_ids: list[str]) -> None:
        """Apply attachment queue updates from this tool result to pending IDs."""
        auto_attachment_ids = self.auto_attachment_ids or []
        for attachment_id in auto_attachment_ids:
            if attachment_id not in pending_attachment_ids:
                pending_attachment_ids.append(attachment_id)
                logger.info("Auto-queued tool attachment %s for display", attachment_id)

        explicit_attachment_ids = self.explicit_attachment_ids or []
        if not explicit_attachment_ids:
            return

        old_count = len(pending_attachment_ids)
        pending_attachment_ids.clear()
        pending_attachment_ids.extend(explicit_attachment_ids)
        logger.info(
            "LLM explicitly controlled attachments: replaced %d queued with %d selected attachments",
            old_count,
            len(explicit_attachment_ids),
        )


@dataclass
class ProcessingServiceConfig:
    """Configuration specific to a ProcessingService instance."""

    prompts: dict[str, str]
    timezone: ZoneInfo
    history_compact_at_tokens: int
    history_max_age_hours: float  # Can be fractional (e.g., 0.5 hours)
    tools_config: ToolsConfig
    delegation_security_level: DelegationSecurityLevel
    id: str  # Unique identifier for this service profile
    allowed_delegation_sources: list[str] | None = None
    description: str = ""  # Human-readable description of this profile
    # Whether the profile pickers offer this profile. See ServiceProfile.
    user_selectable: bool = False
    model_parameters: dict[str, dict[str, object]] | None = (
        None  # regex pattern -> provider params mapping
    )
    fallback_model_id: str | None = None  # Added for LLM fallback
    fallback_model_parameters: dict[str, dict[str, object]] | None = (
        None  # regex pattern -> provider params mapping
    )
    # Web-specific history settings
    history_min_turns: int = 2
    # If None, half of history_compact_at_tokens.
    history_compact_to_tokens: int | None = None
    # If None, the plain settings apply.
    web_history_compact_at_tokens: int | None = None
    web_history_compact_to_tokens: int | None = None
    web_history_min_turns: int | None = None  # If None, uses history_min_turns
    web_history_max_age_hours: float | None = None  # Can be fractional
    history_idle_gap_minutes: float | None = None
    web_history_idle_gap_minutes: float | None = None
    max_iterations: int = 5
    # Visibility grants for note access control
    visibility_grants: set[str] | None = None
    required_note_read_labels: list[str] | None = None
    default_note_visibility_labels: list[str] | None = None
    required_note_visibility_labels: list[str] | None = None
    allowed_note_visibility_labels: list[str] | None = None
    allow_wake_llm: bool = True
    # Whether this profile sees household memory notes. Fail-closed by default:
    # see ProcessingConfig.memory_read.
    memory_read: bool = False
    memory_contribute: bool = False
    memory_contributing_interfaces: frozenset[str] = frozenset()
    note_registry: NoteRegistry | None = None
    # The profile's effective calendars: its own when it names some, else the
    # application-wide ones. Carried onto every tool context built for it.
    calendar_config: CalendarConfig | None = None
    greeting_wav_path: str | None = None
    # Whether the context providers' output reaches this profile at all. See
    # ProcessingConfig.include_aggregated_context.
    include_aggregated_context: bool = False
    # Whether household data reaches this profile at all, judged from the switch
    # above and the profile's provider exclusions together. See
    # ProcessingConfig.receives_household_context.
    receives_household_context: bool = False
    # Submit-then-poll tuning for a pollable local profile (e.g. Deep
    # Research) delegated to via delegate_to_service. None means "use the
    # worker's module defaults" (mirrors RemoteServiceConfig's fields of the
    # same name, but optional here since most local profiles aren't pollable).
    poll_interval_seconds: float | None = None
    max_async_seconds: float | None = None
    # The runtime-taint sink class a whole turn on this profile counts as. Set
    # on a profile whose turn is itself a privileged operation (a sandbox that
    # runs code), so reaching the profile at all is gated by the taint matrix.
    taint_sink_class: SinkClass | None = None
    # Which model tiers this profile may be run on, and by whom. The default is
    # a profile pinned to an inline model, which admits no selection at all.
    tier_eligibility: ModelTierEligibility = field(default_factory=ModelTierEligibility)
    # Whether a run that named no tier takes the profile's default (`explicit`)
    # or is routed by the Auto classifier (`auto`).
    model_selection: Literal["explicit", "auto"] = "explicit"
    # Where this profile's routing threshold sits, in the classifier's own
    # words. Only read when model_selection is `auto`.
    auto_routing_guidance: str | None = None

    def __post_init__(self) -> None:
        """Validate runtime invariants for processing config."""
        if not isinstance(self.delegation_security_level, DelegationSecurityLevel):
            raise TypeError(
                "delegation_security_level must be DelegationSecurityLevel "
                f"(got {type(self.delegation_security_level).__name__})"
            )


@dataclass
class RemoteServiceConfig:
    """Minimal config for a remote A2A profile.

    Mirrors the surface area of ProcessingServiceConfig that
    delegate_to_service and the registry depend on.
    """

    id: str
    description: str
    delegation_security_level: DelegationSecurityLevel
    allowed_delegation_sources: list[str] | None = None
    confirmation_timeout_seconds: float = 3600.0
    # Submit-then-poll tuning for async delegation to this remote (the worker
    # falls back to its module defaults when these are absent).
    poll_interval_seconds: float = 10.0
    max_async_seconds: float = 3600.0
    # Per-HTTP-call timeout, also the grace after which a first submit has
    # definitely returned (used by the reaper to recover a stuck NULL-id run
    # without racing an in-flight submit).
    timeout_seconds: float = 300.0
    # A remote agent chooses its own model, so it is pinned by construction and
    # admits no tier selection. Present so the delegation gate can ask any
    # target the same question.
    tier_eligibility: ModelTierEligibility = field(default_factory=ModelTierEligibility)
