from __future__ import annotations

import asyncio
import contextlib
import copy
import functools
import logging
import os
import signal
import sys
from asyncio import subprocess as asyncio_subprocess
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from zoneinfo import ZoneInfo

import httpx
import uvicorn

# Import Embedding interface/clients
from family_assistant import embeddings
from family_assistant.a2a.attachments import A2AAttachmentTransfer
from family_assistant.config_models import (
    DEFAULT_REMOTE_MAX_ASYNC_SECONDS,
    AppConfig,  # Used at runtime
    ProcessingConfig,  # Used at runtime
    RetryConfig,  # Used at runtime
    RetryModelConfig,  # Used at runtime
    mcp_servers_for_runtime,
)
from family_assistant.config_models import (  # Used at runtime
    CalendarConfig as PydanticCalendarConfig,
)
from family_assistant.context_providers import (
    KnownUsersContextProvider,
    NotesContextProvider,
)
from family_assistant.conversation_summaries import (
    CONVERSATION_SUMMARY_PROMPT_KEY,
    CONVERSATION_SUMMARY_SWEEP_TASK_ID,
    CONVERSATION_SUMMARY_SWEEP_TASK_TYPE,
    ConversationSummarizer,
    make_conversation_summary_sweep_handler,
)
from family_assistant.email_intake.actions import (
    EMAIL_INTAKE_ACTION_TASK_TYPE,
    handle_email_intake_action,
)
from family_assistant.email_intake.outbound import (
    EmailChatInterface,
    MailgunOutboundEmailClient,
)
from family_assistant.embeddings import (
    EmbeddingGenerator,
    GoogleEmbeddingGenerator,
    OpenAIEmbeddingGenerator,
)
from family_assistant.events.indexing_source import IndexingSource
from family_assistant.events.mcp_source import MCPEventSource, is_http_mcp_server
from family_assistant.events.processor import EventProcessor
from family_assistant.events.webhook_source import WebhookEventSource

# Import the whole storage module for task queue functions etc.
# --- NEW: Import ContextProvider and its implementations ---
from family_assistant.indexing.document_indexer import DocumentIndexer
from family_assistant.indexing.email_indexer import EmailIndexer
from family_assistant.indexing.message_history_indexer import (
    enqueue_message_history_backfill_task,
    handle_index_message_history_batch,
)
from family_assistant.indexing.notes_indexer import NotesIndexer
from family_assistant.indexing.tasks import handle_embed_and_store_batch
from family_assistant.interfaces import ChatDeliveryError
from family_assistant.llm.antigravity_egress import (
    EGRESS_CREDENTIAL_ROTATION_INTERVAL_MINUTES,
    EGRESS_CREDENTIAL_ROTATION_TASK_ID,
    EGRESS_CREDENTIAL_ROTATION_TASK_TYPE,
    StoredGitHubCredentials,
    make_egress_credential_rotation_handler,
    stored_github_credentials,
)
from family_assistant.llm.call_context import Workload
from family_assistant.llm.connections import ProviderConnections
from family_assistant.llm.factory import LLMClientFactory
from family_assistant.llm.model_routing import (
    MODEL_ROUTING_PROMPT_KEY,
    JevModelRouter,
    ModelRouter,
    TierRouter,
    validate_routing_prompt_renders,
)
from family_assistant.llm.model_selection import ModelTierEligibility
from family_assistant.llm.model_tiers import (
    models_in_chain,
    resolve_antigravity_tier_client_config,
    resolve_claude_agent_model,
    resolve_entry_client_config,
    resolve_entry_model_parameters,
    resolve_profile_llm_model,
    resolve_tier_client_config,
    validate_profile_model_tier,
)
from family_assistant.llm.providers.google_genai_client import (
    is_antigravity_model,
    is_interactions_agent_model,
)
from family_assistant.llm.typesafe import JevClient
from family_assistant.memory.review import make_memory_review_handler
from family_assistant.memory.sweep import (
    MEMORY_REVIEW_SWEEP_TASK_ID,
    MEMORY_REVIEW_SWEEP_TASK_TYPE,
    MEMORY_REVIEW_TASK_TYPE,
    make_memory_review_sweep_handler,
)
from family_assistant.observability.exporter import start_metrics_exporter
from family_assistant.observability.metrics import record_task_queue_state
from family_assistant.paths import PACKAGE_ROOT
from family_assistant.plugins.base import PluginStartupContext
from family_assistant.plugins.registry import plugin_task_handlers
from family_assistant.plugins.runtime import PluginRuntime, withheld_profile_tools
from family_assistant.processing import (
    DelegatableService,
    ProcessingService,
    ProcessingServiceConfig,
)
from family_assistant.processing.background_turns import BackgroundTurnRunner
from family_assistant.processing.claude_agent_loop import (
    CLAUDE_CODE_OAUTH_TOKEN_ENV,
    build_claude_agent_loop,
    probe_claude_code,
)
from family_assistant.processing.claude_agent_loop import (
    ClientFactory as ClaudeAgentClientFactory,
)
from family_assistant.processing.delegation_turns import RunningDelegationTurns
from family_assistant.processing.history_relevance import (
    JevTurnRelevance,
    TurnRelevance,
)
from family_assistant.processing.interactions_agent_service import (
    InteractionsAgentProcessingService,
)
from family_assistant.security.taint import SinkClass as RuntimeSinkClass
from family_assistant.security.taint import TaintMetadata, merge_taint_policy_config
from family_assistant.services.api_backend import (
    ApiBackend,
    ConnectedAccountTransport,
    HttpApiBackend,
)
from family_assistant.services.apns import APNsService, load_apns_auth_key
from family_assistant.services.attachment_registry import (
    AttachmentRegistry,
    AttachmentRegistryConfig,
)
from family_assistant.services.chatgpt_plan import ChatGPTPlanAuth
from family_assistant.services.confirmation_service import (
    CONFIRMATION_TOOL_EXECUTION_TASK_TYPE,
    ConfirmationService,
)
from family_assistant.services.confirmation_waiters import (
    ConfirmationResultWaiterRegistry,
)
from family_assistant.services.credential_encryption import CredentialEncryption
from family_assistant.services.effective_tool_registry import (
    build_effective_local_tool_registrations,
)
from family_assistant.services.google_provider import GOOGLE_PROVIDER
from family_assistant.services.link_provider import LINK_PROVIDER
from family_assistant.services.notification_dispatcher import NotificationDispatcher
from family_assistant.services.oauth_credentials import OAuthCredentialResolver
from family_assistant.services.oauth_integration_state import (
    OAuthIntegrationState,
    evaluate_oauth_integration_state,
    oauth_integration_configured,
)
from family_assistant.services.push_notification import PushNotificationService
from family_assistant.services.tool_call_review import ToolCallReviewer
from family_assistant.services.user_identity import UserIdentityResolver
from family_assistant.skills import NoteRegistry, load_skills_from_directory
from family_assistant.storage import init_db
from family_assistant.storage.base import create_engine_with_sqlite_optimizations
from family_assistant.storage.database import (
    Database,
    dispose_engine,
    set_engine_history_taint_epoch,
    set_engine_memory_limits,
)
from family_assistant.storage.events import EventSourceType
from family_assistant.storage.repositories.notes import NoteReadPolicy
from family_assistant.storage.tasks import TaskPriority
from family_assistant.task_worker import (
    SCHEDULE_AUTOMATION_ADVANCE_TASK_TYPE,
    ReindexDocumentPayload,
    TaskWorker,
    handle_attachment_cleanup,
    handle_completed_automation_cleanup,
    handle_confirmation_expiry,
    handle_confirmation_tool_execution,
    handle_llm_callback,
    handle_reindex_document,
    handle_script_execution,
    handle_stale_automation_cleanup,
    handle_system_error_log_cleanup,
    handle_system_event_cleanup,
    handle_voice_session_cleanup,
)
from family_assistant.task_worker import (
    handle_log_message as original_handle_log_message,
)
from family_assistant.tools.calendar import GOOGLE_CALENDAR_TOOL_REQUIRED_SCOPES
from family_assistant.tools.google_data import GOOGLE_TOOL_REQUIRED_SCOPES
from family_assistant.tools.infrastructure import (
    CompositeToolsProvider,
    LocalToolsProvider,
    PolicyEnforcingToolsProvider,
    TaintTrackingToolsProvider,
)
from family_assistant.tools.link_wallet import LINK_TOOL_REQUIRED_SCOPES
from family_assistant.tools.mcp import MCPToolsProvider
from family_assistant.tools.memory import MEMORY_WRITE_TOOL_NAMES
from family_assistant.tools.on_demand import OnDemandToolsView
from family_assistant.tools.policy import (
    MAX_POLICY_RULE_PRIORITY,
    PolicyEngine,
    PolicyRule,
    ToolMatcher,
    ToolPolicyConfig,
    ToolPolicyDecision,
)
from family_assistant.tools.threads import THREAD_TOOL_NAMES
from family_assistant.utils.logging_handler import setup_error_logging
from family_assistant.utils.scraping import PlaywrightScraper
from family_assistant.weather import WeatherService
from family_assistant.web.app_creator import configure_app_auth, create_app
from family_assistant.web.auth import AUTH_ENABLED
from family_assistant.web.mcp_adapter.config import require_authentication_for_adapter
from family_assistant.web.thread_turns import WebThreadTurnRunner
from family_assistant.web.web_confirmation_ui_manager import WebConfirmationUIManager

from .services.delegated_run_resumption import (
    DELEGATED_RUN_RESUMER,
    DelegatedRunResumer,
)
from .services.delegation_delivery import (
    DELEGATION_DELIVERY_TASK_TYPE,
    DELEGATION_WAKE_RESUMER,
    DelegationWakeResumer,
)
from .services.turn_resumption import TURN_RESUME_TASK_TYPE, TurnLeaseRegistry
from .telegram.service import TelegramService
from .telegram.turn_resumption import TELEGRAM_RESUMER, TelegramTurnResumer

if TYPE_CHECKING:
    import socket
    from collections.abc import Callable, Collection, Sequence
    from types import FrameType
    from wsgiref.simple_server import WSGIServer

    from fastapi import FastAPI
    from sqlalchemy.ext.asyncio import AsyncEngine

    from family_assistant.config_models import (
        ModelTierConfig,
        ServiceProfile,
    )
    from family_assistant.context_providers import ContextProvider
    from family_assistant.llm import LLMInterface
    from family_assistant.security.taint import SinkClass
    from family_assistant.storage.types import EventConditionEvaluatorConfig
    from family_assistant.tools.types import CalendarConfig as CalendarConfigDict
    from family_assistant.tools.types import MCPServerConfig, ToolExecutionContext

logger = logging.getLogger(__name__)


def _calendar_config_to_dict(
    pydantic_config: PydanticCalendarConfig,
) -> CalendarConfigDict:
    """Convert Pydantic CalendarConfig to TypedDict format for tool functions.

    ``model_dump`` leaves the CalDAV password as a ``SecretStr``, which the
    DAVClient would serialize as its mask rather than the password, so it is
    unwrapped here on the way into the untyped dict.
    """
    dumped = pydantic_config.model_dump(exclude_none=True)
    caldav = dumped.get("caldav")
    if isinstance(caldav, dict) and pydantic_config.caldav is not None:
        password = pydantic_config.caldav.password
        if password is not None:
            caldav["password"] = password.get_secret_value()
    return cast("CalendarConfigDict", dumped)


def _profile_calendar_config(
    profile_calendar_config: PydanticCalendarConfig | None,
    app_calendar_config: PydanticCalendarConfig,
) -> CalendarConfigDict:
    """The calendars a profile's tools, prompts and context all use.

    A profile naming its own calendar uses only that one, so its prompt context
    and its tool calls never disagree about which calendar it is looking at.
    """
    return _calendar_config_to_dict(profile_calendar_config or app_calendar_config)


# Helper function (can be moved to utils if used elsewhere)
def deep_merge_dicts(base_dict: dict, merge_dict: dict) -> dict:
    """Deeply merges merge_dict into base_dict."""
    result = copy.deepcopy(base_dict)
    for key, value in merge_dict.items():
        if isinstance(value, dict) and key in result and isinstance(result[key], dict):
            result[key] = deep_merge_dicts(result[key], value)
        else:
            result[key] = value
    return result


def _build_profile_policy_engine(
    profile_id: str,
    profile_tools_policy: ToolPolicyConfig | None,
    operator_tools_policy: ToolPolicyConfig | None,
    global_tools_policy: ToolPolicyConfig | None = None,
    excluded_global_tools: Sequence[str] | None = None,
    *,
    memory_read: bool = False,
    withheld_tools: Collection[str] = (),
) -> PolicyEngine:
    """Build a policy engine for a profile from explicit policy config.

    Automatically injects a synthetic self-delegation allow rule at the
    ``profile`` layer so that every profile can delegate to itself without
    confirmation.  Self-delegation is never a privilege escalation.

    Rules from ``global_tools_policy`` are injected at the same ``profile``
    layer so they apply to every profile regardless of the profile's own
    ``tools_policy`` (which otherwise replaces the shipped defaults wholesale).
    Operator policy still takes precedence over global rules.

    ``memory_read`` says whether the profile reads the household's memory. A
    profile that does not cannot write it either, so the memory-writing tools
    are withheld here rather than only refused when called: a tool that refuses
    every call it receives is a dead end advertised as a capability, and the
    model has no way to know it should have used ``add_or_update_note``.
    Fail-closed, so a caller that does not say leaves them out.

    ``withheld_tools`` are tools the profile cannot use here -- ones its
    plugin instances cannot serve (see ``withheld_profile_tools``), and the
    thread tools while threads are disabled -- withheld the same way.
    """
    if profile_tools_policy is None:
        msg = (
            f"Profile '{profile_id}' is missing tools_policy. "
            "Every runtime profile must define explicit tools_policy."
        )
        raise ValueError(msg)

    synthetic_rules: list[PolicyRule] = []

    # Withheld global tools are denied FIRST, in the same layer the global rules
    # are injected into. Both position and priority are load-bearing.
    #
    # Priority alone is not enough: MAX_POLICY_RULE_PRIORITY is also the highest
    # a configured global rule may declare, so a global allow at 99 ties with
    # this deny. Ties resolve on declaration order within a layer, so the deny
    # has to be declared before the rules it overrides -- appended after them, a
    # priority-99 global allow wins and the profile silently keeps a tool it
    # asked to give up.
    #
    # The layer matters too: the equivalent rule in a profile's own
    # `tools_policy` cannot work at any priority, because that policy lands in
    # the lower-ranked `defaults` layer. Operator policy still outranks this,
    # which is intended -- the operator's word stays final.
    if excluded_global_tools:
        synthetic_rules.append(
            PolicyRule(
                match=ToolMatcher(names=list(excluded_global_tools)),
                decision=ToolPolicyDecision.DENY,
                priority=MAX_POLICY_RULE_PRIORITY,
                description=(
                    f"Profile '{profile_id}' withholds these globally granted tools."
                ),
            )
        )

    # Same layer, same priority and the same reason for both: a deny declared
    # here is the only one a profile's own allow -- or a global grant -- cannot
    # outrank.
    if not memory_read:
        synthetic_rules.append(
            PolicyRule(
                match=ToolMatcher(names=list(MEMORY_WRITE_TOOL_NAMES)),
                decision=ToolPolicyDecision.DENY,
                priority=MAX_POLICY_RULE_PRIORITY,
                description=(
                    f"Profile '{profile_id}' does not read the household's memory, "
                    "so it cannot write it either."
                ),
            )
        )
    if withheld_tools:
        synthetic_rules.append(
            PolicyRule(
                match=ToolMatcher(names=sorted(withheld_tools)),
                decision=ToolPolicyDecision.DENY,
                priority=MAX_POLICY_RULE_PRIORITY,
                description=(
                    f"Profile '{profile_id}' has no plugin instance that can "
                    "serve these tools."
                ),
            )
        )

    synthetic_rules.append(
        PolicyRule(
            match=ToolMatcher(
                names=["delegate_to_service"],
                argument_equals={"target_service_id": profile_id},
            ),
            decision=ToolPolicyDecision.ALLOW,
            priority=50,
            description=f"Allow self-delegation for profile '{profile_id}'",
            advertise_conditional_grant=False,
        )
    )
    if global_tools_policy is not None:
        synthetic_rules.extend(global_tools_policy.rules)

    synthetic_policy = ToolPolicyConfig(rules=synthetic_rules)

    return PolicyEngine.from_layers(
        defaults=profile_tools_policy,
        profile=synthetic_policy,
        operator=operator_tools_policy,
    )


def delegation_sink_class(
    profile: ServiceProfile, default_model: str
) -> SinkClass | None:
    """The sink a ``delegate_to_service`` call to ``profile`` reaches.

    A profile that declares a ``taint_sink_class`` is classified as that sink.
    A profile served by this application's own LLM loop is not an egress: the
    delegate is seeded with the caller's taint, every tool it calls is gated
    under that taint, and its result taint folds back into the caller, so the
    handoff itself sends nothing anywhere the delegate's own sinks do not
    already account for. A remote A2A agent or a server-side Interactions API
    agent -- configured through ``antigravity_config``, named inline, inherited
    as the global default, or anywhere in the retry chain; a model tier cannot
    name one -- is outside that loop, so it declares nothing here and keeps the
    conservative tag-only classification.
    """
    declared = profile.processing_config.taint_sink_class
    if declared is not None:
        return declared
    processing_config = profile.processing_config
    retry_config = processing_config.retry_config
    retry_chain = (
        []
        if retry_config is None
        else [retry_config.primary, *filter(None, [retry_config.fallback])]
    )
    if (
        profile.remote_a2a
        or processing_config.antigravity_config is not None
        or (
            processing_config.model_tier is None
            and is_interactions_agent_model(
                processing_config.llm_model or default_model
            )
        )
        or models_in_chain(retry_chain, is_interactions_agent_model)
    ):
        return None
    return RuntimeSinkClass.USER_LOCAL


# Envoy Gateway keeps pooled upstream connections for up to an hour (Envoy's
# default cluster idle timeout). If uvicorn closes an idle connection first,
# Envoy can dispatch a request onto it as it closes and return a 503 that never
# reached the app; uvicorn's 5s default made that race routine. Outlasting the
# proxy's idle timeout leaves the close to the proxy.
UVICORN_KEEP_ALIVE_SECONDS = 3660


class ShutdownForwardingServer(uvicorn.Server):
    """A uvicorn server whose exit signal also starts the app's own shutdown.

    uvicorn replaces the process's SIGINT/SIGTERM handlers while it serves and
    re-raises the signal only once it has drained every connection. The chat
    streams that hold connections open close on the app's shutdown event, so
    without forwarding, the drain waits on the streams, the streams wait on the
    drain, and the process is killed with its turns still running instead of
    suspending them.
    """

    def __init__(
        self, config: uvicorn.Config, *, on_exit_signal: Callable[[str], None]
    ) -> None:
        """Must be constructed on the loop that will serve it."""
        super().__init__(config)
        self._on_exit_signal = on_exit_signal
        self._loop = asyncio.get_running_loop()

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        super().handle_exit(sig, frame)
        # A signal handler interrupts the loop between bytecodes; schedule the
        # callback rather than touching asyncio state from inside it.
        self._loop.call_soon_threadsafe(self._on_exit_signal, signal.Signals(sig).name)


class NullChatInterface:
    """A null chat interface for when Telegram service is not configured."""

    async def send_message(
        self,
        conversation_id: str,
        text: str,
        parse_mode: str | None = None,
        reply_to_interface_id: str | None = None,
        attachment_ids: list[str] | None = None,
        on_behalf_of_user_id: str | None = None,
        taint_metadata: TaintMetadata | None = None,
    ) -> str:
        """Delivers nothing: there is no interface configured to deliver to."""
        _ = taint_metadata
        logger.debug(
            "NullChatInterface: send_message called for conversation %s: %s",
            conversation_id,
            text,
        )
        raise ChatDeliveryError(
            f"No chat interface is configured to deliver to {conversation_id}.",
            transient=False,
        )


# --- Wrapper Functions for Type Compatibility ---
# These wrappers might be needed by task handlers if they are registered from here
# or if the Assistant class sets up the task worker directly.


async def task_wrapper_handle_log_message(
    # ast-grep-ignore: no-dict-any - ToolExecutionContext type alias requires this signature
    exec_context: ToolExecutionContext,
    # ast-grep-ignore: no-dict-any - task payload has varying keys per task type
    payload: dict[str, Any],
) -> None:
    """
    Wrapper for the original handle_log_message to match TaskWorker's expected handler signature.
    It extracts db_context from ToolExecutionContext and ensures payload is a dict.
    """
    if not isinstance(payload, dict):
        logger.error(
            f"Payload for handle_log_message task is not a dict: {type(payload)}. Content: {payload}"
        )
        return
    await original_handle_log_message(exec_context.db_context, payload)


def _antigravity_models_in_retry_config(retry_config: RetryConfig | None) -> list[str]:
    """Antigravity model ids named anywhere in a retry chain."""
    if retry_config is None:
        return []
    chain = [retry_config.primary]
    if retry_config.fallback is not None:
        chain.append(retry_config.fallback)
    return models_in_chain(chain, is_antigravity_model)


def validate_antigravity_agent_config(
    profile_id: str,
    processing_config: ProcessingConfig,
    default_model: str,
) -> None:
    """Reject Antigravity profile settings that would fail silently at runtime.

    ``antigravity_config`` is the only way to run the agent: its ``agent``
    names the managed agent, and the profile's ``model_tier`` names the model
    it reasons with. Each configuration refused here would otherwise produce a
    plausible-looking answer instead of an error:

    - the agent id as an inline ``llm_model`` (or as the application default),
      which runs it with no reasoning model, sandbox or token cap of its own;
    - the agent anywhere in a ``retry_config`` chain -- as a fallback it would
      never run, and as a primary the retry format carries none of the agent's
      settings, so a delegated run would silently take the inline path;
    - ``antigravity_config`` with an inline model or no tier, where either the
      settings or the model would simply be discarded;
    - an ``agent`` that is not an Antigravity id, which the client would send
      as an ordinary chat model.

    What a tier must look like to be the agent's reasoning model is checked
    with the rest of tier eligibility, in ``validate_profile_model_tier``.
    """
    retry_chain_models = _antigravity_models_in_retry_config(
        processing_config.retry_config
    )
    if retry_chain_models:
        raise ValueError(
            f"Profile '{profile_id}' names the Antigravity managed agent "
            f"({', '.join(retry_chain_models)}) in retry_config, which is "
            "unsupported (the agent requires the single Google GenAI client). "
            "Configure it with antigravity_config and a model_tier instead."
        )

    antigravity_config = processing_config.antigravity_config
    if antigravity_config is None:
        inline_model = processing_config.llm_model or default_model
        if processing_config.model_tier is None and is_antigravity_model(inline_model):
            raise ValueError(
                f"Profile '{profile_id}' names the Antigravity managed agent "
                f"'{inline_model}' as its model. Set antigravity_config.agent "
                "to it and choose the reasoning model with model_tier instead."
            )
        return

    if not is_antigravity_model(antigravity_config.agent):
        raise ValueError(
            f"Profile '{profile_id}' sets antigravity_config.agent to "
            f"'{antigravity_config.agent}', which is not an Antigravity "
            "managed agent"
        )
    inline = [
        key
        for key in ("provider", "llm_model", "retry_config")
        if getattr(processing_config, key) is not None
    ]
    if inline:
        raise ValueError(
            f"Profile '{profile_id}' sets antigravity_config alongside "
            f"{', '.join(inline)}. The agent's reasoning model comes from "
            "model_tier, so an inline model would be discarded."
        )
    if processing_config.model_tier is None:
        raise ValueError(
            f"Profile '{profile_id}' sets antigravity_config without a "
            "model_tier, so the agent has no reasoning model. Name a tier "
            "whose chain is a single Google model."
        )


def validate_claude_code_profile(
    profile_id: str, processing_config: ProcessingConfig, tiers: Sequence[str]
) -> None:
    """Reject a profile setting a Claude Code turn would silently ignore.

    A turn on a ``runtime: "claude_code"`` tier is run by the Claude Agent SDK
    loop, which does not evaluate a profile-level taint sink.
    """
    if processing_config.taint_sink_class is not None:
        raise ValueError(
            f"Profile '{profile_id}' sets taint_sink_class and can run on "
            f"{', '.join(tiers)}, whose runtime is claude_code. A Claude Code "
            "session does not evaluate a profile-level taint sink."
        )


class Assistant:
    """
    Orchestrates the Family Assistant application's lifecycle, including
    dependency setup, service initialization, and graceful shutdown.
    """

    def __init__(
        self,
        config: AppConfig,
        llm_client_overrides: dict[str, LLMInterface] | None = None,
        database_engine: AsyncEngine | None = None,
        server_socket: socket.socket | None = None,
        connected_account_transport: ConnectedAccountTransport | None = None,
        claude_agent_client_factory: ClaudeAgentClientFactory | None = None,
    ) -> None:
        self.config: AppConfig = config
        # How a Claude Agent SDK profile reaches Claude Code; tests replace the
        # CLI subprocess with a fake transport here.
        self.claude_agent_client_factory = claude_agent_client_factory
        self._connected_account_transport = connected_account_transport
        self._injected_database_engine = database_engine
        self.shutdown_event = asyncio.Event()
        self.server_socket = server_socket
        self.llm_client_overrides = (
            llm_client_overrides if llm_client_overrides is not None else {}
        )
        self.database_engine: AsyncEngine | None = None

        # Initialize all instance attributes
        self.fastapi_app: FastAPI | None = None
        self.shared_httpx_client: httpx.AsyncClient | None = None
        self.weather_service: WeatherService | None = None
        self.embedding_generator: EmbeddingGenerator | None = None
        self.processing_services_registry: dict[str, DelegatableService] = {}
        self.delegation_turns = RunningDelegationTurns()
        self.background_turns: BackgroundTurnRunner | None = None
        # One client per tier, shared by every profile that may run on it: a
        # tier's client is configured from the tier alone, so per-profile copies
        # would be identical objects multiplied by the profile count.
        self._tier_llm_clients: dict[str, LLMInterface] = {}
        # Every client the application builds borrows its provider SDK client
        # from here, so one endpoint is one connection pool however many tiers,
        # profiles and helpers run on it.
        self.llm_connections = ProviderConnections()
        self.a2a_cancel_events: dict[str, asyncio.Event] = {}
        self.a2a_background_tasks: dict[str, asyncio.Task[None]] = {}
        self.default_processing_service: ProcessingService | None = None
        self.scraper_instance: PlaywrightScraper | None = None
        self.attachment_registry: AttachmentRegistry | None = None
        self.document_indexer: DocumentIndexer | None = None
        self.email_indexer: EmailIndexer | None = None
        self.email_chat_interface: EmailChatInterface | None = None
        self.notes_indexer: NotesIndexer | None = None
        self.telegram_service: TelegramService | None = None
        self.push_notification_service: PushNotificationService | None = None
        self.apns_service: APNsService | None = None
        self.notification_dispatcher: NotificationDispatcher | None = None
        self.confirmation_service: ConfirmationService | None = None
        self.confirmation_result_waiters: ConfirmationResultWaiterRegistry | None = None
        self.oauth_integration_states: dict[str, OAuthIntegrationState] = {}
        self.credential_resolvers: dict[str, OAuthCredentialResolver] = {}
        self.api_backend: ApiBackend | None = None
        # Pool of in-process TaskWorker instances and their run() tasks, kept
        # index-aligned so the health monitor can restart an individual worker.
        self.task_workers: list[TaskWorker] = []
        self.task_worker_tasks: list[asyncio.Task] = []
        self.uvicorn_server_task: asyncio.Task | None = None
        self.metrics_server: WSGIServer | None = None
        self.health_monitor_task: asyncio.Task | None = None  # Track health monitor
        self.turn_lease_heartbeat_task: asyncio.Task[None] | None = None
        self.event_processor_task: asyncio.Task | None = None  # Track event processor
        self.plugin_startup_task: asyncio.Task | None = None
        self._tool_call_reviewer: ToolCallReviewer | None = None
        self._jev_client: JevClient | None = None
        self._conversation_summarizer: ConversationSummarizer | None = None
        self._is_shutdown_complete = False

        # Event system
        self.event_processor: EventProcessor | None = None
        self.plugin_runtime: PluginRuntime | None = None

        # Logging handler
        self.error_logging_handler = None

    def _require_database_engine(self) -> AsyncEngine:
        """The application engine, which every worker and handle shares."""
        if not self.database_engine:
            raise RuntimeError("Database engine not initialized")
        return self.database_engine

    def _database(self) -> Database:
        """A handle on this deployment's database.

        Deferred rather than stored: components are wired before the engine
        exists, and the handle is stateless so building one per caller costs
        nothing.
        """
        return Database(self._require_database_engine())

    async def _ensure_playwright_browsers_installed(self) -> None:
        """Ensure Playwright browsers are installed, install if missing."""
        try:
            await self._check_or_install_playwright_browsers()
        except Exception as e:
            logger.warning(f"Could not check/install Playwright browsers: {e}")

    async def _check_or_install_playwright_browsers(self) -> None:
        dry_run_process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "playwright",
            "install",
            "--dry-run",
            stdout=asyncio_subprocess.PIPE,
            stderr=asyncio_subprocess.PIPE,
        )

        try:
            dry_run_stdout, dry_run_stderr = await asyncio.wait_for(
                dry_run_process.communicate(), timeout=10
            )
        except TimeoutError:
            dry_run_process.kill()
            await dry_run_process.communicate()
            logger.warning("Playwright browser check timed out")
            return

        dry_run_output = (dry_run_stdout or b"").decode()
        needs_install = "chromium" in dry_run_output.lower()

        if dry_run_process.returncode != 0:
            needs_install = True
            dry_run_error_output = (dry_run_stderr or b"").decode().strip()
            if dry_run_error_output:
                logger.debug(
                    "Playwright dry-run returned non-zero exit code: %s",
                    dry_run_error_output,
                )

        if needs_install:
            logger.info("Playwright browsers not found, installing chromium...")
            install_process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "playwright",
                "install",
                "chromium",
                stdout=asyncio_subprocess.PIPE,
                stderr=asyncio_subprocess.PIPE,
            )

            try:
                _, install_stderr = await asyncio.wait_for(
                    install_process.communicate(), timeout=300
                )
            except TimeoutError:
                install_process.kill()
                await install_process.communicate()
                logger.warning("Playwright browser installation timed out")
                return

            if install_process.returncode == 0:
                logger.info("Playwright chromium browser installed successfully")
            else:
                install_error_output = (install_stderr or b"").decode().strip()
                logger.warning(
                    "Failed to install Playwright browsers: %s",
                    install_error_output,
                )
        else:
            logger.debug("Playwright browsers already installed")

    def _setup_notifications(self) -> None:
        """Initialize Web Push and iOS APNs services and the fan-out dispatcher."""
        assert self.fastapi_app is not None
        self.push_notification_service = PushNotificationService(
            vapid_private_key=(
                self.config.pwa_config.vapid_private_key.get_secret_value()
                if self.config.pwa_config.vapid_private_key
                else None
            ),
            vapid_contact_email=self.config.pwa_config.vapid_contact_email,
        )

        apns_conf = self.config.apns
        apns_auth_key = load_apns_auth_key(
            auth_key=(
                apns_conf.auth_key.get_secret_value() if apns_conf.auth_key else None
            ),
            auth_key_path=apns_conf.auth_key_path,
        )
        self.apns_service = APNsService(
            team_id=apns_conf.team_id,
            key_id=apns_conf.key_id,
            auth_key=apns_auth_key,
            bundle_id=apns_conf.bundle_id,
            use_sandbox=apns_conf.use_sandbox,
        )

        self.notification_dispatcher = NotificationDispatcher(
            web_push=self.push_notification_service,
            apns=self.apns_service,
        )

        self.fastapi_app.state.push_notification_service = (
            self.push_notification_service
        )
        self.fastapi_app.state.notification_dispatcher = self.notification_dispatcher
        logger.info(
            "Notifications initialized (web_push=%s, apns=%s)",
            self.push_notification_service.enabled,
            self.apns_service.enabled,
        )

    def _log_google_integration_state(self, state: OAuthIntegrationState) -> None:
        """Log the resolved Google integration state at the right severity.

        A disabled integration that the operator *tried* to configure is a
        root-logger error (so it lands in the DB error log); a fully unconfigured
        one is only debug. A waiver is a warning stating the explicit risk
        acceptance.
        """
        if state.enabled:
            if state.taint_enforcement_waived:
                logger.warning(
                    "Google integration ENABLED with taint enforcement WAIVED "
                    "(google_integration.require_taint_enforcement: false): the "
                    "Gmail/Drive tools run without the taint floor. This is a "
                    "deliberate, logged risk acceptance. Enabled tools: %s",
                    sorted(state.enabled_tool_names),
                )
            else:
                logger.info(
                    "Google integration enabled. Enabled tools: %s",
                    sorted(state.enabled_tool_names),
                )
            return

        if self._any_google_config_field_set():
            logger.error("Google integration disabled: %s", state.reason)
        else:
            logger.debug("Google integration not configured: %s", state.reason)

    def _any_google_config_field_set(self) -> bool:
        """Return True if the operator set any Google config field."""
        integration = self.config.google_integration
        return bool(
            integration.oauth_client_id
            or integration.oauth_client_secret
            or integration.credential_encryption_key
        )

    def _log_link_integration_state(self, state: OAuthIntegrationState) -> None:
        """Log the resolved Link integration state at the right severity.

        Because ``link_integration.oauth_client_id`` carries a public default,
        a disabled Link integration logs at error only when the operator
        explicitly enabled it (``link_integration.enabled: true``); otherwise
        it stays quietly at debug.
        """
        if state.enabled:
            logger.info(
                "Link integration enabled. Enabled tools: %s",
                sorted(state.enabled_tool_names),
            )
            return

        if oauth_integration_configured(self.config.link_integration):
            logger.error("Link integration disabled: %s", state.reason)
        else:
            logger.debug("Link integration not configured: %s", state.reason)

    async def setup_dependencies(self) -> None:
        """Initializes and wires up all core application components."""
        await self._setup_application()
        self._setup_embedding_generator()
        await self._setup_database()
        self._setup_chatgpt_plan()
        self._setup_confirmation_interfaces()
        self._setup_attachment_registry()
        self._setup_error_logging()
        await self._setup_root_tools_provider()
        self.plugin_runtime = PluginRuntime(self.config.plugins)
        await self._setup_processing_services()
        self._select_default_processing_service()
        self._setup_indexers()
        self._setup_telegram_service()
        self._setup_event_system()

    async def _setup_application(self) -> None:
        """Create shared application state and validate model credentials."""
        # Ensure Playwright browsers are installed as a failsafe
        await self._ensure_playwright_browsers_installed()

        logger.info(f"Using model: {self.config.model}")

        # Create FastAPI app instance
        self.fastapi_app = create_app()
        logger.info("Created FastAPI app instance")

        # Store config in FastAPI app state for access by routes
        require_authentication_for_adapter(self.config)
        self.fastapi_app.state.config = self.config
        user_identity_resolver = UserIdentityResolver(self.config)
        self.fastapi_app.state.user_identity_resolver = user_identity_resolver
        logger.info("Stored configuration in FastAPI app state.")

        # Store shutdown event for SSE and other async endpoints
        self.fastapi_app.state.shutdown_event = self.shutdown_event

        # Initialize chat_interfaces registry for cross-interface messaging
        self.fastapi_app.state.chat_interfaces = {}
        logger.info("Chat interfaces registry initialized")
        self.fastapi_app.state.confirmation_ui_managers = {}
        logger.info("Confirmation UI manager registry initialized")

        self.shared_httpx_client = httpx.AsyncClient()
        logger.info("Shared httpx.AsyncClient created.")
        self.weather_service = WeatherService.from_config(
            self.config, self.shared_httpx_client
        )

        # Check if Telegram is enabled
        self.telegram_enabled = self.config.telegram_enabled

        if self.telegram_enabled and not self.config.telegram_token:
            raise ValueError(
                "Telegram Bot Token is missing when telegram_enabled=True."
            )

        selected_model = self.config.model
        if selected_model.startswith("gemini/"):
            if not os.getenv("GEMINI_API_KEY"):
                raise ValueError("Gemini API Key is missing (GEMINI_API_KEY env var).")
            logger.info("Gemini model selected. Using GEMINI_API_KEY from environment.")
        elif selected_model.startswith("openrouter/"):
            if not self.config.openrouter_api_key:
                raise ValueError("OpenRouter API Key is missing.")
            os.environ["OPENROUTER_API_KEY"] = (
                self.config.openrouter_api_key.get_secret_value()
            )
            logger.info("OpenRouter model selected. OPENROUTER_API_KEY set.")
        else:
            logger.warning(
                f"No specific API key validation for model: {selected_model}."
            )

    def _setup_embedding_generator(self) -> None:
        """Build and publish the configured embedding generator."""
        assert self.fastapi_app is not None
        embedding_model_name = self.config.embedding_model
        embedding_dimensions = self.config.embedding_dimensions
        embedding_provider = self.config.embedding_provider
        if embedding_provider == "openai":
            self.embedding_generator = self._create_openai_embedding_generator()
        elif embedding_model_name == "mock-deterministic-embedder":
            self.embedding_generator = embeddings.MockEmbeddingGenerator(
                model_name=embedding_model_name,
                dimensions=embedding_dimensions,
                default_embedding_behavior="generate",
            )
        elif embedding_model_name.startswith("/") or embedding_model_name in {
            "all-MiniLM-L6-v2",
            "other-local-model-name",
        }:
            self.embedding_generator = self._create_local_embedding_generator(
                embedding_model_name
            )
        elif embedding_model_name.startswith(("gemini/", "gemini-")):
            self.embedding_generator = self._create_google_embedding_generator(
                embedding_model_name, embedding_dimensions
            )
        else:
            raise ValueError(
                f"Unsupported embedding model: '{embedding_model_name}'. "
                f"Supported formats: 'gemini/<model>' for Google Gemini models "
                f"(e.g., 'gemini/gemini-embedding-001'), "
                f"'mock-deterministic-embedder' for testing, "
                f"or a local model path starting with '/'."
            )
        logger.info(
            f"Using embedding generator: {type(self.embedding_generator).__name__} with model: {self.embedding_generator.model_name}"
        )
        self.fastapi_app.state.embedding_generator = self.embedding_generator

    def _create_openai_embedding_generator(self) -> OpenAIEmbeddingGenerator:
        configured_key = self.config.embedding_api_key or self.config.openai_api_key
        api_key = (
            configured_key.get_secret_value()
            if configured_key
            else os.getenv("OPENAI_API_KEY")
        )
        if not api_key and not self.config.embedding_base_url:
            raise ValueError(
                "embedding_provider='openai' requires an API key "
                "(embedding_api_key / openai_api_key / OPENAI_API_KEY) "
                "or a custom embedding_base_url."
            )
        explicit_dimensions = (
            self.config.embedding_dimensions
            if "embedding_dimensions" in self.config.model_fields_set
            else None
        )
        return OpenAIEmbeddingGenerator(
            model=self.config.embedding_model,
            api_key=api_key,
            base_url=self.config.embedding_base_url,
            dimensions=explicit_dimensions,
        )

    @staticmethod
    def _create_local_embedding_generator(
        embedding_model_name: str,
    ) -> EmbeddingGenerator:
        try:
            if "SentenceTransformerEmbeddingGenerator" not in dir(embeddings):
                raise ImportError("sentence-transformers library not installed.")
            return embeddings.SentenceTransformerEmbeddingGenerator(
                model_name_or_path=embedding_model_name
            )
        except Exception as exc:
            logger.critical(
                "Failed to initialize local embedding model '%s': %s",
                embedding_model_name,
                exc,
            )
            raise SystemExit(f"Local embedding model init failed: {exc}") from exc

    @staticmethod
    def _create_google_embedding_generator(
        embedding_model_name: str, embedding_dimensions: int
    ) -> GoogleEmbeddingGenerator:
        canonical_name = embedding_model_name
        if not canonical_name.startswith("gemini/"):
            canonical_name = f"gemini/{canonical_name}"
        if canonical_name == "gemini/":
            raise ValueError("Embedding model name cannot be just 'gemini/'.")
        return GoogleEmbeddingGenerator(
            model=canonical_name,
            dimensions=embedding_dimensions,
        )

    async def _setup_database(self) -> None:
        """Initialize and publish the application database engine."""
        assert self.fastapi_app is not None
        # Create database engine
        # Use injected engine if provided, otherwise create from config
        if self._injected_database_engine:
            self.database_engine = self._injected_database_engine
            logger.info("Using injected database engine")
        else:
            database_url = self.config.database_url
            self.database_engine = create_engine_with_sqlite_optimizations(database_url)
            logger.info(f"Database engine created for URL: {database_url}")

            # Initialize database only when we create our own engine
            await init_db(self.database_engine)
            db_ctx = Database(self.database_engine)
            await db_ctx.init_vector_db()

        # Attach the deployment history taint epoch to the engine so every
        # Database (web, telegram, task worker, scripts) applies the same
        # read-time amnesty when materializing message-history taint metadata.
        set_engine_history_taint_epoch(
            self.database_engine,
            self.config.taint_policy.history_taint_epoch,
        )

        # Same reasoning for the conversation-memory limits: every writer of a
        # memory note (web notes API, foreground tool, background curator)
        # reaches the notes repository through its own Database handle, and all
        # of them must enforce the deployment's caps.
        set_engine_memory_limits(
            self.database_engine,
            self.config.memory_config.to_limits(),
        )

        # Store engine in FastAPI app state for web dependencies
        self.fastapi_app.state.database_engine = self.database_engine

    def _setup_confirmation_interfaces(self) -> None:
        """Initialize confirmation and email delivery services."""
        assert self.fastapi_app is not None
        user_identity_resolver = self.fastapi_app.state.user_identity_resolver
        # Initialize notification channels (Web Push + iOS APNs) and the dispatcher that fans
        # out to all configured channels. Built before the confirmation service so it can be
        # injected as a dependency.
        self._setup_notifications()

        database_engine = self.database_engine
        assert database_engine is not None
        self.confirmation_service = ConfirmationService(
            db=Database(database_engine),
            notifier=self.notification_dispatcher,
        )
        self.confirmation_result_waiters = ConfirmationResultWaiterRegistry()
        self.fastapi_app.state.confirmation_service = self.confirmation_service
        self.fastapi_app.state.confirmation_result_waiters = (
            self.confirmation_result_waiters
        )
        # Register a durable web confirmation manager so confirmations work for
        # background runs (e.g. async profile delegation) on the web interface,
        # not just inside a live streaming turn.
        self.fastapi_app.state.confirmation_ui_managers["web"] = (
            WebConfirmationUIManager(
                confirmation_service=self.confirmation_service,
                confirmation_result_waiters=self.confirmation_result_waiters,
                stream_hub=getattr(
                    self.fastapi_app.state, "conversation_stream_hub", None
                ),
            )
        )
        outbound_email_client = None
        email_config = self.config.email_intake
        if (
            email_config.outbound_mailgun_api_key
            and email_config.outbound_mailgun_domain
            and self.shared_httpx_client is not None
        ):
            outbound_email_client = MailgunOutboundEmailClient(
                api_key=email_config.outbound_mailgun_api_key.get_secret_value(),
                domain=email_config.outbound_mailgun_domain,
                http_client=self.shared_httpx_client,
                timeout_seconds=email_config.outbound_timeout_seconds,
            )
        self.email_chat_interface = EmailChatInterface(
            database_engine=database_engine,
            outbound_client=outbound_email_client,
            config=email_config,
            user_identity_resolver=user_identity_resolver,
        )
        self.fastapi_app.state.chat_interfaces["email"] = self.email_chat_interface

        # Configure authentication with the database engine
        configure_app_auth(self.fastapi_app, self.database_engine)
        logger.info("Authentication configured with database engine")

    def _setup_attachment_registry(self) -> None:
        """Initialize attachment storage and publish its registry."""
        assert self.fastapi_app is not None
        assert self.database_engine is not None
        # Initialize AttachmentRegistry (consolidates file storage and database metadata)
        # Must come after database engine initialization
        # Prefer chat_attachment_storage_path, fall back to attachment_config.storage_path
        attachment_storage_path = (
            self.config.chat_attachment_storage_path
            or self.config.attachment_config.storage_path
        )
        attachment_config = self.config.attachment_config

        # Include the mailbox base so legacy email attachments with a
        # relative ``storage_path`` resolve against a stable directory
        # instead of the worker process's cwd. ``AppConfig`` normalizes
        # ``attachment_storage_path`` to an absolute path at load time
        # (see the field validator), so by the time it reaches us here
        # it's already stable across restarts regardless of cwd.
        registry_config_payload = cast(
            "AttachmentRegistryConfig", attachment_config.model_dump()
        )
        if self.config.attachment_storage_path:
            registry_config_payload["email_attachment_base_path"] = (
                self.config.attachment_storage_path
            )
        self.attachment_registry = AttachmentRegistry(
            storage_path=attachment_storage_path,
            db_engine=self.database_engine,
            config=registry_config_payload,
        )

        # Store in FastAPI app state for web access
        self.fastapi_app.state.attachment_registry = self.attachment_registry
        logger.info(
            f"AttachmentRegistry initialized with path: {attachment_storage_path}"
        )

    def _setup_error_logging(self) -> None:
        """Enable database-backed error logging when configured."""
        assert self.database_engine is not None
        # Setup error logging to database if enabled
        error_logging_enabled = self.config.logging.database_errors.enabled
        # Also check environment variable to disable for testing
        if error_logging_enabled and not os.environ.get(
            "FAMILY_ASSISTANT_DISABLE_DB_ERROR_LOGGING"
        ):
            self.error_logging_handler = setup_error_logging(self.database_engine)
            logger.info("Database error logging handler initialized")

    async def _setup_root_tools_provider(self) -> None:
        """Build the shared local and MCP tool-provider root."""
        assert self.fastapi_app is not None
        assert self.shared_httpx_client is not None
        google_integration_state = self._setup_google_integration()
        link_integration_state = self._setup_link_integration()
        self.fastapi_app.state.oauth_credential_resolvers = self.credential_resolvers

        logger.info("Creating root ToolsProvider with all available tools")
        root_local_registrations = build_effective_local_tool_registrations(
            self.config,
            google_integration_state,
            self.weather_service,
            link_integration_state=link_integration_state,
        )
        root_local_provider = LocalToolsProvider(
            registrations=root_local_registrations,
            embedding_generator=self.embedding_generator,
        )

        all_mcp_servers_config: dict[str, MCPServerConfig] = {
            server_id: cast("MCPServerConfig", dumped)
            for server_id, dumped in mcp_servers_for_runtime(
                self.config.mcp_config
            ).items()
        }
        root_mcp_provider = MCPToolsProvider(
            mcp_server_configs=all_mcp_servers_config,
            initialization_timeout_seconds=self.config.tools_config.mcp_initialization_timeout_seconds,
            health_check_interval_seconds=self.config.tools_config.mcp_health_check_interval_seconds,
            tool_refresh_interval_seconds=self.config.tools_config.mcp_tool_refresh_interval_seconds,
            tool_call_timeout_seconds=self.config.tools_config.mcp_tool_call_timeout_seconds,
        )
        self.root_tools_provider = CompositeToolsProvider(
            providers=[root_local_provider, root_mcp_provider]
        )
        self.fastapi_app.state.tools_provider = self.root_tools_provider
        self.fastapi_app.state.tool_definitions = (
            await self.root_tools_provider.get_tool_definitions()
        )
        await self._reject_duplicate_tool_names()
        logger.info(
            "Root ToolsProvider initialized with %s tools",
            len(self.fastapi_app.state.tool_definitions),
        )

    def _setup_chatgpt_plan(self) -> None:
        """Make the deployment's ChatGPT sign-in available to clients and the web app.

        Turned off, or without an encryption key to store it under, there is no
        sign-in, and every OpenAI model stays on its API key.
        """
        assert self.fastapi_app is not None
        assert self.shared_httpx_client is not None
        plan_config = self.config.chatgpt_plan
        key = (
            plan_config.credential_encryption_key.get_secret_value()
            or self.config.google_integration.credential_encryption_key.get_secret_value()
        )
        self.fastapi_app.state.chatgpt_plan = None
        if not plan_config.enabled:
            self.fastapi_app.state.chatgpt_plan_unavailable_reason = (
                "ChatGPT sign-in is turned off for this deployment."
            )
            return
        if not key:
            self.fastapi_app.state.chatgpt_plan_unavailable_reason = (
                "ChatGPT sign-in is not available: no credential encryption key is "
                "configured."
            )
            return
        auth = ChatGPTPlanAuth(
            self._database(),
            CredentialEncryption(key),
            self.shared_httpx_client,
            agent_name=plan_config.agent_name,
        )
        self.llm_connections.chatgpt_plan = auth
        self.fastapi_app.state.chatgpt_plan = auth

    def _setup_google_integration(self) -> OAuthIntegrationState:
        """Resolve and publish the Google integration state."""
        assert self.fastapi_app is not None
        assert self.shared_httpx_client is not None
        google_integration_state = evaluate_oauth_integration_state(
            GOOGLE_PROVIDER,
            self.config,
            auth_enabled=AUTH_ENABLED,
            tool_required_scopes=GOOGLE_TOOL_REQUIRED_SCOPES,
            shared_tool_required_scopes=GOOGLE_CALENDAR_TOOL_REQUIRED_SCOPES,
        )
        self.oauth_integration_states[GOOGLE_PROVIDER.name] = google_integration_state
        self.fastapi_app.state.oauth_integration_states = self.oauth_integration_states
        self.fastapi_app.state.oauth_http_client = self.shared_httpx_client
        self._log_google_integration_state(google_integration_state)
        if google_integration_state.enabled:
            encryption = CredentialEncryption(
                self.config.google_integration.credential_encryption_key.get_secret_value()
            )
            transport = self._connected_account_transport
            self.credential_resolvers[GOOGLE_PROVIDER.name] = OAuthCredentialResolver(
                GOOGLE_PROVIDER,
                self.config.google_integration,
                encryption,
                transport.token_http_client if transport else self.shared_httpx_client,
                self.notification_dispatcher,
            )
            self.api_backend = (
                transport.api_backend
                if transport
                else HttpApiBackend(self.shared_httpx_client)
            )
        return google_integration_state

    def _setup_link_integration(self) -> OAuthIntegrationState:
        """Resolve and publish the Stripe Link Agent Wallet integration state."""
        assert self.fastapi_app is not None
        assert self.shared_httpx_client is not None
        link_integration_state = evaluate_oauth_integration_state(
            LINK_PROVIDER,
            self.config,
            auth_enabled=AUTH_ENABLED,
            tool_required_scopes=LINK_TOOL_REQUIRED_SCOPES,
            shared_tool_required_scopes={},
        )
        self.oauth_integration_states[LINK_PROVIDER.name] = link_integration_state
        self.fastapi_app.state.oauth_integration_states = self.oauth_integration_states
        self.fastapi_app.state.oauth_http_client = self.shared_httpx_client
        self._log_link_integration_state(link_integration_state)
        if link_integration_state.enabled:
            encryption = CredentialEncryption(
                self.config.link_integration.credential_encryption_key.get_secret_value()
            )
            self.credential_resolvers[LINK_PROVIDER.name] = OAuthCredentialResolver(
                LINK_PROVIDER,
                self.config.link_integration,
                encryption,
                self.shared_httpx_client,
                self.notification_dispatcher,
            )
        return link_integration_state

    async def _reject_duplicate_tool_names(self) -> None:
        """Close the root provider and fail startup on duplicate tool names."""
        assert self.fastapi_app is not None
        assert self.root_tools_provider is not None
        name_counts = Counter(
            d.get("function", {}).get("name", "")
            for d in self.fastapi_app.state.tool_definitions
        )
        duplicates = sorted(
            name for name, count in name_counts.items() if name and count > 1
        )
        if duplicates:
            message = (
                "Duplicate tool name(s) detected at startup. Gemini and other "
                "LLM providers reject tool lists containing duplicate function "
                f"declarations. Duplicates: {', '.join(duplicates)}. Rename, "
                "unregister, or filter one of the conflicting tools "
                "(e.g. disable the local tool or remove the MCP server that "
                "exposes it)."
            )
            logger.error(message)
            await self.root_tools_provider.close()
            raise RuntimeError(message)

    async def _setup_processing_services(self) -> None:
        """Build every configured local or remote processing service."""
        assert self.fastapi_app is not None
        assert self.root_tools_provider is not None
        resolved_profiles = self.config.service_profiles
        self._validate_flex_tier_entries()
        note_registry = self._load_note_registry()
        delegation_sink_classes = {
            candidate.id: sink_class
            for candidate in resolved_profiles
            if (sink_class := delegation_sink_class(candidate, self.config.model))
            is not None
        }
        tool_call_reviewer = self._create_tool_call_reviewer()
        self._tool_call_reviewer = tool_call_reviewer
        self._jev_client = self._create_jev_client()
        model_router = self._create_model_router()
        self._conversation_summarizer = self._create_conversation_summarizer()
        turn_relevance = self._create_turn_relevance()
        profile_ids = {profile.id for profile in resolved_profiles}
        for experiment in self.config.experiments:
            unknown_profiles = sorted(set(experiment.profiles) - profile_ids)
            if unknown_profiles:
                msg = (
                    f"Experiment '{experiment.id}' names unknown profiles: "
                    f"{', '.join(unknown_profiles)}."
                )
                raise ValueError(msg)
        for profile_conf in resolved_profiles:
            await self._setup_processing_profile(
                profile_conf,
                note_registry,
                delegation_sink_classes,
                tool_call_reviewer,
                model_router,
                turn_relevance,
            )

        if not self.processing_services_registry:
            logger.critical("No processing service profiles initialized.")
            raise SystemExit("No processing service profiles initialized.")

    def _validate_flex_tier_entries(self) -> None:
        """Refuse a tier entry's ``flex`` that its client could not honour.

        Tier clients are built on first use by a profile that can reach them,
        so without this a tier nothing reaches yet would carry an invalid
        setting until the day a profile is pointed at it.
        """
        for tier_id, tier in self.config.model_tiers.items():
            for entry in tier.chain:
                try:
                    LLMClientFactory.validate_flex_config(
                        resolve_entry_client_config(entry, self.config.llm_parameters)
                    )
                except ValueError as error:
                    raise SystemExit(f"model_tiers.{tier_id}: {error}") from error

    def _load_note_registry(self) -> NoteRegistry | None:
        """Load builtin and user skills into the note registry."""
        # Load file-based skills and create NoteRegistry
        # Builtin skills load first; user skills override builtins with the same name.
        all_skills = []
        skills_config = self.config.skills_config
        builtin_dir = (
            Path(skills_config.builtin_dir)
            if skills_config.builtin_dir
            else PACKAGE_ROOT / "skills" / "builtin"
        )
        if builtin_dir.is_dir():
            all_skills.extend(load_skills_from_directory(builtin_dir))
        user_dir = Path(skills_config.user_dir) if skills_config.user_dir else None
        if user_dir:
            all_skills.extend(load_skills_from_directory(user_dir))
        return NoteRegistry(all_skills) if all_skills else None

    def _create_tool_call_reviewer(self) -> ToolCallReviewer | None:
        """Build the optional shared tool-call reviewer."""
        review_config = self.config.tool_call_review
        tool_call_reviewer: ToolCallReviewer | None = None
        if review_config is not None and review_config.enabled:
            review_llm_client = self.llm_client_overrides.get("__tool_call_reviewer__")
            if review_llm_client is None:
                review_llm_client = self.llm_client_overrides.get(
                    self.config.default_service_profile_id
                )
            if review_llm_client is None and self.llm_client_overrides:
                # Constructor overrides are used by tests and embedded callers to
                # prevent external provider access. Reuse one for the shared judge
                # unless a dedicated override was supplied.
                review_llm_client = next(iter(self.llm_client_overrides.values()))
            if review_llm_client is None:
                if review_config.retry_config is not None:
                    primary_entry = review_config.retry_config.primary.model_copy(
                        update={
                            "provider": review_config.retry_config.primary.provider
                            or review_config.provider,
                            "model": review_config.retry_config.primary.model
                            or review_config.model,
                        }
                    )
                    # ast-grep-ignore: no-dict-any - Factory config is assembled dynamically.
                    review_retry: dict[str, Any] = {
                        "primary": resolve_entry_client_config(
                            primary_entry, self.config.llm_parameters
                        )
                    }
                    if review_config.retry_config.fallback is not None:
                        review_retry["fallback"] = resolve_entry_client_config(
                            review_config.retry_config.fallback,
                            self.config.llm_parameters,
                        )
                    # ast-grep-ignore: no-dict-any - Factory config is assembled dynamically.
                    review_client_config: dict[str, Any] = {
                        "retry_config": review_retry
                    }
                else:
                    review_client_config = {
                        "provider": review_config.provider,
                        "model": review_config.model,
                        "model_parameters": self.config.llm_parameters,
                    }

                def create_review_llm_client() -> LLMInterface:
                    return LLMClientFactory.create_client(
                        config=review_client_config,
                        connections=self.llm_connections,
                    )

                tool_call_reviewer = ToolCallReviewer(
                    None,
                    review_config,
                    llm_client_factory=create_review_llm_client,
                )
            else:
                tool_call_reviewer = ToolCallReviewer(review_llm_client, review_config)
        return tool_call_reviewer

    def _create_jev_client(self) -> JevClient | None:
        """The deployment's TypeSafe Jev client, if the operator configured one."""
        typesafe = self.config.typesafe
        if not typesafe.enabled or typesafe.api_key is None:
            return None
        logger.info("TypeSafe Jev enabled with model %s.", typesafe.model)
        return JevClient(
            api_key=typesafe.api_key.get_secret_value(),
            model=typesafe.model,
            # Callers enforce their own budgets; the transport must not cut
            # the longest of them short.
            timeout_seconds=max(
                typesafe.timeout_seconds,
                typesafe.calendar_duplicates.timeout_seconds,
                typesafe.calendar_search.timeout_seconds,
                typesafe.document_search.timeout_seconds,
                typesafe.continue_selection.timeout_seconds,
                typesafe.camera_frames.timeout_seconds,
            ),
            base_url=typesafe.base_url,
        )

    def _create_turn_relevance(self) -> TurnRelevance | None:
        """Jev's turn relevance for compaction events, unless it is off."""
        typesafe = self.config.typesafe
        if self._jev_client is None or typesafe.relevance_mode == "off":
            return None
        return JevTurnRelevance(
            self._jev_client,
            mode=typesafe.relevance_mode,
            threshold=typesafe.relevance_threshold,
            timeout_seconds=typesafe.timeout_seconds,
        )

    def _create_continue_relevance(self) -> TurnRelevance | None:
        """Jev's turn relevance for what "Continue in a thread" ticks, unless it is off."""
        selection = self.config.typesafe.continue_selection
        if self._jev_client is None or selection.mode == "off":
            return None
        return JevTurnRelevance(
            self._jev_client,
            mode=selection.mode,
            threshold=selection.threshold,
            timeout_seconds=selection.timeout_seconds,
        )

    def _create_model_router(self) -> TierRouter | None:
        """Build the deployment's single Auto classifier, if routing is on.

        One router for every profile: what differs per request is the tier list
        and the profile's guidance, both of which travel with the call. Its
        client is its own, never a profile's -- classification runs on a cheap
        model precisely so that deciding how much to spend does not cost what
        spending it would.
        """
        routing = self.config.model_routing
        if routing.mode == "off":
            return None
        if self._jev_client is not None:
            # Jev answers a choice question with a probability per tier, in a
            # fraction of the LLM classifier's time; where the operator has
            # configured it, it is the classifier.
            logger.info(
                "Model routing enabled in '%s' mode, classifier Jev (%s).",
                routing.mode,
                self._jev_client.model,
            )
            return JevModelRouter(
                self._jev_client,
                timeout_seconds=self.config.typesafe.timeout_seconds,
                history_messages=routing.history_messages,
            )

        override = self.llm_client_overrides.get("__model_router__")
        if override is None and self.llm_client_overrides:
            # Overrides exist to keep tests and embedded callers off external
            # providers. Reaching a real one here because nobody named the
            # router specifically would make routing the one call a test cannot
            # stop -- and it now runs on every turn of an auto profile.
            override = next(iter(self.llm_client_overrides.values()))
        prompt_template = (
            self.config.default_profile_settings.processing_config.prompts.get(
                MODEL_ROUTING_PROMPT_KEY
            )
        )
        if not prompt_template:
            raise SystemExit(
                f"model_routing.mode is '{routing.mode}' but prompts.yaml has no "
                f"'{MODEL_ROUTING_PROMPT_KEY}'. The classifier's instructions are "
                "what it routes on, so there is nothing to run without them."
            )
        try:
            # Rendered once here for the same reason a profile's system prompt
            # is: an operator template with a stray brace would otherwise fail
            # once per turn, as a run of routing errors that read like a
            # provider outage.
            validate_routing_prompt_renders(prompt_template)
        except ValueError as error:
            raise SystemExit(str(error)) from error
        classifier_model = routing.classifier.model
        assert classifier_model is not None  # AppConfig validates this with the mode
        llm_client = override or LLMClientFactory.create_client(
            config=resolve_entry_client_config(
                routing.classifier, self.config.llm_parameters
            ),
            connections=self.llm_connections,
        )
        logger.info(
            "Model routing enabled in '%s' mode, classifier %s via %s.",
            routing.mode,
            classifier_model,
            type(llm_client).__name__,
        )
        return ModelRouter(
            llm_client,
            prompt_template=prompt_template,
            classifier_model=classifier_model,
            timeout_seconds=routing.timeout_seconds,
            history_messages=routing.history_messages,
        )

    def _create_conversation_summarizer(self) -> ConversationSummarizer | None:
        """Build the conversation-list summarizer, if summaries are enabled.

        Its client is its own, as the Auto classifier's is: a list label must
        not cost what the conversation it labels cost.
        """
        summaries = self.config.conversation_summaries
        if not summaries.enabled:
            return None
        prompt = self.config.default_profile_settings.processing_config.prompts.get(
            CONVERSATION_SUMMARY_PROMPT_KEY
        )
        if not prompt:
            raise SystemExit(
                "conversation_summaries.enabled is true but prompts.yaml has no "
                f"'{CONVERSATION_SUMMARY_PROMPT_KEY}'."
            )
        override = self.llm_client_overrides.get("__conversation_summarizer__")
        if override is None and self.llm_client_overrides:
            # As for the router: a test that overrides clients must not reach a
            # real provider through a background sweep nobody named.
            override = next(iter(self.llm_client_overrides.values()))
        try:
            llm_client = override or LLMClientFactory.create_client(
                config=resolve_entry_client_config(
                    summaries.model, self.config.llm_parameters
                ),
                connections=self.llm_connections,
            )
        except ValueError as error:
            # Summaries are on by default and the shipped model is Gemini, so a
            # deployment without a Google key meets this at startup. Say which
            # setting to change rather than surfacing a bare missing-key error.
            raise SystemExit(
                f"conversation_summaries could not create its client: {error}. "
                "Set conversation_summaries.model to a provider this deployment "
                "has credentials for, or set conversation_summaries.enabled: false."
            ) from error
        logger.info(
            "Conversation summaries enabled, model %s via %s.",
            summaries.model.model,
            type(llm_client).__name__,
        )
        return ConversationSummarizer(
            llm_client, prompt=prompt, timeout_seconds=summaries.timeout_seconds
        )

    async def _setup_processing_profile(
        self,
        profile_conf: ServiceProfile,
        note_registry: NoteRegistry | None,
        delegation_sink_classes: dict[str, SinkClass],
        tool_call_reviewer: ToolCallReviewer | None,
        model_router: TierRouter | None = None,
        turn_relevance: TurnRelevance | None = None,
    ) -> None:
        """Build and register one configured processing service."""
        profile_id = profile_conf.id

        model_tier = validate_profile_model_tier(profile_conf, self.config.model_tiers)

        assert self.plugin_runtime is not None
        # Checked here rather than when the config is validated: instances can
        # come from environment variables, which are applied after the YAML is.
        try:
            profile_plugins = self.plugin_runtime.for_profile(profile_conf.plugins)
        except ValueError as exc:
            msg = f"Profile '{profile_conf.id}' plugins: {exc}"
            raise ValueError(msg) from exc

        if profile_conf.remote_a2a:
            self._setup_remote_a2a_profile(profile_conf)
            return

        logger.info(f"Initializing ProcessingService for profile ID: '{profile_id}'")
        profile_proc_conf = profile_conf.processing_config
        profile_tools_conf = profile_conf.tools_config

        profile_llm_model = resolve_profile_llm_model(
            profile_proc_conf, model_tier, self.config.model
        )

        tier_eligibility = ModelTierEligibility.from_profile(
            profile_conf, self.config.model_tiers
        )
        runnable = {option.id for option in tier_eligibility.runnable}
        for experiment in self.config.experiments_for_profile(profile_id):
            # A covered tier the profile cannot reach would never see a turn.
            unrunnable = sorted(
                (set(experiment.arms) | set(experiment.tiers)) - runnable
            )
            if unrunnable:
                msg = (
                    f"Experiment '{experiment.id}' names tiers profile "
                    f"'{profile_id}' cannot run on: {', '.join(unrunnable)}. Add "
                    "them to its allowed_model_tiers or delegation_model_tiers."
                )
                raise ValueError(msg)
        llm_client_for_profile, tier_llm_clients = self._create_profile_llm_clients(
            profile_conf, profile_llm_model, model_tier, tier_eligibility
        )

        (
            profile_tools_provider,
            profile_on_demand_view,
        ) = await self._build_profile_tools_provider(
            profile_conf, delegation_sink_classes, tool_call_reviewer
        )

        profile_grants = (
            set(profile_conf.visibility_grants)
            if profile_conf.visibility_grants
            else None
        )
        profile_read_policy = self._profile_note_read_policy(profile_conf)
        context_providers = self._build_profile_context_providers(
            profile_conf, note_registry, profile_read_policy
        )

        service_config = ProcessingServiceConfig(
            taint_sink_class=profile_proc_conf.taint_sink_class,
            prompts=profile_proc_conf.prompts,
            timezone=ZoneInfo(profile_proc_conf.timezone),
            history_budget_chars=profile_proc_conf.history_budget_chars,
            history_min_turns=profile_proc_conf.history_min_turns,
            history_max_age_hours=profile_proc_conf.history_max_age_hours,
            web_history_budget_chars=profile_proc_conf.web_history_budget_chars,
            web_history_min_turns=profile_proc_conf.web_history_min_turns,
            history_idle_gap_minutes=profile_proc_conf.history_idle_gap_minutes,
            web_history_idle_gap_minutes=(
                profile_proc_conf.web_history_idle_gap_minutes
            ),
            web_history_max_age_hours=profile_proc_conf.web_history_max_age_hours,
            max_iterations=profile_proc_conf.max_iterations,
            tools_config=profile_tools_conf,
            delegation_security_level=profile_proc_conf.delegation_security_level,
            allowed_delegation_sources=(profile_proc_conf.allowed_delegation_sources),
            id=profile_id,
            description=profile_conf.description or f"Processing profile: {profile_id}",
            user_selectable=profile_conf.user_selectable,
            visibility_grants=profile_grants,
            required_note_read_labels=(profile_proc_conf.required_note_read_labels),
            default_note_visibility_labels=(
                profile_proc_conf.default_note_visibility_labels
                if profile_proc_conf.default_note_visibility_labels is not None
                else self.config.notes_config.default_visibility_labels or None
            ),
            required_note_visibility_labels=(
                profile_proc_conf.required_note_visibility_labels
            ),
            allowed_note_visibility_labels=(
                profile_proc_conf.allowed_note_visibility_labels
            ),
            allow_wake_llm=profile_proc_conf.allow_wake_llm,
            memory_read=self.config.effective_memory_read(profile_conf),
            memory_contribute=self.config.effective_memory_contribute(profile_conf),
            memory_contributing_interfaces=frozenset(
                self.config.memory_config.contributing_interfaces
            ),
            include_aggregated_context=(profile_proc_conf.include_aggregated_context),
            receives_household_context=(profile_proc_conf.receives_household_context),
            note_registry=note_registry,
            calendar_config=_profile_calendar_config(
                profile_conf.processing_config.calendar_config,
                self.config.calendar_config,
            ),
            greeting_wav_path=profile_proc_conf.greeting_wav_path,
            poll_interval_seconds=profile_proc_conf.poll_interval_seconds,
            max_async_seconds=profile_proc_conf.max_async_seconds,
            tier_eligibility=tier_eligibility,
            model_selection=profile_proc_conf.model_selection,
            auto_routing_guidance=profile_conf.auto_routing_guidance,
        )

        # Interactions API agent profiles (Deep Research, Antigravity)
        # get the pollable subclass so a delegated run submits/polls
        # instead of holding a worker for the whole (potentially very
        # long) run. Direct chat use is unaffected —
        # handle_chat_interaction is inherited unchanged.
        processing_service_class = (
            InteractionsAgentProcessingService
            if is_interactions_agent_model(profile_llm_model)
            else ProcessingService
        )
        merged_taint_policy = merge_taint_policy_config(
            base=self.config.taint_policy, profile=profile_conf.taint_policy
        )
        processing_service_instance = processing_service_class(
            llm_client=llm_client_for_profile,
            tools_provider=profile_tools_provider,
            service_config=service_config,
            context_providers=context_providers,
            server_url=self.config.server_url,
            app_config=self.config,
            attachment_registry=self.attachment_registry,
            event_sources=self.event_processor.sources
            if self.event_processor
            else None,
            processing_services_registry=self.processing_services_registry,
            plugins=profile_plugins,
            on_demand_view=profile_on_demand_view,
            credential_resolvers=self.credential_resolvers,
            api_backend=self.api_backend,
            taint_policy=merged_taint_policy,
            tier_llm_clients=tier_llm_clients,
            model_router=model_router,
            turn_relevance=turn_relevance,
            jev_client=self._jev_client,
            home_activity_publisher=(
                getattr(self.fastapi_app.state, "conversation_stream_hub", None)
                if self.fastapi_app is not None
                else None
            ),
            browser_live_view_publisher=(
                getattr(self.fastapi_app.state, "conversation_stream_hub", None)
                if self.fastapi_app is not None
                else None
            ),
            delegation_turns=self.delegation_turns,
        )
        claude_code_models = {
            option.id: resolve_claude_agent_model(
                option.id,
                self.config.model_tiers[option.id],
                self.config.llm_parameters,
            )
            for option in tier_eligibility.runnable
            if self.config.model_tiers[option.id].runtime == "claude_code"
        }
        if claude_code_models:
            validate_claude_code_profile(
                profile_id, profile_proc_conf, sorted(claude_code_models)
            )
            if os.environ.get(CLAUDE_CODE_OAUTH_TOKEN_ENV):
                processing_service_instance.claude_agent_loop = build_claude_agent_loop(
                    processing_service_instance,
                    agent_config=self.config.claude_code,
                    models=claude_code_models,
                    client_factory=self.claude_agent_client_factory,
                )
                if self.claude_agent_client_factory is None:
                    await probe_claude_code(profile_id, self.config.claude_code)
            else:
                logger.info(
                    "Profile '%s' runs tiers %s on their API chain: their "
                    "runtime is claude_code and %s is not set.",
                    profile_id,
                    ", ".join(sorted(claude_code_models)),
                    CLAUDE_CODE_OAUTH_TOKEN_ENV,
                )

        # Render once now so a template referencing a placeholder that no
        # longer exists -- {current_time} and {aggregated_other_context} moved
        # into the turn-context block -- is a startup failure rather than an
        # error the first time somebody talks to this profile.
        try:
            processing_service_instance.validate_system_prompt_renders()
        except (ValueError, TypeError) as exc:
            raise SystemExit(
                f"Profile '{profile_id}' has an invalid system_prompt: {exc}"
            ) from exc

        self.processing_services_registry[profile_id] = processing_service_instance

    def _profile_note_read_policy(self, profile_conf: ServiceProfile) -> NoteReadPolicy:
        """The note-read confinement a profile's context and tools run under.

        One method rather than a derivation at each call site, because this is
        where the memory master switch becomes "no memory note reaches this
        profile through any path".
        """
        return NoteReadPolicy.for_profile(
            visibility_grants=(
                set(profile_conf.visibility_grants)
                if profile_conf.visibility_grants
                else None
            ),
            required_labels=profile_conf.processing_config.required_note_read_labels,
            memory_read=self.config.effective_memory_read(profile_conf),
        )

    def _build_profile_context_providers(
        self,
        profile_conf: ServiceProfile,
        note_registry: NoteRegistry | None,
        read_policy: NoteReadPolicy,
    ) -> list[ContextProvider]:
        """Build and filter the household-context sources for one profile.

        Only sources that change when someone writes a note or edits the config
        belong here: their output goes into the system prompt. Anything that
        changes from one request to the next is a tool instead.
        """
        assert self.attachment_registry is not None
        profile_config = profile_conf.processing_config
        providers: list[ContextProvider] = [
            NotesContextProvider(
                get_db_context_func=self._database,
                prompts=profile_config.prompts,
                attachment_registry=self.attachment_registry,
                read_policy=read_policy,
                note_registry=note_registry,
            ),
            KnownUsersContextProvider(
                chat_id_to_name_map=profile_conf.chat_id_to_name_map,
                prompts=profile_config.prompts,
            ),
        ]

        excluded = set(profile_config.excluded_context_providers)
        if not excluded:
            return providers
        return [provider for provider in providers if provider.name not in excluded]

    async def _build_profile_tools_provider(
        self,
        profile_conf: ServiceProfile,
        delegation_sink_classes: dict[str, SinkClass],
        tool_call_reviewer: ToolCallReviewer | None,
    ) -> tuple[TaintTrackingToolsProvider, OnDemandToolsView | None]:
        """Apply policy, taint tracking, and on-demand visibility for a profile."""
        assert self.root_tools_provider is not None
        profile_proc_conf = profile_conf.processing_config
        profile_tools_conf = profile_conf.tools_config
        policy_engine = _build_profile_policy_engine(
            profile_conf.id,
            profile_conf.tools_policy,
            profile_conf.operator_tools_policy,
            self.config.global_tools_policy,
            profile_conf.excluded_global_tools,
            memory_read=self.config.effective_memory_read(profile_conf),
            withheld_tools=withheld_profile_tools(
                self.config.plugins, profile_conf.plugins
            )
            | (
                set()
                if self.config.conversation_threads.enabled
                else set(THREAD_TOOL_NAMES)
            ),
        )
        confirmation_timeout = profile_tools_conf.confirmation_timeout_seconds
        policy_provider = PolicyEnforcingToolsProvider(
            wrapped_provider=self.root_tools_provider,
            policy_engine=policy_engine,
            confirmation_timeout=confirmation_timeout,
        )
        merged_taint_policy = merge_taint_policy_config(
            base=self.config.taint_policy, profile=profile_conf.taint_policy
        )
        review_config = self.config.tool_call_review
        profile_tools_provider = TaintTrackingToolsProvider(
            policy_provider,
            taint_policy=merged_taint_policy,
            confirmation_timeout=confirmation_timeout,
            delegation_sink_classes=delegation_sink_classes,
            tool_call_reviewer=tool_call_reviewer,
            review_config=review_config,
            deployment_review_guidance=(
                review_config.guidance if review_config is not None else ""
            ),
            profile_review_guidance=profile_proc_conf.review_guidance,
            include_aggregated_context=profile_proc_conf.include_aggregated_context,
            # This provider is what every caller holds, so it is where tool
            # executions are counted -- whichever entry path reached them.
            profile=profile_conf.id,
        )
        on_demand_tool_names = profile_tools_conf.get_on_demand_tool_names()
        on_demand_mcp_ids = set(profile_tools_conf.get_on_demand_mcp_server_ids())
        profile_on_demand_view = None
        if on_demand_tool_names or on_demand_mcp_ids:
            profile_on_demand_view = OnDemandToolsView(
                wrapped_provider=profile_tools_provider,
                on_demand_tool_names=on_demand_tool_names,
                on_demand_mcp_server_ids=on_demand_mcp_ids,
            )
        await profile_tools_provider.get_tool_definitions()
        if profile_on_demand_view is not None:
            # A tool carrying a meta-tool's name is a registry or MCP-server
            # misconfiguration, and every consumer of this view intercepts
            # those names before dispatch. Fail the boot rather than the first
            # conversation or call that happens to reach one.
            await profile_on_demand_view.ensure_no_reserved_name_collisions()
        return profile_tools_provider, profile_on_demand_view

    def _create_profile_llm_clients(
        self,
        profile_conf: ServiceProfile,
        profile_llm_model: str,
        model_tier: ModelTierConfig | None,
        tier_eligibility: ModelTierEligibility,
    ) -> tuple[LLMInterface, dict[str, LLMInterface]]:
        """Every client this profile may run on, and the one it runs on by default.

        One construction path, because the default tier's client has to *be* the
        map's entry for that tier rather than a second client configured the
        same way: a run that names the default tier and a run that names nothing
        must reach the same object, or telemetry, caching and provider state
        split between two of them.

        Building them at startup means a tier's chain, parameters and provider
        credentials are validated then, and the first request at a tier pays no
        construction cost. Each tier's client is shared with every other profile
        that may run on it, since nothing in its configuration is per-profile. A profile pinned to an inline model has no tiers and
        gets an empty map.

        A test may override any tier individually with a
        ``"<profile_id>@<tier>"`` key in ``llm_client_overrides``; a bare profile
        id overrides every tier, which is what a test that does not care about
        tiers wants.
        """
        profile_id = profile_conf.id
        profile_override = self.llm_client_overrides.get(profile_id)
        if profile_override is None:
            self._validate_computer_use_config(profile_conf, profile_llm_model)
            validate_antigravity_agent_config(
                profile_id, profile_conf.processing_config, self.config.model
            )

        default_tier = tier_eligibility.default_tier
        if default_tier is None:
            if profile_override is not None:
                logger.info(
                    "Profile '%s' using overridden LLM client: %s",
                    profile_id,
                    type(profile_override).__name__,
                )
                return profile_override, {}
            client_config = self._build_profile_llm_client_config(
                profile_conf, profile_llm_model, model_tier
            )
            llm_client = LLMClientFactory.create_client(
                config=client_config, connections=self.llm_connections
            )
            logger.info(
                "Profile '%s' using client: %s", profile_id, type(llm_client).__name__
            )
            return llm_client, {}

        clients: dict[str, LLMInterface] = {}
        for option in tier_eligibility.runnable:
            override = (
                self.llm_client_overrides.get(f"{profile_id}@{option.id}")
                or profile_override
            )
            if override is not None:
                clients[option.id] = override
                continue
            clients[option.id] = (
                self._antigravity_tier_llm_client(profile_conf, option.id)
                if profile_conf.processing_config.antigravity_config is not None
                else self._tier_llm_client(option.id)
            )
            logger.info(
                "Profile '%s' tier '%s' using client: %s",
                profile_id,
                option.id,
                type(clients[option.id]).__name__,
            )
        return clients[default_tier], clients

    def _tier_llm_client(self, tier_id: str) -> LLMInterface:
        """The shared client for a tier, built on first use."""
        client = self._tier_llm_clients.get(tier_id)
        if client is None:
            client_config = resolve_tier_client_config(
                self.config.model_tiers[tier_id], self.config.llm_parameters
            )
            client = LLMClientFactory.create_client(
                config=client_config, connections=self.llm_connections
            )
            self._tier_llm_clients[tier_id] = client
        return client

    def _antigravity_tier_llm_client(
        self, profile_conf: ServiceProfile, tier_id: str
    ) -> LLMInterface:
        """The agent, reasoning with *tier_id*'s model, for this profile alone."""
        antigravity_config = profile_conf.processing_config.antigravity_config
        assert antigravity_config is not None
        client_config = resolve_antigravity_tier_client_config(
            antigravity_config,
            self.config.model_tiers[tier_id],
            self.config.llm_parameters,
        )
        logger.info(
            "Creating Antigravity client for profile '%s' tier '%s' "
            "(agent '%s', reasoning model '%s')",
            profile_conf.id,
            tier_id,
            antigravity_config.agent,
            client_config["antigravity_model"],
        )
        return LLMClientFactory.create_client(
            config=client_config, connections=self.llm_connections
        )

    @staticmethod
    def _validate_computer_use_config(
        profile_conf: ServiceProfile, profile_llm_model: str
    ) -> None:
        profile_proc_conf = profile_conf.processing_config
        if not profile_proc_conf.enable_computer_use:
            return
        if profile_proc_conf.retry_config is not None:
            raise ValueError(
                f"Profile '{profile_conf.id}' has enable_computer_use=True "
                "with retry_config, which is unsupported (computer use "
                "requires the single Google GenAI client)"
            )
        resolved_provider = profile_proc_conf.provider or (
            "google" if profile_llm_model.startswith("gemini-") else None
        )
        if resolved_provider != "google":
            raise ValueError(
                f"Profile '{profile_conf.id}' has enable_computer_use=True "
                f"but provider is '{resolved_provider}' (must be 'google')"
            )

    def _build_profile_llm_client_config(
        self,
        profile_conf: ServiceProfile,
        profile_llm_model: str,
        model_tier: ModelTierConfig | None = None,
        # ast-grep-ignore: no-dict-any - Factory config has varying provider keys.
    ) -> dict[str, Any]:
        profile_proc_conf = profile_conf.processing_config
        if model_tier is not None:
            logger.info(
                "Creating LLM client for profile '%s' from model tier '%s' (chain: %s)",
                profile_conf.id,
                profile_proc_conf.model_tier,
                ", ".join(entry.model or "?" for entry in model_tier.chain),
            )
            return resolve_tier_client_config(model_tier, self.config.llm_parameters)
        if profile_proc_conf.retry_config is not None:
            return self._build_retry_client_config(profile_conf)

        model_parameters = (
            resolve_entry_model_parameters(
                RetryModelConfig(
                    provider=profile_proc_conf.provider,
                    model=profile_llm_model,
                    llm_parameters=profile_proc_conf.llm_parameters,
                ),
                self.config.llm_parameters,
            )
            if profile_proc_conf.llm_parameters
            else self.config.llm_parameters
        )
        # ast-grep-ignore: no-dict-any - Factory config has varying provider keys.
        client_config: dict[str, Any] = {
            "model": profile_llm_model,
            "model_parameters": model_parameters,
        }
        if profile_proc_conf.provider:
            client_config["provider"] = profile_proc_conf.provider
        if profile_proc_conf.enable_computer_use:
            client_config["enable_computer_use"] = True
        if profile_proc_conf.computer_use_excluded_functions:
            client_config["computer_use_excluded_functions"] = (
                profile_proc_conf.computer_use_excluded_functions
            )
        logger.info(
            "Creating LLM client for profile '%s' with model='%s'%s",
            profile_conf.id,
            profile_llm_model,
            f", provider='{profile_proc_conf.provider}'"
            if profile_proc_conf.provider
            else "",
        )
        return client_config

    def _build_retry_client_config(
        self,
        profile_conf: ServiceProfile,
        # ast-grep-ignore: no-dict-any - Factory config has varying retry keys.
    ) -> dict[str, Any]:
        retry_config = profile_conf.processing_config.retry_config
        assert retry_config is not None
        llm_params = self.config.llm_parameters
        # ast-grep-ignore: no-dict-any - Factory config has varying retry keys.
        retry_config_dict: dict[str, Any] = {
            "primary": resolve_entry_client_config(retry_config.primary, llm_params)
        }
        if retry_config.fallback is not None:
            retry_config_dict["fallback"] = resolve_entry_client_config(
                retry_config.fallback, llm_params
            )
        logger.info(
            "Creating RetryingLLMClient for profile '%s' with primary='%s', "
            "fallback='%s'",
            profile_conf.id,
            retry_config.primary.model,
            retry_config.fallback.model if retry_config.fallback else None,
        )
        return {"retry_config": retry_config_dict}

    def _select_default_processing_service(self) -> None:
        """Select and publish the default local processing service."""
        assert self.fastapi_app is not None
        default_service_profile_id = self.config.default_service_profile_id
        self.fastapi_app.state.processing_services = self.processing_services_registry
        self.fastapi_app.state.continue_turn_relevance = (
            self._create_continue_relevance()
        )
        self.fastapi_app.state.a2a_cancel_events = self.a2a_cancel_events
        self.fastapi_app.state.a2a_background_tasks = self.a2a_background_tasks

        candidate = self.processing_services_registry.get(default_service_profile_id)
        if candidate is not None and not isinstance(candidate, ProcessingService):
            raise SystemExit(
                f"Default service profile '{default_service_profile_id}' is a remote A2A profile. "
                f"The default profile must be a local ProcessingService."
            )
        self.default_processing_service = candidate
        if self.default_processing_service is None:
            logger.warning(
                f"Default service profile ID '{default_service_profile_id}' not found. Falling back to first available."
            )
            for pid, svc in self.processing_services_registry.items():
                if isinstance(svc, ProcessingService):
                    default_service_profile_id = pid
                    self.default_processing_service = svc
                    break
            if self.default_processing_service is None:
                raise SystemExit(
                    "No local ProcessingService profiles available for default."
                )

        self.fastapi_app.state.processing_service = self.default_processing_service
        self.fastapi_app.state.llm_client = self.default_processing_service.llm_client
        # Note: tools_provider and tool_definitions are already set to root provider above
        logger.info(
            f"Default processing service set to profile ID: '{default_service_profile_id}'."
        )

    def _setup_indexers(self) -> None:
        """Initialize document, email, and notes indexing."""
        assert self.fastapi_app is not None
        assert self.default_processing_service is not None
        assert self.embedding_generator is not None
        assert self.attachment_registry is not None
        self.scraper_instance = PlaywrightScraper()
        self.fastapi_app.state.scraper = self.scraper_instance

        pipeline_config = self.config.indexing_pipeline_config.model_dump()
        if not pipeline_config.get("processors"):
            logger.warning("No processors in 'indexing_pipeline_config'.")

        self.document_indexer = DocumentIndexer(
            pipeline_config=pipeline_config,
            llm_client=self.default_processing_service.llm_client,
            embedding_generator=self.embedding_generator,
            scraper=self.scraper_instance,
        )
        self.email_indexer = EmailIndexer(
            pipeline=self.document_indexer.pipeline,
            attachment_registry=self.attachment_registry,
            app_config=self.config,
        )
        self.notes_indexer = NotesIndexer(pipeline=self.document_indexer.pipeline)
        logger.info("DocumentIndexer, EmailIndexer, and NotesIndexer initialized.")

    def _setup_telegram_service(self) -> None:
        """Initialize Telegram delivery when enabled."""
        assert self.fastapi_app is not None
        assert self.attachment_registry is not None
        assert self.confirmation_service is not None
        assert self.confirmation_result_waiters is not None
        # Instantiate TelegramService in setup_dependencies but don't start polling yet
        if not self.default_processing_service:  # Should be set by now
            raise RuntimeError(
                "Default processing service not available for TelegramService setup."
            )

        # Only initialize Telegram service if enabled
        if self.telegram_enabled:
            assert self.database_engine is not None, (
                "Database engine must be initialized before creating TelegramService"
            )
            # telegram_token is verified earlier when telegram_enabled is True
            assert self.config.telegram_token is not None
            self.telegram_service = TelegramService(
                telegram_token=self.config.telegram_token.get_secret_value(),
                processing_service=self.default_processing_service,
                processing_services_registry=self.processing_services_registry,
                app_config=self.config,
                attachment_registry=self.attachment_registry,
                database=self._database(),
                confirmation_service=self.confirmation_service,
                confirmation_result_waiters=self.confirmation_result_waiters,
                fastapi_app=self.fastapi_app,  # Pass FastAPI app for chat_interfaces access
                # use_batching argument removed
            )
            self.fastapi_app.state.telegram_service = self.telegram_service
            # Register telegram chat interface in the registry
            self.fastapi_app.state.chat_interfaces["telegram"] = (
                self.telegram_service.chat_interface
            )
            self.fastapi_app.state.confirmation_ui_managers["telegram"] = (
                self.telegram_service.confirmation_manager
            )
            self._turn_lease_registry().register_resumer(
                TELEGRAM_RESUMER,
                TelegramTurnResumer(self.telegram_service.update_handler),
            )
            logger.info(
                "TelegramService instantiated and stored in FastAPI app state during setup_dependencies."
            )
        else:
            self.telegram_service = None
            self.fastapi_app.state.telegram_service = None
            logger.info("Telegram service disabled (telegram_enabled=False)")

    def _setup_event_system(self) -> None:
        """Initialize configured event sources and their processor."""
        assert self.fastapi_app is not None
        # Initialize event system if enabled
        event_config = self.config.event_system
        if event_config.enabled:
            event_sources = {}  # Dict, not list

            assert self.plugin_runtime is not None
            event_sources.update(self.plugin_runtime.event_sources())

            # Always add indexing source since it's needed for document indexing events
            self.indexing_source = IndexingSource()
            event_sources["indexing"] = self.indexing_source
            logger.info("Created IndexingSource for document indexing events")

            # Add webhook source if enabled
            if event_config.sources.webhook.enabled:
                self.webhook_source = WebhookEventSource()
                event_sources["webhook"] = self.webhook_source
                self.fastapi_app.state.webhook_source = self.webhook_source
                logger.info("Created WebhookEventSource for incoming webhooks")
            else:
                self.webhook_source = None

            if event_config.sources.mcp.enabled and any(
                is_http_mcp_server(server)
                for server in self.config.mcp_config.mcpServers.values()
            ):
                event_sources[EventSourceType.mcp.value] = MCPEventSource(
                    servers=self.config.mcp_config.mcpServers,
                    database=self._database,
                    config=event_config.sources.mcp,
                )
                logger.info("Created MCPEventSource for MCP server events")

            if event_sources:
                sample_interval_hours = event_config.storage.sample_interval_hours

                assert self.database_engine is not None, (
                    "Database engine must be initialized before creating EventProcessor"
                )
                self.event_processor = EventProcessor(
                    sources=event_sources,
                    sample_interval_hours=sample_interval_hours,
                    config=cast(
                        "EventConditionEvaluatorConfig",
                        event_config.model_dump(),
                    ),
                    get_db_context_func=self._database,
                    timezone=ZoneInfo(
                        self.config.default_profile_settings.processing_config.timezone
                    ),
                    profile_wake_llm_flags={
                        profile.id: profile.processing_config.allow_wake_llm
                        for profile in self.config.service_profiles
                    },
                    trusted_event_server_ids=[
                        server_id
                        for server_id, server in self.config.mcp_config.mcpServers.items()
                        if server.trusted_events
                    ],
                    trusted_event_sources=[
                        EventSourceType.home_assistant.value
                        for ha_cfg in self.config.plugins.home_assistant.values()
                        if ha_cfg.events and ha_cfg.trusted_events
                    ],
                )
                logger.info(
                    f"Event processor initialized with {len(event_sources)} sources"
                )
                # Processing services are built before the event system, so they
                # get the sources here rather than at construction.
                for service in self.processing_services_registry.values():
                    if isinstance(service, ProcessingService):
                        service.event_sources = self.event_processor.sources
                if self.fastapi_app is not None:
                    self.fastapi_app.state.event_sources = self.event_processor.sources
            else:
                logger.info("Event system enabled but no event sources configured")

    def _setup_remote_a2a_profile(self, profile_conf: ServiceProfile) -> None:
        """Create a RemoteA2AService for a remote A2A profile."""
        from family_assistant.a2a.auth import A2AAuthConfig  # noqa: PLC0415
        from family_assistant.a2a.client import A2AClientWrapper  # noqa: PLC0415
        from family_assistant.a2a.remote_service import (  # noqa: PLC0415
            RemoteA2AService,
        )
        from family_assistant.processing.types import (  # noqa: PLC0415
            RemoteServiceConfig,
        )

        remote_config = profile_conf.remote_a2a
        assert remote_config is not None  # caller checked

        auth_config = A2AAuthConfig(
            type=remote_config.auth.type,
            token_env=remote_config.auth.token_env,
            header_name=remote_config.auth.header_name,
        )

        # Validate auth env vars at startup
        auth_errors = auth_config.validate_env_vars()
        if auth_errors:
            logger.warning(
                "Remote A2A profile '%s' has auth config issues: %s",
                profile_conf.id,
                "; ".join(auth_errors),
            )

        if self.attachment_registry is None:
            raise RuntimeError(
                "AttachmentRegistry must be initialized before remote A2A profiles."
            )
        attachments = A2AAttachmentTransfer(
            attachment_registry=self.attachment_registry,
            db_context=self._database(),
        )

        client = A2AClientWrapper(
            agent_url=remote_config.agent_url,
            auth_config=auth_config,
            timeout=remote_config.timeout_seconds,
            attachments=attachments,
        )

        # The async wall-clock cap is decoupled from the per-HTTP-call timeout: an
        # async delegation is polled across many short calls and may legitimately
        # run far longer than a single request, so default it to one hour rather
        # than killing the run at the timeout_seconds boundary. The cap only reaps
        # a genuinely orphaned remote run; the assistant can poll status within it.
        max_async_seconds = (
            remote_config.max_async_seconds
            if remote_config.max_async_seconds is not None
            else DEFAULT_REMOTE_MAX_ASYNC_SECONDS
        )
        service_config = RemoteServiceConfig(
            id=profile_conf.id,
            description=profile_conf.description
            or remote_config.skills_description
            or f"Remote A2A agent at {remote_config.agent_url}",
            delegation_security_level=profile_conf.processing_config.delegation_security_level,
            allowed_delegation_sources=profile_conf.processing_config.allowed_delegation_sources,
            confirmation_timeout_seconds=profile_conf.tools_config.confirmation_timeout_seconds,
            poll_interval_seconds=remote_config.poll_interval_seconds,
            max_async_seconds=max_async_seconds,
            timeout_seconds=remote_config.timeout_seconds,
        )

        service = RemoteA2AService(
            service_config=service_config,
            client=client,
            attachments=attachments,
        )

        self.processing_services_registry[profile_conf.id] = service
        logger.info(
            "Registered remote A2A profile '%s' -> %s",
            profile_conf.id,
            remote_config.agent_url,
        )

    async def start_services(self) -> None:
        """Starts all long-running services and waits for shutdown."""
        if not self.default_processing_service or not self.embedding_generator:
            raise RuntimeError("Dependencies not set up before starting services.")
        assert self.fastapi_app is not None, "FastAPI app not initialized"

        # Only start Telegram polling if enabled
        if self.telegram_enabled:
            if not self.telegram_service:
                raise RuntimeError(
                    "TelegramService not initialized before starting services."
                )
            await self.telegram_service.start_polling()
            logger.info("TelegramService polling started.")
        else:
            logger.info("Telegram service disabled, skipping polling.")

        # Get port from config, default to 8000
        server_port = self.config.server_port

        if self.server_socket is not None:
            # Use the pre-bound socket to avoid race conditions
            uvicorn_config = uvicorn.Config(
                self.fastapi_app,
                fd=self.server_socket.fileno(),
                log_level="info",
                timeout_keep_alive=UVICORN_KEEP_ALIVE_SECONDS,
            )
            logger.info(f"Web server using pre-bound socket on port {server_port}")
        else:
            # Use normal host/port binding
            uvicorn_config = uvicorn.Config(
                self.fastapi_app,
                host="0.0.0.0",
                port=server_port,
                log_level="info",
                timeout_keep_alive=UVICORN_KEEP_ALIVE_SECONDS,
            )
            logger.info(f"Web server running on http://0.0.0.0:{server_port}")

        server = ShutdownForwardingServer(
            uvicorn_config, on_exit_signal=self.initiate_shutdown
        )
        self.uvicorn_server_task = asyncio.create_task(server.serve())

        if self.config.metrics_enabled:
            self.metrics_server = start_metrics_exporter(
                self.config.metrics_port, addr=self.config.metrics_bind_host
            )

        logger.info(
            "In development, run 'poe dev' and access the app at http://localhost:5173"
        )

        default_profile_conf = next(
            p
            for p in self.config.service_profiles
            if p.id == self.default_processing_service.service_config.id
        )

        worker_timezone = ZoneInfo(default_profile_conf.processing_config.timezone)

        # Build a pool of in-process workers. Multiple workers are required so a
        # handler that parks on an in-process future (e.g. a confirmation-gated
        # delegated run) is unblocked by a sibling that services the task resolving
        # it; in-process only, since workers share in-memory futures and registries
        # within this event loop. The reserved workers additionally keep capacity
        # free for interactive work while the general ones are busy.
        # The workers run delegation wake turns, so they are what resumes one.
        self._turn_lease_registry().register_resumer(
            DELEGATION_WAKE_RESUMER, DelegationWakeResumer(self._database())
        )
        self._turn_lease_registry().register_self_deciding_resumer(
            DELEGATED_RUN_RESUMER, DelegatedRunResumer(self._database())
        )
        self.background_turns = BackgroundTurnRunner(
            max_concurrent=self.config.max_background_turns,
            lease_registry=self._turn_lease_registry(),
        )
        worker_count = self.config.task_worker_count
        reserved_worker_count = self.config.reserved_task_worker_count
        worker_lanes: list[TaskPriority | None] = [None] * worker_count + [
            TaskPriority.INTERACTIVE
        ] * reserved_worker_count
        self.task_workers = [
            self._build_task_worker(
                default_timezone=worker_timezone,
                engine=self._require_database_engine(),
                min_priority=min_priority,
            )
            for min_priority in worker_lanes
        ]
        self.task_worker_tasks = [
            asyncio.create_task(worker.run()) for worker in self.task_workers
        ]
        logger.info(
            f"Started task worker pool with {worker_count} general and "
            f"{reserved_worker_count} reserved worker(s): "
            f"{[w.worker_id for w in self.task_workers]}"
        )

        # Start health monitoring for the task worker pool
        self.health_monitor_task = asyncio.create_task(
            self._monitor_task_worker_health()
        )
        self.turn_lease_heartbeat_task = asyncio.create_task(
            self._turn_lease_registry().run_heartbeat(
                Database(self._require_database_engine())
            )
        )

        await self._run_startup_tasks()

        await self.shutdown_event.wait()
        logger.info("Shutdown signal received by Assistant. Stopping services...")
        # First, while uvicorn drains: the suspension grace is the part of the
        # termination budget worth spending.
        await self._suspend_turns()

        if server.started and self.uvicorn_server_task:
            server.should_exit = True
            await self.uvicorn_server_task
            logger.info("Web server stopped.")

        # Final cleanup will be in stop_services, called from main's finally block.

    async def _run_startup_tasks(self) -> None:
        """Start the event processor and seed the work that startup schedules.

        Called once the task worker pool is running, which is what every task
        seeded here depends on. The event processor is optional -- a deployment
        can turn the event system off -- so only the tasks that belong to it
        sit behind that guard; the memory steps do not.
        """
        if self.event_processor:
            self.event_processor_task = asyncio.create_task(
                self.event_processor.start()
            )
            logger.info("Event processor started")

            # Create system cleanup task
            await self._setup_system_tasks()

        await self._record_memory_enablement()
        await self._seed_memory_review_sweep()
        await self._seed_conversation_summary_sweep()
        await self._seed_egress_credential_rotation()

        if self.plugin_runtime is None:
            return
        assert self.database_engine is not None
        self.plugin_startup_task = asyncio.create_task(
            self.plugin_runtime.on_startup(
                PluginStartupContext(
                    database=Database(self.database_engine),
                    shared_workspace_path=Path(self.config.shared_workspace_path),
                )
            )
        )

    def _turn_lease_registry(self) -> TurnLeaseRegistry:
        assert self.fastapi_app is not None, "FastAPI app not initialized"
        return self.fastapi_app.state.turn_lease_registry

    async def _suspend_turns(self) -> None:
        """Suspend in-progress turns so another process can resume them."""
        if self.fastapi_app is None:
            return
        try:
            await self._turn_lease_registry().suspend_all()
        except Exception:
            logger.exception("Failed to suspend in-progress turns for shutdown")

    async def _hand_off_turn_leases(self) -> None:
        """Make suspended turns' leases due now rather than when they expire."""
        if self.fastapi_app is None or self.database_engine is None:
            return
        try:
            await self._turn_lease_registry().hand_off(Database(self.database_engine))
        except Exception:
            # The leases still expire on their own; resumption is only delayed.
            logger.exception("Failed to hand off suspended turn leases")

    def initiate_shutdown(self, signal_name: str) -> None:
        """Sets the shutdown event to begin graceful shutdown."""
        if not self.shutdown_event.is_set():
            logger.warning(
                f"Received signal {signal_name}. Initiating shutdown via Assistant..."
            )
            self.shutdown_event.set()
        else:
            logger.warning(
                f"Shutdown already in progress. Signal {signal_name} received again."
            )

    def _memory_contributing_profiles(self) -> set[str]:
        """The profiles that actually feed the memory curator.

        Through the effective setting, so the master switch empties this set
        the same way it takes memory out of every profile's context and tools.
        """
        return {
            profile.id
            for profile in self.config.service_profiles
            if self.config.effective_memory_contribute(profile)
        }

    def _configured_memory_contributing_profiles(self) -> set[str]:
        """The profiles an operator has configured to feed the memory curator.

        The raw setting, master switch aside: only the enablement boundary uses
        it, because the switch pauses the mechanism rather than ending a
        profile's contribution, and a boundary discarded while it was off could
        not be restored by turning it back on.
        """
        return {
            profile.id
            for profile in self.config.service_profiles
            if profile.processing_config.memory_contribute
        }

    async def _record_memory_enablement(self) -> None:
        """Reconcile the stored contribution boundary with the configuration.

        See docs/design/conversation-memory.md, "Enablement boundary": each time
        contribution is turned on for a profile the moment is recorded, and a
        review considers only rows newer than it, so turning the feature on
        learns from what is said next rather than spending a burst of model
        calls on months of old conversation. Run at startup because that is
        when the configuration is read; a profile already recorded as
        contributing keeps the moment it has, so a restart does not re-stamp
        the boundary and discard everything said since. This is the one place
        that reads the configured setting rather than the effective one:
        ``memory_config.enabled: false`` pauses the mechanism, and a deployment
        that turns it back on resumes from the moments it already had.
        """
        assert self.database_engine is not None, (
            "Database engine must be initialized before recording memory enablement"
        )
        await Database(self.database_engine).memory_review.record_enablement(
            profile_ids_contributing=self._configured_memory_contributing_profiles(),
            now=datetime.now(UTC),
        )

    async def _seed_memory_review_sweep(self) -> None:
        """Schedule the recurring review sweep, when there is anything to sweep.

        Two conditions, and both are deliberate. The master switch is what a
        deployment turns the whole mechanism off with; the contributor check is
        what keeps a deployment that has turned contribution off on every
        profile from running a query every few minutes that can only ever
        return nothing. A sweep seeded by an earlier configuration and left
        behind by a later one is harmless: the handler reads the same two
        conditions and returns immediately.

        Nothing else gates it. The sweep is run by the task worker pool, which
        `run` always starts -- there is no configuration that leaves a
        deployment without one -- so this is seeded from startup directly
        rather than from `_setup_system_tasks`, which only runs when the event
        system is enabled and would otherwise leave memory fully on with no
        curator ever running.
        """
        assert self.database_engine is not None, (
            "Database engine must be initialized before seeding the review sweep"
        )
        db_ctx = Database(self.database_engine)
        settings = self.config.memory_config.to_review_settings()
        contributors = self._memory_contributing_profiles()
        if not settings.enabled or not contributors:
            logger.info(
                "Memory review sweep not scheduled: "
                f"enabled={settings.enabled}, contributing profiles={len(contributors)}."
            )
            return
        try:
            await db_ctx.tasks.enqueue(
                task_id=MEMORY_REVIEW_SWEEP_TASK_ID,
                task_type=MEMORY_REVIEW_SWEEP_TASK_TYPE,
                payload={},
                scheduled_at=datetime.now(UTC),
                recurrence_rule=(
                    f"FREQ=MINUTELY;INTERVAL={settings.sweep_interval_minutes}"
                ),
                max_retries_override=5,
                priority=TaskPriority.BACKGROUND,
            )
            logger.info(
                "Memory review sweep scheduled every "
                f"{settings.sweep_interval_minutes} minute(s) for "
                f"{len(contributors)} contributing profile(s)."
            )
        except Exception:
            # Logged rather than raised, as every other system task setup is:
            # a sweep that failed to seed is re-seeded on the next restart, and
            # nothing else in startup depends on it.
            logger.exception("Memory review sweep task setup failed")

    async def _seed_conversation_summary_sweep(self) -> None:
        """Schedule the recurring conversation-summary sweep, when enabled.

        Seeded from startup directly, like the memory review sweep, because the
        task worker pool always runs. A sweep left queued by an earlier
        configuration that enabled summaries finds no handler-side summarizer
        and returns at once.
        """
        if self._conversation_summarizer is None:
            return
        assert self.database_engine is not None, (
            "Database engine must be initialized before seeding the summary sweep"
        )
        interval = self.config.conversation_summaries.sweep_interval_minutes
        try:
            await Database(self.database_engine).tasks.enqueue(
                task_id=CONVERSATION_SUMMARY_SWEEP_TASK_ID,
                task_type=CONVERSATION_SUMMARY_SWEEP_TASK_TYPE,
                payload={},
                scheduled_at=datetime.now(UTC),
                recurrence_rule=f"FREQ=MINUTELY;INTERVAL={interval}",
                max_retries_override=5,
                priority=TaskPriority.BACKGROUND,
            )
            logger.info(
                f"Conversation summary sweep scheduled every {interval} minute(s)."
            )
        except Exception:
            # Logged rather than raised, as the other system task setups are:
            # a sweep that failed to seed is re-seeded on the next restart.
            logger.exception("Conversation summary sweep task setup failed")

    def _stored_egress_credentials(self) -> StoredGitHubCredentials | None:
        """What the store must hold for every profile's sandbox, if anything."""
        return stored_github_credentials(
            profile.processing_config.antigravity_config.environment
            for profile in self.config.service_profiles
            if profile.processing_config.antigravity_config is not None
        )

    async def _seed_egress_credential_rotation(self) -> None:
        """Schedule rotation of the stored sandbox egress credential, if one is used.

        Seeded only when a profile's egress rules put a credential in the store:
        rotating one nobody references would keep a live GitHub token at Google
        for no run to use. Seeded from startup directly, like the memory review
        sweep, because it depends on the task worker pool and not on the event
        system. See docs/design/antigravity-stored-egress-credentials.md.
        """
        assert self.database_engine is not None, (
            "Database engine must be initialized before seeding credential rotation"
        )
        if self._stored_egress_credentials() is None:
            logger.info(
                "Egress credential rotation not scheduled: no profile stores one."
            )
            return
        try:
            await Database(self.database_engine).tasks.enqueue(
                task_id=EGRESS_CREDENTIAL_ROTATION_TASK_ID,
                task_type=EGRESS_CREDENTIAL_ROTATION_TASK_TYPE,
                payload={},
                scheduled_at=datetime.now(UTC),
                recurrence_rule=(
                    "FREQ=MINUTELY;"
                    f"INTERVAL={EGRESS_CREDENTIAL_ROTATION_INTERVAL_MINUTES}"
                ),
                max_retries_override=5,
                priority=TaskPriority.BACKGROUND,
            )
            logger.info(
                "Egress credential rotation scheduled every "
                f"{EGRESS_CREDENTIAL_ROTATION_INTERVAL_MINUTES} minute(s)."
            )
        except Exception:
            # Logged rather than raised, as every other system task setup is:
            # rotation that failed to seed is re-seeded on the next restart, and
            # each submit still stores a freshly minted token in the meantime.
            logger.exception("Egress credential rotation task setup failed")

    async def _setup_system_tasks(self) -> None:
        """Upsert system tasks on startup."""

        async def setup_tasks() -> None:
            assert self.database_engine is not None, (
                "Database engine must be initialized before setting up system tasks"
            )
            db_ctx = Database(self.database_engine)
            # Get the timezone from the default profile
            if not self.default_processing_service:
                logger.error(
                    "Default processing service not available for system tasks setup"
                )
                return

            local_tz = self.default_processing_service.service_config.timezone

            # Get current time in local timezone and calculate next 3 AM local time
            now_local = datetime.now(local_tz)
            next_3am_local = now_local.replace(
                hour=3, minute=0, second=0, microsecond=0
            )

            # If it's already past 3 AM today, schedule for tomorrow
            if now_local >= next_3am_local:
                next_3am_local += timedelta(days=1)

            # Convert to UTC for storage
            next_3am_utc = next_3am_local.astimezone(UTC)

            # Upsert the system event cleanup task
            try:
                await db_ctx.tasks.enqueue(
                    task_id="system_event_cleanup_daily",
                    task_type="system_event_cleanup",
                    payload={"retention_hours": 48},
                    scheduled_at=next_3am_utc,
                    recurrence_rule="FREQ=DAILY;BYHOUR=3;BYMINUTE=0",
                    max_retries_override=5,  # Higher retry count for system tasks
                    priority=TaskPriority.BACKGROUND,
                )
                logger.info(
                    f"System event cleanup task scheduled for {next_3am_local} ({local_tz})"
                )
            except Exception as e:
                # If task already exists, this is fine - just log it
                logger.info(f"System event cleanup task setup: {e}")

            # Upsert the error log cleanup task
            try:
                # Get retention days from config
                error_log_retention_days = (
                    self.config.logging.database_errors.retention_days
                )

                await db_ctx.tasks.enqueue(
                    task_id="system_error_log_cleanup_daily",
                    task_type="system_error_log_cleanup",
                    payload={"retention_days": error_log_retention_days},
                    scheduled_at=next_3am_utc,
                    recurrence_rule="FREQ=DAILY;BYHOUR=3;BYMINUTE=0",
                    max_retries_override=5,  # Higher retry count for system tasks
                    priority=TaskPriority.BACKGROUND,
                )
                logger.info(
                    f"System error log cleanup task scheduled for {next_3am_local} ({local_tz}) with {error_log_retention_days} day retention"
                )
            except Exception as e:
                # If task already exists, this is fine - just log it
                logger.info(f"System error log cleanup task setup: {e}")

            try:
                await db_ctx.tasks.enqueue(
                    task_id="system_voice_session_cleanup_daily",
                    task_type="voice_session_cleanup",
                    payload={},
                    scheduled_at=next_3am_utc,
                    recurrence_rule="FREQ=DAILY;BYHOUR=3;BYMINUTE=0",
                    max_retries_override=5,
                    priority=TaskPriority.BACKGROUND,
                )
            except Exception as e:
                logger.info(f"Voice session cleanup task setup: {e}")

            # Upsert the stale delegation run reaper (runs hourly so a
            # stranded run that never retried is surfaced reasonably soon).
            try:
                await db_ctx.tasks.enqueue(
                    task_id="system_delegation_run_cleanup_hourly",
                    task_type="delegation_run_cleanup",
                    payload={},
                    scheduled_at=datetime.now(UTC),
                    recurrence_rule="FREQ=HOURLY;BYMINUTE=0",
                    max_retries_override=5,
                    priority=TaskPriority.BACKGROUND,
                )
                logger.info("Delegation run cleanup task scheduled (hourly)")
            except Exception as e:
                logger.info(f"Delegation run cleanup task setup: {e}")

            # Upsert the confirmation expiry sweep. It runs once at startup,
            # which is when prompts orphaned by a restart are found, and
            # hourly after that.
            try:
                await db_ctx.tasks.enqueue(
                    task_id="system_confirmation_expiry_hourly",
                    task_type="confirmation_expiry",
                    payload={},
                    scheduled_at=datetime.now(UTC),
                    recurrence_rule="FREQ=HOURLY;BYMINUTE=0",
                    max_retries_override=5,
                    priority=TaskPriority.BACKGROUND,
                )
                logger.info("Confirmation expiry sweep scheduled (hourly)")
            except Exception:
                logger.exception("Confirmation expiry sweep setup failed")

            # Upsert the completed automation cleanup task
            try:
                await db_ctx.tasks.enqueue(
                    task_id="system_completed_automation_cleanup_daily",
                    task_type="completed_automation_cleanup",
                    payload={"retention_hours": 24},
                    scheduled_at=next_3am_utc,
                    recurrence_rule="FREQ=DAILY;BYHOUR=3;BYMINUTE=0",
                    max_retries_override=5,
                    priority=TaskPriority.BACKGROUND,
                )
                logger.info(
                    f"Completed automation cleanup task scheduled for {next_3am_local} ({local_tz})"
                )
            except Exception as e:
                logger.warning(f"Completed automation cleanup task setup: {e}")

            # Upsert the stale automation reaper. One-shot automations that
            # are still armed for something that already happened without them
            # -- a worker that died, a recurrence rule with nothing left --
            # never fire, so nothing else ever collects them.
            try:
                await db_ctx.tasks.enqueue(
                    task_id="system_stale_automation_cleanup_daily",
                    task_type="stale_automation_cleanup",
                    payload={},
                    scheduled_at=next_3am_utc,
                    recurrence_rule="FREQ=DAILY;BYHOUR=3;BYMINUTE=0",
                    max_retries_override=5,
                    priority=TaskPriority.BACKGROUND,
                )
                logger.info(
                    f"Stale automation cleanup task scheduled for {next_3am_local} ({local_tz})"
                )
            except Exception:
                logger.exception("Stale automation cleanup task setup failed")

            # Upsert the unreferenced attachment reaper. Uploads commit their
            # row before the message that references them exists, so a send
            # that never persists a message leaves the row and file behind.
            try:
                await db_ctx.tasks.enqueue(
                    task_id="system_attachment_cleanup_daily",
                    task_type="attachment_cleanup",
                    payload={"grace_hours": 24},
                    scheduled_at=next_3am_utc,
                    recurrence_rule="FREQ=DAILY;BYHOUR=3;BYMINUTE=0",
                    max_retries_override=5,
                    priority=TaskPriority.BACKGROUND,
                )
                logger.info(
                    f"Attachment cleanup task scheduled for {next_3am_local} ({local_tz})"
                )
            except Exception:
                # The enqueue upserts, so a failure here is a real one, and it
                # leaves the reaper with no caller until the next restart.
                logger.exception("Attachment cleanup task setup failed")

            if self.embedding_generator is None:
                logger.info(
                    "No embedding generator configured; skipping the message "
                    "history backfill, which has nothing to index with."
                )
            else:
                try:
                    await enqueue_message_history_backfill_task(
                        db_ctx,
                        embedding_model=self.embedding_generator.model_name,
                    )
                    logger.info("Message history backfill task scheduled")
                except Exception as e:
                    logger.warning(f"Message history backfill task setup: {e}")

        try:
            await setup_tasks()
        except RuntimeError as e:
            if "different loop" in str(e):
                logger.warning(
                    "Skipping system tasks setup due to event loop mismatch. "
                    "This can happen during startup and tasks will be set up on next restart."
                )
            else:
                logger.error(f"Failed to setup system tasks: {e}")
        except Exception as e:
            logger.error(f"Failed to setup system tasks: {e}")

    def _build_task_worker(
        self,
        default_timezone: ZoneInfo,
        engine: AsyncEngine,
        min_priority: TaskPriority | None = None,
    ) -> TaskWorker:
        """Construct and fully configure a single TaskWorker for the pool.

        Every worker in the pool is built here so they share an identical handler
        set and the same shared dependencies (processing service, confirmation
        waiters/managers, etc.), and they share the application engine -- one
        database, one engine, one connection pool. ``min_priority`` is what makes
        a worker reserved: it decides which of those handlers the worker actually
        dequeues for, so a general worker (``None``) picks up any queued task
        while a reserved one takes only interactive, non-parking work.
        """
        if self.default_processing_service is None:
            raise RuntimeError("default_processing_service must be set before workers")
        if self.embedding_generator is None:
            raise RuntimeError("embedding_generator must be set before workers")
        if self.fastapi_app is None:
            raise RuntimeError("fastapi_app must be set before workers")
        worker = TaskWorker(
            processing_service=self.default_processing_service,
            chat_interface=self.telegram_service.chat_interface
            if self.telegram_service
            else NullChatInterface(),
            calendar_config=_calendar_config_to_dict(self.config.calendar_config),
            timezone=default_timezone,
            embedding_generator=self.embedding_generator,
            # shutdown_event is likely handled internally by TaskWorker or passed differently
            indexing_source=getattr(
                self, "indexing_source", None
            ),  # Pass indexing source if available
            event_sources=self.event_processor.sources
            if self.event_processor
            else None,
            engine=engine,  # Dedicated per-worker engine
            chat_interfaces=self.fastapi_app.state.chat_interfaces,
            confirmation_result_waiters=self.confirmation_result_waiters,
            confirmation_ui_managers=self.fastapi_app.state.confirmation_ui_managers,
            notification_dispatcher=self.notification_dispatcher,
            stream_hub=self.fastapi_app.state.conversation_stream_hub,
            min_priority=min_priority,
            # Web threads stream their first turn live; other surfaces' threads
            # run in the worker itself.
            thread_turn_runner=WebThreadTurnRunner(self.fastapi_app.state),
            turn_lease_registry=self._turn_lease_registry(),
            background_turns=self.background_turns,
        )
        worker.register_task_handler("log_message", task_wrapper_handle_log_message)
        if self.document_indexer:
            worker.register_task_handler(
                "process_uploaded_document",
                self.document_indexer.process_document,
                workload=Workload.BACKGROUND,
            )
        if self.email_indexer:
            worker.register_task_handler(
                "index_email",
                self.email_indexer.handle_index_email,
                workload=Workload.BACKGROUND,
            )
        worker.register_task_handler(
            EMAIL_INTAKE_ACTION_TASK_TYPE,
            handle_email_intake_action,
            workload=Workload.BACKGROUND,
        )
        if self.notes_indexer:
            worker.register_task_handler(
                "index_note",
                self.notes_indexer.handle_index_note,
                workload=Workload.BACKGROUND,
            )
        worker.register_task_handler(
            "llm_callback",
            functools.partial(
                handle_llm_callback,
                stream_hub=self.fastapi_app.state.conversation_stream_hub,
            ),
            workload=Workload.BACKGROUND,
        )
        worker.register_task_handler(
            TURN_RESUME_TASK_TYPE,
            self._turn_lease_registry().handle_resume_task,
        )
        worker.register_task_handler(
            "delegated_profile_run",
            worker.handle_delegated_profile_run,
        )
        worker.register_task_handler(
            DELEGATION_DELIVERY_TASK_TYPE,
            worker.handle_delegation_delivery,
        )
        worker.register_task_handler(
            "delegation_poll",
            worker.handle_delegation_poll,
        )
        worker.register_task_handler(
            "delegation_reconcile",
            worker.handle_delegation_reconcile,
        )
        worker.register_task_handler(
            "delegation_run_cleanup",
            worker.handle_delegation_run_cleanup,
        )
        worker.register_task_handler(
            "embed_and_store_batch",
            handle_embed_and_store_batch,
            workload=Workload.BACKGROUND,
        )
        worker.register_task_handler(
            "index_message_history_batch",
            handle_index_message_history_batch,
            workload=Workload.BACKGROUND,
        )
        worker.register_task_handler(
            "system_event_cleanup", handle_system_event_cleanup
        )
        worker.register_task_handler(
            "system_error_log_cleanup", handle_system_error_log_cleanup
        )
        worker.register_task_handler(
            "voice_session_cleanup", handle_voice_session_cleanup
        )
        worker.register_task_handler(
            "script_execution", handle_script_execution, workload=Workload.BACKGROUND
        )
        worker.register_task_handler(
            SCHEDULE_AUTOMATION_ADVANCE_TASK_TYPE,
            worker.handle_schedule_automation_advance,
        )
        worker.register_task_handler(
            CONFIRMATION_TOOL_EXECUTION_TASK_TYPE,
            handle_confirmation_tool_execution,
        )
        worker.register_task_handler(
            "completed_automation_cleanup", handle_completed_automation_cleanup
        )
        worker.register_task_handler(
            "stale_automation_cleanup", handle_stale_automation_cleanup
        )
        worker.register_task_handler("confirmation_expiry", handle_confirmation_expiry)
        worker.register_task_handler("attachment_cleanup", handle_attachment_cleanup)
        worker.register_task_handler(
            "reindex_document",
            self.handle_reindex_document,
            workload=Workload.BACKGROUND,
        )
        worker.register_task_handler(
            MEMORY_REVIEW_SWEEP_TASK_TYPE,
            make_memory_review_sweep_handler(
                settings=self.config.memory_config.to_review_settings(),
                configured_contributors=self._memory_contributing_profiles(),
            ),
            workload=Workload.BACKGROUND,
        )
        worker.register_task_handler(
            CONVERSATION_SUMMARY_SWEEP_TASK_TYPE,
            make_conversation_summary_sweep_handler(
                summarizer=self._conversation_summarizer,
                config=self.config.conversation_summaries,
                stream_hub=self.fastapi_app.state.conversation_stream_hub,
            ),
            workload=Workload.BACKGROUND,
        )
        worker.register_task_handler(
            MEMORY_REVIEW_TASK_TYPE,
            make_memory_review_handler(
                settings=self.config.memory_config.to_review_settings(),
                configured_contributors=self._memory_contributing_profiles(),
                limits=self.config.memory_config.to_limits(),
                # A message row stores who wrote it as a user id and nothing
                # more, so the transcript's sender names come from the
                # operator's own `users` configuration. Config rather than a
                # live interface lookup: a review renders rows that may be a
                # day old, and the name a deployment chose is the one the
                # household recognises.
                name_for_user_id=UserIdentityResolver(
                    self.config
                ).label_for_stored_user_id,
            ),
            workload=Workload.BACKGROUND,
        )
        worker.register_task_handler(
            EGRESS_CREDENTIAL_ROTATION_TASK_TYPE,
            make_egress_credential_rotation_handler(
                needs=self._stored_egress_credentials(),
                api_key=(
                    self.config.gemini_api_key.get_secret_value()
                    if self.config.gemini_api_key
                    else None
                ),
            ),
        )
        for task_type, handler in plugin_task_handlers().items():
            if task_type in worker.task_handlers:
                msg = f"A plugin registers core task type {task_type!r}"
                raise ValueError(msg)
            worker.register_task_handler(task_type, handler)
        logger.info(f"Registered task handlers for worker {worker.worker_id}")
        return worker

    async def _check_and_restart_workers(self) -> None:
        """Run one health-check pass over the pool, restarting dead/stuck workers.

        Each worker is checked individually so a single dead or stuck worker is
        restarted in place without disturbing its healthy siblings. Restarting
        reuses the same TaskWorker instance (same engine and handlers) on a fresh
        ``run()`` task; the new task replaces the old one at the same pool index.
        """
        for index, worker in enumerate(self.task_workers):
            worker_task = self.task_worker_tasks[index]

            if worker_task.done():
                if worker_task.cancelled():
                    logger.warning(
                        f"Task worker {worker.worker_id} was cancelled, restarting..."
                    )
                else:
                    try:
                        # This re-raises any exception that occurred in the task
                        worker_task.result()
                        logger.warning(
                            f"Task worker {worker.worker_id} exited normally, "
                            "restarting..."
                        )
                    except Exception as e:
                        logger.exception(
                            f"Task worker {worker.worker_id} crashed with error: {e}"
                        )

                logger.info(f"Restarting task worker {worker.worker_id}...")
                self.task_worker_tasks[index] = asyncio.create_task(worker.run())
                continue

            stuck_reason = worker.stuck_reason()
            if stuck_reason is not None:
                logger.error(
                    f"Task worker {worker.worker_id} appears stuck ({stuck_reason}), "
                    "cancelling and restarting..."
                )
                worker_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await worker_task

                self.task_worker_tasks[index] = asyncio.create_task(worker.run())
                logger.info(f"Task worker {worker.worker_id} restarted after stalling")

    async def _monitor_task_worker_health(self) -> None:
        """Monitors the health of the task worker pool and restarts dead workers."""
        HEALTH_CHECK_INTERVAL = 30  # Check every 30 seconds

        while not self.shutdown_event.is_set():
            try:
                await asyncio.sleep(HEALTH_CHECK_INTERVAL)

                if not self.task_workers or not self.task_worker_tasks:
                    continue

                await self._check_and_restart_workers()
                await self._sample_task_queue_state()

            except asyncio.CancelledError:
                # Shutdown requested
                break
            except Exception as e:
                logger.exception(f"Error in task worker health monitor: {e}")
                await asyncio.sleep(HEALTH_CHECK_INTERVAL)

        logger.info("Task worker health monitor stopped")

    async def _sample_task_queue_state(self) -> None:
        """Publish the queue-state and due-latency gauges for the whole pool.

        Sampled here, once per health-check period, rather than by each worker
        on each poll: the gauges describe the queue, not a worker, and several
        workers publishing interleaved readings of the same numbers would make
        the series depend on how many happened to poll last.
        """
        snapshot = await self._database().tasks.queue_state_snapshot(datetime.now(UTC))
        for priority, lane in snapshot.lanes.items():
            record_task_queue_state(
                priority=priority.label,
                scheduled=lane.scheduled,
                due=lane.due,
                processing=lane.processing,
                stalled=lane.stalled,
                exhausted=lane.exhausted,
                due_latency_seconds=lane.due_latency_seconds,
            )

    async def stop_services(self) -> None:
        """Gracefully stops all managed services."""
        if self._is_shutdown_complete:
            logger.info("stop_services already completed.")
            return

        logger.info("Assistant stop_services called.")
        # Ensure shutdown_event is set, in case stop_services is called directly
        if not self.shutdown_event.is_set():
            self.shutdown_event.set()

        # Closed before anything else waits: the exporter owns a listening
        # socket on its own thread, and a test that starts two Assistants in a
        # row would otherwise fail to bind the second.
        if self.metrics_server is not None:
            self.metrics_server.shutdown()
            self.metrics_server.server_close()
            self.metrics_server = None

        # Before the workers go: a turn may be waiting on work they service.
        await self._suspend_turns()

        # Cancel only the background tasks we own (not all tasks in the event loop)
        # This prevents interfering with pytest-xdist workers and other infrastructure
        owned_tasks = []
        if self.health_monitor_task and not self.health_monitor_task.done():
            owned_tasks.append(self.health_monitor_task)
        if self.turn_lease_heartbeat_task and not self.turn_lease_heartbeat_task.done():
            owned_tasks.append(self.turn_lease_heartbeat_task)
        if self.event_processor_task and not self.event_processor_task.done():
            owned_tasks.append(self.event_processor_task)
        if self.plugin_startup_task and not self.plugin_startup_task.done():
            owned_tasks.append(self.plugin_startup_task)
        owned_tasks.extend(task for task in self.task_worker_tasks if not task.done())

        if owned_tasks:
            logger.info(f"Cancelling {len(owned_tasks)} owned background tasks...")
            for task in owned_tasks:
                task.cancel()
            await asyncio.gather(*owned_tasks, return_exceptions=True)
            logger.info("Owned background tasks cancelled.")

        # Turns no lease resumes -- callback and memory review tasks -- are
        # stopped while the database is still up, so they can hand their
        # tasks back to the queue.
        if self.background_turns is not None:
            await self.background_turns.cancel_all()

        # Only now that this process's workers are gone, so none of them can
        # claim a lease and be torn down with it.
        await self._hand_off_turn_leases()

        # Cancel in-flight non-blocking A2A send tasks so a shutdown does not
        # leave their a2a_tasks rows stuck in 'working'.
        a2a_tasks = [t for t in self.a2a_background_tasks.values() if not t.done()]
        if a2a_tasks:
            logger.info(f"Cancelling {len(a2a_tasks)} in-flight A2A send tasks...")
            for task in a2a_tasks:
                task.cancel()
            await asyncio.gather(*a2a_tasks, return_exceptions=True)

        if self.telegram_service:
            await self.telegram_service.stop_polling()

        # Stop event processor if running
        if self.event_processor:
            await self.event_processor.stop()
            logger.info("Event processor stopped")

        # Uvicorn server task is awaited in start_services after shutdown_event.wait()

        if (
            self.fastapi_app
            and self.fastapi_app.state.processing_services
            and isinstance(self.fastapi_app.state.processing_services, dict)
        ):
            logger.info(
                f"Closing tool providers for {len(self.fastapi_app.state.processing_services)} services..."
            )
            for (
                profile_id,
                service_instance,
            ) in self.fastapi_app.state.processing_services.items():
                if service_instance.kind == "remote":
                    try:
                        await service_instance.close()
                    except Exception as e:
                        logger.exception(
                            f"Error closing remote service '{profile_id}': {e}"
                        )
                elif (
                    hasattr(service_instance, "tools_provider")
                    and service_instance.tools_provider
                ):
                    try:
                        await service_instance.tools_provider.close()
                    except Exception as e:
                        logger.exception(
                            f"Error closing tools_provider for profile '{profile_id}': {e}"
                        )
        elif (
            self.default_processing_service
            and self.default_processing_service.tools_provider
        ):
            logger.warning(
                "Processing services registry not found, closing default tools_provider."
            )
            await self.default_processing_service.tools_provider.close()

        if self._tool_call_reviewer is not None:
            try:
                await self._tool_call_reviewer.close()
            except Exception:
                logger.exception("Error closing shared tool-call reviewer")

        if self.plugin_runtime is not None:
            await self.plugin_runtime.close()
        if self._jev_client is not None:
            await self._jev_client.close()
        try:
            await self.llm_connections.aclose()
        except Exception:
            logger.exception("Error closing LLM provider connections")
        if self.shared_httpx_client:
            await self.shared_httpx_client.aclose()
            logger.info("Shared httpx client closed.")

        # Close the error logging handler if it exists
        if self.error_logging_handler:
            self.error_logging_handler.close()
            logging.getLogger().removeHandler(self.error_logging_handler)
            logger.info("Error logging handler closed.")

        # Close database engine (only if we created it, not if it was injected)
        if self.database_engine and not self._injected_database_engine:
            await dispose_engine(self.database_engine)
            logger.info("Database engine disposed.")
        elif self._injected_database_engine:
            logger.info(
                "Database engine was injected, not disposing (managed by caller)."
            )

        self._is_shutdown_complete = True
        logger.info("Assistant stop_services finished.")

    def is_shutdown_complete(self) -> bool:
        return self._is_shutdown_complete

    async def handle_reindex_document(
        self,
        exec_context: ToolExecutionContext,
        # ast-grep-ignore: no-dict-any - Payload from generic task dispatch system (JSON deserialized)
        payload: dict[str, Any],
    ) -> None:
        await handle_reindex_document(
            exec_context, cast("ReindexDocumentPayload", payload)
        )
