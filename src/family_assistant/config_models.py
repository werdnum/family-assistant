"""Pydantic models for application configuration.

This module provides type-safe configuration models that replace untyped dict access.
Using Pydantic models ensures:
1. Typos in configuration property names are caught at load time
2. Type validation for all configuration values
3. Better IDE support with autocomplete
4. Clear documentation of the configuration schema

Configuration priority (lowest to highest):
1. Code defaults (defined in model Field defaults)
2. config.yaml file
3. Environment variables

Fields that hold credentials
----------------------------
Type a credential-bearing field ``SecretStr``. Pydantic then masks it in
``model_dump``, so it cannot reach a diagnostic dump
(``get_resolved_config``, ``get_profile_config``, ``GET /api/debug/profiles``),
and the guarantee is enforced by the type rather than by anything guessing from
the field's name.

Startup logging in ``config_loader`` routes whole-config logs through
:func:`family_assistant.config_inspection.redact_sensitive_config` using
``model_dump(mode="json")`` on successful validation (omitting whole-config
logging on validation failure to prevent leaking pre-validation raw secrets).
Read the value with ``.get_secret_value()`` at the point of use; the type
checker will point out every place that needs it.

Two things this cannot express, handled in
:mod:`family_assistant.config_inspection` instead:

* A credential *inside* a larger value -- the password in ``database_url``, a
  ``token=`` parameter in an endpoint. The field as a whole is not secret and
  masking it would throw away the host and database an operator needs.
* Config whose shape is not declared -- ``mcp_config.mcpServers`` uses
  ``extra="allow"`` and its ``env`` blocks are keyed by operator-chosen
  variable names, so there is no field to annotate.

Add a case to ``tests/unit/test_config_inspection.py`` when you add a
credential field.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import zoneinfo
from contextvars import ContextVar
from email.utils import parseaddr
from fnmatch import fnmatchcase
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Literal
from urllib.parse import urlsplit

from pydantic import (
    AnyHttpUrl,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    TypeAdapter,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

if TYPE_CHECKING:
    from collections.abc import Generator

    from pydantic_settings import PydanticBaseSettingsSource

from .config_sources import DeepMergedYamlSource
from .delegation_security import DelegationSecurityLevel
from .memory.limits import MemoryLimits
from .memory.review_settings import MemoryReviewSettings
from .plugins.config import PluginsConfig
from .security.taint import SinkClass, TaintPolicyConfig
from .telegram.commands import BUILT_IN_SLASH_COMMANDS, normalize_slash_command
from .tools.mcp_attachments import (
    MCPAttachmentMode,
    file_path_mode_is_supported,
)
from .tools.mcp_auth import (
    MCPUserAuthConfig,  # noqa: TC001 - Pydantic evaluates this model at runtime
)
from .tools.policy import (
    ToolPolicyConfig,
    ToolPolicyDecision,
)

logger = logging.getLogger(__name__)


class RetryModelConfig(BaseModel):
    """Configuration for a single model in retry/fallback chain."""

    model_config = ConfigDict(extra="forbid")

    provider: str | None = None
    model: str | None = None
    # Request parameters for this entry only, overlaid on the top-level
    # `llm_parameters` map. That map is keyed by model substring, so the same
    # model at two reasoning efforts cannot be expressed there at all -- the
    # first matching pattern wins for every use of the model. An overlay here
    # is re-inserted under the entry's exact model id after the global patterns,
    # so it applies last and only to this entry.
    # ast-grep-ignore: no-dict-any - LLM params are provider-specific and genuinely arbitrary
    llm_parameters: dict[str, Any] | None = None
    # Send this entry's background calls -- the ones nobody is waiting on --
    # at the provider's discounted Flex price class, degrading to Standard on
    # the same model when Flex has no capacity. Interactive calls are never
    # affected. Google and OpenAI-compatible providers only; see
    # docs/design/flex-inference.md.
    flex: bool = False


class RetryConfig(BaseModel):
    """Configuration for LLM retry/fallback behavior."""

    model_config = ConfigDict(extra="forbid")

    primary: RetryModelConfig = Field(default_factory=RetryModelConfig)
    fallback: RetryModelConfig | None = None


_TIER_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")
_TIER_SLASH_COMMAND_PATTERN = re.compile(r"^/[a-z0-9_]{1,31}$")


def _reject_built_in_slash_command(claimant: str, command: str) -> None:
    """Refuse a configured command the bot already answers itself.

    ``command`` must already be normalised. The built-in handlers are registered
    before any configured command and Telegram dispatches to the first match, so
    a configuration claiming one of those names loses every time: the built-in
    action runs and the thing that was configured never does. Failing at startup
    says so, rather than advertising a command in the menu that does something
    else entirely.
    """
    if command not in BUILT_IN_SLASH_COMMANDS:
        return
    msg = (
        f"{claimant} uses slash command {command!r}, which the bot answers with "
        "a built-in command. Built-in handlers are registered first and win, so "
        "the configured command would never run."
    )
    raise ValueError(msg)


class ModelTierConfig(BaseModel):
    """A named model recipe: which models to run, and how.

    A tier says how inference runs; a profile says how the agent operates.
    Profiles reference a tier by name through
    ``processing_config.model_tier`` instead of naming providers and models
    inline, so replacing a model is a tier-map edit rather than a change to
    every profile that used it.
    """

    model_config = ConfigDict(extra="forbid")

    # Primary first, optional availability fallback second. Two entries is the
    # ceiling because that is what RetryingLLMClient serves: a chain answers
    # "what if the selected model is unavailable", not "try progressively
    # weaker models".
    chain: list[RetryModelConfig]
    # User-facing name for the tier (e.g. "Max" for `frontier`). Config
    # vocabulary and UI vocabulary are deliberately allowed to differ.
    label: str | None = None
    # One line describing when this tier is worth its cost.
    description: str | None = None
    # Per-message chat command that runs one request on this tier, on whatever
    # profile the conversation is already using. A tier command and a profile
    # command are separate commands rather than a combinatorial set, so a
    # message carries one or the other.
    slash_command: str | None = None
    # Where a turn on this tier runs. Unset is the ordinary loop, calling the
    # chain's models through their API clients. "claude_code" runs the turn in
    # a Claude Code session on the primary's model, billed to the Claude
    # subscription, wherever the deployment provides a subscription token; the
    # chain still serves the turn without a token, and when a session fails
    # before it produces anything.
    runtime: Literal["claude_code"] | None = None

    @field_validator("slash_command")
    @classmethod
    def validate_slash_command(cls, v: str | None) -> str | None:
        if v is not None and not _TIER_SLASH_COMMAND_PATTERN.match(v):
            msg = (
                f"Invalid model tier slash_command {v!r}. It must start with '/' "
                "and continue with 1-31 lowercase letters, digits or underscores."
            )
            raise ValueError(msg)
        return v

    @field_validator("chain")
    @classmethod
    def validate_chain(cls, v: list[RetryModelConfig]) -> list[RetryModelConfig]:
        if not 1 <= len(v) <= 2:
            msg = (
                f"A model tier chain must have 1 or 2 entries (a primary and an "
                f"optional fallback), got {len(v)}."
            )
            raise ValueError(msg)
        if any(not entry.model for entry in v):
            msg = "Every model tier chain entry must set 'model'."
            raise ValueError(msg)
        return v

    @model_validator(mode="after")
    def validate_runtime(self) -> ModelTierConfig:
        if self.runtime != "claude_code":
            return self
        primary = self.chain[0]
        problem: str | None = None
        if primary.provider != "anthropic":
            problem = (
                f"its primary is on provider '{primary.provider}', and Claude "
                "Code runs only Anthropic models"
            )
        elif primary.flex:
            problem = "its primary sets flex, a price class Claude Code does not accept"
        if problem is not None:
            msg = (
                f"A model tier with runtime 'claude_code' runs its primary in a "
                f"Claude Code session, but {problem}."
            )
            raise ValueError(msg)
        return self


DecisionProvider = Literal["typesafe", "google"]

DecisionTask = Literal[
    "model_routing",
    "history_relevance",
    "calendar_duplicates",
    "calendar_search",
    "document_search",
    "continue_selection",
    "attachment_selection",
    "camera_frames",
    "scripting",
]

ALL_DECISION_TASKS: tuple[DecisionTask, ...] = (
    "model_routing",
    "history_relevance",
    "calendar_duplicates",
    "calendar_search",
    "document_search",
    "continue_selection",
    "attachment_selection",
    "camera_frames",
    "scripting",
)

DEFAULT_DECISION_MODELS: dict[DecisionProvider, str] = {
    "typesafe": "jev-1.13.0",
    "google": "gemini-decision-2",
}


class DecisionModelTargetConfig(BaseModel):
    """Provider/model endpoint fields shared by the default and per-task overrides."""

    model_config = ConfigDict(extra="forbid")

    provider: DecisionProvider | None = None
    """``typesafe`` (TypeSafe Jev) or ``google`` (Gemini Decisions API)."""
    model: str | None = None
    """Model id for ``provider``. Defaults to ``jev-1.13.0`` for ``typesafe``
    and ``gemini-decision-2`` for ``google``."""
    api_key: SecretStr | None = None
    """Optional API key override; defaults to ``TYPESAFE_API_KEY`` or
    ``GEMINI_API_KEY`` matching ``provider``."""
    base_url: str | None = None
    """Optional custom API base URL."""


class DecisionTaskConfig(DecisionModelTargetConfig):
    """Per-task decision model settings for tasks without a shadow/active mode here."""

    enabled: bool = True
    """Set false to keep this task off the decision model even when a default
    decision model is configured."""
    timeout_seconds: float | None = Field(default=None, gt=0)
    """Per-task request timeout; inherits ``decision_model.timeout_seconds`` when unset."""


class DecisionFilterConfig(DecisionModelTargetConfig):
    """A decision model as a relevance filter over one surface's candidates.

    Each candidate gets its own yes/no question; those answering yes with
    probability at or above ``threshold`` survive, highest first. ``shadow``
    asks and records what the filter would have kept while the surface keeps
    its own scoring; ``active`` uses the answers; ``off`` never asks. A
    timeout or failure always falls back to the surface's own scoring.
    """

    mode: Literal["off", "shadow", "active"] = "shadow"
    threshold: float = Field(default=0.5, ge=0, le=1)
    timeout_seconds: float = Field(default=1.0, gt=0)


class CameraFrameJudgeConfig(DecisionModelTargetConfig):
    """A decision model judging whether each camera frame satisfies a condition.

    ``active`` sends frames to the configured decision model; ``off`` keeps
    frames off the decision model and asks the turn's chat model instead. See
    docs/design/camera-analyst-jev.md.
    """

    mode: Literal["off", "active"] = "active"
    threshold: float = Field(default=0.5, ge=0, le=1)
    """The probability at which a frame counts as satisfying the condition."""
    timeout_seconds: float = Field(default=10.0, gt=0)
    """Per frame. A frame not judged by then is reported as unanalysed."""


class ResolvedDecisionTarget(BaseModel):
    """Concrete provider, model, key and endpoint resolved for one decision task."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: DecisionProvider
    model: str
    api_key: SecretStr
    base_url: str | None = None


class DecisionModelConfig(DecisionModelTargetConfig):
    """Operator-configured decision model(s) (TypeSafe Jev or Gemini Decisions).

    A single default ``provider`` / ``model`` serves every task unless a task
    section overrides ``provider`` or ``model`` (for example using Gemini
    Decisions for ``camera_frames`` while keeping TypeSafe Jev for routing).

    Setting ``TYPESAFE_API_KEY`` with ``provider`` unset defaults to
    ``provider: "typesafe"`` so deployments with a TypeSafe key continue
    working without extra YAML. ``GEMINI_API_KEY`` does not auto-enable a
    decision model: opt in explicitly with ``provider: "google"`` (globally or
    per task), which then reuses ``GEMINI_API_KEY`` unless ``api_key`` overrides
    it.
    """

    timeout_seconds: float = Field(default=1.0, gt=0)
    """Default request timeout for tasks that do not set their own."""
    model_routing: DecisionTaskConfig = Field(default_factory=DecisionTaskConfig)
    """Auto tier classification when ``model_routing.mode`` is not ``off``."""
    history_relevance: DecisionFilterConfig = Field(
        default_factory=lambda: DecisionFilterConfig(mode="active")
    )
    """Which earlier turns a new message continues at each compaction event."""
    calendar_duplicates: DecisionFilterConfig = Field(
        default_factory=lambda: DecisionFilterConfig(threshold=0.6)
    )
    """Which events near a new one are the same occurrence. The bar sits above
    an even chance because a match blocks the write until the model retries."""
    calendar_search: DecisionFilterConfig = Field(
        default_factory=lambda: DecisionFilterConfig(mode="active")
    )
    """Which events in the searched range match ``search_text``."""
    document_search: DecisionFilterConfig = Field(
        default_factory=lambda: DecisionFilterConfig(mode="active", timeout_seconds=2.5)
    )
    """Which of ``search_documents``' deeper candidate pool answer the query."""
    continue_selection: DecisionFilterConfig = Field(
        default_factory=lambda: DecisionFilterConfig(mode="active", timeout_seconds=2.0)
    )
    """Which Home turns "Continue in a thread" ticks to bring along."""
    attachment_selection: DecisionFilterConfig = Field(
        default_factory=lambda: DecisionFilterConfig(mode="active", timeout_seconds=2.0)
    )
    """Which queued attachments to include when a turn queues more than ``attachment_selection_threshold``."""
    camera_frames: CameraFrameJudgeConfig = Field(
        default_factory=CameraFrameJudgeConfig
    )
    """Which camera frames satisfy a camera search's condition."""
    scripting: DecisionTaskConfig = Field(
        default_factory=lambda: DecisionTaskConfig(timeout_seconds=10.0)
    )
    """``classify()`` and ``classify_yes_no()`` in Monty scripts."""

    def task_config(
        self, task: DecisionTask
    ) -> DecisionTaskConfig | DecisionFilterConfig | CameraFrameJudgeConfig:
        match task:
            case "model_routing":
                return self.model_routing
            case "history_relevance":
                return self.history_relevance
            case "calendar_duplicates":
                return self.calendar_duplicates
            case "calendar_search":
                return self.calendar_search
            case "document_search":
                return self.document_search
            case "continue_selection":
                return self.continue_selection
            case "attachment_selection":
                return self.attachment_selection
            case "camera_frames":
                return self.camera_frames
            case "scripting":
                return self.scripting

    def task_timeout_seconds(self, task: DecisionTask) -> float:
        task_cfg = self.task_config(task)
        if task_cfg.timeout_seconds is not None:
            return task_cfg.timeout_seconds
        return self.timeout_seconds


class ModelRoutingConfig(BaseModel):
    """The Auto classifier: whether it runs, and what runs it.

    Auto is a routing policy over tiers rather than a tier of its own. One
    classifier serves every profile that opts in with
    ``processing_config.model_selection: auto``; what differs per profile is
    the tier list it chooses from and the profile's ``auto_routing_guidance``,
    both of which travel with the request. A second classifier per profile
    would be a second model to evaluate for no decision it could make better.
    """

    model_config = ConfigDict(extra="forbid")

    mode: Literal["off", "shadow", "active"] = "off"
    """``shadow`` records what Auto would have chosen while the run executes on
    the profile's configured tier; ``active`` lets the decision pick the tier.
    ``off`` never calls the classifier at all."""
    classifier: RetryModelConfig = Field(default_factory=RetryModelConfig)
    timeout_seconds: float = Field(default=10.0, gt=0)
    history_messages: int = Field(default=6, ge=0)
    """How many recent messages of the conversation the classifier sees."""


class ExperimentConfig(BaseModel):
    """A live model experiment: the turns it covers are randomly assigned one
    of the arms, and the assignment is recorded on each reply.

    See docs/design/live-model-experiments.md.
    """

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    """Recorded on every enrolled reply. Start a new id rather than editing a
    running experiment's arms: assignment is re-derived from the id, so
    changing the arms reshuffles conversations already under way."""
    profiles: list[str] = Field(min_length=1)
    tiers: list[str] = Field(default_factory=list)
    """The tiers whose turns this experiment covers, whoever chose them: an
    experiment on ``frontier`` splits every Frontier turn between its arms,
    including turns a person picked Frontier for. Empty covers only the turns
    nobody chose a tier for."""
    arms: dict[str, int] = Field(min_length=2)
    """Model tier id -> relative weight."""
    enabled: bool = True

    @field_validator("arms")
    @classmethod
    def validate_weights_are_positive(cls, v: dict[str, int]) -> dict[str, int]:
        if any(weight <= 0 for weight in v.values()):
            msg = "Experiment arm weights must be positive integers."
            raise ValueError(msg)
        return v


class ConversationSummaryConfig(BaseModel):
    """Generated one-line summaries shown in the web and iOS conversation lists.

    A recurring sweep summarizes conversations once they have gone quiet, on a
    model of their own rather than a profile's: a list label must cost far
    less than the conversation it labels.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    model: RetryModelConfig = Field(default_factory=RetryModelConfig)
    sweep_interval_minutes: int = Field(default=2, ge=1)
    idle_seconds: int = Field(default=60, ge=0)
    """How long a conversation must be quiet before it is summarized, so a turn
    in progress is not summarized halfway."""
    lookback_days: int = Field(default=30, ge=1)
    """Only conversations active within this window are summarized; older ones
    keep showing their latest message."""
    batch_size: int = Field(default=10, ge=1)
    """Summaries generated per sweep, bounding the sweep's run time."""
    timeout_seconds: float = Field(default=60.0, gt=0, le=120)
    """Per attempt; a timed-out attempt is retried once. Generous because the
    sweep runs in the background and a timeout costs the summary. Capped so two
    attempts fit in one sweep's time budget."""


class ConversationThreadsConfig(BaseModel):
    """Threads: work that outlives a turn, spun off a user's Home conversation.

    See docs/design/one-thread-chat-ux.md.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False


class ToolCallReviewEscalationConfig(BaseModel):
    """Turn-local thresholds used by tool-call review escalation."""

    model_config = ConfigDict(extra="forbid")

    consecutive_denials: int = Field(default=3, ge=1)
    total_denials_per_turn: int = Field(default=20, ge=1)


class ToolCallReviewConfig(BaseModel):
    """Configuration for the non-agentic tool-call reviewer."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    provider: str | None = "anthropic"
    # See docs/design/tool-call-review-judge-tuning.md for the evaluation.
    model: str = "claude-haiku-5-5"
    retry_config: RetryConfig | None = None
    timeout_seconds: float = Field(default=30.0, gt=0)
    max_reviews_per_turn: int = Field(default=25, ge=1)
    escalation: ToolCallReviewEscalationConfig = Field(
        default_factory=ToolCallReviewEscalationConfig
    )
    browser_brief_review_enabled: bool = True
    guidance: str = ""


class AntigravityEgressCredentialConfig(BaseModel):
    """A credential the sandbox's egress proxy injects on matching requests.

    Names a *kind* of credential, never a value: the secret material is read
    from the process environment when a run is submitted, so a leaked config
    file discloses which domains get a credential rather than the credential.
    The sandbox never receives it either -- the proxy adds the header on the
    way out, so nothing the agent can print or write to a file contains it.
    """

    model_config = ConfigDict(extra="forbid")

    # `github_app`: mint a short-lived installation access token from the
    # GitHub App named by GITHUB_APP_ID / GITHUB_APP_INSTALLATION_ID and the
    # private key at GITHUB_APP_PRIVATE_KEY_PATH (or inline in
    # GITHUB_APP_PRIVATE_KEY). `bearer`: use the static token in `token_env`.
    type: Literal["github_app", "bearer"]
    header_name: str = "Authorization"
    # `bearer` renders "Bearer <token>"; `basic` renders
    # "Basic base64(x-access-token:<token>)", which is how GitHub authenticates
    # git-over-HTTPS as opposed to its REST API. Getting this wrong surfaces as
    # a 401 midway through an agent run rather than as a config error, so it is
    # chosen per rule rather than guessed from the domain.
    scheme: Literal["bearer", "basic"] = "bearer"
    # Required by (and only meaningful to) `type: "bearer"`.
    token_env: str | None = None

    @model_validator(mode="after")
    def validate_credential(self) -> AntigravityEgressCredentialConfig:
        if self.type == "bearer" and not self.token_env:
            msg = "Antigravity egress credential of type 'bearer' requires 'token_env'"
            raise ValueError(msg)
        if self.type != "bearer" and self.token_env:
            msg = (
                f"Antigravity egress credential of type '{self.type}' does not "
                "read 'token_env'"
            )
            raise ValueError(msg)
        return self


class AntigravityEgressRuleConfig(BaseModel):
    """One domain rule for the Antigravity sandbox's egress proxy."""

    model_config = ConfigDict(extra="forbid")

    # Supports wildcards ("*.githubusercontent.com"); "*" matches every domain,
    # which is how the API spells "restrict nothing, but still inject headers
    # on the rules that carry a credential".
    domain: str
    # Static headers injected alongside any credential. For non-secret values
    # only -- a secret belongs in `credential`, which reads the environment.
    headers: dict[str, str] = Field(default_factory=dict)
    credential: AntigravityEgressCredentialConfig | None = None

    @model_validator(mode="after")
    def validate_git_domain(self) -> AntigravityEgressRuleConfig:
        # A GitHub App's git credential is only ever for github.com. Enterprise
        # hosts are not supported, and a wildcard would hand the credential to
        # every host it covers.
        credential = self.credential
        if (
            credential is not None
            and credential.type == "github_app"
            and credential.scheme == "basic"
            and self.domain != "github.com"
        ):
            msg = (
                f"Antigravity egress rule {self.domain!r} carries a GitHub git "
                "credential, which is only supported on 'github.com'"
            )
            raise ValueError(msg)
        if credential is not None and any(
            name.lower() == credential.header_name.lower() for name in self.headers
        ):
            msg = (
                f"Antigravity egress rule {self.domain!r} sets "
                f"{credential.header_name!r} in both 'headers' and 'credential'; "
                "only one of them can reach the wire"
            )
            raise ValueError(msg)
        return self


class AntigravityEnvironmentConfig(BaseModel):
    """The sandbox environment one Antigravity run gets.

    Today this is the egress policy: whether the sandbox reaches the network at
    all, which domains it may reach, and which credentials the proxy attaches
    on the way out. Mounted files are not configured here -- they come from a
    delegation's attachments (see ``InteractionsAgentProcessingService``).
    """

    model_config = ConfigDict(extra="forbid")

    # `default` sends no network block, leaving the API's own policy (all
    # outbound traffic allowed, no injection). `disabled` cuts the sandbox off
    # entirely. `allowlist` sends `allowlist` and nothing else is reachable.
    network: Literal["default", "disabled", "allowlist"] = "default"
    allowlist: list[AntigravityEgressRuleConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_network(self) -> AntigravityEnvironmentConfig:
        if self.network == "allowlist" and not self.allowlist:
            msg = (
                "Antigravity environment sets network: 'allowlist' with an "
                "empty allowlist, which leaves the sandbox unable to reach "
                "anything. Use network: 'disabled' to mean that deliberately."
            )
            raise ValueError(msg)
        if self.network != "allowlist" and self.allowlist:
            msg = (
                f"Antigravity environment sets an allowlist but network is "
                f"'{self.network}', so the allowlist would be discarded. Set "
                "network: 'allowlist' to apply it."
            )
            raise ValueError(msg)
        return self


class AntigravityConfig(BaseModel):
    """Runtime configuration for a Google Antigravity managed-agent profile.

    Its presence is what makes a profile an Antigravity profile: ``agent``
    selects the managed agent, and the other fields cap what a single run may
    spend and describe the sandbox environment it runs in. The model the agent
    reasons with is not configured here -- it is the profile's ``model_tier``,
    whose single Google entry is sent as the agent's reasoning model, so a
    request can run the agent on another model the way it would any profile.
    """

    model_config = ConfigDict(extra="forbid")

    # The agent revision, e.g. "antigravity-preview-09-2026". Required rather
    # than defaulted so an upstream revision change is a config change here.
    agent: str
    # Ceiling on the tokens one agent run may consume. Unset means the API's
    # own default; the agent plans and executes autonomously in a sandbox, so
    # this is the only bound on how long it iterates other than wall clock.
    max_total_tokens: int | None = Field(default=None, gt=0)
    # Unset means a fresh default sandbox with unrestricted egress and no
    # credentials, which is what the profile ships as. Configuring a credential
    # here widens the profile's Rule of Two class -- see
    # docs/design/antigravity-environment-and-credentials.md.
    environment: AntigravityEnvironmentConfig | None = None


class ClaudeAgentConfig(BaseModel):
    """Deployment-wide settings for turns run in Claude Code sessions.

    Which turns run there is decided by the tier: a tier with
    ``runtime: "claude_code"`` runs its primary model in a Claude Agent SDK
    session, billed to the Claude subscription whose OAuth token the
    deployment provides. See docs/design/claude-agent-sdk-profile.md.
    """

    model_config = ConfigDict(extra="forbid")

    # The Claude Code executable. Unset means the one bundled with the
    # claude-agent-sdk package, which is what pins its version to the lockfile.
    cli_path: str | None = None


# The `name` of every context provider the assistant can attach to a profile.
# Duplicated here rather than imported so config validation does not depend on
# the provider module; `test_context_provider_names_match_config` keeps the two
# in step, since a name drifting out of this set would silently turn an
# exclusion into a no-op.
CONTEXT_PROVIDER_NAMES: frozenset[str] = frozenset({
    "notes",
    "known_users",
})

_GLOB_METACHARACTERS = "*?["


def _is_glob(name: str) -> bool:
    """Whether a tool name contains `fnmatch` wildcard syntax."""
    return any(char in name for char in _GLOB_METACHARACTERS)


class ProcessingConfig(BaseModel):
    """Configuration for message processing behavior.

    This is used within service profiles to configure LLM behavior,
    history handling, and other processing parameters.
    """

    model_config = ConfigDict(extra="forbid")

    prompts: dict[str, str] = Field(default_factory=dict)
    timezone: str = "UTC"

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, v: str) -> str:
        try:
            zoneinfo.ZoneInfo(v)
        except (zoneinfo.ZoneInfoNotFoundError, KeyError) as e:
            msg = f"Invalid timezone '{v}'. Must be a valid IANA timezone (e.g. 'Australia/Sydney', 'America/New_York', 'UTC')."
            raise ValueError(msg) from e
        return v

    # The prompt's history window: whole turns, always keeping the newest
    # `history_min_turns`, and never a turn older than the age cap. Once the
    # provider counts a prompt above `history_compact_at_tokens`, the next turn
    # starts with a compaction event that brings it down to about
    # `history_compact_to_tokens` (half the trigger when unset). The `web_`
    # variants override them on the web interface when set.
    history_compact_at_tokens: int = 100_000
    history_compact_to_tokens: int | None = None
    history_min_turns: int = 2
    history_max_age_hours: float = 24.0
    web_history_compact_at_tokens: int | None = None
    web_history_compact_to_tokens: int | None = None
    web_history_min_turns: int | None = None
    web_history_max_age_hours: float | None = None
    # The first message after this much quiet is a compaction event. Provider
    # caches have expired by then, so re-deciding the window costs nothing
    # extra. None or 0 disables idle events; the `web_` variant falls back to
    # the plain one when unset, so 0 is how the web interface opts out alone.
    history_idle_gap_minutes: float | None = None
    web_history_idle_gap_minutes: float | None = None
    llm_model: str | None = None
    provider: str | None = None  # 'google', 'openai', 'anthropic'
    # Per-profile request parameters for an inline model (e.g. a computer-use
    # visual profile that cannot use `model_tier`), overlaid on top-level
    # `llm_parameters` under this profile's exact model id only.
    # ast-grep-ignore: no-dict-any - LLM params are provider-specific and genuinely arbitrary
    llm_parameters: dict[str, Any] | None = None
    retry_config: RetryConfig | None = None
    # Name of an entry in the top-level `model_tiers` map. A profile names
    # either a tier or an inline model (`provider`/`llm_model`/`retry_config`),
    # never both -- the loader rejects a definition that does both, and a
    # declaration of either kind drops the other when inherited.
    model_tier: str | None = None

    @model_validator(mode="after")
    def validate_inline_llm_parameters(self) -> ProcessingConfig:
        if not self.llm_parameters:
            return self
        if self.model_tier is not None:
            msg = (
                "processing_config.llm_parameters cannot be combined with "
                f"model_tier '{self.model_tier}': set llm_parameters on the "
                "tier's chain entry instead."
            )
            raise ValueError(msg)
        if self.retry_config is not None:
            msg = (
                "processing_config.llm_parameters cannot be combined with "
                "retry_config: set llm_parameters on retry_config.primary / "
                "fallback instead."
            )
            raise ValueError(msg)
        return self

    # Whether this profile's tier is fixed by whoever asked (`explicit`) or
    # chosen per request by the Auto classifier (`auto`). Auto never reaches
    # past `auto_model_tiers`, and `model_tier` remains the tier a run lands on
    # when nothing selected one and when routing fails.
    model_selection: Literal["explicit", "auto"] = "explicit"
    review_guidance: str = ""
    delegation_security_level: DelegationSecurityLevel = DelegationSecurityLevel.CONFIRM
    allowed_delegation_sources: list[str] | None = None
    # Context providers inject the household's own data -- always-loaded notes,
    # the skills catalog, known users -- into the system prompt. A profile
    # that exists to look at one attachment and answer in text has no use for
    # any of it, and injecting it hands private data to a prompt built around
    # untrusted content. Listing a provider name here drops it for this profile.
    excluded_context_providers: list[str] = Field(default_factory=list)
    # Master switch for the same data, above excluded_context_providers: false
    # means the profile receives no aggregated context at all. Defaults to false
    # so a profile nobody thought about is denied rather than granted -- most
    # shipped profiles want none of it, and two of them (media_analyst,
    # telephone_external) must not have it. Every profile's user messages carry
    # their send time either way; it is not what this gates.
    include_aggregated_context: bool = False

    @field_validator("excluded_context_providers")
    @classmethod
    def validate_excluded_context_providers(cls, v: list[str]) -> list[str]:
        unknown = sorted(set(v) - CONTEXT_PROVIDER_NAMES)
        if unknown:
            msg = (
                f"Unknown context provider(s) in excluded_context_providers: "
                f"{', '.join(unknown)}. Valid names: "
                f"{', '.join(sorted(CONTEXT_PROVIDER_NAMES))}."
            )
            raise ValueError(msg)
        return v

    @property
    def receives_household_context(self) -> bool:
        """Whether the household's own data reaches this profile at all.

        Judged from the master switch and the exclusions together, failing
        closed: a profile that drops any household provider was configured to
        be kept apart from household data, so it counts as receiving none.
        Content copied out of a Home conversation may enter only a profile for
        which this is true.
        """
        return self.include_aggregated_context and not (
            CONTEXT_PROVIDER_NAMES & set(self.excluded_context_providers)
        )

    # Runs the profile on the Antigravity managed agent, reasoning with the
    # model its tier names. Combinations the agent cannot honour (no tier, a
    # tier with a fallback, an inline model) are rejected at startup.
    antigravity_config: AntigravityConfig | None = None
    # The runtime-taint sink class a whole turn on this profile counts as.
    # Set it on a profile whose turn is itself a privileged operation -- a
    # sandbox that runs code, say -- so the taint matrix gates reaching the
    # profile at all, the way it already gates the equivalent tool. Unset (the
    # default) means the profile is not a sink in its own right and only its
    # tools are evaluated.
    taint_sink_class: SinkClass | None = None

    max_iterations: int = 5
    calendar_config: CalendarConfig | None = None  # Per-profile calendar config
    greeting_wav_path: str | None = None
    default_note_visibility_labels: list[str] | None = None
    required_note_visibility_labels: list[str] | None = None
    allowed_note_visibility_labels: list[str] | None = None
    # Read floor, the mirror of required_note_visibility_labels. A note or file
    # skill must carry every label listed here to be readable by this profile.
    # Grants alone cannot express this: a note is visible when its labels are a
    # *subset* of the grants, so an unlabelled note -- and every label-less file
    # skill -- is visible to every reader. None (the default) is the ordinary
    # reader, confined by grants only.
    required_note_read_labels: list[str] | None = None
    # Whether this profile sees the household's conversation memory, and
    # whether its conversations are reviewed into it. Two settings because they
    # are two decisions: a specialised profile can benefit from the household's
    # standing preferences without teaching its own conversations back into
    # shared memory. Contributing implies reading, which startup validation
    # enforces. `memory_read` is also the whole of memory's visibility: the one
    # place a profile's NoteReadPolicy is derived grants or denies the `memory`
    # label from it, so the setting and the profile's visibility_grants cannot
    # disagree. See docs/design/conversation-memory.md, "Two settings, one
    # convenience default".
    memory_read: bool = False
    memory_contribute: bool = False
    allow_wake_llm: bool = True
    enable_computer_use: bool = False
    computer_use_excluded_functions: list[str] = Field(default_factory=list)
    # Submit-then-poll tuning for a pollable local profile (e.g. Deep
    # Research) delegated to via delegate_to_service. Ignored by ordinary
    # local profiles, which are never pollable. Mirrors RemoteA2AConfig's
    # fields of the same name; unset means "use the worker's module defaults".
    poll_interval_seconds: float | None = Field(default=None, gt=0)
    max_async_seconds: float | None = Field(default=None, gt=0)


class ToolsConfig(BaseModel):
    """Operational tool configuration.

    Tool access control lives in ``tools_policy``. This model only contains
    non-policy settings such as timeouts and optional on-demand catalog hints.
    """

    model_config = ConfigDict(extra="forbid")

    on_demand_local_tools: list[str] = Field(default_factory=list)
    on_demand_mcp_server_ids: list[str] = Field(default_factory=list)
    mcp_initialization_timeout_seconds: int = 60
    mcp_health_check_interval_seconds: int = 30
    mcp_tool_refresh_interval_seconds: float | None = Field(default=1800.0, gt=0)
    mcp_tool_call_timeout_seconds: float = Field(default=1800.0, gt=0)
    confirmation_timeout_seconds: float = 3600.0
    async_delegation_enabled: bool = True
    delegate_handoff_after_seconds: float = 15.0
    delegate_handoff_max_seconds: float = 120.0
    delegate_status_poll_seconds: float = 0.25

    def get_on_demand_tool_names(self) -> set[str]:
        """Return tool names configured for on-demand loading."""
        return set(self.on_demand_local_tools)

    def get_on_demand_mcp_server_ids(self) -> list[str]:
        """Return MCP server IDs configured for on-demand loading."""
        return list(self.on_demand_mcp_server_ids)


class RemoteA2AAuthConfig(BaseModel):
    """Auth configuration for a remote A2A agent (config-level)."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["bearer", "api_key", "none"] = "none"
    token_env: str | None = None
    header_name: str = "Authorization"


# Default wall-clock cap for an async (submit-then-poll) A2A delegation when
# ``max_async_seconds`` is not set explicitly. This is intentionally decoupled
# from ``timeout_seconds`` (the per-HTTP-call timeout): an async delegation is
# polled across many short HTTP calls and may legitimately run far longer than a
# single request. The cap only exists to reap a genuinely orphaned remote run
# that never reaches a terminal state; the assistant can poll a still-running
# delegation via ``get_delegation_status`` within this envelope.
DEFAULT_REMOTE_MAX_ASYNC_SECONDS = 3600.0


class RemoteA2AConfig(BaseModel):
    """Configuration for a remote A2A agent profile."""

    model_config = ConfigDict(extra="forbid")

    agent_url: str
    auth: RemoteA2AAuthConfig = Field(default_factory=RemoteA2AAuthConfig)
    timeout_seconds: float = Field(default=300.0, gt=0)
    skills_description: str | None = None
    # Async (submit-then-poll) delegation tuning. poll_interval_seconds is the
    # base cadence for polling an in-flight remote task; max_async_seconds is the
    # total wall-clock cap before the delegation is cancelled + failed. When
    # max_async_seconds is unset it defaults to DEFAULT_REMOTE_MAX_ASYNC_SECONDS
    # (1 hour) rather than the per-call timeout, so a long-running remote run is
    # not killed at the 5-minute HTTP-call boundary.
    poll_interval_seconds: float = Field(default=10.0, gt=0)
    max_async_seconds: float | None = Field(default=None, gt=0)


class BrowserHandoffConfig(BaseModel):
    """Optional integration with an external browser-server (handoff service).

    When ``enabled`` and ``service_url`` are set, the semantic DOM browser tools
    run against a remote ``browser-server`` session instead of a local headless
    Playwright browser. The same rich tools (snapshot/click/fill/.../screenshot)
    work unchanged; the difference is the browser lives on a service that can
    transfer the live session to a human via noVNC (enabling
    ``browser_request_handoff``). Disabled by default — when off, browsing uses
    the in-process local Playwright backend exactly as before.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    # Cluster-internal base URL, e.g.
    # http://browser-server.browser-server.svc.cluster.local:8000
    service_url: str | None = None
    # Auth reuses the remote-A2A model: bearer token read from token_env at
    # request time (never stored in YAML).
    auth: RemoteA2AAuthConfig = Field(default_factory=RemoteA2AAuthConfig)
    timeout_seconds: float = 30.0
    # Profiles permitted to use the remote backend / request a human handoff.
    handoff_capable_profiles: list[str] = Field(
        default_factory=lambda: ["browser_profile"]
    )

    # These profiles use a separate credential-protected remote session.
    autofill_capable_profiles: list[str] = Field(
        default_factory=lambda: [
            "credential_browser_profile",
            "credential_browser_visual_profile",
        ]
    )


class ServiceProfile(BaseModel):
    """Configuration for a service profile.

    Service profiles allow different assistant behaviors for different
    contexts (e.g., browser profile, research profile, reminder profile).
    When remote_a2a is set, the profile delegates to a remote A2A agent
    instead of running a local ProcessingService.
    """

    model_config = ConfigDict(extra="forbid")

    id: str
    # Set to false on an operator override to retire a shipped profile from
    # defaults.yaml. Disabled profiles are omitted during resolution so they
    # are not instantiated, advertised in pickers, registered for slash
    # commands, or offered as delegation targets.
    enabled: bool = True
    description: str = ""
    processing_config: ProcessingConfig = Field(default_factory=ProcessingConfig)
    tools_config: ToolsConfig = Field(default_factory=ToolsConfig)
    tools_policy: ToolPolicyConfig | None = None
    taint_policy: TaintPolicyConfig | None = None
    operator_tools_policy: ToolPolicyConfig | None = Field(default=None, exclude=True)
    chat_id_to_name_map: dict[int, str] = Field(default_factory=dict)
    slash_commands: list[str] = Field(default_factory=list)
    # Whether the web and iOS profile pickers offer this profile. Opt-in, so an
    # internal profile (a delegation target, a background task's profile) stays
    # out of the picker without anyone remembering to hide it. Listing only: it
    # does not stop a slash command, a delegation or an explicit request from
    # reaching the profile. The default profile is always offered.
    user_selectable: bool = False
    visibility_grants: list[str] = Field(default_factory=list)
    # Tool names to withhold from this profile even though `global_tools_policy`
    # grants them to every profile. A profile's own `tools_policy` cannot deny a
    # global grant -- global rules are injected at the `profile` policy layer,
    # which outranks the `defaults` layer a profile's own policy occupies, so
    # layer beats priority. This is the only way for a profile that must hold no
    # privileges to actually hold none.
    excluded_global_tools: list[str] = Field(default_factory=list)
    remote_a2a: RemoteA2AConfig | None = None
    # Which instance of each plugin this profile uses: plugin id -> instance
    # name, or null to go without. A plugin's "default" instance applies unless
    # overridden. See family_assistant.plugins.config.
    plugins: dict[str, str | None] = Field(default_factory=dict)
    # Tiers this profile may run on. `None` means "only its configured
    # `model_tier`", which is what a profile pinned to a model or to a
    # provider-coupled runtime stays at.
    allowed_model_tiers: list[str] | None = None
    # The subset of `allowed_model_tiers` a *model-composed* request may select
    # without a confirmation -- a `delegate_to_service` `model_tier` argument
    # today, and Auto routing when it lands. A user's explicit selection is
    # authorized by `allowed_model_tiers` instead: it is the user's own choice
    # to spend more, where this is authority handed to a model.
    auto_model_tiers: list[str] | None = None
    # Tiers a delegating model may name for this profile *in addition to*
    # `auto_model_tiers`, without Auto ever routing to them and without the
    # tier picker listing them. This is where exact-model presets live -- a
    # single-model tier such as `opus` -- so another profile can ask for one
    # specific model (a "council" fanning a question out to several) while
    # everyday routing and the product's tier vocabulary stay as they are.
    delegation_model_tiers: list[str] | None = None
    # Where this profile's routing threshold sits, in the classifier's own
    # words. Thresholds are contextual to the agent -- a diagnostic profile
    # reaches for stronger reasoning more readily than a chat assistant -- so
    # the guidance travels with the request rather than living in the shared
    # classifier prompt.
    auto_routing_guidance: str | None = None


class DefaultProfileSettings(BaseModel):
    """Default settings applied to all profiles unless overridden."""

    model_config = ConfigDict(extra="forbid")

    processing_config: ProcessingConfig = Field(default_factory=ProcessingConfig)
    tools_config: ToolsConfig = Field(default_factory=ToolsConfig)
    tools_policy: ToolPolicyConfig | None = None
    taint_policy: TaintPolicyConfig | None = None
    operator_tools_policy: ToolPolicyConfig | None = Field(default=None, exclude=True)
    chat_id_to_name_map: dict[int, str] = Field(default_factory=dict)
    slash_commands: list[str] = Field(default_factory=list)
    visibility_grants: list[str] = Field(default_factory=list)
    allowed_model_tiers: list[str] | None = None
    auto_model_tiers: list[str] | None = None
    delegation_model_tiers: list[str] | None = None
    auto_routing_guidance: str | None = None
    # Which instance of each plugin this profile uses: plugin id -> instance
    # name, or null to go without. A plugin's "default" instance applies unless
    # overridden. See family_assistant.plugins.config.
    plugins: dict[str, str | None] = Field(default_factory=dict)


class NotesConfig(BaseModel):
    """Configuration for notes visibility behavior."""

    model_config = ConfigDict(extra="forbid")

    default_visibility_labels: list[str] = Field(default_factory=list)


class MemoryConfig(BaseModel):
    """Bounds and naming for the conversation-memory store.

    Every memory write is held to these at the notes repository, whichever
    interface it arrives through. See docs/design/conversation-memory.md.
    """

    model_config = ConfigDict(extra="forbid")

    core_note_max_chars: int = MemoryLimits.DEFAULTS.core_note_max_chars
    topic_note_max_chars: int = MemoryLimits.DEFAULTS.topic_note_max_chars
    topic_index_max_chars: int = MemoryLimits.DEFAULTS.topic_index_max_chars
    review_input_max_chars: int = MemoryLimits.DEFAULTS.review_input_max_chars
    max_edits_per_review: int = MemoryLimits.DEFAULTS.max_edits_per_review
    core_note_title: str = MemoryLimits.DEFAULTS.core_note_title

    enabled: bool = MemoryReviewSettings.DEFAULTS.enabled
    """The master switch. With it off nothing is swept and nothing is reviewed.

    On by default, which costs a deployment nothing while contribution ships
    off on every profile: the sweep is not even seeded until some profile is
    configured to contribute.
    """
    sweep_interval_minutes: int = Field(
        default=MemoryReviewSettings.DEFAULTS.sweep_interval_minutes, gt=0
    )
    idle_window_minutes: dict[str, int] = Field(
        default_factory=lambda: dict(MemoryReviewSettings.DEFAULTS.idle_window_minutes)
    )
    default_idle_window_minutes: int = Field(
        default=MemoryReviewSettings.DEFAULTS.default_idle_window_minutes, gt=0
    )
    max_deferral_hours: int = Field(
        default=MemoryReviewSettings.DEFAULTS.max_deferral_hours, gt=0
    )
    contributing_interfaces: list[str] = Field(
        default_factory=lambda: sorted(
            MemoryReviewSettings.DEFAULTS.contributing_interfaces
        )
    )

    def to_limits(self) -> MemoryLimits:
        """The runtime value the storage layer enforces."""
        return MemoryLimits(
            core_note_max_chars=self.core_note_max_chars,
            topic_note_max_chars=self.topic_note_max_chars,
            topic_index_max_chars=self.topic_index_max_chars,
            review_input_max_chars=self.review_input_max_chars,
            max_edits_per_review=self.max_edits_per_review,
            core_note_title=self.core_note_title,
        )

    def to_review_settings(self) -> MemoryReviewSettings:
        """The value the sweep and the due predicate are evaluated against."""
        return MemoryReviewSettings(
            enabled=self.enabled,
            sweep_interval_minutes=self.sweep_interval_minutes,
            idle_window_minutes=dict(self.idle_window_minutes),
            default_idle_window_minutes=self.default_idle_window_minutes,
            max_deferral_hours=self.max_deferral_hours,
            contributing_interfaces=frozenset(self.contributing_interfaces),
        )


class SkillsConfig(BaseModel):
    """Configuration for file-based skills directories."""

    model_config = ConfigDict(extra="forbid")

    user_dir: str | None = None
    builtin_dir: str | None = None


class CalDAVCalendarConfig(BaseModel):
    """Configuration for an individual CalDAV calendar collection."""

    model_config = ConfigDict(extra="forbid")

    url: str
    id: str | None = None
    name: str | None = None
    default: bool | None = None


class ICalFeedConfig(BaseModel):
    """Configuration for an individual iCal feed."""

    model_config = ConfigDict(extra="forbid")

    url: str
    id: str | None = None
    name: str | None = None


class CalDAVConfig(BaseModel):
    """CalDAV server configuration."""

    model_config = ConfigDict(extra="forbid")

    username: str | None = None
    password: SecretStr | None = None
    calendar_urls: list[str | CalDAVCalendarConfig] = Field(default_factory=list)
    base_url: str | None = None


class ICalConfig(BaseModel):
    """iCal URL configuration."""

    model_config = ConfigDict(extra="forbid")

    urls: list[str | ICalFeedConfig] = Field(default_factory=list)


class DuplicateDetectionEmbeddingConfig(BaseModel):
    """Embedding settings for duplicate detection."""

    model_config = ConfigDict(extra="forbid")

    model: str = "sentence-transformers/all-MiniLM-L6-v2"
    device: str = "cpu"


class DuplicateDetectionConfig(BaseModel):
    """Calendar duplicate event detection settings."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    similarity_strategy: str = "embedding"  # "embedding" or "fuzzy"
    similarity_threshold: float = 0.30
    time_window_hours: int = 2
    embedding: DuplicateDetectionEmbeddingConfig = Field(
        default_factory=DuplicateDetectionEmbeddingConfig
    )


class CalendarConfig(BaseModel):
    """Calendar integration configuration."""

    model_config = ConfigDict(extra="forbid")

    caldav: CalDAVConfig | None = None
    ical: ICalConfig | None = None
    duplicate_detection: DuplicateDetectionConfig = Field(
        default_factory=DuplicateDetectionConfig
    )


class PWAConfig(BaseModel):
    """PWA and push notification configuration."""

    model_config = ConfigDict(extra="forbid")

    vapid_public_key: str | None = None
    vapid_private_key: SecretStr | None = None
    vapid_contact_email: str | None = None


class ApnsConfig(BaseModel):
    """Apple Push Notification service (iOS) configuration.

    The APNs sender is enabled only when team_id, key_id, bundle_id and a private key (either
    `auth_key` inline or `auth_key_path`) are all configured.
    """

    model_config = ConfigDict(extra="forbid")

    team_id: str | None = None
    key_id: str | None = None
    auth_key: SecretStr | None = None
    auth_key_path: str | None = None
    bundle_id: str | None = None
    use_sandbox: bool = False


class OAuthIntegrationConfig(BaseModel):
    """Per-user OAuth integration configuration for one provider.

    OAuth client credentials, the Fernet key used to encrypt stored refresh
    tokens at rest, the operator-tunable data scopes requested at consent, and
    whether the provider's data tools require taint enforcement before they
    register.
    """

    model_config = ConfigDict(extra="forbid")

    oauth_client_id: str = ""
    oauth_client_secret: SecretStr = SecretStr("")
    credential_encryption_key: SecretStr = SecretStr("")
    scopes: list[str] = Field(default_factory=list)
    require_taint_enforcement: bool = True


class GoogleIntegrationConfig(OAuthIntegrationConfig):
    """Per-user Gmail/Drive/Calendar integration configuration.

    Enables the user-scoped Google data feature: OAuth client credentials, the
    Fernet key used to encrypt stored refresh tokens at rest, the operator-tunable
    data scopes requested at consent, and whether the Gmail/Drive tools require
    taint enforcement before they register.
    """

    scopes: list[str] = Field(
        default_factory=lambda: [
            "https://www.googleapis.com/auth/gmail.readonly",
            "https://www.googleapis.com/auth/gmail.compose",
            "https://www.googleapis.com/auth/drive.readonly",
            "https://www.googleapis.com/auth/drive.file",
            "https://www.googleapis.com/auth/calendar.readonly",
            "https://www.googleapis.com/auth/calendar.events",
        ]
    )


class LinkIntegrationConfig(OAuthIntegrationConfig):
    """Per-user Stripe Link Agent Wallet integration configuration.

    Disabled by default even though ``oauth_client_id`` carries Link CLI's
    public client id, so an unconfigured deployment stays quietly off until
    an operator explicitly sets ``enabled: true`` (or ``LINK_INTEGRATION_ENABLED``).
    """

    enabled: bool = False
    oauth_client_id: str = "lwlpk_U7Qy7ThG69STZk"
    oauth_client_secret: SecretStr = SecretStr("")
    scopes: list[str] = Field(
        default_factory=lambda: [
            "payment_methods.agentic",
            "userinfo:read",
        ]
    )
    require_taint_enforcement: bool = False


class ChatGPTPlanConfig(BaseModel):
    """Running OpenAI models on a ChatGPT plan (Sign in with ChatGPT).

    Once someone signs in from the web app, every direct-OpenAI chat model
    tries the plan before its API key. See docs/design/chatgpt-plan-usage.md.
    """

    model_config = ConfigDict(extra="forbid")

    # Off removes the sign-in from the web app and keeps every OpenAI model on
    # its API key.
    enabled: bool = True

    # Fernet key for the stored tokens. Empty uses the Google integration's
    # key, which CREDENTIAL_ENCRYPTION_KEY sets for both.
    credential_encryption_key: SecretStr = SecretStr("")
    # The name the ChatGPT consent screen shows for this app.
    agent_name: str = "Family Assistant"


class GeminiVoiceConfig(BaseModel):
    """Gemini voice settings."""

    model_config = ConfigDict(extra="forbid")

    name: str = "Puck"
    # BCP-47 code for the language and accent the assistant speaks in, e.g.
    # "en-AU". None leaves it to Gemini.
    language_code: str | None = None


class GeminiSessionConfig(BaseModel):
    """Gemini session settings."""

    model_config = ConfigDict(extra="forbid")

    max_duration_minutes: int = 15


class GeminiTranscriptionConfig(BaseModel):
    """Gemini transcription settings."""

    model_config = ConfigDict(extra="forbid")

    input_enabled: bool = True
    output_enabled: bool = True
    # BCP-47 codes for the user's speech. Empty means Gemini auto-detects, which
    # misreads short or noisy utterances as another language.
    language_codes: list[str] = Field(default_factory=list)
    # Domain-specific phrases (family names, suburbs, Home Assistant devices) to
    # bias input speech recognition. Recommended up to ~100 terms; Gemini caps
    # the list at 1,000.
    custom_vocabulary: list[str] = Field(default_factory=list, max_length=1000)


class GeminiVADConfig(BaseModel):
    """Gemini Voice Activity Detection settings."""

    model_config = ConfigDict(extra="forbid")

    automatic: bool = True
    start_of_speech_sensitivity: str = "DEFAULT"
    end_of_speech_sensitivity: str = "DEFAULT"
    prefix_padding_ms: int | None = None
    silence_duration_ms: int | None = None


def _car_audio_vad_default() -> GeminiVADConfig:
    return GeminiVADConfig(
        start_of_speech_sensitivity="START_SENSITIVITY_LOW", prefix_padding_ms=300
    )


class GeminiAffectiveDialogConfig(BaseModel):
    """Gemini affective dialog settings."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False


class GeminiProactivityConfig(BaseModel):
    """Gemini proactivity settings."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    proactive_audio: bool = False


LiveThinkingLevel = Literal["LOW", "MEDIUM", "HIGH"]


class GeminiThinkingConfig(BaseModel):
    """Gemini thinking/reasoning settings."""

    model_config = ConfigDict(extra="forbid")

    include_thoughts: bool = False
    # Background reasoning depth for Gemini 4 Live: "LOW", "MEDIUM", or "HIGH".
    # None keeps fast default mode (~0.39s TTFA, blocking tools). Setting a level
    # marks tools NON_BLOCKING for capable clients and unlocks background
    # reasoning and spoken fillers.
    thinking_level: LiveThinkingLevel | None = None

    @field_validator("thinking_level", mode="before")
    @classmethod
    def _normalize_thinking_level(cls, value: object) -> object:
        if isinstance(value, str):
            stripped = value.strip()
            return stripped.upper() if stripped else None
        return value


class TelephoneVADOverrides(BaseModel):
    """VAD overrides for telephone calls."""

    model_config = ConfigDict(extra="forbid")

    start_of_speech_sensitivity: str = "START_SENSITIVITY_HIGH"
    end_of_speech_sensitivity: str = "DEFAULT"
    silence_duration_ms: int | None = 1000


class TelephoneGreetingConfig(BaseModel):
    """Configuration for pre-recorded greeting played on call answer."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    wav_path: str | None = None


class TelephoneOverrides(BaseModel):
    """Telephone-specific overrides for Gemini Live API."""

    model_config = ConfigDict(extra="forbid")

    vad: TelephoneVADOverrides = Field(default_factory=TelephoneVADOverrides)
    greeting: TelephoneGreetingConfig = Field(default_factory=TelephoneGreetingConfig)


class GeminiLiveToolsConfig(BaseModel):
    """How a Live session reaches the profile's tools."""

    model_config = ConfigDict(extra="forbid")

    on_demand: bool = True
    """Reach on-demand tools through ``search_tools``/``call_tool``.

    A Live session cannot be handed new tool declarations mid-session, so the
    profile's on-demand tools are declared as two meta-tools instead of being
    flattened into the declaration list. Turning this off declares every
    advertisable tool up front. See
    docs/design/voice-mode-on-demand-tools.md.
    """

    on_demand_tools: list[str] = Field(default_factory=list)
    """Tools a Live session reaches through ``search_tools``, though chat declares them.

    Added to the profile's own on-demand set for Live sessions only: every
    declared tool's schema is paid for in every call's setup, and a voice call
    uses a narrower set of tools than chat. Names a profile does not have are
    ignored, since one list serves every profile a call can use.
    """

    delegation_targets: list[str] | None = None
    """The only profiles a Live session may delegate to; ``None`` allows all.

    A call rarely delegates, and the full catalog of targets is one of the
    largest parts of its system instruction. Narrowing it to a general profile
    that can sub-delegate keeps the catalog to a line without losing reach.
    Both the catalog and ``delegate_to_service`` apply it.
    """

    excluded_tools: list[str] = Field(default_factory=list)
    """Tools a Live session never offers or runs, though chat may.

    For tools whose output is fine in a chat turn but too large to be heard
    in voice. Applied by name to the declarations, the on-demand catalog,
    ``search_tools``, ``call_tool`` and direct calls.
    """


LiveApiMode = Literal["auto", "bidi", "interactions"]
LiveTransportMode = Literal["webrtc", "websocket"]
LIVE_INTERACTIONS_ONLY_MODELS = frozenset({"gemini-live-duplex-1"})
LIVE_INTERACTIONS_SUPPORTED_MODELS = frozenset({
    "gemini-live-1",
    "gemini-live-duplex-1",
})


class GeminiLiveConfig(BaseModel):
    """Gemini Live Voice API configuration."""

    model_config = ConfigDict(extra="forbid")

    model: str = "gemini-live-1"
    api_mode: LiveApiMode = "auto"
    """Which Gemini Live API surface clients connect to.

    ``"auto"`` uses the Live Interactions API for models that require it
    (``gemini-live-duplex-1``) and ``BidiGenerateContent`` otherwise. Set
    ``"interactions"`` to run ``gemini-live-1`` over Live Interactions
    (WebRTC / WebSocket) too.
    """
    transport: LiveTransportMode = "webrtc"
    """Preferred transport for Live Interactions clients that support both."""
    tools: GeminiLiveToolsConfig = Field(default_factory=GeminiLiveToolsConfig)
    voice: GeminiVoiceConfig = Field(default_factory=GeminiVoiceConfig)
    session: GeminiSessionConfig = Field(default_factory=GeminiSessionConfig)
    transcription: GeminiTranscriptionConfig = Field(
        default_factory=GeminiTranscriptionConfig
    )
    vad: GeminiVADConfig = Field(default_factory=GeminiVADConfig)
    # Replaces `vad` when a native client's audio runs through a car (CarPlay).
    # The car's mic hears the assistant through the cabin speakers, and default
    # sensitivity takes that echo for the user barging in.
    car_audio_vad: GeminiVADConfig = Field(default_factory=_car_audio_vad_default)
    affective_dialog: GeminiAffectiveDialogConfig = Field(
        default_factory=GeminiAffectiveDialogConfig
    )
    proactivity: GeminiProactivityConfig = Field(
        default_factory=GeminiProactivityConfig
    )
    thinking: GeminiThinkingConfig = Field(default_factory=GeminiThinkingConfig)
    telephone_overrides: TelephoneOverrides = Field(default_factory=TelephoneOverrides)
    large_tool_result_threshold_kb: int = Field(default=8, ge=1)
    """Tool results at least this size (KiB) reach a Live session as an attachment.

    Far below the chat threshold (``attachment_config``): a Live model prefills
    a function response before it says anything, so a large one is heard as
    dead air.
    """

    @model_validator(mode="after")
    def _validate_api_mode_for_model(self) -> GeminiLiveConfig:
        if self.model in LIVE_INTERACTIONS_ONLY_MODELS and self.api_mode == "bidi":
            msg = (
                f"gemini_live_config.model='{self.model}' requires the Live "
                "Interactions API; set api_mode to 'interactions' or 'auto'."
            )
            raise ValueError(msg)
        if (
            self.api_mode == "interactions"
            and self.model not in LIVE_INTERACTIONS_SUPPORTED_MODELS
        ):
            msg = (
                f"gemini_live_config.model='{self.model}' does not support "
                "api_mode='interactions'; use 'gemini-live-1' or "
                "'gemini-live-duplex-1'."
            )
            raise ValueError(msg)
        return self

    def resolved_api_mode(self) -> Literal["bidi", "interactions"]:
        """Resolve ``api_mode`` (turning ``"auto"`` into a concrete surface)."""
        if self.api_mode == "auto":
            return (
                "interactions"
                if self.model in LIVE_INTERACTIONS_ONLY_MODELS
                else "bidi"
            )
        return self.api_mode


class IndexingProcessorConfig(BaseModel):
    """Configuration for a single indexing processor."""

    model_config = ConfigDict(extra="allow")

    type: str
    # ast-grep-ignore: no-dict-any - Processor configs are genuinely arbitrary
    config: dict[str, Any] = Field(default_factory=dict)


class IndexingPipelineConfig(BaseModel):
    """Document indexing pipeline configuration."""

    model_config = ConfigDict(extra="forbid")

    processors: list[IndexingProcessorConfig] = Field(default_factory=list)


class AttachmentConfig(BaseModel):
    """Attachment handling configuration."""

    model_config = ConfigDict(extra="forbid")

    max_file_size: int = 104857600  # 100MB
    max_multimodal_size: int = 20971520  # 20MB
    storage_path: str = "/tmp/chat_attachments"
    large_tool_result_threshold_kb: int = 48
    """Tool results at least this size (KiB) reach the chat model as an attachment.

    Inline results replay on every later turn, so a 50 KiB one costs about 40% of
    the history compaction budget. 48 KiB sits just above the largest user guide
    (``scripting.md``, about 43 KiB), which the assistant should read inline.
    """


def _normalize_string_set(values: object, label: str) -> set[str]:
    if values is None:
        return set()
    if not isinstance(values, (list, set, tuple)):
        msg = f"{label} values must be a list or set"
        raise TypeError(msg)

    normalized_values: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            msg = f"{label} values must be strings"
            raise TypeError(msg)
        normalized = value.strip()
        if not normalized:
            msg = f"Invalid {label}: {value!r}"
            raise ValueError(msg)
        normalized_values.add(normalized)
    return normalized_values


def _normalize_email_address_set(values: object, label: str) -> set[str]:
    if values is None:
        return set()
    if not isinstance(values, (list, set, tuple)):
        msg = f"{label} values must be a list or set"
        raise TypeError(msg)

    normalized_addresses: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            msg = f"{label} values must be strings"
            raise TypeError(msg)
        _, parsed_address = parseaddr(value)
        normalized = parsed_address.strip().lower()
        if not normalized:
            msg = f"Invalid {label}: {value!r}"
            raise ValueError(msg)
        normalized_addresses.add(normalized)
    return normalized_addresses


class EmailIntakeUserMapping(BaseModel):
    """Maps authorized inbound email addresses to an application user."""

    model_config = ConfigDict(extra="forbid")

    user_id: str = Field(min_length=1)
    sender_addresses: set[str] = Field(default_factory=set)
    recipient_addresses: set[str] = Field(default_factory=set)

    @field_validator("sender_addresses", "recipient_addresses", mode="before")
    @classmethod
    def normalize_addresses(cls, values: object) -> set[str]:
        if values is None:
            return set()
        if not isinstance(values, (list, set, tuple)):
            msg = "Email intake mapping addresses must be a list or set"
            raise TypeError(msg)

        normalized_addresses: set[str] = set()
        for value in values:
            if not isinstance(value, str):
                msg = "Email intake mapping addresses must be strings"
                raise TypeError(msg)
            _, parsed_address = parseaddr(value)
            normalized = parsed_address.strip().lower()
            if not normalized:
                msg = f"Invalid email intake mapping address: {value!r}"
                raise ValueError(msg)
            normalized_addresses.add(normalized)
        return normalized_addresses

    @model_validator(mode="after")
    def require_at_least_one_address(self) -> EmailIntakeUserMapping:
        if not self.sender_addresses and not self.recipient_addresses:
            msg = "Email intake user mappings require at least one sender or recipient address"
            raise ValueError(msg)
        return self


class OIDCUserIdentityConfig(BaseModel):
    """OIDC identities associated with a canonical application user."""

    model_config = ConfigDict(extra="forbid")

    emails: set[str] = Field(default_factory=set)
    subjects: set[str] = Field(default_factory=set)

    @field_validator("emails", mode="before")
    @classmethod
    def normalize_emails(cls, values: object) -> set[str]:
        return _normalize_email_address_set(values, "OIDC email")

    @field_validator("subjects", mode="before")
    @classmethod
    def normalize_subjects(cls, values: object) -> set[str]:
        return _normalize_string_set(values, "OIDC subject")


class TelegramUserIdentityConfig(BaseModel):
    """Telegram identities associated with a canonical application user."""

    model_config = ConfigDict(extra="forbid")

    user_ids: set[int] = Field(default_factory=set)
    developer: bool = False


class EmailIntakeIdentityConfig(BaseModel):
    """Inbound email identities associated with a canonical application user."""

    model_config = ConfigDict(extra="forbid")

    sender_addresses: set[str] = Field(default_factory=set)
    recipient_addresses: set[str] = Field(default_factory=set)

    @field_validator("sender_addresses", "recipient_addresses", mode="before")
    @classmethod
    def normalize_addresses(cls, values: object) -> set[str]:
        return _normalize_email_address_set(values, "email intake address")


class UserIdentityConfig(BaseModel):
    """Canonical application user and the external identities that resolve to it."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    label: str | None = None
    oidc: OIDCUserIdentityConfig = Field(default_factory=OIDCUserIdentityConfig)
    telegram: TelegramUserIdentityConfig = Field(
        default_factory=TelegramUserIdentityConfig
    )
    email_intake: EmailIntakeIdentityConfig = Field(
        default_factory=EmailIntakeIdentityConfig
    )

    @field_validator("id")
    @classmethod
    def normalize_id(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            msg = "User id must not be empty"
            raise ValueError(msg)
        return normalized

    @field_validator("label")
    @classmethod
    def normalize_label(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        return normalized or None

    @model_validator(mode="after")
    def require_identity(self) -> UserIdentityConfig:
        if (
            not self.oidc.emails
            and not self.oidc.subjects
            and not self.telegram.user_ids
            and not self.email_intake.sender_addresses
            and not self.email_intake.recipient_addresses
        ):
            msg = f"User {self.id!r} must configure at least one external identity"
            raise ValueError(msg)
        return self


class EmailIntakeConfig(BaseModel):
    """Security controls for inbound email webhooks.

    DKIM and DMARC are always evaluated locally against the raw MIME message that
    Mailgun forwards in the ``body-mime`` form field. When
    :attr:`require_authenticated_sender` is set, DMARC pass (aligned DKIM or SPF) is
    required before an email is accepted.
    """

    model_config = ConfigDict(extra="forbid")

    mailgun_webhook_signing_key: SecretStr | None = None
    mailgun_signature_max_age_seconds: int = Field(default=300, gt=0)
    allowed_sender_addresses: list[str] = Field(default_factory=list)
    allowed_recipient_addresses: list[str] = Field(default_factory=list)
    known_contact_sender_addresses: list[str] = Field(default_factory=list)
    recognized_machine_sender_addresses: list[str] = Field(default_factory=list)
    require_authenticated_sender: bool = False
    require_user_mapping: bool = False
    enable_actions: bool = False
    action_profile_id: str = "email_intake"
    user_mappings: list[EmailIntakeUserMapping] = Field(default_factory=list)
    max_raw_request_bytes: int = Field(default=25 * 1024 * 1024, gt=0)
    max_attachment_bytes: int = Field(default=10 * 1024 * 1024, gt=0)
    max_total_attachment_bytes: int = Field(default=25 * 1024 * 1024, gt=0)
    outbound_mailgun_api_key: SecretStr | None = None
    outbound_mailgun_domain: str | None = None
    outbound_from_address: str | None = None
    outbound_timeout_seconds: float = Field(default=10.0, gt=0)


class EventStorageConfig(BaseModel):
    """Event system storage configuration."""

    model_config = ConfigDict(extra="forbid")

    sample_interval_hours: float = 1.0
    max_event_size: int = 100000  # 100KB
    retention_hours: int = 48


class WebhookSourceConfig(BaseModel):
    """Webhook event source configuration."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    secrets: dict[str, SecretStr] = Field(
        default_factory=dict,
        description="Optional per-source secrets for signature verification. "
        "Keys are source names, values are secret keys.",
    )


class MCPEventSourceConfig(BaseModel):
    """Polling MCP servers' Events extension for event automations."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    # How often enabled listeners are re-read to start and stop subscriptions.
    reconcile_interval_seconds: float = Field(default=30.0, gt=0)
    # Used when a server does not suggest an interval; a suggestion below the
    # minimum is raised to it.
    default_poll_interval_seconds: float = Field(default=30.0, gt=0)
    min_poll_interval_seconds: float = Field(default=10.0, gt=0)
    max_error_backoff_seconds: float = Field(default=300.0, gt=0)
    request_timeout_seconds: float = Field(default=30.0, gt=0)


class EventSourcesConfig(BaseModel):
    """Event sources configuration."""

    model_config = ConfigDict(extra="forbid")

    webhook: WebhookSourceConfig = Field(default_factory=WebhookSourceConfig)
    mcp: MCPEventSourceConfig = Field(default_factory=MCPEventSourceConfig)


class EventSystemConfig(BaseModel):
    """Event system configuration."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    storage: EventStorageConfig = Field(default_factory=EventStorageConfig)
    sources: EventSourcesConfig = Field(default_factory=EventSourcesConfig)


class MessageBatchingConfig(BaseModel):
    """Message batching configuration for Telegram."""

    model_config = ConfigDict(extra="forbid")

    strategy: str = "default"
    delay_seconds: float = 5.0
    media_group_quiet_seconds: float = 1.0
    media_group_max_wait_seconds: float = 60.0


class KeychuteConfig(BaseModel):
    """Configuration for brokered HTTP calls from scripts."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    url: str | None = None
    token: SecretStr | None = None
    token_file: str | None = None
    ca_bundle: str | None = None
    max_response_bytes: int = Field(default=25 * 1024 * 1024, ge=1)


class AuthenticatedSiteMitigations(BaseModel):
    """Best-effort review settings for one authenticated site.

    These describe defence in depth, not a read/write barrier: see
    docs/design/authenticated-site-capabilities.md, "Imperfect mitigations".
    """

    model_config = ConfigDict(extra="forbid")

    native_computer_use_safety: bool = True
    action_review: Literal["off", "observe"] = "off"
    # Named here so a site can declare the check it intends; running it is
    # deferred (M4), so the runtime only carries the name.
    postcondition_check: str | None = None


class AuthenticatedSiteConfig(BaseModel):
    """One operator-configured authenticated browsing capability.

    Everything a run is allowed to reach comes from here, never from the model:
    the jar, the start URL, the complete origin set, who may act on the bound
    account, which caller profiles may ask for it, and which two browser
    profiles execute it. See docs/design/authenticated-site-capabilities.md.
    """

    model_config = ConfigDict(extra="forbid")

    display_name: str
    # A saved browser-server cookie jar. Optional when `credential_alias` is
    # set: such a site logs itself in from a jarless session instead.
    jar_id: str | None = None
    start_url: str
    authenticated_origins: list[str]
    navigation_allowlist: list[str] = Field(default_factory=list)
    # Routing, not release authority. It names the one Keychute secret this
    # site's runs may ask for, and tells the tool that an absent or probe-stale
    # jar (never a revoked one) should lead to a login attempt rather than
    # `login_required`. Whether that secret is released, for which page
    # origins, and with what approval lives in the Keychute policy row.
    credential_alias: str | None = None
    authorized_users: list[str]
    caller_profiles: list[str]
    browser_profile: str = "authenticated_browser_profile"
    visual_profile: str = "authenticated_browser_visual_profile"
    damage_envelope: str
    mitigations: AuthenticatedSiteMitigations = Field(
        default_factory=AuthenticatedSiteMitigations
    )

    def authorizes_caller(
        self, *, profile_id: str | None, user_name: str | None, user_id: str | None
    ) -> bool:
        return profile_id in self.caller_profiles and not (
            {user_name, user_id} - {None}
        ).isdisjoint(self.authorized_users)

    @property
    def effective_origins(self) -> frozenset[str]:
        """The complete origin set browser-server confines the session to."""
        return frozenset(self.authenticated_origins) | frozenset(
            self.navigation_allowlist
        )

    @model_validator(mode="after")
    def validate_acquisition_path(self) -> AuthenticatedSiteConfig:
        """Reject a site with no way to acquire a login."""
        if self.jar_id is None and self.credential_alias is None:
            msg = (
                "An authenticated site needs at least one login-acquisition "
                "path: set jar_id (a saved login), credential_alias (Keychute "
                "autofill), or both."
            )
            raise ValueError(msg)
        return self

    @field_validator("authenticated_origins", "navigation_allowlist")
    @classmethod
    def validate_origins(cls, value: list[str]) -> list[str]:
        """Require exact https origins, because confinement compares them exactly."""
        for origin in value:
            parsed = urlsplit(origin)
            if (
                parsed.scheme != "https"
                or not parsed.netloc
                or parsed.path
                or parsed.query
                or parsed.fragment
            ):
                msg = (
                    f"{origin!r} is not an exact https origin. Write origins as "
                    "https://host or https://host:port, with no path."
                )
                raise ValueError(msg)
        return value

    @model_validator(mode="after")
    def validate_start_url_is_in_scope(self) -> AuthenticatedSiteConfig:
        """Reject a start URL the session would be confined away from."""
        parsed = urlsplit(self.start_url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        if origin not in self.effective_origins:
            msg = (
                f"start_url {self.start_url!r} is on origin {origin!r}, which is "
                "not in authenticated_origins or navigation_allowlist, so the "
                "session would be confined away from its own starting page."
            )
            raise ValueError(msg)
        return self


class DatabaseErrorsLoggingConfig(BaseModel):
    """Configuration for database error logging."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    retention_days: int = 30


class LoggingConfig(BaseModel):
    """Logging configuration."""

    model_config = ConfigDict(extra="forbid")

    database_errors: DatabaseErrorsLoggingConfig = Field(
        default_factory=DatabaseErrorsLoggingConfig
    )


class MCPAttachmentParameterConfig(BaseModel):
    """One attachment parameter, when a bare mode is not enough.

    The server's own description is dropped when the parameter's schema is
    replaced -- it describes the string the server used to want, which can
    contradict the attachment outright -- so this is where an operator puts
    back something useful for the model to read.
    """

    model_config = ConfigDict(extra="forbid")

    mode: MCPAttachmentMode
    description: str | None = None


class MCPServerConfig(BaseModel):
    """Configuration for a single MCP server.

    Uses extra="allow" to support arbitrary server-specific configuration.
    """

    model_config = ConfigDict(extra="allow")

    command: str | None = None
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    tool_metadata: dict[str, list[str]] = Field(default_factory=dict)
    # Maps tool name -> parameter name -> how this deployment wants that
    # parameter adapted: an attachment mode (bare, or with a description), or
    # "drop" to hide it. See docs/operations/CONFIGURATION_REFERENCE.md.
    parameter_overrides: dict[
        str,
        dict[
            str,
            MCPAttachmentMode | Literal["drop"] | MCPAttachmentParameterConfig,
        ],
    ] = Field(default_factory=dict)
    # Declared (rather than left to extra="allow") so diagnostic dumps mask it
    # by type. `env` values cannot be declared this way -- their keys are
    # operator-chosen environment variable names -- so they are redacted
    # structurally by config_inspection instead.
    token: SecretStr | None = None
    user_auth: MCPUserAuthConfig | None = None
    tool_name_prefix: str = Field(default="", pattern=r"^[A-Za-z0-9_-]*$")
    # Whether this server's events are as trustworthy as its tool output: the
    # operator's statement that an event's payload carries nothing an outside
    # party wrote. A wake_llm listener on such an event runs under the profile
    # that created it, with the payload contributing no taint, instead of the
    # restricted event_handler profile. Off by default, like every event source.
    trusted_events: bool = False

    @model_validator(mode="after")
    def validate_user_auth(self) -> MCPServerConfig:
        """User credentials are exclusive with shared tokens and require HTTP."""
        if self.user_auth is not None:
            transport = str(
                (self.__pydantic_extra__ or {}).get("transport", "stdio")
            ).lower()
            if self.token is not None or transport not in {
                "sse",
                "http",
                "streamable_http",
                "streamablehttp",
            }:
                raise ValueError(
                    "user_auth requires an HTTP transport and cannot be combined with token"
                )
        return self

    @model_validator(mode="after")
    def validate_parameter_overrides(self) -> MCPServerConfig:
        """Reject ``file_path`` materialisation on a transport that cannot use it.

        ``file_path`` writes the attachment into our own filesystem and hands
        the server the path, which only means anything to a stdio server we
        spawned ourselves. Configuring it for a remote server would send a path
        the server cannot open, so it fails at load rather than at the first
        tool call.
        """
        if not self.parameter_overrides:
            return self
        transport = str(
            (self.__pydantic_extra__ or {}).get("transport") or "stdio"
        ).lower()
        if file_path_mode_is_supported(transport):
            return self
        offenders = sorted(
            f"{tool_name}.{parameter_name}"
            for tool_name, parameters in self.parameter_overrides.items()
            for parameter_name, parameter in parameters.items()
            if (
                parameter.mode
                if isinstance(parameter, MCPAttachmentParameterConfig)
                else parameter
            )
            == "file_path"
        )
        if offenders:
            msg = (
                f"parameter_overrides mode 'file_path' requires a stdio MCP "
                f"server, but transport is {transport!r}: {', '.join(offenders)}. "
                f"Use 'data_uri' instead."
            )
            raise ValueError(msg)
        return self


class MCPConfig(BaseModel):
    """MCP (Model Context Protocol) servers configuration."""

    model_config = ConfigDict(extra="forbid")

    mcpServers: dict[str, MCPServerConfig] = Field(default_factory=dict)


class MCPExternalAuthorizationServer(BaseModel):
    """An OAuth authorization server outside the application, for MCP sign-in.

    With this set the adapter's own authorization server is off: MCP clients
    sign in with ``issuer`` and present its access tokens at ``/api/mcp``, where
    an edge gateway can verify them before the request reaches the application.
    See docs/design/mcp-adapter.md.
    """

    model_config = ConfigDict(extra="forbid")

    # Must be the identity provider the web login uses, so a token's ``sub`` is
    # the same user identifier a login session carries.
    issuer: str
    jwks_uri: str
    # The ``aud`` value the issuer puts on tokens meant for this endpoint.
    audience: str
    # Advertised as the resource's ``scopes_supported``, which is what a client
    # asks the issuer for. Without it a client may request every scope the
    # issuer lists, which an issuer that checks scopes per client refuses.
    scopes: list[str] = Field(
        default_factory=lambda: ["openid", "email", "profile", "offline_access"]
    )

    @field_validator("issuer")
    @classmethod
    def _issuer_url(cls, value: str) -> str:
        """Refuse an issuer the resource metadata could not publish verbatim.

        A token's ``iss`` must equal ``issuer`` exactly, and the metadata
        carries it as a parsed URL, which normalizes (a bare host gains a
        slash). An issuer that changes under parsing would be advertised as a
        different identifier from the one tokens are checked against.
        """
        normalized = str(_HTTP_URL.validate_python(value))
        if normalized != value:
            raise ValueError(f"issuer must be written as {normalized!r}")
        return value

    @field_validator("jwks_uri")
    @classmethod
    def _jwks_url(cls, value: str) -> str:
        _HTTP_URL.validate_python(value)
        return value


_HTTP_URL: TypeAdapter[AnyHttpUrl] = TypeAdapter(AnyHttpUrl)


class MCPAdapterConfig(BaseModel):
    """Family Assistant as an MCP server for external clients.

    Exposes ``ask_family_assistant`` over Streamable HTTP at ``/api/mcp`` and the
    OAuth authorization server that claude.ai connectors sign in through. Off by
    default: dynamic client registration is an unauthenticated surface an operator
    who does not use the feature should not carry. See docs/design/mcp-adapter.md.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    # Explicit None inherits the application default instead of the MCP worker.
    profile_id: str | None = "worker"
    # How long one tool call waits for a turn before handing back a turn id to
    # collect the reply with. Under ChatGPT's one-minute cap on a tool call.
    reply_wait_seconds: float = Field(default=45.0, gt=0, le=55)
    # None means the adapter's own OAuth authorization server signs clients in.
    authorization_server: MCPExternalAuthorizationServer | None = None


def mcp_servers_for_runtime(
    mcp_config: MCPConfig,
    # ast-grep-ignore: no-dict-any - Runtime MCP server dicts are heterogeneous by design
) -> dict[str, dict[str, Any]]:
    """Serialize MCP server entries for connecting, with the token unwrapped.

    ``model_dump`` masks the ``SecretStr`` token, which is what diagnostic
    dumps want and what a client trying to authenticate must not get.
    """
    # ast-grep-ignore: no-dict-any - Runtime MCP server dicts are heterogeneous by design
    servers: dict[str, dict[str, Any]] = {}
    for server_id, server_config in mcp_config.mcpServers.items():
        dumped = server_config.model_dump()
        token = server_config.token
        if token is not None:
            dumped["token"] = token.get_secret_value()
        servers[server_id] = dumped
    return servers


class MQTTConfig(BaseModel):
    """MQTT broker configuration for publishing messages to external devices."""

    model_config = ConfigDict(extra="forbid")

    broker_host: str | None = None
    broker_port: int = 1883
    username: str | None = None
    password: SecretStr | None = None


class UCPConfigObject(BaseModel):
    """UCP extension object whose schema is defined by a service or capability."""

    model_config = ConfigDict(extra="allow")


class UCPAvailableInstrumentConfig(BaseModel):
    """Payment instrument advertised by a UCP payment handler."""

    model_config = ConfigDict(extra="allow")

    type: str
    constraints: UCPConfigObject | None = None


class UCPServiceBindingConfig(BaseModel):
    """UCP service transport binding advertised by this platform."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    version: str = "2026-04-08"
    spec: str = "https://ucp.dev/2026-04-08/specification/overview"
    transport: Literal["rest", "mcp", "a2a", "embedded"] = "mcp"
    schema_url: str | None = Field(
        default="https://ucp.dev/2026-04-08/services/shopping/mcp.openrpc.json",
        alias="schema",
    )
    endpoint: str | None = None
    id: str | None = None
    config: UCPConfigObject | None = None


class UCPCapabilityConfig(BaseModel):
    """UCP capability declaration advertised by this platform."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    version: str = "2026-04-08"
    spec: str
    schema_url: str = Field(alias="schema")
    id: str | None = None
    config: UCPConfigObject | None = None
    extends: str | list[str] | None = None


class UCPPaymentHandlerConfig(BaseModel):
    """UCP payment handler declaration advertised by this platform."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    id: str
    version: str
    spec: str
    schema_url: str = Field(alias="schema")
    available_instruments: list[UCPAvailableInstrumentConfig] | None = None
    config: UCPConfigObject | None = None


class UCPSigningKeyConfig(BaseModel):
    """Public signing key material to publish in the UCP profile."""

    model_config = ConfigDict(extra="forbid")

    kid: str
    kty: str = "EC"
    crv: str
    x: str
    y: str
    use: str = "sig"
    alg: str


class UCPConfig(BaseModel):
    """Universal Commerce Protocol platform profile and signing configuration."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    version: str = "2026-04-08"
    profile_path: str = "/.well-known/ucp"
    profile_url: str | None = None
    profile_cache_max_age_seconds: int = Field(default=300, ge=60)
    signing_key_id: str | None = None
    signing_private_key: SecretStr | None = None
    signing_private_key_path: str | None = None
    additional_signing_keys: list[UCPSigningKeyConfig] = Field(default_factory=list)
    trusted_endpoint_suffixes: list[str] = Field(
        default_factory=lambda: ["myshopify.com"]
    )
    """Host suffixes a merchant profile may point its shopping MCP endpoint at
    even when cross-site, letting Shopify storefronts on custom domains resolve
    to their ``*.myshopify.com`` shop host. Same-origin and same-site endpoints
    are always accepted regardless of this list."""
    services: dict[str, list[UCPServiceBindingConfig]] = Field(
        default_factory=lambda: {
            "dev.ucp.shopping": [UCPServiceBindingConfig()],
        }
    )
    capabilities: dict[str, list[UCPCapabilityConfig]] = Field(
        default_factory=lambda: {
            "dev.ucp.shopping.checkout": [
                UCPCapabilityConfig(
                    spec="https://ucp.dev/2026-04-08/specification/checkout",
                    schema="https://ucp.dev/2026-04-08/schemas/shopping/checkout.json",
                )
            ],
            "dev.ucp.shopping.cart": [
                UCPCapabilityConfig(
                    spec="https://ucp.dev/2026-04-08/specification/cart",
                    schema="https://ucp.dev/2026-04-08/schemas/shopping/cart.json",
                )
            ],
            "dev.ucp.shopping.fulfillment": [
                UCPCapabilityConfig(
                    spec="https://ucp.dev/2026-04-08/specification/fulfillment",
                    schema="https://ucp.dev/2026-04-08/schemas/shopping/fulfillment.json",
                    extends="dev.ucp.shopping.checkout",
                )
            ],
            "dev.ucp.shopping.order": [
                UCPCapabilityConfig(
                    spec="https://ucp.dev/2026-04-08/specification/order",
                    schema="https://ucp.dev/2026-04-08/schemas/shopping/order.json",
                )
            ],
            "dev.ucp.common.identity_linking": [
                UCPCapabilityConfig(
                    spec="https://ucp.dev/2026-04-08/specification/identity-linking",
                    schema="https://ucp.dev/2026-04-08/schemas/common/identity_linking.json",
                )
            ],
        }
    )
    payment_handlers: dict[str, list[UCPPaymentHandlerConfig]] = Field(
        default_factory=dict
    )

    @model_validator(mode="after")
    def require_served_or_absolute_profile_url(self) -> UCPConfig:
        if self.profile_url is None and self.profile_path != "/.well-known/ucp":
            msg = (
                "ucp_config.profile_url is required when ucp_config.profile_path "
                "is not /.well-known/ucp"
            )
            raise ValueError(msg)
        return self


class OIDCConfig(BaseModel):
    """OpenID Connect authentication configuration."""

    model_config = ConfigDict(extra="forbid")

    client_id: str = ""
    client_secret: SecretStr = SecretStr("")
    discovery_url: str = ""
    allowed_emails: list[str] = Field(default_factory=list)


class OpenAIImageRequestConfig(BaseModel):
    """Configuration shared by OpenAI image generate/edit requests."""

    model_config = ConfigDict(extra="forbid")

    size: Literal["1024x1024", "1536x1024", "1024x1536", "auto"] = "auto"
    quality: Literal["low", "medium", "high", "auto"] = "high"
    input_fidelity: Literal["low", "high"] = "high"
    output_format: Literal["png", "jpeg", "webp"] = "png"
    output_compression: int | None = Field(default=None, ge=0, le=100)


class OpenAIImageConfig(BaseModel):
    """OpenAI image configuration for generation and transformation."""

    model_config = ConfigDict(extra="forbid")

    model: str = "gpt-image-2.6-sunburst"
    default_generate: OpenAIImageRequestConfig = Field(
        default_factory=OpenAIImageRequestConfig
    )
    default_edit: OpenAIImageRequestConfig = Field(
        default_factory=OpenAIImageRequestConfig
    )


class GeminiImageConfig(BaseModel):
    """Gemini image configuration for generation and transformation.

    ``model`` selects the Gemini image model. Examples: ``gemini-nano-banana-3``
    (Nano Banana 3, the default), ``gemini-3-pro-image`` (Nano Banana Pro,
    studio 4K layouts), and ``gemini-3.1-flash-lite-image`` (Nano Banana 2 Lite,
    fastest and cheapest).
    """

    model_config = ConfigDict(extra="forbid")

    model: str = "gemini-nano-banana-3"


class GeminiOmniVideoConfig(BaseModel):
    """Gemini Omni Flash video-generation configuration (Interactions API)."""

    model_config = ConfigDict(extra="forbid")

    model: str = "gemini-omni-1.2-flash"


class AppConfig(BaseSettings):
    """Main application configuration.

    This is the root configuration model that contains all application settings.
    Property access is type-safe - misspelled property names will raise AttributeError.

    Inherits from BaseSettings to support layered configuration sources
    (YAML files, env vars) via pydantic-settings.
    """

    # A value that fails validation has not yet become a SecretStr, so an
    # error that echoed its input could print a credential into the logs.
    model_config = SettingsConfigDict(
        extra="forbid",
        nested_model_default_partial_update=True,
        hide_input_in_errors=True,
    )

    # ContextVar used to pass YAML file paths to settings_customise_sources thread-safely.
    _yaml_files_ctx: ClassVar[ContextVar[list[str] | None]] = ContextVar(
        "yaml_files", default=None
    )

    @classmethod
    @contextlib.contextmanager
    def yaml_source_context(cls, yaml_files: list[str]) -> Generator[None]:
        """Context manager to set YAML file paths for AppConfig construction.

        YAML paths are normalized to absolute paths against the current cwd
        once, at entry. Downstream consumers — including
        ``_normalize_storage_path`` that resolves relative
        ``attachment_storage_path`` values against the config file's
        directory — can then trust that ``_yaml_files_ctx`` always holds
        absolute paths, regardless of how ``load_config`` was invoked.
        """
        absolute_yaml_files = [os.path.abspath(path) for path in yaml_files]
        token = cls._yaml_files_ctx.set(absolute_yaml_files)
        try:
            yield
        finally:
            cls._yaml_files_ctx.reset(token)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Only use init_settings + optional YAML source. Env vars are handled as post-processing."""
        sources: list[PydanticBaseSettingsSource] = [init_settings]
        yaml_files = cls._yaml_files_ctx.get()
        if yaml_files:
            sources.append(DeepMergedYamlSource(settings_cls, yaml_files))
        return tuple(sources)

    # Secrets and API keys (primarily from environment)
    telegram_token: SecretStr | None = None
    telegram_enabled: bool = True
    telegram_api_base_url: str | None = (
        None  # Custom Telegram Bot API URL (for testing or self-hosted)
    )
    openrouter_api_key: SecretStr | None = None
    gemini_api_key: SecretStr | None = None
    openai_api_key: SecretStr | None = None
    typesafe_api_key: SecretStr | None = None

    # User access control
    users: list[UserIdentityConfig] = Field(default_factory=list)
    allowed_user_ids: list[int] = Field(default_factory=list)
    developer_chat_id: int | None = None

    # Image generation
    image_generation_backend: Literal["openai", "gemini", "mock"] | None = None
    openai_image: OpenAIImageConfig = Field(default_factory=OpenAIImageConfig)
    gemini_image: GeminiImageConfig = Field(default_factory=GeminiImageConfig)

    # Video generation. Defaults to Gemini Omni Flash when GEMINI_API_KEY is set.
    video_generation_backend: Literal["gemini_omni", "mock"] | None = None
    gemini_omni_video: GeminiOmniVideoConfig = Field(
        default_factory=GeminiOmniVideoConfig
    )

    # Model configuration
    model: str = "gemini/gemini-helium"
    embedding_model: str = "gemini/gemini-embedding-001"
    embedding_dimensions: int = 1536
    # Optional explicit embedding provider selection. When None, the provider is
    # inferred from the embedding_model name (e.g. "gemini/" prefix, local path).
    # Set to "openai" to use any OpenAI-compatible embeddings endpoint, in which
    # case embedding_model is sent to the API verbatim.
    embedding_provider: Literal["gemini", "openai", "sentence_transformer"] | None = (
        None
    )
    # Base URL for an OpenAI-compatible embeddings endpoint (e.g. OpenRouter:
    # "https://openrouter.ai/api/v1"). Only used when embedding_provider == "openai".
    embedding_base_url: str | None = None
    # API key for the OpenAI-compatible embeddings endpoint. Falls back to
    # openai_api_key / OPENAI_API_KEY when unset.
    embedding_api_key: SecretStr | None = None

    # Storage paths
    database_url: str = "sqlite+aiosqlite:///family_assistant.db"
    server_url: str = "http://localhost:8000"
    document_storage_path: str = "/mnt/data/files"
    attachment_storage_path: str = "/mnt/data/mailbox/attachments"
    mailbox_raw_dir: str | None = None  # Directory for saving raw email requests
    # The shared workspace: files the workspace_* tools read and write, and
    # which AI workers mount.
    shared_workspace_path: str = "/workspace"
    chat_attachment_storage_path: str | None = (
        None  # Falls back to attachment_config.storage_path
    )

    # Weather integration
    willyweather_api_key: SecretStr | None = None
    willyweather_location_id: int | None = None

    # Debug flags
    debug_llm_messages: bool = False
    dev_mode: bool = False

    # Authentication
    oidc: OIDCConfig = Field(default_factory=OIDCConfig)

    # Service profiles
    default_service_profile_id: str = "default_assistant"
    service_profiles: list[ServiceProfile] = Field(default_factory=list)
    default_profile_settings: DefaultProfileSettings = Field(
        default_factory=DefaultProfileSettings
    )
    # Instances of each plugin (family_assistant.plugins), by instance name.
    plugins: PluginsConfig = Field(default_factory=PluginsConfig)
    # Tool policy rules injected into *every* profile's policy engine, regardless
    # of the profile's own tools_policy (which otherwise replaces the defaults
    # wholesale). Use this for tools that must be available in all contexts, such
    # as report_technical_problem. Operator policy can still override these.
    global_tools_policy: ToolPolicyConfig | None = None
    taint_policy: TaintPolicyConfig = Field(default_factory=TaintPolicyConfig)
    tool_call_review: ToolCallReviewConfig | None = None

    # Feature configurations
    calendar_config: CalendarConfig = Field(default_factory=CalendarConfig)
    pwa_config: PWAConfig = Field(default_factory=PWAConfig)
    apns: ApnsConfig = Field(default_factory=ApnsConfig)
    google_integration: GoogleIntegrationConfig = Field(
        default_factory=GoogleIntegrationConfig
    )
    link_integration: LinkIntegrationConfig = Field(
        default_factory=LinkIntegrationConfig
    )
    chatgpt_plan: ChatGPTPlanConfig = Field(default_factory=ChatGPTPlanConfig)
    gemini_live_config: GeminiLiveConfig = Field(default_factory=GeminiLiveConfig)
    mcp_config: MCPConfig = Field(default_factory=MCPConfig)
    mcp_adapter: MCPAdapterConfig = Field(default_factory=MCPAdapterConfig)
    indexing_pipeline_config: IndexingPipelineConfig = Field(
        default_factory=IndexingPipelineConfig
    )
    attachment_config: AttachmentConfig = Field(default_factory=AttachmentConfig)
    email_intake: EmailIntakeConfig = Field(default_factory=EmailIntakeConfig)
    event_system: EventSystemConfig = Field(default_factory=EventSystemConfig)
    message_batching_config: MessageBatchingConfig = Field(
        default_factory=MessageBatchingConfig
    )
    keychute_config: KeychuteConfig = Field(default_factory=KeychuteConfig)
    # Settings for turns on a `runtime: "claude_code"` tier.
    claude_code: ClaudeAgentConfig = Field(default_factory=ClaudeAgentConfig)
    browser_handoff_config: BrowserHandoffConfig = Field(
        default_factory=BrowserHandoffConfig
    )
    # Operator-configured authenticated browsing capabilities, keyed by the
    # stable site id the high-level tool takes. Empty by default: a deployment
    # that configures none has the feature switched off entirely.
    authenticated_sites: dict[str, AuthenticatedSiteConfig] = Field(
        default_factory=dict
    )
    notes_config: NotesConfig = Field(default_factory=NotesConfig)
    memory_config: MemoryConfig = Field(default_factory=MemoryConfig)
    skills_config: SkillsConfig = Field(default_factory=SkillsConfig)
    mqtt_config: MQTTConfig = Field(default_factory=MQTTConfig)
    ucp_config: UCPConfig = Field(default_factory=UCPConfig)

    # LLM parameters (pattern -> parameters mapping)
    # ast-grep-ignore: no-dict-any - LLM params are provider-specific and genuinely arbitrary
    llm_parameters: dict[str, dict[str, Any]] = Field(default_factory=dict)

    # Named model recipes profiles select with `processing_config.model_tier`.
    model_tiers: dict[str, ModelTierConfig] = Field(default_factory=dict)

    # The Auto classifier that picks a tier per request for profiles whose
    # `processing_config.model_selection` is `auto`.
    model_routing: ModelRoutingConfig = Field(default_factory=ModelRoutingConfig)
    decision_model: DecisionModelConfig = Field(default_factory=DecisionModelConfig)

    # Live model experiments; see docs/design/live-model-experiments.md.
    experiments: list[ExperimentConfig] = Field(default_factory=list)

    conversation_summaries: ConversationSummaryConfig = Field(
        default_factory=ConversationSummaryConfig
    )

    conversation_threads: ConversationThreadsConfig = Field(
        default_factory=ConversationThreadsConfig
    )

    @model_validator(mode="after")
    def validate_conversation_summaries_name_a_model(self) -> AppConfig:
        """Enabled summaries need a model, or every sweep fails the same way."""
        if (
            self.conversation_summaries.enabled
            and not self.conversation_summaries.model.model
        ):
            msg = (
                "conversation_summaries.enabled is true but "
                "conversation_summaries.model names no model. Set its provider "
                "and model, or disable it."
            )
            raise ValueError(msg)
        return self

    def resolve_decision_target(
        self, task: DecisionTask
    ) -> ResolvedDecisionTarget | None:
        """Concrete decision model endpoint for *task*, or ``None`` if off/unconfigured."""
        dm = self.decision_model
        task_cfg = dm.task_config(task)
        if isinstance(task_cfg, DecisionTaskConfig) and not task_cfg.enabled:
            return None
        if (
            isinstance(task_cfg, (DecisionFilterConfig, CameraFrameJudgeConfig))
            and task_cfg.mode == "off"
        ):
            return None

        has_typesafe_key = self.typesafe_api_key is not None and bool(
            self.typesafe_api_key.get_secret_value()
        )
        default_provider: DecisionProvider | None = dm.provider or (
            "typesafe" if has_typesafe_key else None
        )
        provider: DecisionProvider | None = task_cfg.provider or default_provider
        if provider is None:
            return None

        inherits_default = provider == default_provider
        model = (
            task_cfg.model
            or (dm.model if inherits_default else None)
            or DEFAULT_DECISION_MODELS[provider]
        )
        api_key = (
            task_cfg.api_key
            or (dm.api_key if inherits_default else None)
            or (
                self.typesafe_api_key if provider == "typesafe" else self.gemini_api_key
            )
        )
        if api_key is None or not api_key.get_secret_value():
            return None

        base_url = task_cfg.base_url or (dm.base_url if inherits_default else None)
        return ResolvedDecisionTarget(
            provider=provider,
            model=model,
            api_key=api_key,
            base_url=base_url,
        )

    @model_validator(mode="after")
    def validate_model_routing_names_a_classifier(self) -> AppConfig:
        """A classifier that is switched on has to say what runs it.

        Discovering the omission on the first routed turn would produce a run
        of `error` outcomes that look like a provider problem rather than a
        configuration one.
        """
        if (
            self.model_routing.mode != "off"
            and not self.model_routing.classifier.model
            and self.resolve_decision_target("model_routing") is None
        ):
            msg = (
                f"model_routing.mode is '{self.model_routing.mode}' but "
                "model_routing.classifier names no model. Set the classifier's "
                "provider and model, or set mode to 'off'."
            )
            raise ValueError(msg)
        return self

    @field_validator("model_tiers")
    @classmethod
    def validate_model_tier_names(
        cls, v: dict[str, ModelTierConfig]
    ) -> dict[str, ModelTierConfig]:
        invalid = sorted(name for name in v if not _TIER_NAME_PATTERN.match(name))
        if invalid:
            msg = (
                f"Invalid model tier name(s): {', '.join(invalid)}. Tier names "
                "must start with a lowercase letter and contain only lowercase "
                "letters, digits and underscores."
            )
            raise ValueError(msg)
        return v

    # Logging configuration
    logging: LoggingConfig = Field(default_factory=LoggingConfig)

    # Server port (optional, defaults to 8000)
    server_port: int = 8000

    # Prometheus metrics exporter. Served on a port of its own rather than as a
    # route on the main app, which an Ingress publishes to the internet in its
    # entirety -- see docs/design/prometheus-metrics.md.
    #
    # Off by default, and loopback-only when switched on. The endpoint carries
    # token spend, model line-up and error rates and has no authentication of
    # its own, so a deployment that wants it reachable from a scraper says so
    # explicitly. Getting this wrong then breaks scraping, which is visible and
    # gets fixed, rather than publishing the data, which is not.
    metrics_enabled: bool = False
    metrics_port: int = 9090
    metrics_bind_host: str = "127.0.0.1"

    # Number of in-process TaskWorker instances to run concurrently.
    # Multiple workers are required so a handler that parks waiting on an
    # in-process future (e.g. a confirmation-gated delegated profile run) can be
    # unblocked by a sibling worker servicing the task that resolves it. Workers
    # are in-process only: they share in-memory futures and registries within a
    # single event loop and cannot span processes.
    task_worker_count: int = Field(default=2, ge=1)

    # Number of additional in-process TaskWorker instances reserved for
    # interactive work. A reserved worker claims only tasks in the interactive
    # lane, and never a handler that parks on another queued task, so a burst of
    # background work on the general workers cannot delay a reminder or a
    # confirmation. Set to 0 to run general workers only.
    reserved_task_worker_count: int = Field(default=1, ge=0)

    # How many background LLM turns (delegated runs) may run at once. They run
    # outside the task workers, so this bounds model and tool load rather than
    # worker capacity; a run that finds no room waits and tries again shortly.
    max_background_turns: int = Field(default=4, ge=1)

    # Attachment selection thresholds (global)
    attachment_selection_threshold: int = 3  # Trigger selection when > this many
    max_response_attachments: int = 6  # Max attachments per response

    @model_validator(mode="after")
    def validate_metrics_port_is_not_the_application_port(self) -> AppConfig:
        """Reject a metrics port that collides with the application's.

        The exporter binds synchronously during startup, before the Uvicorn
        task scheduled just before it gets to run. On a collision Uvicorn is
        the one that fails to bind, and it does so inside a background task
        nobody observes, leaving a process that is up and serving metrics
        while the API it exists to serve is gone. Failing here instead turns
        a silent half-outage into a startup error naming the setting.
        """
        if self.metrics_enabled and self.metrics_port == self.server_port:
            msg = (
                f"metrics_port ({self.metrics_port}) must differ from server_port "
                f"({self.server_port}): the exporter and the application cannot "
                f"share a port, and the application is the one that loses."
            )
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def validate_experiments(self) -> AppConfig:
        """Arms and tiers name configured tiers, and no turn is in two experiments.

        Whether each named profile exists, and each arm is a tier it can
        actually run on, is checked when the profiles are built: the loader
        validates intermediate configs whose ``service_profiles`` is only the
        operator's list, before it merges in the shipped profiles by id.
        """
        ids = [experiment.id for experiment in self.experiments]
        if len(ids) != len(set(ids)):
            msg = f"Experiment ids must be unique: {', '.join(ids)}."
            raise ValueError(msg)
        # (profile, covered tier) -> experiment; ``None`` is "nobody chose".
        enrolled: dict[tuple[str, str | None], str] = {}
        for experiment in self.experiments:
            unknown_tiers = sorted(
                (set(experiment.arms) | set(experiment.tiers)) - set(self.model_tiers)
            )
            if unknown_tiers:
                msg = (
                    f"Experiment '{experiment.id}' names tiers that are not "
                    f"model tiers: {', '.join(unknown_tiers)}."
                )
                raise ValueError(msg)
            remote = sorted(
                profile.id
                for profile in self.service_profiles
                if profile.remote_a2a and profile.id in experiment.profiles
            )
            if remote:
                msg = (
                    f"Experiment '{experiment.id}' names remote profiles, whose "
                    f"turns run elsewhere and cannot be assigned an arm: "
                    f"{', '.join(remote)}."
                )
                raise ValueError(msg)
            if not experiment.enabled:
                continue
            covered: list[str | None] = list(experiment.tiers) or [None]
            for profile_id in experiment.profiles:
                for tier in covered:
                    other = enrolled.setdefault((profile_id, tier), experiment.id)
                    if other != experiment.id:
                        scope = f"tier '{tier}'" if tier else "unchosen turns"
                        msg = (
                            f"Profile '{profile_id}' has two enabled experiments "
                            f"on {scope}: '{other}' and '{experiment.id}'."
                        )
                        raise ValueError(msg)
        return self

    def experiments_for_profile(self, profile_id: str) -> list[ExperimentConfig]:
        """The enabled experiments *profile_id* is enrolled in."""
        return [
            experiment
            for experiment in self.experiments
            if experiment.enabled and profile_id in experiment.profiles
        ]

    def experiment_for_turn(
        self, profile_id: str, *, tier: str | None, chosen: bool
    ) -> ExperimentConfig | None:
        """The enabled experiment covering a turn of *profile_id* on *tier*.

        An experiment naming the tier wins over one on unchosen turns, which
        only sees a turn nobody chose a tier for.
        """
        experiments = self.experiments_for_profile(profile_id)
        named = next((e for e in experiments if tier in e.tiers), None)
        if named is not None or chosen:
            return named
        return next((e for e in experiments if not e.tiers), None)

    @model_validator(mode="after")
    def validate_model_tier_slash_commands_are_unique(self) -> AppConfig:
        """Reject a tier command that another command already answers to.

        A chat surface dispatches a leading ``/word`` by looking it up, so two
        configurations claiming one word means whichever the lookup finds first
        wins and the other silently never runs. A tier command and a profile
        command mean different things -- pick the intelligence for this message
        versus pick the agent -- so a collision between them is the same
        ambiguity, not a resolvable precedence. The bot's own commands are in
        the same namespace and are registered ahead of both, so claiming one of
        those is the same defect with a guaranteed loser.

        Compared on the normalised command, since that is what dispatch keys on:
        ``/Deep`` and ``/deep`` are one word to Telegram, not two.
        """
        owners: dict[str, str] = {}
        for tier_name, tier in self.model_tiers.items():
            if tier.slash_command is None:
                continue
            command = normalize_slash_command(tier.slash_command)
            _reject_built_in_slash_command(f"Model tier {tier_name!r}", command)
            existing = owners.get(command)
            if existing is not None:
                msg = (
                    f"Model tiers {existing!r} and {tier_name!r} both use "
                    f"slash_command {tier.slash_command!r}. A command names one "
                    "thing to run."
                )
                raise ValueError(msg)
            owners[command] = tier_name

        for profile in self.service_profiles:
            for raw_command in profile.slash_commands:
                command = normalize_slash_command(raw_command)
                _reject_built_in_slash_command(f"Profile {profile.id!r}", command)
                tier_name = owners.get(command)
                if tier_name is not None:
                    msg = (
                        f"Profile {profile.id!r} uses slash command "
                        f"{raw_command!r}, which model tier {tier_name!r} also "
                        "claims. A tier command selects the intelligence for one "
                        "message and a profile command selects the agent, so one "
                        "word cannot mean both."
                    )
                    raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def validate_excluded_global_tools_are_granted(self) -> AppConfig:
        """Reject an exclusion that withholds nothing.

        `excluded_global_tools` exists to take a globally granted tool away from a
        profile that must hold no privileges. A name that no global rule grants
        withholds nothing — whether it is a typo or a tool that was never global —
        and the generated matcher silently matches nothing, leaving the grant it
        was meant to remove in place. For a profile processing untrusted input
        that is a security control that reads as configured and does nothing, so
        it fails at startup instead.

        Only enforced against name-based global rules that can actually confer
        access. A rule matching by tag or MCP server could still grant the named
        tool, and this cannot tell, so a policy containing one of those is left
        alone rather than risking a false rejection. A `deny` rule is the reverse
        error: counting the names it denies as granted would let an exclusion
        matching only that deny validate while withholding nothing, which is the
        no-op this exists to reject. `confirm` counts as granted, since a tool
        reachable behind a confirmation is still reachable.

        Names are glob patterns on both sides, because `ToolMatcher.matches`
        resolves them with `fnmatchcase`. Comparing them as literals would reject
        a working config -- a grant of `read_*` excluded as `read_text_attachment`,
        or the reverse -- and refusing to start is a worse failure than the no-op
        this guards against. When both sides are patterns, neither matches the
        other's literal text even where their match sets overlap (`read_*` and
        `*_attachment` meet on `read_text_attachment`), so such a pair is left
        alone: deciding whether two globs can intersect is not worth doing to
        reach a stricter answer than "cannot tell".
        """
        if self.global_tools_policy is None:
            granted: set[str] = set()
            has_unanalysable_rule = False
        else:
            granting_rules = [
                rule
                for rule in self.global_tools_policy.rules
                if rule.decision is not ToolPolicyDecision.DENY
            ]
            granted = {
                name for rule in granting_rules for name in (rule.match.names or ())
            }
            has_unanalysable_rule = any(
                rule.match.names is None for rule in granting_rules
            )
        if has_unanalysable_rule:
            return self

        for profile in self.service_profiles:
            ineffective = sorted(
                excluded
                for excluded in set(profile.excluded_global_tools)
                # Either direction counts: the exclusion may be the pattern and
                # the grant concrete, or the other way round. Overlap in either
                # sense means the two rules can meet on a real tool.
                if not any(
                    fnmatchcase(grant, excluded)
                    or fnmatchcase(excluded, grant)
                    or (_is_glob(grant) and _is_glob(excluded))
                    for grant in granted
                )
            )
            if ineffective:
                msg = (
                    f"Profile {profile.id!r} excludes global tool(s) "
                    f"{', '.join(ineffective)}, which global_tools_policy does not "
                    "grant, so the exclusion withholds nothing. Remove the entry, "
                    "or correct it to one of: "
                    f"{', '.join(sorted(granted)) or '(none granted)'}."
                )
                raise ValueError(msg)
        return self

    def _globally_granted_tool_names(
        self, known_tools: frozenset[str]
    ) -> frozenset[str]:
        """Tool names `global_tools_policy` confers on every profile.

        A glob is expanded against the tool registry rather than skipped. A
        global grant lands in a layer a profile's own policy cannot refuse, so a
        grant of `get_*` reaches an authenticated profile exactly as a literal
        name does; leaving it out would let the widest kind of grant be the one
        the check never sees.
        """
        if self.global_tools_policy is None:
            return frozenset()
        granted: set[str] = set()
        for rule in self.global_tools_policy.rules:
            if rule.decision is ToolPolicyDecision.DENY:
                continue
            for name in rule.match.names or ():
                if _is_glob(name):
                    granted.update(
                        tool for tool in known_tools if fnmatchcase(tool, name)
                    )
                else:
                    granted.add(name)
        return frozenset(granted)

    def _unanalysable_global_grants(self) -> list[str]:
        """Global granting rules whose reach cannot be decided statically.

        Argument-only grants have no bounded set of tool names.
        A tag or MCP-server matcher grants by a property the registry supplies
        at runtime, so which tools it hands an authenticated profile is not
        knowable here. Since those grants outrank the profile's own policy, the
        honest answer is to refuse the site configuration rather than to
        validate a surface that may be wider than it looks.
        """
        if self.global_tools_policy is None:
            return []
        return [
            (rule.description or f"rule {index}")
            for index, rule in enumerate(self.global_tools_policy.rules)
            if rule.decision is not ToolPolicyDecision.DENY
            and (
                not rule.match.names
                or rule.match.tags_all
                or rule.match.tags_any
                or rule.match.mcp_server_ids
            )
        ]

    @model_validator(mode="after")
    def validate_authenticated_sites(self) -> AppConfig:
        """Reject an authenticated site whose profiles are not bounded.

        Pointing a site at the shipped `browser_profile` is a configuration
        error rather than a silent widening: that profile grants `browser_exec`,
        receives the globally granted tools, and delegates without a pin. The
        check is the profile's *effective* surface and is mechanical -- see
        :mod:`family_assistant.tools.authenticated_site_surface` -- so a rule it
        cannot analyse statically fails closed.
        """
        if not self.authenticated_sites:
            return self

        if (
            self.browser_handoff_config.enabled
            and not self.browser_handoff_config.service_url
        ):
            raise ValueError(
                "Authenticated sites require browser_handoff_config.service_url"
            )

        # Deferred: the tool table lives in `family_assistant.tools`, which
        # imports far more than a configuration model should at import time.
        from family_assistant.tools.authenticated_site_surface import (  # noqa: PLC0415
            admissible_tools,
            surface_violations,
        )
        from family_assistant.tools.catalog import (  # noqa: PLC0415
            LOCAL_TOOL_METADATA_BY_NAME,
        )

        unanalysable = self._unanalysable_global_grants()
        if unanalysable:
            msg = (
                "global_tools_policy grants tools without explicit names, or by tag or MCP server "
                f"({', '.join(unanalysable)}), which outranks an authenticated "
                "browser profile's own policy and cannot be checked against the "
                "admissible tool set. Configuring an authenticated site with "
                "such a rule in place would validate a surface that may be "
                "wider than it looks; name the tools instead."
            )
            raise ValueError(msg)

        admissible = admissible_tools(LOCAL_TOOL_METADATA_BY_NAME)
        globally_granted = self._globally_granted_tool_names(
            frozenset(LOCAL_TOOL_METADATA_BY_NAME)
        )
        profiles_by_id = {profile.id: profile for profile in self.service_profiles}

        for site_id, site in sorted(self.authenticated_sites.items()):
            missing_callers = sorted(set(site.caller_profiles) - set(profiles_by_id))
            if missing_callers:
                msg = (
                    f"Authenticated site {site_id!r} names caller profile(s) "
                    f"{', '.join(missing_callers)}, which do not exist."
                )
                raise ValueError(msg)

            for role, profile_id, pinned_target in (
                ("browser_profile", site.browser_profile, site.visual_profile),
                ("visual_profile", site.visual_profile, None),
            ):
                profile = profiles_by_id.get(profile_id)
                if profile is None:
                    msg = (
                        f"Authenticated site {site_id!r} names {role} "
                        f"{profile_id!r}, which is not a configured service profile."
                    )
                    raise ValueError(msg)
                if profile.remote_a2a is not None:
                    raise ValueError(
                        f"Authenticated site {site_id!r} requires local browser roles; "
                        f"{profile_id!r} configures remote_a2a."
                    )
                violations = surface_violations(
                    tools_policy=profile.tools_policy,
                    operator_tools_policy=profile.operator_tools_policy,
                    excluded_global_tools=frozenset(profile.excluded_global_tools),
                    excluded_context_providers=frozenset(
                        profile.processing_config.excluded_context_providers
                    ),
                    include_aggregated_context=(
                        profile.processing_config.include_aggregated_context
                    ),
                    globally_granted_tools=globally_granted,
                    admissible=admissible,
                    pinned_delegation_target=pinned_target,
                )
                if violations:
                    detail = "; ".join(violations)
                    msg = (
                        f"Authenticated site {site_id!r} cannot use {role} "
                        f"{profile_id!r}: {detail}."
                    )
                    raise ValueError(msg)
                if (
                    role == "browser_profile"
                    and profile.tools_config.async_delegation_enabled
                ):
                    msg = (
                        f"Authenticated site {site_id!r} browser profile {profile_id!r} "
                        "must disable async_delegation_enabled so visual delegation "
                        "finishes within the authenticated session lifetime."
                    )
                    raise ValueError(msg)
                allowed_sources = profile.processing_config.allowed_delegation_sources
                required_sources = (
                    set(site.caller_profiles)
                    if role == "browser_profile"
                    else {site.browser_profile}
                )
                if allowed_sources is not None:
                    rejected_sources = sorted(required_sources - set(allowed_sources))
                    if rejected_sources:
                        msg = (
                            f"Authenticated site {site_id!r} {role} {profile_id!r} "
                            "must accept allowed_delegation_sources from "
                            f"{', '.join(rejected_sources)}."
                        )
                        raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def validate_memory_contribution_implies_reading(self) -> AppConfig:
        """Reject a profile configured to contribute to memory but not read it.

        Contribution feeds a profile's conversations to the curator, which then
        writes entries the profile itself cannot see. That is a profile
        teaching a notebook it is not allowed to open: it can neither honour
        what it taught nor be corrected by it, and nothing reports the
        asymmetry at runtime. The design makes reading the prerequisite, so the
        contradiction is a startup error rather than a silent oddity.

        Raises:
            ValueError: naming every profile with the combination.
        """
        offenders = sorted(
            profile.id
            for profile in self.service_profiles
            if profile.processing_config.memory_contribute
            and not profile.processing_config.memory_read
        )
        if offenders:
            raise ValueError(
                f"Profile(s) {', '.join(offenders)} set memory_contribute "
                "without memory_read. Contributing to the household's memory "
                "requires reading it: set memory_read: true, or turn "
                "memory_contribute off."
            )
        return self

    def effective_memory_read(self, profile: ServiceProfile) -> bool:
        """Whether this profile actually reads the household's memory.

        The one place the master switch meets a profile's own setting.
        ``memory_config.enabled: false`` is documented as turning the whole
        mechanism off for every profile at once, and that is only true if every
        consumer of ``memory_read`` -- the profile's note read policy, the
        withholding of the memory-writing tools, the ``memory_read`` its
        running service advertises -- asks here rather than reading the profile
        field directly. The raw fields keep their meaning for validation: a
        profile that contributes without reading is still a startup error
        however the switch is set, so turning the mechanism back on cannot
        surface a contradiction that startup would have rejected.
        """
        return self.memory_config.enabled and profile.processing_config.memory_read

    def effective_memory_contribute(self, profile: ServiceProfile) -> bool:
        """Whether this profile's conversations actually feed the curator.

        The contribution half of :meth:`effective_memory_read`. Note that the
        *recorded* enablement moments are deliberately not derived from this:
        the master switch pauses the mechanism without discarding what a
        contributing profile has already established, so turning it back on
        resumes from the moment it had.
        """
        return (
            self.memory_config.enabled and profile.processing_config.memory_contribute
        )

    @model_validator(mode="after")
    def validate_user_identity_uniqueness(self) -> AppConfig:
        user_ids: set[str] = set()
        oidc_emails: dict[str, str] = {}
        oidc_subjects: dict[str, str] = {}
        telegram_user_ids: dict[int, str] = {}
        email_senders: dict[str, str] = {}
        email_recipients: dict[str, str] = {}

        def add_unique(
            mapping: dict[Any, str],
            value: Any,  # noqa: ANN401 - helper validates heterogeneous identity keys
            user_id: str,
            label: str,
        ) -> None:
            existing_user_id = mapping.get(value)
            if existing_user_id is not None and existing_user_id != user_id:
                msg = (
                    f"{label} {value!r} is configured for both "
                    f"{existing_user_id!r} and {user_id!r}"
                )
                raise ValueError(msg)
            mapping[value] = user_id

        for user in self.users:
            if user.id in user_ids:
                msg = f"Duplicate user id {user.id!r}"
                raise ValueError(msg)
            user_ids.add(user.id)
            for email in user.oidc.emails:
                add_unique(oidc_emails, email, user.id, "OIDC email")
            for subject in user.oidc.subjects:
                add_unique(oidc_subjects, subject, user.id, "OIDC subject")
            for telegram_user_id in user.telegram.user_ids:
                add_unique(
                    telegram_user_ids,
                    telegram_user_id,
                    user.id,
                    "Telegram user id",
                )
            for sender in user.email_intake.sender_addresses:
                add_unique(email_senders, sender, user.id, "Email sender")
            for recipient in user.email_intake.recipient_addresses:
                add_unique(email_recipients, recipient, user.id, "Email recipient")

        return self

    @field_validator("attachment_storage_path", "document_storage_path")
    @classmethod
    def _normalize_storage_path(cls, value: str) -> str:
        """Anchor storage paths to a stable absolute directory at load time.

        Email-attachment ``storage_path`` values are persisted relative to
        ``attachment_storage_path``. If the config value itself were left
        relative, ``AttachmentRegistry`` would resolve it against whatever
        cwd the worker process had at startup — a later restart from a
        different directory would re-anchor the mailbox root and every
        stored relative path would point to the wrong place.

        To make the result stable across restarts regardless of cwd:

        - Absolute values are returned unchanged.
        - Relative values are anchored to the first YAML config file's
          directory (the deployment-owned, restart-invariant location).
          ``settings_customise_sources`` populates
          ``_yaml_files_ctx`` when ``AppConfig`` is constructed via
          ``yaml_source_context`` (production load path).
        - When no YAML context is available (tests, ad-hoc scripts),
          fall back to ``os.path.abspath`` — same cwd-dependent behavior
          as before, but warned about by the caller environment since
          there's no stable anchor to substitute.
        """
        if not value:
            return value
        path = Path(value)
        if path.is_absolute():
            return str(path)
        yaml_files = cls._yaml_files_ctx.get()
        if yaml_files:
            config_dir = Path(yaml_files[0]).resolve().parent
            return str(config_dir / path)
        return os.path.abspath(value)

    @property
    def tools_config(self) -> ToolsConfig:
        """Operational tool configuration from default_profile_settings."""
        return self.default_profile_settings.tools_config
