"""
Direct Google Generative AI (Gemini) implementation for LLM interactions.
"""

import asyncio
import base64
import json
import logging
import mimetypes
import os
import re
import time
import uuid
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Mapping,
    Sequence,
)
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar, cast

if TYPE_CHECKING:
    from family_assistant.tools.types import ToolAttachment

import aiofiles
import httpx
import httpx2
from google import genai
from google.genai import types
from google.genai.client import DebugConfig
from google.genai.interactions import Interaction, Usage
from opentelemetry import trace
from pydantic import BaseModel, ValidationError

from family_assistant.config_models import AntigravityEnvironmentConfig
from family_assistant.json_schema import JsonSchemaObject
from family_assistant.llm import (
    BaseLLMClient,
    JsonObject,
    LLMOutput,
    LLMStreamEvent,
    StreamEventMetadata,
    StructuredOutputError,
    ToolCallFunction,
    ToolCallItem,
    UserMessageDict,
    _format_messages_for_debug,
    describe_attachment_for_fallback,
)
from family_assistant.llm.antigravity_egress import (
    AntigravityCredentialStore,
    AntigravityEgressResolver,
    EgressResolver,
    github_git_instruction,
)
from family_assistant.llm.call_context import current_service_tier
from family_assistant.llm.connections import ConnectionKey, ProviderConnections
from family_assistant.llm.deferred_tools import resolve_deferred_tools
from family_assistant.llm.genai_sdk import new_genai_client
from family_assistant.llm.google_types import (
    GeminiProviderMetadata,
    GeminiThoughtSignature,
)
from family_assistant.llm.messages import (
    AssistantMessage,
    ImageUrlContentPart,
    LLMMessage,
    MessageReasoningInfo,
    TextContentPart,
    ToolMessage,
    UserMessage,
    is_turn_scaffolding,
)
from family_assistant.llm.providers.gemini_interactions import (
    InteractionGenerationSettings,
    InteractionStepAccumulator,
    function_tools,
    history_steps,
    interaction_generation_settings,
    interaction_replay_metadata,
    native_retrieval_tools,
    read_steps,
    tool_choice_setting,
)
from family_assistant.llm.utils.call_telemetry import LLMCallTelemetry
from family_assistant.observability.metrics import (
    current_call_attribution,
    record_llm_call,
)
from family_assistant.processing.protocol import (
    DelegationPermanentError,
    DelegationTaskNotFoundError,
    DelegationTransientError,
)
from family_assistant.tools.computer_use_names import COMPUTER_USE_FUNCTION_NAMES
from family_assistant.tools.types import ToolDefinition, normalize_json_schema_type

from ..base import (
    AuthenticationError,
    ContextLengthError,
    InvalidRequestError,
    LLMProviderError,
    ModelNotFoundError,
    ProviderConnectionError,
    ProviderTimeoutError,
    RateLimitError,
    ServiceUnavailableError,
)

logger = logging.getLogger(__name__)


def _system_prefixed_content(content: str) -> str:
    """Prefix system content for Gemini without duplicating an existing marker."""
    if content.startswith("System:"):
        return content
    return f"System: {content}"


tracer = trace.get_tracer(__name__)


_ATTACHMENTS_RESPONSE_KEY = "attachments"


def _is_inline_media_mime_type(mime_type: str | None) -> bool:
    """Whether Gemini reads this MIME type natively as an inline media part."""
    return mime_type is not None and (
        mime_type.startswith(("image/", "video/", "audio/"))
        or mime_type == "application/pdf"
    )


def _first_finish_reason(
    response: types.GenerateContentResponse,
) -> types.FinishReason | None:
    """The finish reason of the first candidate, when the response carries one."""
    for candidate in response.candidates or []:
        if candidate.finish_reason is not None:
            return candidate.finish_reason
    return None


T = TypeVar("T", bound=BaseModel)
_T = TypeVar("_T")

# The llm_parameters key that keeps a Gemini model's chat on generateContent,
# as use_responses_api does for OpenAI. It is read by the client, not sent.
USE_INTERACTIONS_API_PARAM = "use_interactions_api"

# The keyword arguments of one ``interactions.create`` chat call.
# ast-grep-ignore: no-dict-any - **kwargs for the Interactions SDK's create()
type InteractionRequest = dict[str, Any]

# The llm_parameters key that turns off Gemini's native retrieval of deferred
# tools for a model (on by default; it is also the kill switch). Read by the
# client, not sent.
NATIVE_TOOL_RETRIEVAL_PARAM = "native_tool_retrieval"


def _declares_tool_search(request: Mapping[str, object]) -> bool:
    tools = request.get("tools")
    return isinstance(tools, list) and any(
        isinstance(tool, dict) and tool.get("type") == "tool_search" for tool in tools
    )


def _refuses_tool_retrieval(error: BaseException) -> bool:
    """Whether *error* is the API refusing tool retrieval for this request."""
    if _http_status(error) != 400:
        return False
    message = str(error).lower()
    return (
        "tool_search" in message or "tool search" in message or "retrieval" in message
    )


# Statuses that end a chat interaction without an answer. "incomplete" is not
# one: like a generateContent MAX_TOKENS finish, it returns what was produced.
_CHAT_INTERACTION_FAILED_STATUSES = frozenset({"failed", "cancelled"})

# Maps Interactions API ErrorEvent.error.code values to our typed exception classes.
# See https://cloud.google.com/apis/design/errors for canonical error codes.
_STREAM_ERROR_CODE_TO_EXCEPTION: dict[str, type[LLMProviderError]] = {
    "resource_exhausted": RateLimitError,
    "deadline_exceeded": ProviderTimeoutError,
    "unauthenticated": AuthenticationError,
    "permission_denied": AuthenticationError,
    "not_found": ModelNotFoundError,
    "invalid_argument": InvalidRequestError,
    "internal": ServiceUnavailableError,
    "unavailable": ServiceUnavailableError,
}

# Maps SDK HTTP status codes (from APIStatusError.status_code) to our typed exceptions.
_SDK_STATUS_CODE_TO_EXCEPTION: dict[int, type[LLMProviderError]] = {
    400: InvalidRequestError,
    401: AuthenticationError,
    403: AuthenticationError,
    404: ModelNotFoundError,
    429: RateLimitError,
}

_INTERACTION_TERMINAL_ERROR_STATUSES = {
    "failed",
    "cancelled",
    "incomplete",
    "budget_exceeded",
}


def _caused_by_transport_failure(error: BaseException) -> bool:
    """Whether a failed connection or timeout lies anywhere in the cause chain."""
    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        # The SDK raises whichever HTTP package it runs on: httpx2 by
        # default since google-genai 3, httpx where a caller injected one.
        if isinstance(current, (httpx.TransportError, httpx2.TransportError)):
            return True
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return False


# Waits between retries of an environment file transfer that found the
# environment missing; see GoogleGenAIClient._ride_out_missing_environment.
_UPLOAD_NOT_FOUND_RETRY_DELAYS = (0.5, 1.0, 2.0, 4.0)


def _http_status(error: BaseException) -> int | None:
    """The HTTP status an SDK error carries, whichever SDK layer raised it.

    The Interactions client's errors carry ``status_code``; the file transfer
    helpers go through the older client, whose ``ClientError`` carries
    ``code``.
    """
    for attribute in ("status_code", "code"):
        value = getattr(error, attribute, None)
        if isinstance(value, int):
            return value
    return None


@dataclass(frozen=True)
class SandboxFile:
    """One file to place in an agent run's sandbox before the run starts."""

    # Absolute path inside the sandbox, e.g. ``/workspace/data.csv``.
    path: str
    content: bytes
    mime_type: str


@dataclass
class AgentStep:
    """One step of a running agent, as its event stream describes it."""

    # The step's type, e.g. ``code_execution_call`` or ``thought``.
    kind: str
    text: str = ""
    is_error: bool = False


def _event_dict(event: object) -> dict[str, Any]:  # ast-grep-ignore: no-dict-any
    """An SSE event as plain JSON, whatever the SDK handed back."""
    if isinstance(event, BaseModel):
        return event.model_dump(mode="json", exclude_none=True)
    if isinstance(event, dict):
        return cast("dict[str, Any]", event)  # ast-grep-ignore: no-dict-any
    return {}


def _step_text(step: Mapping[str, Any]) -> str:  # ast-grep-ignore: no-dict-any
    """The readable part of a step as it starts: the code run, or its output."""
    arguments = step.get("arguments")
    if isinstance(arguments, Mapping) and isinstance(arguments.get("code"), str):
        return arguments["code"]
    for key in ("result", "text"):
        if isinstance(step.get(key), str):
            return step[key]
    pieces = [
        part.get("text", "")
        for part in step.get("content") or step.get("summary") or []
        if isinstance(part, Mapping)
    ]
    return "".join(pieces)


def _apply_step_event(
    steps: list[AgentStep],
    event: Mapping[str, Any],  # ast-grep-ignore: no-dict-any
) -> None:
    """Fold one stream event into the steps seen so far.

    An ``error`` frame is the provider failing after the stream opened. It is
    raised, classified, rather than folded away: the steps before it would read
    as a successful look at a run that has in fact gone wrong.
    """
    event_type = event.get("event_type")
    if event_type == "error":
        raise _peek_stream_error(event.get("error") or {})
    if event_type == "step.start":
        step = event.get("step") or {}
        steps.append(
            AgentStep(
                kind=str(step.get("type") or "step"),
                text=_step_text(step),
                is_error=bool(step.get("is_error")),
            )
        )
    elif event_type in {"step.delta", "content.delta"} and steps:
        delta = event.get("delta") or {}
        content = delta.get("content")
        text = (
            content.get("text") if isinstance(content, Mapping) else delta.get("text")
        )
        if isinstance(text, str):
            steps[-1].text += text


# Error-frame codes a peek may simply try again later; the rest say the look
# cannot succeed. An unrecognised code is treated as passing, since a peek is
# only a look and the next one will say more.
_PEEK_PERMANENT_ERROR_CODES = frozenset({
    "unauthenticated",
    "permission_denied",
    "invalid_argument",
    "invalid_request",
})


def _peek_stream_error(
    error: Mapping[str, Any],  # ast-grep-ignore: no-dict-any
) -> Exception:
    """The delegation error an event stream's ``error`` frame amounts to."""
    code = str(error.get("code") or "")
    message = (
        f"The run's event stream reported an error ({code or 'no code'}): "
        f"{error.get('message') or 'no message'}"
    )
    if code == "not_found":
        return DelegationTaskNotFoundError(message)
    if code in _PEEK_PERMANENT_ERROR_CODES:
        return DelegationPermanentError(message)
    return DelegationTransientError(message)


class SandboxFileMissingError(DelegationPermanentError):
    """A listed sandbox file that the environment cannot produce.

    The environments listing keeps an entry for a file the agent moved or
    deleted after writing it -- a moved directory included, reported as a file
    -- and downloading one answers 404 or 503 for a while and then an empty
    200. That is one file gone, not a failure of the run's other outputs.
    """


@dataclass(frozen=True)
class SandboxFileEntry:
    """One file an agent run left in its environment."""

    # Relative to the environment root, e.g. ``workspace/outputs/model.stl``.
    path: str
    size_bytes: int | None
    mime_type: str | None
    modified: datetime | None = None


def _agent_interaction_response(response: object) -> Interaction:
    """Normalize an agent response at the SDK boundary before callers inspect it."""
    if isinstance(response, Interaction):
        return response
    if isinstance(response, dict):
        # The API returns environment.env as a list of single-key maps,
        # while the SDK expects a dict. No caller reads the response's
        # environment; keep validating the fields used to deliver the result.
        return Interaction.model_validate({
            key: value for key, value in response.items() if key != "environment"
        })
    raise TypeError(
        f"Expected an Interactions API Interaction, got {type(response).__name__}"
    )


def _image_modality_tokens(
    by_modality: Any,  # noqa: ANN401 - genai per-modality token list
    *,
    token_attr: str = "tokens",
) -> int | None:
    """Image-modality tokens from one Interactions per-modality breakdown.

    ``None`` when the breakdown is absent, so a run that reports no modalities
    emits no image bucket rather than a zero that would read as "no image
    tokens" when it means "not reported". The SDK types this a list; anything
    else is not a breakdown to read.
    """
    if not isinstance(by_modality, list) or not by_modality:
        return None
    return sum(
        getattr(entry, token_attr, 0) or 0
        for entry in by_modality
        if str(getattr(entry, "modality", "")).upper().endswith("IMAGE")
    )


def is_interaction_terminal_error_status(status: str) -> bool:
    """Check if an Interaction status is a terminal (non-success) end state.

    Deliberately a deny-list, not an allow-list of "pending" statuses: the
    Interactions API can report statuses this SDK doesn't enumerate (e.g. a
    capacity-queueing "queued" state alongside the known ``in_progress``/
    ``requires_action``), and any such status must be treated as still
    pending rather than failed. Mirrors the streaming path's own
    ``interaction.status_update`` handling.
    """
    return status in _INTERACTION_TERMINAL_ERROR_STATUSES


def is_deep_research_model(model: str) -> bool:
    """Check if a model identifier corresponds to a Deep Research agent."""
    return "deep-research" in model


def is_antigravity_model(model: str) -> bool:
    """Check if a model identifier corresponds to an Antigravity managed agent.

    A prefix match rather than an equality test against the current preview
    id, so a later ``antigravity-*`` revision routes through the same path
    without a code change -- the same stance ``is_deep_research_model`` takes
    on the Deep Research tiers. The ``models/`` prefix the client attaches to
    every model id is stripped first, so this holds for both the configured
    id and the client's own ``model_name``.
    """
    return model.removeprefix("models/").startswith("antigravity")


def is_interactions_agent_model(model: str) -> bool:
    """Whether a model identifier names an Interactions API agent.

    These do not go through ``generateContent`` at all: they are submitted to
    ``interactions.create`` with an ``agent=`` rather than a ``model=``, and
    run server-side until they reach a terminal state.
    """
    return is_deep_research_model(model) or is_antigravity_model(model)


def _normalize_thought_signature(raw_value: bytes | None) -> bytes | None:
    """
    Ensure thought signatures are raw bytes.

    Some SDKs/fixtures may surface base64-encoded signatures; decode them if so,
    otherwise return the original bytes unchanged.
    """
    if not raw_value:
        return None

    # Try a safe base64 decode round-trip. If the value was base64-encoded text,
    # the round-trip without padding should match. Otherwise, fall back to the
    # original bytes to avoid corrupting opaque binary signatures.
    try:
        decoded = base64.b64decode(raw_value, validate=True)
        if base64.b64encode(decoded).rstrip(b"=") == raw_value.rstrip(b"="):
            return decoded
    except Exception:
        pass

    return raw_value


def gemini_unrepresentable_parameters(parameters: JsonSchemaObject) -> list[str]:
    """Name the parameters whose schemas the Gemini converter can only approximate.

    A boolean property schema, and boolean or draft-07 tuple-form ``items``,
    have no single typed schema to convert, so ``convert_tools_to_genai_format``
    sends them as strings. That is tolerated for MCP servers, whose schemas we
    do not control; our own tools are held to it by a test.
    """
    unrepresentable: list[str] = []
    for name, schema in parameters.get("properties", {}).items():
        if not isinstance(schema, dict):
            unrepresentable.append(name)
        elif "items" in schema and not isinstance(schema["items"], dict):
            unrepresentable.append(f"{name}.items")
    return unrepresentable


def convert_tools_to_genai_format(tools: list[ToolDefinition]) -> list[Any]:
    """Convert OpenAI-style tools to Gemini format."""

    function_declarations = []

    for tool in tools:
        if tool.get("type") != "function":
            continue

        func_def = tool.get("function", {})

        # Convert OpenAI-style parameters to Google schema
        params = func_def.get("parameters", {})
        properties = params.get("properties", {})
        if unrepresentable := gemini_unrepresentable_parameters(params):
            logger.warning(
                "Tool %r: Gemini cannot represent the schema of %s; sending as strings",
                func_def.get("name"),
                ", ".join(unrepresentable),
            )

        # Convert properties to Google format
        google_properties = {}
        for prop_name, prop_schema in properties.items():
            prop_def = prop_schema if isinstance(prop_schema, dict) else {}
            prop_type, prop_nullable = normalize_json_schema_type(
                prop_def.get("type", "string")
            )

            if prop_type == "array":
                # Handle array types - need to specify items
                items_schema = prop_def.get("items", {})
                items_def = items_schema if isinstance(items_schema, dict) else {}
                items_type_name, items_nullable = normalize_json_schema_type(
                    items_def.get("type", "string")
                )
                items_type = types.Type(items_type_name.upper())

                google_properties[prop_name] = types.Schema(
                    type=types.Type.ARRAY,
                    description=prop_def.get("description", ""),
                    nullable=prop_nullable or None,
                    items=types.Schema(
                        type=items_type,
                        description=items_def.get("description", ""),
                        nullable=items_nullable or None,
                    ),
                )
            else:
                # Handle non-array types
                schema_type = types.Type(prop_type.upper())
                google_properties[prop_name] = types.Schema(
                    type=schema_type,
                    description=prop_def.get("description", ""),
                    nullable=prop_nullable or None,
                )

        # Create function declaration
        func_decl = types.FunctionDeclaration(
            name=func_def.get("name"),
            description=func_def.get("description", ""),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties=google_properties,
                required=params.get("required", []),
            ),
        )
        function_declarations.append(func_decl)

    # Return a Tool with all function declarations
    if function_declarations:
        return [types.Tool(function_declarations=function_declarations)]
    return []


# `llm_parameters` keys that are spelled differently on GenerateContentConfig.
# `max_tokens` is the name every other provider client takes.
_GENERATION_PARAM_ALIASES = {"max_tokens": "max_output_tokens"}

# GenerateContentConfig fields this client sets per request from the call it is
# serving. A configured value would be silently overwritten, so it is refused.
_CLIENT_OWNED_GENERATION_FIELDS = frozenset({
    "automatic_function_calling",
    "http_options",
    "response_json_schema",
    "response_mime_type",
    "response_schema",
    "should_return_http_response",
    "system_instruction",
    "tool_config",
    "tools",
})


def _generation_config_fields(
    params: Mapping[str, object], *, model: str
) -> dict[str, object]:
    """Map configured request parameters onto ``GenerateContentConfig`` fields.

    Every field the SDK models is accepted under its own name, so
    ``thinking_config``, ``safety_settings``, ``seed`` and the rest reach the
    request without each needing a line here. A key that is not a field fails
    at construction, naming the model, rather than being dropped from every
    request that model serves. The result is validated once here so a bad
    value fails at startup too.
    """
    fields: dict[str, object] = {
        # HIGH for every request (affects images, PDFs, videos) unless configured.
        "media_resolution": types.MediaResolution.MEDIA_RESOLUTION_HIGH,
    }
    for key, value in params.items():
        field = _GENERATION_PARAM_ALIASES.get(key, key)
        if field in _CLIENT_OWNED_GENERATION_FIELDS:
            raise ValueError(
                f"llm_parameters for Gemini model '{model}' set '{key}', which "
                "the client sets itself on every request."
            )
        if field not in types.GenerateContentConfig.model_fields:
            raise ValueError(
                f"llm_parameters for Gemini model '{model}' set unknown "
                f"parameter '{key}'. Use a google.genai GenerateContentConfig "
                "field name, e.g. thinking_config: {thinking_level: high}."
            )
        fields[field] = value
    try:
        types.GenerateContentConfig.model_validate(fields)
    except ValidationError as error:
        raise ValueError(
            f"Invalid llm_parameters for Gemini model '{model}': {error}"
        ) from error
    return fields


_API_VERSION_SUFFIX = re.compile(r"/(v\d+(?:alpha|beta)?)/?$")


def _http_options_for_base_url(base_url: str) -> types.HttpOptions:
    """SDK HTTP options for a configured endpoint.

    The SDK appends its own API version to ``base_url``, so a URL that already
    ends in one (``.../v1beta``, the form LiteLLM-era configs used) is split
    into the two rather than requesting ``/v1beta/v1beta/models/...``.
    """
    match = _API_VERSION_SUFFIX.search(base_url)
    if match is None:
        return types.HttpOptions(base_url=base_url)
    return types.HttpOptions(
        base_url=base_url[: match.start()] + "/", api_version=match.group(1)
    )


# Gemini reports the capacity a request was served from as its usage's traffic
# type; these are the price classes those name.
_SERVED_SERVICE_TIERS: dict[object, str] = {
    types.TrafficType.ON_DEMAND: "standard",
    types.TrafficType.ON_DEMAND_FLEX: "flex",
    types.TrafficType.ON_DEMAND_PRIORITY: "priority",
    types.TrafficType.PROVISIONED_THROUGHPUT: "provisioned",
}


async def _close_genai_client(client: genai.Client) -> None:
    """Release a shared SDK client's async connection pool."""
    await client.aio.aclose()


class GoogleGenAIClient(BaseLLMClient):
    """Direct Google Generative AI implementation."""

    def __init__(
        self,
        api_key: str,
        model: str,
        model_parameters: dict[str, dict[str, object]] | None = None,
        base_url: str | None = None,
        enable_url_context: bool = False,
        enable_google_search: bool = False,
        enable_computer_use: bool = False,
        computer_use_excluded_functions: list[str] | None = None,
        antigravity_model: str | None = None,
        antigravity_max_total_tokens: int | None = None,
        antigravity_environment: AntigravityEnvironmentConfig | None = None,
        antigravity_egress_resolver: EgressResolver | None = None,
        debug_messages: bool | None = None,
        debug_config: dict[str, str | None] | None = None,
        connections: ProviderConnections | None = None,
        **kwargs: Any,  # noqa: ANN401 # Accepts arbitrary Google GenAI API parameters
    ) -> None:
        """
        Initialize Google GenAI client.

        Args:
            api_key: Google API key
            model: Model identifier (e.g., "gemini-2.0-flash-001", "gemini-1.5-pro")
            model_parameters: Pattern-based parameters matching existing config format
            base_url: Optional API base URL for custom endpoints.
            enable_url_context: Enable URL understanding (supports up to 20 URLs per request)
            enable_google_search: Enable Google Search grounding for real-time information
            enable_computer_use: Enable native Gemini computer use tools (explicit opt-in)
            computer_use_excluded_functions: List of computer use function names to exclude
            antigravity_model: Reasoning model for an Antigravity managed-agent model id
            antigravity_max_total_tokens: Token ceiling for one Antigravity agent run
            antigravity_environment: Sandbox environment (egress policy and injected
                credentials) for an Antigravity agent run
            antigravity_egress_resolver: Pre-built resolver for that environment,
                primarily for tests; built from ``antigravity_environment`` when omitted
            debug_messages: Enable detailed message logging. If None, reads from DEBUG_LLM_MESSAGES env var.
            debug_config: SDK DebugConfig dict for record/replay in tests (client_mode, replay_id, replays_directory)
            connections: Registry to borrow the SDK client from; the client
                owns a private one when omitted, or when ``debug_config`` is
                set, since a record/replay client is bound to one cassette
            **kwargs: Default parameters for generation, as for ``model_parameters``
        """
        http_options = _http_options_for_base_url(base_url) if base_url else None
        self._owns_client = connections is None or bool(debug_config)
        # Create client with optional debug_config for record/replay in tests
        if debug_config:
            self.client = new_genai_client(
                api_key=api_key,
                http_options=http_options,
                debug_config=DebugConfig(**debug_config),
            )
        elif connections is None:
            self.client = new_genai_client(api_key=api_key, http_options=http_options)
        else:
            self.client = connections.get(
                ConnectionKey("google", base_url, api_key),
                lambda: new_genai_client(api_key=api_key, http_options=http_options),
                _close_genai_client,
            )
        # Google API requires 'models/' prefix
        self.model_name = (
            f"models/{model}" if not model.startswith("models/") else model
        )
        self.model_parameters = model_parameters or {}
        self.default_kwargs = kwargs
        request_params = {
            **self.default_kwargs,
            **self._get_model_specific_params(self.model_name),
        }
        use_interactions_api = request_params.pop(USE_INTERACTIONS_API_PARAM, True)
        native_tool_retrieval = request_params.pop(NATIVE_TOOL_RETRIEVAL_PARAM, True)
        if not isinstance(native_tool_retrieval, bool):
            raise ValueError(
                f"llm_parameters for Gemini model '{model}' set "
                f"{NATIVE_TOOL_RETRIEVAL_PARAM}={native_tool_retrieval!r}; it must be "
                "true or false."
            )
        self._native_tool_retrieval = native_tool_retrieval
        self._native_tool_retrieval_rejected = False
        if not isinstance(use_interactions_api, bool):
            raise ValueError(
                f"llm_parameters for Gemini model '{model}' set "
                f"{USE_INTERACTIONS_API_PARAM}={use_interactions_api!r}; it must be "
                "true or false."
            )
        self._generation_fields = _generation_config_fields(request_params, model=model)
        # Chat turns go to the Interactions API unless the model opts out.
        # Computer use and the Interactions agents keep their own paths.
        self._interaction_settings: InteractionGenerationSettings | None = (
            interaction_generation_settings(self._generation_fields, model=model)
            if use_interactions_api
            and not enable_computer_use
            and not is_interactions_agent_model(model)
            else None
        )

        # New configuration options
        self.enable_url_context = enable_url_context
        self.enable_google_search = enable_google_search
        self.enable_computer_use = enable_computer_use
        self.computer_use_excluded_functions = computer_use_excluded_functions
        self.antigravity_model = antigravity_model
        self.antigravity_max_total_tokens = antigravity_max_total_tokens
        self.antigravity_environment = antigravity_environment
        # Only a resolver this client built is closed by it; an injected one
        # belongs to whoever passed it in.
        self._owned_antigravity_egress: AntigravityEgressResolver | None = None
        if antigravity_egress_resolver is not None:
            self._antigravity_egress: EgressResolver | None = (
                antigravity_egress_resolver
            )
        elif antigravity_environment is not None:
            # The store writes with the same API key the interaction is
            # submitted under, because the credential it holds is only
            # reachable from that project in the first place.
            self._owned_antigravity_egress = AntigravityEgressResolver(
                antigravity_environment,
                credential_store=AntigravityCredentialStore(api_key=api_key),
            )
            self._antigravity_egress = self._owned_antigravity_egress
        else:
            self._antigravity_egress = None

        # Debug configuration - read from env var if not explicitly set
        if debug_messages is None:
            self._debug_messages = os.getenv("DEBUG_LLM_MESSAGES", "false").lower() in {
                "true",
                "1",
                "yes",
            }
        else:
            self._debug_messages = debug_messages

        logger.info(
            f"GoogleGenAIClient initialized for model: {model} with default kwargs: {kwargs}, "
            f"model-specific parameters: {model_parameters}, "
            f"URL context: {enable_url_context}, Google Search: {enable_google_search}, "
            f"computer use: {enable_computer_use}, "
            f"computer use excluded: {computer_use_excluded_functions}, "
            f"debug_messages: {self._debug_messages}"
        )

    @property
    def should_debug_messages(self) -> bool:
        """Whether to log detailed message debugging information."""
        return self._debug_messages

    async def close(self) -> None:
        """Close the client and flush any pending cassettes (for record/replay)."""
        # Close the underlying API client to flush replay cassettes
        # The _api_client may be a ReplayApiClient which has a close() method.
        # A borrowed client is closed by the registry it came from.
        if self._owns_client:
            try:
                api_client = getattr(self.client, "_api_client", None)
                if api_client and hasattr(api_client, "close"):
                    api_client.close()
            except Exception as e:
                logger.debug(f"Error closing API client: {e}")
        if self._owned_antigravity_egress is not None:
            await self._owned_antigravity_egress.aclose()

    async def __aenter__(self) -> "GoogleGenAIClient":
        """Enter async context manager."""
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:  # noqa: ANN401
        """Exit async context manager and close client."""
        await self.close()

    def _get_model_specific_params(self, model: str) -> dict[str, object]:
        """Get parameters for a specific model based on pattern matching."""
        params = {}
        for pattern, pattern_params in self.model_parameters.items():
            if pattern in model:
                params.update(pattern_params)
                logger.debug(
                    f"Applied parameters for pattern '{pattern}': {pattern_params}"
                )
        return params

    def _build_base_generation_config(self) -> types.GenerateContentConfig:
        """A fresh GenerateContentConfig carrying every configured request parameter.

        Every generateContent path starts here, so a parameter configured in
        ``llm_parameters`` reaches chat, streaming and structured output alike.
        Callers then set the fields the client owns (tools, response format).
        The price class is the in-flight call's, not the client's: one client
        serves interactive and background calls alike.
        """
        config = types.GenerateContentConfig.model_validate(self._generation_fields)
        if current_service_tier() == "flex":
            config.service_tier = types.ServiceTier.FLEX
        return config

    def _extract_text_response(self, response: object) -> str | None:
        """Extract text content from a GenerateContent response."""
        response_obj = cast("Any", response)

        if hasattr(response_obj, "text") and response_obj.text:
            return cast("str", response_obj.text)

        if hasattr(response_obj, "candidates") and response_obj.candidates:
            candidates = response_obj.candidates
            candidate = candidates[0]
            if (
                hasattr(candidate, "content")
                and candidate.content
                and hasattr(candidate.content, "parts")
            ):
                text_parts: list[str] = []
                for part in candidate.content.parts:
                    is_thought = hasattr(part, "thought") and part.thought
                    if not is_thought and hasattr(part, "text") and part.text:
                        text_parts.append(part.text)
                if text_parts:
                    return "".join(text_parts)

        return None

    async def generate_structured(
        self,
        messages: Sequence[LLMMessage],
        response_model: type[T],
        max_retries: int = 2,
    ) -> T:
        """Generate structured output using Gemini's native JSON Schema mode.

        The schema goes to ``response_json_schema`` rather than ``response_schema``:
        the latter is a restricted OpenAPI subset whose proto rejects any keyword it
        does not model, so a Pydantic model with ``extra="forbid"`` or a mapping field
        is refused outright with a 400. ``response_json_schema`` takes JSON Schema as
        Pydantic emits it and ignores the keywords it does not implement, which the
        validate-and-retry loop below already covers.
        """
        self._validate_user_input(messages)

        attempt_messages = list(messages)
        generation_config = self._build_base_generation_config()
        generation_config.response_mime_type = "application/json"
        generation_config.response_json_schema = response_model.model_json_schema()

        raw_response: str | None = None
        last_error: Exception | None = None

        for attempt in range(max_retries + 1):
            try:
                contents = self._convert_messages_to_genai_format(
                    self._process_tool_messages(attempt_messages)
                )
                response = await self._instrumented_structured_request(
                    attempt_messages, contents, generation_config
                )
                raw_response = self._extract_text_response(response)
                if not raw_response:
                    raise ValueError("LLM returned empty content")
                return response_model.model_validate_json(raw_response)
            except (ValidationError, json.JSONDecodeError, ValueError) as e:
                last_error = e
                logger.warning(
                    "Gemini structured output validation failed "
                    f"(attempt {attempt + 1}/{max_retries + 1}): {e}"
                )
                if attempt < max_retries:
                    if raw_response is not None:
                        attempt_messages.append(AssistantMessage(content=raw_response))
                    attempt_messages.append(
                        UserMessage(
                            content=(
                                "Your previous response did not satisfy the required schema. "
                                f"Error: {e}\n\n"
                                "Please try again with valid structured JSON."
                            )
                        )
                    )
            except Exception as e:
                raise self._map_error_to_typed_exception(e) from e

        raise StructuredOutputError(
            message=f"Failed to generate valid structured output after {max_retries + 1} attempts",
            provider="google",
            model=self.model_name,
            raw_response=raw_response,
            validation_error=last_error,
        )

    async def _instrumented_structured_request(
        self,
        messages: Sequence[LLMMessage],
        contents: Any,  # noqa: ANN401 - genai ContentListUnion
        generation_config: Any,  # noqa: ANN401 - genai GenerateContentConfig
    ) -> Any:  # noqa: ANN401 - genai GenerateContentResponse
        """Run one structured-output request under the shared telemetry.

        Wraps the request rather than the whole `generate_structured` call: a
        schema-validation retry is a second billed request, and rolling the two
        together would report one call that cost twice what it looks like.
        """
        span = tracer.start_span("llm.provider.structured")
        telemetry = LLMCallTelemetry(
            span,
            provider="google",
            system="google-genai",
            requested_model=self.model_name,
            messages=messages,
            tools=None,
            tool_choice=None,
            streaming=False,
            operation="structured",
            response_schema=generation_config,
        )
        try:
            response = await self.client.aio.models.generate_content(
                model=self.model_name,
                contents=contents,
                config=generation_config,
            )
            # Before finishing, so the resolved model reaches the metric: an
            # alias resolves to a dated snapshot, and without this a
            # structured call would always report the requested name.
            telemetry.record_response_metadata(
                resolved_model=getattr(response, "model_version", None),
                response_id=getattr(response, "response_id", None),
            )
            usage = getattr(response, "usage_metadata", None)
            telemetry.record_usage(
                self._reasoning_info_from_usage_metadata(usage) if usage else None
            )
            telemetry.finish_success(None)
        except Exception as e:
            telemetry.finish_error(e)
            raise
        finally:
            # Cancellation during tool-call review or shutdown passes every
            # `except Exception`; without this the billable request would reach
            # no counter at all. A no-op once a terminal path has run.
            telemetry.finish_abandoned()
            span.end()
        return response

    async def generate_json(
        self,
        messages: Sequence[LLMMessage],
        max_retries: int = 2,
    ) -> JsonObject:
        """Generate a JSON object using Gemini's native JSON-object mode."""
        self._validate_user_input(messages)

        attempt_messages = self._add_system_instruction(
            messages,
            (
                "You must respond with a valid JSON object. "
                "The required fields and structure are defined by the conversation. "
                "Do not omit requested keys. Respond ONLY with the JSON object."
            ),
        )
        generation_config = self._build_base_generation_config()
        generation_config.response_mime_type = "application/json"

        raw_response: str | None = None
        last_error: Exception | None = None

        for attempt in range(max_retries + 1):
            try:
                contents = self._convert_messages_to_genai_format(
                    self._process_tool_messages(attempt_messages)
                )
                response = await self._instrumented_structured_request(
                    attempt_messages, contents, generation_config
                )
                raw_response = self._extract_text_response(response)
                if not raw_response:
                    raise ValueError("LLM returned empty content")
                return self._parse_json_object_response(raw_response)
            except (json.JSONDecodeError, TypeError, ValueError) as e:
                last_error = e
                logger.warning(
                    "Gemini JSON output validation failed "
                    f"(attempt {attempt + 1}/{max_retries + 1}): {e}"
                )
                if attempt < max_retries:
                    if raw_response is not None:
                        attempt_messages.append(AssistantMessage(content=raw_response))
                    attempt_messages.append(
                        UserMessage(
                            content=(
                                f"Your previous response was not a valid JSON object. Error: {e}\n\n"
                                "Please try again and respond with a JSON object only."
                            )
                        )
                    )
            except Exception as e:
                raise self._map_error_to_typed_exception(e) from e

        raise StructuredOutputError(
            message=f"Failed to generate valid JSON output after {max_retries + 1} attempts",
            provider="google",
            model=self.model_name,
            raw_response=raw_response,
            validation_error=last_error,
        )

    def _supports_multimodal_tools(self) -> bool:
        return True

    def _process_tool_messages(
        self,
        messages: list[LLMMessage],
    ) -> list[LLMMessage]:
        """Keep tool attachments on their ToolMessages.

        Gemini accepts inline data blobs inside a FunctionResponse, so
        transient_attachments stay on the message and
        _convert_messages_to_genai_format attaches them there instead of
        injecting a following user message.
        """
        return list(messages)

    def create_attachment_injection(
        self,
        attachment: "ToolAttachment",
    ) -> UserMessage:
        """Create user message with attachment for Gemini"""
        # Handle JSON/text attachments using base class logic first
        if (
            attachment.content
            and attachment.mime_type
            and (
                attachment.mime_type in {"application/json", "text/csv"}
                or attachment.mime_type.startswith("text/")
            )
        ):
            # Delegate to base class for intelligent JSON/text handling
            # This returns a UserMessage object
            return super().create_attachment_injection(attachment)

        # Handle multimodal content (images/PDFs) with provider-specific format
        parts: list[dict[str, object] | types.Part] = [
            {"text": "[System: File from previous tool response]"}
        ]

        # Gemini supports images, videos, audio, and PDFs via types.Part.from_bytes()
        if attachment.content and _is_inline_media_mime_type(attachment.mime_type):
            # Use the recommended types.Part.from_bytes() method for multimodal content
            media_part = types.Part.from_bytes(
                data=attachment.content, mime_type=attachment.mime_type
            )
            parts.append(media_part)
        elif attachment.content:
            # Other binary content with data - describe what we have
            size_mb = len(attachment.content) / (1024 * 1024)
            parts.append({
                "text": f"[File content: {attachment.mime_type}, {size_mb:.1f}MB - {attachment.description}. Note: Binary content not accessible to model, text extraction may be needed]"
            })
        elif attachment.file_path:
            # Try to read file content for supported types
            try:
                self._append_file_path_attachment(parts, attachment)
            except Exception as e:
                # Error reading file - fall back to description
                parts.append({
                    "text": f"[File: {attachment.file_path} - Error reading file: {e!s}]"
                })

        # `parts` carries the media for Gemini, which reads `parts` and ignores
        # `content`. Every other adapter does the reverse, and a cross-provider
        # fallback renders this same message -- `RetryingLLMClient` builds the
        # injection from the primary alone -- so `content` is what the fallback
        # sees, and a placeholder there would drop the attachment silently.
        return UserMessage(
            content=describe_attachment_for_fallback(attachment),
            parts=parts,
        )

    def _render_attachment_as_text(self, attachment: "ToolAttachment") -> str:
        """Render a non-media tool attachment as text for the function response.

        Uses the same rendering as an injected attachment message: small
        text/JSON inline, large text/JSON as a schema the model queries with
        `jq_query`, anything else as a description. Inlining the raw bytes as
        a blob would hand Gemini megabytes of JSON as tokens.
        """
        injection = self.create_attachment_injection(attachment)
        if isinstance(injection.content, str):
            return injection.content
        return describe_attachment_for_fallback(attachment)

    @staticmethod
    def _append_file_path_attachment(
        parts: list[dict[str, object] | types.Part], attachment: "ToolAttachment"
    ) -> None:
        """Append a file-backed attachment or its readable description."""
        assert attachment.file_path is not None
        file_path = Path(attachment.file_path)
        if not file_path.exists() or not file_path.is_file():
            parts.append({
                "text": f"[File: {attachment.file_path} - File not found or inaccessible]"
            })
            return

        max_file_size = 20 * 1024 * 1024
        file_size = file_path.stat().st_size
        if file_size > max_file_size:
            size_mb = file_size / (1024 * 1024)
            parts.append({
                "text": f"[File: {file_path.name} ({size_mb:.1f}MB) - Too large to process "
                f"(exceeds {max_file_size // (1024 * 1024)}MB limit). "
                f"{attachment.description or 'No description'}]"
            })
            return

        file_content = file_path.read_bytes()
        effective_mime_type = attachment.mime_type
        if not effective_mime_type:
            guessed_mime_type, _ = mimetypes.guess_type(str(file_path))
            if guessed_mime_type:
                effective_mime_type = guessed_mime_type

        if _is_inline_media_mime_type(effective_mime_type):
            parts.append(
                types.Part.from_bytes(data=file_content, mime_type=effective_mime_type)
            )
            return

        size_mb = len(file_content) / (1024 * 1024)
        parts.append({
            "text": f"[File: {file_path.name} ({effective_mime_type or 'unknown type'}, "
            f"{size_mb:.1f}MB) - {attachment.description or 'No description'}. "
            f"Binary content not accessible to model]"
        })

    def _convert_messages_to_genai_format(
        self,
        messages: list[LLMMessage],
    ) -> list[types.ContentUnionDict]:
        """Convert typed LLMMessage objects to Gemini format using SDK types.

        Returns a list compatible with the SDK's ContentListUnionDict type. In practice,
        we return types.Content objects, but ContentUnionDict allows for the full
        flexibility the SDK supports (Content, ContentDict, str, images, files, parts).

        All parts use types.Part with proper snake_case field names (function_call,
        function_response, thought_signature) to ensure proper SDK validation.
        """
        # Build proper Content objects for the new API
        contents: list[types.ContentUnionDict] = []

        for _msg_idx, msg in enumerate(messages):
            role = msg.role
            content = msg.content or ""

            if role == "system":
                # System messages can be included as user messages with a prefix
                system_content = content if isinstance(content, str) else ""
                contents.append(
                    types.Content(
                        role="user",
                        parts=[
                            types.Part(text=_system_prefixed_content(system_content))
                        ],
                    )
                )
            elif role == "user":
                # Check if message already has parts (e.g., from attachment injection)
                if isinstance(msg, UserMessage) and msg.parts:
                    # Parts from _inject_tool_attachments can be mix of Part objects and dicts
                    # The SDK will accept both, but we document this flexibility here
                    # This is safe because _inject_tool_attachments uses types.Part.from_bytes()
                    contents.append(types.Content(role="user", parts=msg.parts))
                # Handle both simple string content and multi-part content (text + images)
                elif isinstance(content, str):
                    # Simple text content
                    contents.append(
                        types.Content(role="user", parts=[types.Part(text=content)])
                    )
                elif isinstance(content, list):
                    # Multi-part content (e.g., text + images)
                    user_parts: list[types.Part] = []
                    for part in content:
                        if isinstance(part, TextContentPart):
                            user_parts.append(types.Part(text=part.text))
                        elif isinstance(part, ImageUrlContentPart):
                            # Extract base64 image data
                            image_url = part.image_url["url"]
                            if image_url.startswith("data:"):
                                # Parse data URL: data:image/jpeg;base64,<base64_data>
                                try:
                                    # Split on comma to separate metadata from data
                                    header, base64_data = image_url.split(",", 1)
                                    # Extract MIME type
                                    mime_type = header.split(";")[0].split(":")[1]

                                    # Decode base64 to bytes
                                    image_bytes = base64.b64decode(base64_data)

                                    # Create inline data part using SDK types
                                    user_parts.append(
                                        types.Part.from_bytes(
                                            data=image_bytes,
                                            mime_type=mime_type,
                                        )
                                    )
                                except Exception as e:
                                    logger.error(f"Failed to parse image data URL: {e}")
                                    # Skip this image part if parsing fails
                            else:
                                # Non-data URLs should already be converted by ProcessingService
                                # Log a warning if we still see them here
                                logger.warning(
                                    f"Non-data URL images not supported by Gemini API: {image_url[:50]}..."
                                )
                        elif isinstance(part, str):
                            # Fallback for string parts
                            user_parts.append(types.Part(text=part))

                    if user_parts:
                        contents.append(types.Content(role="user", parts=user_parts))
                else:
                    # Fallback for other content types - try to convert to string
                    contents.append(
                        types.Content(
                            role="user", parts=[types.Part(text=str(content))]
                        )
                    )
            elif role == "assistant":
                assistant_parts: list[types.Part] = []

                # Add text content if present
                if content and isinstance(content, str):
                    assistant_parts.append(types.Part(text=content))

                # Add tool calls if present, with thought signatures attached per-call
                if isinstance(msg, AssistantMessage) and msg.tool_calls:
                    for tc in msg.tool_calls:
                        # Tool calls must be properly typed ToolCallItem objects
                        if not isinstance(tc, ToolCallItem):
                            logger.warning(
                                f"Expected ToolCallItem, got {type(tc)}. Skipping."
                            )
                            continue

                        if tc.type != "function":
                            continue

                        func_name = tc.function.name
                        func_args_str = tc.function.arguments
                        func_id = tc.id if isinstance(tc.id, str) else None
                        thought_signature_bytes = None
                        tc_metadata = tc.provider_metadata
                        if isinstance(tc_metadata, GeminiProviderMetadata):
                            if tc_metadata.thought_signature:
                                thought_signature_bytes = _normalize_thought_signature(
                                    tc_metadata.thought_signature.to_google_format()
                                )
                        elif (
                            isinstance(tc_metadata, dict)
                            and tc_metadata.get("provider") == "google"
                            and tc_metadata.get("thought_signature")
                        ):
                            try:
                                thought_signature_bytes = _normalize_thought_signature(
                                    GeminiProviderMetadata.from_dict(
                                        dict(tc_metadata)
                                    ).thought_signature.to_google_format()  # type: ignore[union-attr]
                                )
                            except Exception as e:
                                logger.debug(
                                    "Failed to decode thought_signature from provider_metadata: %s",
                                    e,
                                )

                        # Convert arguments to dict for SDK while keeping raw signature untouched
                        args_dict: dict[str, object] | None = None
                        if isinstance(func_args_str, dict):
                            args_dict = func_args_str
                        elif isinstance(func_args_str, str):
                            try:
                                parsed_args = json.loads(func_args_str)
                                if isinstance(parsed_args, dict):
                                    args_dict = parsed_args
                            except json.JSONDecodeError:
                                args_dict = None

                        # Create FunctionCall Part with thought_signature if present
                        # Only include thought_signature if we actually have one
                        # (per Google docs: pass it back exactly as received, or omit if not received)
                        if thought_signature_bytes:
                            assistant_parts.append(
                                types.Part(
                                    function_call=types.FunctionCall(
                                        name=func_name,
                                        args=args_dict,
                                        id=func_id,
                                    ),
                                    thought_signature=thought_signature_bytes,
                                )
                            )
                        else:
                            # Workaround for Gemini API: if no thought signature is present for a
                            # function call, we must provide a dummy signature to avoid validation
                            # errors.
                            # See: https://ai.google.dev/gemini-api/docs/thought-signatures (FAQ section)
                            assistant_parts.append(
                                types.Part(
                                    function_call=types.FunctionCall(
                                        name=func_name,
                                        args=args_dict,
                                        id=func_id,
                                    ),
                                    thought_signature=b"skip_thought_signature_validator",
                                )
                            )

                if assistant_parts:
                    contents.append(types.Content(role="model", parts=assistant_parts))
            elif role == "tool":
                # Handle tool responses
                if not isinstance(msg, ToolMessage):
                    continue

                tool_content = msg.content

                # For Computer Use, we need to extract the URL from the response
                # The content may have attachment IDs appended (e.g., "[Attachment ID(s): ...]")
                # which breaks JSON parsing, so we strip that suffix first
                json_content = tool_content
                if isinstance(json_content, str):
                    # Strip attachment ID suffix if present
                    attachment_marker = "\n[Attachment ID(s):"
                    if attachment_marker in json_content:
                        json_content = json_content.split(attachment_marker)[0]

                # Try to parse the content as JSON
                try:
                    response_data = (
                        json.loads(json_content)
                        if isinstance(json_content, str)
                        else json_content
                    )
                except json.JSONDecodeError:
                    response_data = {"result": tool_content}

                # SDK requires response to be a dict, not a primitive value
                if not isinstance(response_data, dict):
                    response_data = {"result": response_data}

                fr_parts: list[types.FunctionResponsePart] = []
                if msg.transient_attachments:
                    attachment_texts: list[str] = []
                    for att in msg.transient_attachments:
                        if att.content and _is_inline_media_mime_type(att.mime_type):
                            fr_parts.append(
                                types.FunctionResponsePart(
                                    inline_data=types.FunctionResponseBlob(
                                        mime_type=att.mime_type,
                                        data=att.content,
                                        display_name=att.description
                                        or att.attachment_id,
                                    )
                                )
                            )
                        elif att.content:
                            attachment_texts.append(
                                self._render_attachment_as_text(att)
                            )
                        # file_path-only attachments would need the File API;
                        # tools populate content for anything the model reads.
                    if attachment_texts:
                        response_data = {
                            **response_data,
                            _ATTACHMENTS_RESPONSE_KEY: attachment_texts,
                        }

                # Prepare FunctionResponse arguments
                function_response_args = {
                    "id": msg.tool_call_id,
                    "name": msg.name,
                    "response": response_data,
                }
                if fr_parts:
                    function_response_args["parts"] = fr_parts

                # Debug logging for Computer Use
                logger.debug(
                    f"Building FunctionResponse for '{msg.name}': "
                    f"response_data={response_data}, "
                    f"has_attachments={msg.transient_attachments is not None}"
                )

                # Create FunctionResponse using SDK types with snake_case
                part = types.Part(
                    function_response=types.FunctionResponse(**function_response_args),
                )
                # Function responses are user turns in the Gemini conversation
                # schema. Gemini 3.6 rejects the legacy "function" role even for
                # text-only responses.
                contents.append(types.Content(role="user", parts=[part]))

        return contents

    def _convert_tools_to_genai_format(self, tools: list[ToolDefinition]) -> list[Any]:
        """Convert OpenAI-style tools to Gemini format."""
        # If Computer Use is enabled, filter out manually-defined computer use tools
        # because we use types.Tool(computer_use=...) instead
        if self.enable_computer_use:
            filtered_tools = [
                tool
                for tool in tools
                if tool.get("function", {}).get("name")
                not in COMPUTER_USE_FUNCTION_NAMES
            ]
            return convert_tools_to_genai_format(filtered_tools)

        return convert_tools_to_genai_format(tools)

    def _create_grounding_tools(self) -> list[Any]:
        """Create grounding tools (URL context and Google Search) based on configuration."""
        grounding_tools = []

        # Add URL context tool if enabled
        if self.enable_url_context:
            url_context_tool = types.Tool(url_context=types.UrlContext())
            grounding_tools.append(url_context_tool)
            logger.debug("Added URL context tool")

        # Add Google Search tool if enabled
        if self.enable_google_search:
            google_search_tool = types.Tool(google_search=types.GoogleSearch())
            grounding_tools.append(google_search_tool)
            logger.debug("Added Google Search grounding tool")

        return grounding_tools

    def _prepare_all_tools(
        self,
        tools: list[ToolDefinition] | None = None,
        tool_choice: str | None = "auto",
    ) -> list[Any]:
        """Prepare all tools including function tools and grounding tools.

        Args:
            tools: List of tool definitions in OpenAI format
            tool_choice: Tool choice mode - "auto", "none", "required", or specific tool name.
                        When "none", returns empty list to prevent any tool calls.
        """
        # When tool_choice is "none", don't include any tools at all
        # This forces the model to return a text response
        if tool_choice == "none":
            return []

        all_tools: list[Any] = []

        # Add Computer Use tool if enabled
        if self.enable_computer_use:
            computer_use_tool = types.Tool(
                computer_use=types.ComputerUse(
                    environment=types.Environment.ENVIRONMENT_BROWSER,
                    enable_prompt_injection_detection=True,
                    excluded_predefined_functions=(
                        list(self.computer_use_excluded_functions)
                        if self.computer_use_excluded_functions
                        else None
                    ),
                )
            )
            all_tools.append(computer_use_tool)
            logger.debug("Added Computer Use tool for browser environment")

        # Add function tools if provided
        if tools:
            function_tools = self._convert_tools_to_genai_format(tools)
            all_tools.extend(function_tools)

        # Add grounding tools (URL context and Google Search)
        grounding_tools = self._create_grounding_tools()
        all_tools.extend(grounding_tools)

        return all_tools

    @property
    def _agent_label(self) -> str:
        """Human-readable name of the Interactions agent, for logs and errors."""
        return (
            "Antigravity" if is_antigravity_model(self._agent_name) else "Deep Research"
        )

    @property
    def agent_operation_name(self) -> str:
        """The ``operation`` metric label for this agent's runs.

        Public because the pollable delegation path records its own metrics and
        has to use the same value: an agent that reported ``deep_research``
        when run interactively and something else when delegated would split
        one agent across two series.
        """
        return self._agent_label.lower().replace(" ", "_")

    @property
    def _agent_name(self) -> str:
        """The bare agent id to send as ``agent=`` on an Interactions call."""
        return self.model_name.replace("models/", "")

    async def generate_response(
        self,
        messages: Sequence[LLMMessage],
        tools: list[ToolDefinition] | None = None,
        tool_choice: str | None = "auto",
    ) -> LLMOutput:
        """Generate response using Google GenAI."""
        # Validate user input before processing
        self._validate_user_input(messages)
        if self._interaction_settings is not None:
            return await self._generate_interaction_chat_response(
                messages, tools, tool_choice, self._interaction_settings
            )
        tools = resolve_deferred_tools(tools, messages)

        with tracer.start_as_current_span("llm.provider.generate") as span:
            telemetry = LLMCallTelemetry(
                span,
                provider="google",
                system="google-genai",
                requested_model=self.model_name,
                messages=messages,
                tools=tools,
                tool_choice=tool_choice,
                streaming=False,
            )

            async def request_success() -> LLMOutput:
                # Keep messages as typed objects for processing
                typed_messages = list(messages)

                # Debug logging if enabled
                if self.should_debug_messages:
                    logger.info(
                        f"=== LLM Request to {self.model_name} ===\n"
                        f"{_format_messages_for_debug(typed_messages, tools, tool_choice)}"
                    )

                # Process tool attachments with typed messages
                processed_typed_messages = self._process_tool_messages(typed_messages)

                # Convert messages to format expected by new API
                # _convert_messages_to_genai_format expects typed LLMMessage objects
                contents = self._convert_messages_to_genai_format(
                    processed_typed_messages
                )

                # Debug: Log post-processed messages if enabled
                if self.should_debug_messages:
                    logger.info(
                        f"=== After _process_tool_messages ({len(processed_typed_messages)} messages) ===\n"
                        f"{_format_messages_for_debug(processed_typed_messages, None, None)}"
                    )
                    debug_lines = ["--- Gemini SDK payload (pre-stream) ---"]
                    for content in contents:
                        if not isinstance(content, types.Content):
                            continue
                        part_descriptions: list[str] = []
                        for part in getattr(content, "parts", []) or []:
                            ts = getattr(part, "thought_signature", None)
                            fc = getattr(part, "function_call", None)
                            fr = getattr(part, "function_response", None)
                            ts_len = (
                                len(ts) if isinstance(ts, (bytes, bytearray)) else 0
                            )
                            fc_name = fc.name if fc else None
                            fr_name = fr.name if fr else None
                            part_descriptions.append(
                                f"part(ts_len={ts_len}, fc={fc_name}, fr={fr_name})"
                            )
                        debug_lines.append(
                            f"{content.role}: " + ", ".join(part_descriptions)
                        )
                    logger.info("\n".join(debug_lines))

                generation_config = self._build_base_generation_config()

                # Prepare all tools (function tools + grounding tools)
                # Pass tool_choice to respect "none" mode which returns empty list
                all_tools = self._prepare_all_tools(tools, tool_choice)

                # Add tools to config if any are available
                if all_tools:
                    generation_config.tools = all_tools
                    # Disable automatic function calling so we can manually handle
                    # function calls and thought signatures
                    generation_config.automatic_function_calling = (
                        types.AutomaticFunctionCallingConfig(disable=True)
                    )

                # Configure tool behavior based on tool_choice setting
                if tool_choice == "none":
                    # Explicitly configure the model to not call functions
                    # This ensures the model returns text even if tools were provided earlier in conversation
                    generation_config.tool_config = types.ToolConfig(
                        function_calling_config=types.FunctionCallingConfig(
                            mode=types.FunctionCallingConfigMode.NONE
                        )
                    )
                elif tool_choice == "required":
                    # Force the model to call any available tool
                    generation_config.tool_config = types.ToolConfig(
                        function_calling_config=types.FunctionCallingConfig(
                            mode=types.FunctionCallingConfigMode.ANY
                        )
                    )
                elif tool_choice and tool_choice not in {"auto", "required"}:
                    # Specific tool name: restrict to calling only this tool
                    generation_config.tool_config = types.ToolConfig(
                        function_calling_config=types.FunctionCallingConfig(
                            mode=types.FunctionCallingConfigMode.ANY,
                            allowed_function_names=[tool_choice],
                        )
                    )

                response = await self.client.aio.models.generate_content(
                    model=self.model_name,
                    contents=contents,
                    config=generation_config,
                )

                # Extract content from response
                content = None
                if hasattr(response, "text"):
                    content = response.text
                elif hasattr(response, "candidates") and response.candidates:
                    # New API structure - get text from first candidate
                    candidate = response.candidates[0]
                    if (
                        hasattr(candidate, "content")
                        and candidate.content
                        and hasattr(candidate.content, "parts")
                    ):
                        parts = candidate.content.parts
                        # Collect text from non-thought parts only
                        if parts:
                            text_parts = []
                            for part in parts:
                                # Skip thought parts - they're for debugging only
                                is_thought = hasattr(part, "thought") and part.thought
                                if (
                                    not is_thought
                                    and hasattr(part, "text")
                                    and part.text
                                ):
                                    text_parts.append(part.text)
                            if text_parts:
                                content = "".join(text_parts)

                # Extract tool calls and thought signatures from response
                tool_calls = None
                thought_summaries: list[dict[str, str | int]] = []

                if hasattr(response, "candidates") and response.candidates:
                    candidate = response.candidates[0]
                    if (
                        hasattr(candidate, "content")
                        and candidate.content
                        and hasattr(candidate.content, "parts")
                        and candidate.content.parts
                    ):
                        found_tool_calls = []

                        for part_index, part in enumerate(candidate.content.parts):
                            # Extract thought summary if present (readable for debugging/introspection)
                            if hasattr(part, "thought") and part.thought:
                                # When part.thought is True, the thought text is in part.text
                                thought_text = getattr(part, "text", "")
                                thought_summaries.append({
                                    "part_index": part_index,
                                    "summary": thought_text,
                                })

                            if hasattr(part, "function_call") and part.function_call:
                                # Convert Google function call to our format
                                func_call = part.function_call
                                if not func_call.name:
                                    logger.warning(
                                        "Received a tool call without a name: %s",
                                        func_call,
                                    )
                                    continue

                                # Extract thought signature for THIS specific part if present
                                thought_sig = None
                                if (
                                    hasattr(part, "thought_signature")
                                    and part.thought_signature
                                ):
                                    # Wrap in opaque GeminiThoughtSignature - no processing
                                    thought_sig = GeminiThoughtSignature(
                                        part.thought_signature
                                    )

                                # Store func_call with its thought signature
                                found_tool_calls.append((func_call, thought_sig))

                        # Create ToolCallItem objects, each with its own thought signature if present
                        if found_tool_calls:
                            tool_calls = []
                            for func_call, thought_sig in found_tool_calls:
                                provider_metadata = None
                                if thought_sig:
                                    # Create GeminiProviderMetadata object with thought signature
                                    provider_metadata = GeminiProviderMetadata(
                                        thought_signature=thought_sig
                                    )

                                # Preserve the original args structure as provided by the SDK
                                args_value = (
                                    func_call.args if func_call.args is not None else {}
                                )
                                func_call_id = (
                                    func_call.id
                                    if isinstance(func_call.id, str)
                                    else None
                                )
                                call_id = (
                                    func_call_id or f"call_{uuid.uuid4().hex[:24]}"
                                )

                                tool_calls.append(
                                    ToolCallItem(
                                        id=call_id,
                                        type="function",
                                        function=ToolCallFunction(
                                            name=func_call.name,
                                            arguments=args_value,
                                        ),
                                        provider_metadata=provider_metadata,
                                    )
                                )

                # Extract usage information if available
                reasoning_info: MessageReasoningInfo | None = None
                if hasattr(response, "usage_metadata") and response.usage_metadata:
                    usage = response.usage_metadata
                    reasoning_info = self._reasoning_info_from_usage_metadata(usage)

                # Add thought summaries to reasoning_info for debugging/introspection
                if thought_summaries:
                    if reasoning_info is None:
                        reasoning_info = MessageReasoningInfo()
                    reasoning_info["thought_summaries"] = thought_summaries

                telemetry.record_response_metadata(
                    resolved_model=response.model_version,
                    response_id=response.response_id,
                    finish_reason=_first_finish_reason(response),
                )

                llm_output = LLMOutput(
                    content=content,
                    tool_calls=tool_calls,
                    reasoning_info=telemetry.finalize_usage(reasoning_info),
                    provider_metadata=None,  # Thought signatures are now on individual tool calls
                    resolved_model=response.model_version,
                )

                telemetry.record_output(llm_output)
                telemetry.finish_success(asdict(llm_output))

                return llm_output

            try:
                return await request_success()
            except Exception as e:
                telemetry.finish_error(e)
                raise self._map_error_to_typed_exception(e) from e
            finally:
                # Cancellation -- a task timeout, a shutdown, an abandoned
                # indexing job -- passes every `except Exception`, and the
                # request still ran and may still be billed. A no-op once a
                # terminal path has recorded the call.
                telemetry.finish_abandoned()

    def _stream_error_frame_exception(
        self, error: object, label: str
    ) -> LLMProviderError:
        """The typed error an Interactions stream's ``error`` frame amounts to."""
        error_code = getattr(error, "code", None)
        error_message = getattr(error, "message", None) or str(error)
        logger.error(f"{label} stream error: code={error_code} msg={error_message}")
        exc_class = _STREAM_ERROR_CODE_TO_EXCEPTION.get(
            error_code or "", LLMProviderError
        )
        if exc_class is RateLimitError:
            return RateLimitError(
                error_message,
                provider="google",
                model=self.model_name,
                retry_after=self._parse_retry_after(error_message),
            )
        return exc_class(error_message, provider="google", model=self.model_name)

    def _interaction_chat_request(
        self,
        messages: Sequence[LLMMessage],
        tools: list[ToolDefinition] | None,
        tool_choice: str | None,
        settings: InteractionGenerationSettings,
        *,
        native_retrieval: bool,
        # ast-grep-ignore: no-dict-any - **kwargs for the Interactions SDK's create()
    ) -> dict[str, Any]:
        """``interactions.create`` kwargs for one stateless chat turn.

        *tools* arrive with on-demand ones marked deferred. With
        *native_retrieval* they become a client-side ``tool_search`` (see
        ``native_retrieval_tools``); otherwise, or when nothing is deferred,
        the list is narrowed to what the history has activated, as every
        adapter without native deferral does.
        """

        def to_contents(batch: list[LLMMessage]) -> list[types.Content]:
            contents = self._convert_messages_to_genai_format(batch)
            assert all(isinstance(content, types.Content) for content in contents)
            return cast("list[types.Content]", contents)

        retrieval = native_retrieval_tools(tools or []) if native_retrieval else None
        steps = history_steps(
            self._process_tool_messages(list(messages)),
            to_contents,
            media_resolution=settings.media_resolution,
            loaded=retrieval.loaded if retrieval is not None else None,
        )
        request_tools: list[JsonObject] = (
            retrieval.tools
            if retrieval is not None
            else function_tools(resolve_deferred_tools(tools, messages) or [])
        )
        if self.enable_url_context:
            request_tools.append({"type": "url_context"})
        if self.enable_google_search:
            request_tools.append({"type": "google_search"})
        generation = dict(settings.generation_config)
        choice = tool_choice_setting(tool_choice)
        if choice is not None and request_tools:
            generation["tool_choice"] = choice
        # ast-grep-ignore: no-dict-any - **kwargs for the Interactions SDK's create()
        request: dict[str, Any] = {
            "model": self._agent_name,
            "store": False,
            "input": steps,
        }
        if request_tools:
            request["tools"] = request_tools
        if generation:
            request["generation_config"] = generation
        service_tier = (
            "flex" if current_service_tier() == "flex" else settings.service_tier
        )
        if service_tier is not None:
            request["service_tier"] = service_tier
        return request

    @property
    def _native_retrieval_enabled(self) -> bool:
        return self._native_tool_retrieval and not self._native_tool_retrieval_rejected

    async def _create_chat_interaction(
        self,
        request: InteractionRequest,
        without_retrieval: Callable[[], InteractionRequest],
    ) -> object:
        """``interactions.create(**request)``, falling back if native retrieval is refused.

        Tool retrieval is a preview, enabled per model. If the API rejects the
        client-side ``tool_search`` for this model, the request is sent again
        without it and the client stops asking: the fallback narrows the tool
        list as before, costing a cache miss per activation but nothing else.
        """
        try:
            return await self.client.aio.interactions.create(**request)
        except Exception as e:
            if not (_declares_tool_search(request) and _refuses_tool_retrieval(e)):
                raise
            self._native_tool_retrieval_rejected = True
            logger.warning(
                "Gemini model %s refused native tool retrieval (%s); "
                "narrowing its tool list instead from now on",
                self.model_name,
                e,
            )
        return await self.client.aio.interactions.create(**without_retrieval())

    def _interaction_chat_reasoning_info(
        self,
        usage: Usage | None,
        served_tier: object,
        thought_summaries: Sequence[str],
    ) -> MessageReasoningInfo | None:
        reasoning_info = self._reasoning_info_from_interaction_usage(usage)
        if isinstance(served_tier, str) and served_tier:
            reasoning_info = reasoning_info or MessageReasoningInfo()
            reasoning_info["service_tier"] = served_tier
        if thought_summaries:
            reasoning_info = reasoning_info or MessageReasoningInfo()
            reasoning_info["thought_summaries"] = [
                {"summary": summary} for summary in thought_summaries
            ]
        return reasoning_info

    def _raise_for_failed_chat_interaction(self, status: object) -> None:
        if status in _CHAT_INTERACTION_FAILED_STATUSES:
            raise ServiceUnavailableError(
                f"Gemini chat interaction {status}",
                provider="google",
                model=self.model_name,
            )

    async def _generate_interaction_chat_response(
        self,
        messages: Sequence[LLMMessage],
        tools: list[ToolDefinition] | None,
        tool_choice: str | None,
        settings: InteractionGenerationSettings,
    ) -> LLMOutput:
        """One non-streamed chat turn on the Interactions API."""
        # Built before the span: rendering history happens in this process,
        # and a failure there is not a provider error.
        request = self._interaction_chat_request(
            messages,
            tools,
            tool_choice,
            settings,
            native_retrieval=self._native_retrieval_enabled,
        )
        request["stream"] = False

        def without_retrieval() -> InteractionRequest:
            fallback = self._interaction_chat_request(
                messages, tools, tool_choice, settings, native_retrieval=False
            )
            fallback["stream"] = False
            return fallback

        with tracer.start_as_current_span("llm.provider.generate") as span:
            telemetry = LLMCallTelemetry(
                span,
                provider="google",
                system="google-genai",
                requested_model=self.model_name,
                messages=messages,
                tools=tools,
                tool_choice=tool_choice,
                streaming=False,
            )

            async def request_success() -> LLMOutput:
                interaction = _agent_interaction_response(
                    await self._create_chat_interaction(request, without_retrieval)
                )
                telemetry.record_response_metadata(
                    resolved_model=interaction.model,
                    response_id=interaction.id,
                    finish_reason=interaction.status,
                )
                self._raise_for_failed_chat_interaction(interaction.status)
                steps = [
                    cast("JsonObject", step.model_dump(mode="json", exclude_none=True))
                    for step in interaction.steps or []
                ]
                output = read_steps(steps)
                llm_output = LLMOutput(
                    content=output.content,
                    tool_calls=[
                        ToolCallItem(
                            id=call_id,
                            type="function",
                            function=ToolCallFunction(name=name, arguments=arguments),
                        )
                        for call_id, name, arguments in output.tool_calls
                    ]
                    or None,
                    reasoning_info=telemetry.finalize_usage(
                        self._interaction_chat_reasoning_info(
                            interaction.usage,
                            interaction.service_tier,
                            output.thought_summaries,
                        )
                    ),
                    provider_metadata=interaction_replay_metadata(steps),
                    resolved_model=interaction.model,
                )
                telemetry.record_output(llm_output)
                telemetry.finish_success(asdict(llm_output))
                return llm_output

            try:
                return await request_success()
            except Exception as e:
                telemetry.finish_error(e)
                if isinstance(e, LLMProviderError):
                    raise
                raise self._map_error_to_typed_exception(e) from e
            finally:
                telemetry.finish_abandoned()

    async def _generate_interaction_chat_stream(
        self,
        messages: Sequence[LLMMessage],
        tools: list[ToolDefinition] | None,
        tool_choice: str | None,
        settings: InteractionGenerationSettings,
    ) -> AsyncIterator[LLMStreamEvent]:
        """One streamed chat turn on the Interactions API.

        Text streams as it arrives. The steps are rebuilt from the deltas,
        since the completion event carries none, and recorded on the done
        event for replay; tool calls are emitted once the stream ends, as the
        generateContent path does.
        """
        request = self._interaction_chat_request(
            messages,
            tools,
            tool_choice,
            settings,
            native_retrieval=self._native_retrieval_enabled,
        )
        request["stream"] = True

        def without_retrieval() -> InteractionRequest:
            fallback = self._interaction_chat_request(
                messages, tools, tool_choice, settings, native_retrieval=False
            )
            fallback["stream"] = True
            return fallback

        span = tracer.start_span("llm.provider.generate_stream")
        telemetry = LLMCallTelemetry(
            span,
            provider="google",
            system="google-genai",
            requested_model=self.model_name,
            messages=messages,
            tools=tools,
            tool_choice=tool_choice,
            streaming=True,
        )
        content_yielded = False

        async def stream_events() -> AsyncGenerator[LLMStreamEvent]:
            nonlocal content_yielded
            stream = cast(
                "AsyncIterator[Any]",
                await self._create_chat_interaction(request, without_retrieval),
            )
            accumulator = InteractionStepAccumulator()
            usage: Usage | None = None
            served_model: str | None = None
            served_tier: object = None
            status: object = None
            with trace.use_span(span, end_on_exit=False):
                async for chunk in stream:
                    interaction = getattr(chunk, "interaction", None)
                    if model := getattr(interaction, "model", None):
                        served_model = model
                        telemetry.record_response_metadata(resolved_model=model)
                    if reported := getattr(interaction, "usage", None):
                        usage = reported
                        telemetry.record_usage(
                            self._reasoning_info_from_interaction_usage(reported)
                        )
                    served_tier = (
                        getattr(interaction, "service_tier", None) or served_tier
                    )
                    event = _event_dict(chunk)
                    event_type = event.get("event_type")
                    index = event.get("index")
                    if event_type == "step.start" and isinstance(index, int):
                        accumulator.start(index, event.get("step") or {})
                    elif event_type == "step.delta" and isinstance(index, int):
                        text = accumulator.delta(index, event.get("delta") or {})
                        if text:
                            text_event = LLMStreamEvent(type="content", content=text)
                            telemetry.observe_event(text_event)
                            yield text_event  # noqa: ASYNC119 - use_span only scopes the tracing context
                            content_yielded = True
                    elif event_type == "step.stop" and isinstance(index, int):
                        accumulator.stop(index)
                    elif event_type == "interaction.status_update":
                        status = event.get("status") or status
                        self._raise_for_failed_chat_interaction(status)
                    elif event_type in {
                        "interaction.completed",
                        "interaction.complete",
                    }:
                        status = getattr(interaction, "status", None) or status
                        self._raise_for_failed_chat_interaction(status)
                    elif event_type == "error":
                        raise self._stream_error_frame_exception(
                            chunk.error, "Gemini chat"
                        )

            steps = accumulator.steps
            output = read_steps(steps)
            for call_id, name, arguments in output.tool_calls:
                tool_call_event = LLMStreamEvent(
                    type="tool_call",
                    tool_call=ToolCallItem(
                        id=call_id,
                        type="function",
                        function=ToolCallFunction(name=name, arguments=arguments),
                    ),
                    tool_call_id=call_id,
                )
                telemetry.observe_event(tool_call_event)
                yield tool_call_event

            telemetry.record_response_metadata(
                resolved_model=served_model,
                finish_reason=status if isinstance(status, str) else None,
            )
            done_metadata: StreamEventMetadata = {}
            if (replay_metadata := interaction_replay_metadata(steps)) is not None:
                done_metadata["provider_metadata"] = replay_metadata
            if served_model:
                done_metadata["resolved_model"] = served_model
            done_metadata["reasoning_info"] = telemetry.finalize_usage(
                self._interaction_chat_reasoning_info(
                    usage, served_tier, output.thought_summaries
                )
            )
            telemetry.finish_success({"streaming": True, "metadata": done_metadata})
            yield LLMStreamEvent(type="done", metadata=done_metadata)

        events = stream_events()
        try:
            async for stream_event in events:
                yield stream_event
        except Exception as e:
            telemetry.finish_error(e)
            typed_error = (
                e
                if isinstance(e, LLMProviderError)
                else self._map_error_to_typed_exception(e)
            )
            logger.exception(
                f"Gemini Interactions chat stream error ({type(typed_error).__name__}): {e}"
            )
            if not content_yielded:
                raise typed_error from e
            yield LLMStreamEvent(
                type="error",
                error=str(e),
                metadata={
                    "error_id": str(e.__class__.__name__),
                    "error_type": type(typed_error).__name__,
                    "provider": "google",
                    "model": self.model_name,
                },
            )
        finally:
            try:
                await events.aclose()
            finally:
                telemetry.finish_abandoned()
                span.end()

    def _map_error_message_to_typed_exception(self, e: Exception) -> LLMProviderError:
        """Map an exception that carries no HTTP status, by its message."""
        error_message = str(e)

        if "401" in error_message or "api key" in error_message.lower():
            return AuthenticationError(
                error_message, provider="google", model=self.model_name
            )
        elif "429" in error_message or "quota" in error_message.lower():
            return RateLimitError(
                error_message,
                provider="google",
                model=self.model_name,
                retry_after=self._parse_retry_after(error_message),
            )
        elif (
            "503" in error_message
            or "unavailable" in error_message.lower()
            or "overloaded" in error_message.lower()
        ):
            return ServiceUnavailableError(
                error_message, provider="google", model=self.model_name
            )
        elif "404" in error_message or "not found" in error_message.lower():
            return ModelNotFoundError(
                error_message, provider="google", model=self.model_name
            )
        elif "token" in error_message.lower() and "limit" in error_message.lower():
            return ContextLengthError(
                error_message, provider="google", model=self.model_name
            )
        elif "invalid" in error_message.lower() or "400" in error_message:
            return InvalidRequestError(
                error_message, provider="google", model=self.model_name
            )
        elif (
            "connection" in error_message.lower() or "network" in error_message.lower()
        ):
            return ProviderConnectionError(
                error_message, provider="google", model=self.model_name
            )
        elif "timeout" in error_message.lower():
            return ProviderTimeoutError(
                error_message, provider="google", model=self.model_name
            )
        else:
            logger.error(f"Google GenAI API error: {e}", exc_info=e)
            return LLMProviderError(
                error_message, provider="google", model=self.model_name
            )

    @staticmethod
    def _reasoning_info_from_usage_metadata(
        usage: Any,  # noqa: ANN401 - types.GenerateContentResponseUsageMetadata
    ) -> MessageReasoningInfo:
        """Build reasoning info from Gemini's `usage_metadata`.

        Gemini caches implicitly and reports hits in `cached_content_token_count`
        as a *subset* of `prompt_token_count`, so cached tokens are not added to
        the total the way Anthropic's separate buckets are.
        """
        reasoning_info = MessageReasoningInfo(
            prompt_tokens=getattr(usage, "prompt_token_count", 0) or 0,
            completion_tokens=getattr(usage, "candidates_token_count", 0) or 0,
            total_tokens=getattr(usage, "total_token_count", 0) or 0,
        )
        # A reported zero is a known cache miss; only an absent field is left
        # out, so a miss stays distinguishable from "provider reported nothing".
        cached_tokens = getattr(usage, "cached_content_token_count", None)
        if cached_tokens is not None:
            reasoning_info["cached_prompt_tokens"] = cached_tokens
        thoughts_tokens = getattr(usage, "thoughts_token_count", None)
        if thoughts_tokens is not None:
            reasoning_info["reasoning_tokens"] = thoughts_tokens
        # Billed apart from the prompt and the candidates: what the provider
        # spent running code execution or search grounding on its own.
        tool_use_tokens = getattr(usage, "tool_use_prompt_token_count", None)
        if tool_use_tokens is not None:
            reasoning_info["tool_use_tokens"] = tool_use_tokens
        # An ordinary Gemini turn can carry images too -- an attachment on a
        # chat message is the common case -- and they are not billed at the
        # text rate, so the split belongs here rather than only on the image
        # backends. The cached slice is recorded so the buckets can stay
        # disjoint instead of counting cached images twice.
        for field, key in (
            ("prompt_tokens_details", "image_input_tokens"),
            ("candidates_tokens_details", "image_output_tokens"),
            ("cache_tokens_details", "cached_image_tokens"),
        ):
            image_tokens = _image_modality_tokens(
                getattr(usage, field, None), token_attr="token_count"
            )
            if image_tokens is not None:
                reasoning_info[key] = image_tokens  # pyright: ignore[reportGeneralTypeIssues] - key is a literal from the tuple above
        served_tier = _SERVED_SERVICE_TIERS.get(getattr(usage, "traffic_type", None))
        if served_tier is not None:
            reasoning_info["service_tier"] = served_tier
        return reasoning_info

    @staticmethod
    def _reasoning_info_from_interaction_usage(
        usage: Usage | None,
    ) -> MessageReasoningInfo | None:
        """Build reasoning info from an Interactions API run's `usage`.

        A managed agent's spend is reported on the interaction rather than as
        chat usage, so it reaches no `generate_content` response and has to be
        read from here. The buckets follow the same Gemini conventions the
        chat path does: cached tokens are a subset of the input, while thought
        and server-side tool tokens are billed apart from the output.
        """
        if usage is None:
            return None
        reasoning_info = MessageReasoningInfo(
            prompt_tokens=usage.total_input_tokens or 0,
            completion_tokens=usage.total_output_tokens or 0,
            total_tokens=usage.total_tokens or 0,
        )
        for field, key in (
            ("total_cached_tokens", "cached_prompt_tokens"),
            ("total_thought_tokens", "reasoning_tokens"),
            ("total_tool_use_tokens", "tool_use_tokens"),
        ):
            value = getattr(usage, field, None)
            if value is not None:
                reasoning_info[key] = value  # pyright: ignore[reportGeneralTypeIssues] - key is a literal from the tuple above
        # An Interactions run can be multimodal on both sides -- reference
        # images in, generated video out -- and those tokens are not billed at
        # the text rate, so the modality split has to reach the buckets.
        for field, key in (
            ("input_tokens_by_modality", "image_input_tokens"),
            ("output_tokens_by_modality", "image_output_tokens"),
            ("cached_tokens_by_modality", "cached_image_tokens"),
        ):
            image_tokens = _image_modality_tokens(getattr(usage, field, None))
            if image_tokens is not None:
                reasoning_info[key] = image_tokens  # pyright: ignore[reportGeneralTypeIssues] - key is a literal from the tuple above
        return reasoning_info

    @staticmethod
    def _parse_retry_after(error_message: str) -> float | None:
        """Extract retry delay from Gemini error messages.

        Gemini errors may include 'retryDelay: 36s' or similar patterns.
        """
        match = re.search(r"retryDelay[\":\s]*(\d+(?:\.\d+)?)s", error_message)
        if match:
            return float(match.group(1))
        return None

    def _map_error_to_typed_exception(self, e: Exception) -> LLMProviderError:
        """Map a raw exception to a typed LLMProviderError subclass.

        An HTTP status is authoritative where the SDK error carries one --
        generateContent's ``APIError.code`` and the Interactions API's
        ``status_code`` alike -- so a 503, which a Flex request returns when
        capacity runs out, is unavailable rather than an unknown error. Only
        errors without one fall back to matching the message.
        """
        error_message = str(e)
        status_code = _http_status(e)

        if status_code is not None:
            exc_class = _SDK_STATUS_CODE_TO_EXCEPTION.get(status_code)
            if exc_class:
                if exc_class is RateLimitError:
                    return RateLimitError(
                        error_message,
                        provider="google",
                        model=self.model_name,
                        retry_after=self._parse_retry_after(error_message),
                    )
                return exc_class(
                    error_message, provider="google", model=self.model_name
                )
            if status_code >= 500:
                return ServiceUnavailableError(
                    error_message, provider="google", model=self.model_name
                )

        return self._map_error_message_to_typed_exception(e)

    async def format_user_message_with_file(
        self,
        prompt_text: str | None,
        file_path: str | None,
        mime_type: str | None,
        max_text_length: int | None,
    ) -> UserMessageDict:
        """
        Format user message with optional file content.

        For the new API, file handling is different and would need to be adapted.
        """
        if not file_path:
            # No file, just text
            return {"role": "user", "content": prompt_text or ""}

        # For now, handle files as text content
        # The new API has different file upload mechanisms

        if mime_type and mime_type.startswith("image/"):
            logger.warning(
                "Image upload not implemented for new google-genai API - treating as text"
            )

        # Handle as text file
        async with aiofiles.open(file_path, encoding="utf-8") as f:
            file_content = await f.read()

        # Apply max length if specified
        if max_text_length and len(file_content) > max_text_length:
            file_content = file_content[:max_text_length]
            logger.info(f"Truncated file content to {max_text_length} characters")

        # Combine prompt and file content
        if prompt_text:
            combined_content = f"{prompt_text}\n\nFile content:\n{file_content}"
        else:
            combined_content = file_content

        return {"role": "user", "content": combined_content}

    def generate_response_stream(
        self,
        messages: Sequence[LLMMessage],
        tools: list[ToolDefinition] | None = None,
        tool_choice: str | None = "auto",
    ) -> AsyncIterator[LLMStreamEvent]:
        """Generate streaming response using Google GenAI."""
        # Validate user input before processing
        self._validate_user_input(messages)

        if is_interactions_agent_model(self.model_name):
            return self._generate_agent_interaction_stream(messages)
        if self._interaction_settings is not None:
            return self._generate_interaction_chat_stream(
                messages, tools, tool_choice, self._interaction_settings
            )
        tools = resolve_deferred_tools(tools, messages)
        return self._generate_response_stream(messages, tools, tool_choice)

    def _extract_agent_input_text(self, messages: Sequence[LLMMessage]) -> str:
        """Collapse the trailing run of user messages into one input string.

        Interactions agents take a single ``input`` string rather than a
        message list, so scaffolding is dropped rather than serialized: the
        turn-context block would otherwise be appended verbatim to the request
        the agent is asked to carry out.
        """
        # Collect all contiguous trailing user messages for input
        # This handles cases where user sends multiple messages in a row
        user_input_parts: list[str] = []
        for msg in reversed(messages):
            if is_turn_scaffolding(msg):
                continue
            if msg.role != "user":
                # Stop at the first non-user message
                break

            self._reject_unrepresentable_input(msg)

            msg_text = ""
            if isinstance(msg.content, str):
                msg_text = msg.content
            elif isinstance(msg.content, list):
                text_fragments = []
                for part in msg.content:
                    if isinstance(part, TextContentPart):
                        text_fragments.append(part.text)
                    elif isinstance(part, str):
                        text_fragments.append(part)
                msg_text = "\n".join(text_fragments)

            if msg_text:
                user_input_parts.insert(0, msg_text)

        return "\n\n".join(user_input_parts)

    def _reject_unrepresentable_input(self, msg: LLMMessage) -> None:
        """Refuse a message whose non-text payload the agent cannot receive.

        An Interactions agent takes one ``input`` string, so anything that is
        not text -- an image or PDF injected as provider ``parts``, an image
        URL part -- is unrepresentable. Dropping it silently would hand the
        agent a request that names a file it never received and let it answer
        confidently about nothing, so the turn fails instead. Text-shaped
        attachments (``text/*``, JSON, CSV) are unaffected: the base adapter
        injects those as text, which this path carries.
        """
        if getattr(msg, "parts", None):
            raise InvalidRequestError(
                f"{self._agent_label} cannot read attachments: this request "
                "carries media the agent has no way to receive. Send the "
                "content as text, or use a profile that reads attachments.",
                provider="google",
                model=self.model_name,
            )
        if isinstance(msg.content, list):
            unsupported = sorted({
                part.type
                for part in msg.content
                if not isinstance(part, str | TextContentPart)
                and getattr(part, "type", None) is not None
            })
            if unsupported:
                raise InvalidRequestError(
                    f"{self._agent_label} cannot read {', '.join(unsupported)} "
                    "content: the agent takes a single text request. Send the "
                    "content as text, or use a profile that reads attachments.",
                    provider="google",
                    model=self.model_name,
                )

    def _extract_agent_system_prompt(self, messages: Sequence[LLMMessage]) -> str:
        """Concatenate every system message into one instruction string.

        Returned unmarked: the ``System:`` prefix disambiguates system content
        only where it has to travel as something else, and which of the two
        agent shapes applies is the caller's to decide.
        """
        return "\n\n".join(
            msg.content for msg in messages if msg.role == "system" and msg.content
        ).strip()

    def _resolve_previous_interaction_id(
        self, messages: Sequence[LLMMessage], explicit: str | None
    ) -> str | None:
        """Find the interaction to continue from, preferring an explicit id.

        An explicit value (e.g. a delegation run's stored interaction id) wins;
        otherwise it is scanned out of the last assistant message's provider
        metadata, which is where the interactive chat path records it.
        """
        if explicit is not None:
            return explicit

        for msg in reversed(messages):
            if (
                msg.role == "assistant"
                and isinstance(msg, AssistantMessage)
                and msg.provider_metadata
            ):
                pm = msg.provider_metadata
                if isinstance(pm, GeminiProviderMetadata) and pm.interaction_id:
                    return pm.interaction_id
                if isinstance(pm, dict) and pm.get("interaction_id"):
                    return cast("str | None", pm.get("interaction_id"))
        return None

    def _build_agent_create_kwargs(
        self,
        messages: Sequence[LLMMessage],
        *,
        previous_interaction_id: str | None = None,
        # ast-grep-ignore: no-dict-any - **kwargs for the Interactions SDK's create()
    ) -> dict[str, Any]:
        """Build ``interactions.create`` kwargs for an Interactions agent call.

        Shapes the input for whichever agent ``model_name`` names — Deep
        Research or Antigravity — and resolves ``previous_interaction_id`` for
        multi-turn continuation. Does not set ``stream`` — callers choose
        streaming (interactive) or not (submit-then-poll).
        """
        resolved_previous_interaction_id = self._resolve_previous_interaction_id(
            messages, previous_interaction_id
        )
        input_text = self._extract_agent_input_text(messages)
        system_prompt = self._extract_agent_system_prompt(messages)

        # ast-grep-ignore: no-dict-any - **kwargs for the Interactions SDK's create()
        create_kwargs: dict[str, Any] = {
            "agent": self._agent_name,
            "background": True,
        }

        if is_antigravity_model(self._agent_name):
            create_kwargs["agent_config"] = self._antigravity_agent_config()
            # Antigravity takes a first-class system_instruction, so the prompt
            # stays out of the task the agent plans against instead of being
            # read as part of it.
            if system_prompt.strip():
                create_kwargs["system_instruction"] = system_prompt.strip()
        else:
            create_kwargs["agent_config"] = {
                "type": "deep-research",
                "thinking_summaries": "auto",
                "visualization": "auto",
            }
            # Deep Research exposes no system_instruction, so the prompt is
            # folded into the single input string -- where it does need the
            # marker, being otherwise indistinguishable from the task text.
            if system_prompt:
                input_text = (
                    f"{_system_prefixed_content(system_prompt)}\n\n{input_text}"
                )

        create_kwargs["input"] = input_text

        if not input_text:
            raise InvalidRequestError(
                f"{self._agent_label} requires non-empty input",
                provider="google",
                model=self.model_name,
            )

        logger.info(
            f"Starting {self._agent_label} interaction. Model: {self.model_name}, "
            f"Prev ID: {resolved_previous_interaction_id}"
        )

        if resolved_previous_interaction_id:
            create_kwargs["previous_interaction_id"] = resolved_previous_interaction_id
        return create_kwargs

    # ast-grep-ignore: no-dict-any - agent_config payload for the Interactions SDK
    def _antigravity_agent_config(self) -> dict[str, Any]:
        """Build the ``agent_config`` block for an Antigravity agent run.

        ``model`` and ``max_total_tokens`` are omitted when unset so the API's
        own defaults apply, rather than this client pinning a model the
        operator never chose.
        """
        # ast-grep-ignore: no-dict-any - agent_config payload for the Interactions SDK
        agent_config: dict[str, Any] = {"type": "antigravity"}
        if self.antigravity_model:
            agent_config["model"] = self.antigravity_model
        if self.antigravity_max_total_tokens is not None:
            agent_config["max_total_tokens"] = self.antigravity_max_total_tokens
        return agent_config

    # ast-grep-ignore: no-dict-any - environment payload for the Interactions SDK
    async def _build_agent_environment(
        self,
        # ast-grep-ignore: no-dict-any - environment payload for the Interactions SDK
    ) -> tuple[dict[str, Any] | None, bool]:
        """Build the ``environment`` block, or ``None`` to send none.

        Also returns whether git reaches GitHub through a stored credential,
        which the agent must be told how to use.

        Carries the run's egress policy, which comes from static profile config
        and so applies to both the submit and the streaming path. Credentials
        named by that policy are minted here, per run. Files are not mounted
        here: see ``_provision_sandbox``.

        Antigravity always gets a block, even an otherwise empty one: the API
        requires the field and rejects a create request that omits it with
        ``Missing required field 'environment'``, so its default sandbox is
        stated as ``{"type": "remote"}`` rather than left implicit. Deep
        Research takes no environment at all, so it sends none unless there is
        something to put in one.
        """
        # ast-grep-ignore: no-dict-any - environment payload for the Interactions SDK
        environment: dict[str, Any] = {}
        github_git = False
        if self._antigravity_egress is not None:
            egress = await self._antigravity_egress.resolve()
            if egress.network is not None:
                environment["network"] = egress.network
            if egress.env:
                environment["env"] = dict(egress.env)
            github_git = egress.github_git
        if not environment and not is_antigravity_model(self._agent_name):
            return None, github_git
        return {"type": "remote", **environment}, github_git

    async def _build_agent_request(
        self,
        messages: Sequence[LLMMessage],
        *,
        previous_interaction_id: str | None = None,
        # ast-grep-ignore: no-dict-any - **kwargs for the Interactions SDK's create()
    ) -> dict[str, Any]:
        """The full create request: input, system instruction and sandbox.

        One place for both the submit and the streaming path, because the
        sandbox and the instruction are coupled: a stored git credential only
        reaches GitHub once the agent has put its variable in git's header.
        """
        create_kwargs = self._build_agent_create_kwargs(
            messages, previous_interaction_id=previous_interaction_id
        )
        environment, github_git = await self._build_agent_environment()
        if environment is None:
            return create_kwargs
        if github_git:
            create_kwargs["system_instruction"] = "\n\n".join(
                part
                for part in (
                    create_kwargs.get("system_instruction"),
                    github_git_instruction(),
                )
                if part
            )
        create_kwargs["environment"] = environment
        return create_kwargs

    async def _provision_sandbox(
        self,
        # ast-grep-ignore: no-dict-any - environment payload for the Interactions SDK
        environment: Mapping[str, Any],
        files: Sequence[SandboxFile],
        previous_interaction_id: str | None,
        # ast-grep-ignore: no-dict-any - environment payload for the Interactions SDK
    ) -> dict[str, Any]:
        """The environment a submitted run executes in, holding ``files``.

        A resumed run executes in the environment its predecessor used, so the
        agent finds its earlier work where it left it. The API would otherwise
        fork the predecessor's disk into a sandbox of its own and leave behind
        any file uploaded for the resume, or -- given an environment created
        for the resume -- run there instead of where the work is.

        Files go through the environments API's upload rather than as inline
        ``environment.sources``, because the API rejects an inline source over
        1 MiB of base64 (and a request whose inline sources total over 2 MiB)
        with a bare ``400 Request contains an invalid argument`` -- which is
        every photo or screenshot a user attaches.

        The Environments API's create call rejects ``env`` with ``Unknown
        parameter 'env'``, and the Interactions API rejects ``env`` alongside
        ``environment_id`` with ``Updating environment variables for an
        existing environment is not supported`` (#1635). A first run that
        carries ``env`` therefore lets ``interactions.create`` create its
        sandbox implicitly so ``env`` is bound at creation; any files for that
        run are uploaded to the returned ``environment_id`` immediately after
        create, and a resumed run omits ``env`` because the sandbox it
        continues already holds it. A first run without ``env`` gets an
        environment created ahead of time so its files are in place before the
        run starts. Environments are not deleted: deleting one deletes the
        interactions run in it.
        """
        environments = self.client.aio.environments
        environment_id: str | None = None
        if previous_interaction_id is not None:
            previous = _agent_interaction_response(
                await self.client.aio.interactions.get(
                    previous_interaction_id, stream=False
                )
            )
            environment_id = previous.environment_id
        if environment_id is None and "env" in environment:
            return dict(environment)
        if environment_id is None:
            created = await environments.create_environment(
                network=environment.get("network")
            )
            if not created.id:
                raise DelegationTransientError(
                    "Environments API create response carried no environment id"
                )
            environment_id = created.id
        for file in files:
            await self._upload_sandbox_file(environment_id, file)
        # ast-grep-ignore: no-dict-any - environment payload for the Interactions SDK
        block: dict[str, Any] = {"type": "remote", "environment_id": environment_id}
        if "network" in environment:
            block["network"] = environment["network"]
        return block

    @staticmethod
    def _uploading_files_note(files: Sequence[SandboxFile]) -> str:
        """Tell the agent that its attached files are being uploaded right after start."""
        paths = ", ".join(f"`{file.path}`" for file in files)
        verb = "is" if len(files) == 1 else "are"
        return (
            f"Note: {paths} {verb} being uploaded into the sandbox right now "
            "and will appear in a few seconds; if a file is not there on your "
            "first check, wait briefly and check again."
        )

    async def _upload_sandbox_file(
        self, environment_id: str, file: SandboxFile
    ) -> None:
        """Upload one file into a run's environment."""
        try:
            await self._ride_out_missing_environment(
                lambda: self.client.aio.environments.files.upload(
                    environment=environment_id,
                    path=file.path,
                    file=file.content,
                    mime_type=file.mime_type,
                )
            )
        except Exception as e:
            if _http_status(e) == 404:
                raise DelegationPermanentError(
                    f"The sandbox this run continues ({environment_id}) does "
                    f"not accept new files, so {file.path} could not be "
                    "added. Start a new delegation to send files."
                ) from e
            raise

    async def _ride_out_missing_environment(
        self, transfer: Callable[[], Awaitable[_T]]
    ) -> _T:
        """Run a file transfer, retrying while its environment reads as missing.

        The environments API is eventually consistent: a just-created
        environment can answer with a 404 for about a second, and a file
        transfer on a long-lived one occasionally does too. A 404 that outlasts
        the retries is a real one, and is raised.
        """
        for delay in _UPLOAD_NOT_FOUND_RETRY_DELAYS:
            try:
                return await transfer()
            except Exception as e:
                if _http_status(e) != 404:
                    raise
            await asyncio.sleep(delay)
        return await transfer()

    def _classify_agent_delegation_error(self, e: Exception) -> Exception:
        """Map an Interactions API exception to the delegation error taxonomy.

        Generic to any Interactions API agent (``agent=`` can be a Deep
        Research model today, or e.g. an Antigravity managed agent in
        future), not just Deep Research — used by the submit/poll/cancel
        primitives for the pollable-delegation path (not the interactive
        streaming path, which raises ``LLMProviderError`` subtypes via
        ``_map_error_to_typed_exception`` instead). Duck-types on ``status_code``
        (SDK ``APIStatusError``), mirroring ``_map_error_to_typed_exception``'s own
        pattern.

        A connection that failed or timed out is transient wherever it
        surfaces: the SDK's connection errors and the egress credential store
        both chain the ``httpx`` error that caused them. Without this, one
        blip polling a long run failed the whole delegation and orphaned its
        result. Anything else unrecognized is returned unwrapped, so the
        worker fails fast on it.
        """
        status_code = _http_status(e)
        if status_code == 404:
            return DelegationTaskNotFoundError(str(e))
        if status_code in {400, 401, 403}:
            return DelegationPermanentError(str(e))
        if status_code == 429 or (status_code is not None and status_code >= 500):
            return DelegationTransientError(str(e))
        if _caused_by_transport_failure(e):
            return DelegationTransientError(str(e))
        return e

    async def start_agent_interaction(
        self,
        messages: Sequence[LLMMessage],
        *,
        previous_interaction_id: str | None = None,
        sandbox_files: Sequence[SandboxFile] = (),
    ) -> Interaction:
        """Start an Interactions agent run without waiting for it to finish.

        Used by the pollable-delegation path: submits in the background and
        returns immediately with the interaction's initial (non-terminal)
        state instead of streaming until the whole run completes. Raises the
        generic delegation error taxonomy
        (``DelegationTransientError``/``DelegationPermanentError``/
        ``DelegationTaskNotFoundError``) rather than ``LLMProviderError``.

        Which agent runs follows from ``model_name`` — submitting needs
        agent-specific input shaping (see ``_build_agent_create_kwargs``),
        while ``get_agent_interaction``/``cancel_agent_interaction`` below
        need none, because polling or cancelling by id is the same call
        whatever produced the id.
        """
        # A fresh sandbox under this profile's egress policy, with the caller's
        # files in it. Only the submit path carries files: the interactive path
        # goes through the provider-agnostic `generate_response_stream`, which
        # has no attachments to mount.
        try:
            create_kwargs = await self._build_agent_request(
                messages, previous_interaction_id=previous_interaction_id
            )
        except Exception as e:
            raise self._classify_agent_delegation_error(e) from e
        # Accounting starts here, not above: building the kwargs and resolving
        # the sandbox's credentials can fail without any request reaching
        # Google, and a failure that never left the process is not a provider
        # error. A submission that does reach the API is counted here because
        # it is the last place it can be -- a run that never gets an id
        # reaches no terminal poll.
        started = time.monotonic()
        try:
            interaction = await self._submit_agent_interaction(
                create_kwargs, sandbox_files
            )
        except Exception as e:
            error = self._classify_agent_delegation_error(e)
            self._record_failed_submission(error, time.monotonic() - started)
            raise error from e
        if not interaction.id:
            error = DelegationTransientError(
                "Interactions API create response carried no interaction id"
            )
            self._record_failed_submission(error, time.monotonic() - started)
            raise error
        return interaction

    async def _submit_agent_interaction(
        self,
        # ast-grep-ignore: no-dict-any - SDK create() kwargs
        create_kwargs: dict[str, Any],
        sandbox_files: Sequence[SandboxFile],
    ) -> Interaction:
        """Provision the sandbox, submit the interaction, and upload any post-create files."""
        if sandbox_files or self.runs_in_sandbox:
            environment = await self._provision_sandbox(
                create_kwargs.get("environment", {}),
                sandbox_files,
                create_kwargs.get("previous_interaction_id"),
            )
            create_kwargs["environment"] = environment
        else:
            environment = {}
        upload_after_create = (
            bool(sandbox_files) and "environment_id" not in environment
        )
        if upload_after_create:
            create_kwargs["input"] = (
                f"{create_kwargs['input']}\n\n"
                f"{self._uploading_files_note(sandbox_files)}"
            )
        interaction = _agent_interaction_response(
            await self.client.aio.interactions.create(**create_kwargs, stream=False)
        )
        if upload_after_create:
            if not interaction.environment_id:
                raise DelegationTransientError(
                    "Interactions API create response carried no environment id"
                )
            for file in sandbox_files:
                await self._upload_sandbox_file(interaction.environment_id, file)
        return interaction

    def _record_failed_submission(
        self, error: BaseException, duration_seconds: float
    ) -> None:
        """Count a submission that reached the API but started no run.

        Recorded on failure only: a submission that succeeds is counted when
        the run reaches a terminal state, and counting it here too would
        double every run.
        """
        record_llm_call(
            attribution=current_call_attribution(),
            provider="google",
            model=self.model_name,
            resolved_model=None,
            operation=self.agent_operation_name,
            outcome="error",
            error_type=type(error).__name__,
            duration_seconds=duration_seconds,
            time_to_first_output_seconds=None,
            reasoning_info=None,
        )

    def reasoning_info_from_interaction(
        self,
        interaction: Interaction,
    ) -> MessageReasoningInfo | None:
        """Token usage for a finished agent run, for callers that poll.

        The pollable delegation path never sees the stream that would otherwise
        carry usage, so it reads the totals off the interaction it polled.
        """
        return self._reasoning_info_from_interaction_usage(interaction.usage)

    async def get_agent_interaction(self, interaction_id: str) -> Interaction:
        """Fetch the current state of any Interactions API agent run (one poll).

        Generic by design — polling by id needs no agent-specific knowledge.
        Raises the generic delegation error taxonomy on failure (see
        ``start_agent_interaction``).
        """
        try:
            return _agent_interaction_response(
                await self.client.aio.interactions.get(interaction_id, stream=False)
            )
        except Exception as e:
            raise self._classify_agent_delegation_error(e) from e

    async def list_sandbox_files(
        self, environment_id: str, directory: str
    ) -> list[SandboxFileEntry]:
        """Every file under ``directory`` in a run's environment, recursively.

        A directory the run never created is an empty listing rather than an
        error: the API answers it with a 404, which would otherwise classify as
        the *run* having vanished.
        """
        entries: list[SandboxFileEntry] = []
        page_token: str | None = None
        while True:
            try:
                response = await self.client.aio.environments.files.list(
                    environment=environment_id,
                    path=directory,
                    recursive=True,
                    page_token=page_token,
                )
            except Exception as e:
                if _http_status(e) == 404:
                    return []
                raise self._classify_agent_delegation_error(e) from e
            entries.extend(
                SandboxFileEntry(
                    path=entry.path,
                    size_bytes=entry.size_bytes,
                    mime_type=entry.mime_type,
                    modified=entry.modified,
                )
                for entry in response.files or []
                if entry.type == "FILE" and entry.path
            )
            if not response.next_page_token:
                return entries
            page_token = response.next_page_token

    @property
    def runs_in_sandbox(self) -> bool:
        """Whether this client's agent works in a sandbox it can leave files in."""
        return is_antigravity_model(self._agent_name)

    async def download_sandbox_file(self, environment_id: str, path: str) -> bytes:
        """The content of one file in a run's environment."""
        try:
            return await self._ride_out_missing_environment(
                lambda: self.client.aio.environments.files.download(
                    environment_id=environment_id, path=path
                )
            )
        except Exception as e:
            # Missing for good, the file is lost -- not the run, which a 404
            # would otherwise classify as, and resubmit.
            if _http_status(e) == 404:
                raise SandboxFileMissingError(
                    f"{path} could not be read back from the sandbox: {e}"
                ) from e
            raise self._classify_agent_delegation_error(e) from e

    async def peek_agent_interaction(
        self, interaction_id: str, *, read_seconds: float
    ) -> list[AgentStep]:
        """The steps a run has taken so far, read from its event stream.

        A plain read of a run in progress carries no steps until it finishes;
        its event stream does, replaying every step from the start before
        waiting for the next. The stream never closes while the run is going --
        the agent may be in a minute-long command -- so it is read for
        ``read_seconds`` and then let go, which leaves the run untouched.
        """
        steps: list[AgentStep] = []
        try:
            stream = await self.client.aio.interactions.get(interaction_id, stream=True)
        except Exception as e:
            raise self._classify_agent_delegation_error(e) from e
        try:
            async with asyncio.timeout(read_seconds):
                async for event in cast("AsyncIterator[object]", stream):
                    _apply_step_event(steps, _event_dict(event))
        except TimeoutError:
            pass
        except (
            DelegationTransientError,
            DelegationPermanentError,
            DelegationTaskNotFoundError,
        ):
            raise
        except Exception as e:
            raise self._classify_agent_delegation_error(e) from e
        finally:
            close = getattr(stream, "close", None)
            if close is not None:
                await close()
        return steps

    async def cancel_agent_interaction(self, interaction_id: str) -> None:
        """Best-effort cancellation of any Interactions API agent run.

        Generic by design (see ``get_agent_interaction``). Callers (e.g.
        ``InteractionsAgentProcessingService.cancel_async``) are expected to
        swallow any exception this raises, mirroring
        ``RemoteA2AService.cancel_async``.
        """
        await self.client.aio.interactions.cancel(interaction_id)

    async def _generate_agent_interaction_stream(
        self,
        messages: Sequence[LLMMessage],
    ) -> AsyncIterator[LLMStreamEvent]:
        """
        Handle Interactions API agent runs (Deep Research, Antigravity).

        These agents require background execution and polling/streaming via
        interactions.create. Deltas the agent emits that have no text form
        (images today, and any future step type) are skipped rather than
        rendered, so the interactive transcript stays the agent's prose.
        """
        agent_label = self._agent_label
        # Built before the span, and so before the metrics lifecycle: shaping
        # the request and resolving the sandbox's egress credential both happen
        # entirely in this process, and a failure there is not a provider
        # error. Counted inside, it would put a Google call that never left the
        # process into the provider error rate.
        create_kwargs = await self._build_agent_request(messages)
        create_kwargs["stream"] = True

        span = tracer.start_span("llm.provider.agent_interaction")
        telemetry = LLMCallTelemetry(
            span,
            provider="google",
            system="google-genai",
            requested_model=self.model_name,
            messages=messages,
            tools=None,
            tool_choice=None,
            streaming=True,
            operation=self.agent_operation_name,
        )

        content_yielded = False
        interaction_id: str | None = None
        last_event_id: str | None = None
        # An agent run reports its spend on the interaction, not as chat usage,
        # so it has to be picked up off whichever events carry the interaction.
        # Last one wins: the totals are cumulative for the run.
        interaction_usage: Any | None = None
        interaction_model: str | None = None

        async def stream_events() -> AsyncGenerator[LLMStreamEvent]:
            nonlocal content_yielded, interaction_id, last_event_id
            nonlocal interaction_usage, interaction_model
            stream = cast(
                "AsyncIterator[Any]",
                await self.client.aio.interactions.create(**create_kwargs),
            )

            thought_summaries: list[str] = []

            # 3. Process stream
            async for chunk in stream:
                event_type = getattr(chunk, "event_type", None)
                # Track event IDs for potential stream reconnection
                if event_id := getattr(chunk, "event_id", None):
                    last_event_id = event_id

                if served := getattr(
                    getattr(chunk, "interaction", None), "model", None
                ):
                    interaction_model = served
                    # Recorded as it arrives, for the same reason the usage is:
                    # a terminal error status or an error frame raises straight
                    # past the finalization block, and a failure series that
                    # substitutes the alias cannot be analysed by model.
                    telemetry.record_response_metadata(resolved_model=served)

                if usage := getattr(getattr(chunk, "interaction", None), "usage", None):
                    interaction_usage = usage
                    # Recorded as it arrives rather than only at finalization: a
                    # terminal error status or an error frame raises out of this
                    # loop, and a run that failed still spent what it spent.
                    # Interactions usage is cumulative, so the last one seen is
                    # the total and later reports simply supersede earlier ones.
                    telemetry.record_usage(
                        self._reasoning_info_from_interaction_usage(usage)
                    )

                # Capture Interaction ID
                if event_type in {"interaction.created", "interaction.start"}:
                    interaction_id = chunk.interaction.id
                    logger.info(f"{agent_label} interaction started: {interaction_id}")

                elif event_type in {"step.delta", "content.delta"}:
                    if chunk.delta.type == "text":
                        text_event = LLMStreamEvent(
                            type="content", content=chunk.delta.text
                        )
                        telemetry.observe_event(text_event)
                        yield text_event
                        content_yielded = True
                    elif chunk.delta.type == "thought_summary":
                        thought_text = chunk.delta.content.text
                        thought_summaries.append(thought_text)
                        thought_event = LLMStreamEvent(
                            type="content", content=f"\n*Thinking: {thought_text}*\n"
                        )
                        telemetry.observe_event(thought_event)
                        yield thought_event
                        content_yielded = True
                    elif chunk.delta.type == "image":
                        # Image deltas (e.g. visualization charts) are not yet surfaced as
                        # attachments; skip them so text output is unaffected.
                        logger.debug(
                            f"Ignoring {agent_label} image delta (visualization not yet wired)"
                        )

                elif event_type in {"interaction.completed", "interaction.complete"}:
                    logger.info(f"{agent_label} interaction complete")

                elif event_type == "interaction.status_update":
                    status = getattr(chunk, "status", None) or getattr(
                        getattr(chunk, "interaction", None), "status", None
                    )
                    if status in _INTERACTION_TERMINAL_ERROR_STATUSES:
                        raise ServiceUnavailableError(
                            f"{agent_label} interaction {status}",
                            provider="google",
                            model=self.model_name,
                        )

                elif event_type == "error":
                    raise self._stream_error_frame_exception(chunk.error, agent_label)

            # 4. Finalize
            done_metadata: StreamEventMetadata = {}
            if interaction_id:
                done_metadata["provider_metadata"] = GeminiProviderMetadata(
                    interaction_id=interaction_id
                )
            if last_event_id:
                done_metadata["last_event_id"] = last_event_id
            # Both agents read the open web server-side and quote it back.
            done_metadata["provider_external_read"] = {
                "source_id": f"{self.agent_operation_name}:{interaction_id or self.model_name}",
                "reason": (
                    f"{agent_label} read the web on the provider's side; its "
                    "reply carries what it read."
                ),
            }

            run_usage = self._reasoning_info_from_interaction_usage(interaction_usage)
            if thought_summaries:
                run_usage = run_usage or MessageReasoningInfo()
                run_usage["thought_summaries"] = [
                    {"summary": t} for t in thought_summaries
                ]
            if run_usage is not None:
                done_metadata["reasoning_info"] = run_usage

            # The interaction reports the model it actually ran, which an alias
            # can make different from the configured one -- the pollable path
            # already records it, and this is its interactive equivalent.
            if interaction_id or interaction_model:
                telemetry.record_response_metadata(
                    response_id=interaction_id, resolved_model=interaction_model
                )
            done_metadata["reasoning_info"] = telemetry.finalize_usage(
                done_metadata.get("reasoning_info")
            )
            telemetry.finish_success({"streaming": True, "metadata": done_metadata})

            yield LLMStreamEvent(type="done", metadata=done_metadata)

        events = stream_events()
        try:
            async for stream_event in events:
                yield stream_event
        except Exception as e:
            telemetry.finish_error(e)

            # If the exception is already a typed LLMProviderError (e.g. raised by
            # stream error/status handlers above), use it directly.
            if isinstance(e, LLMProviderError):
                typed_error = e
            else:
                typed_error = self._map_error_to_typed_exception(e)
            logger.exception(
                f"Google {agent_label} error ({type(typed_error).__name__}): {e}"
            )

            # If no content has been yielded, raise typed exception so
            # RetryingLLMClient can catch it and retry/fallback
            if not content_yielded:
                raise typed_error from e

            # Content already yielded — can't retry, yield error event then done
            yield LLMStreamEvent(
                type="error",
                error=str(e),
                metadata={
                    "error_type": type(typed_error).__name__,
                    "provider": "google",
                    "model": self.model_name,
                },
            )

            # Yield done event to preserve interaction_id for session resumption
            error_done_metadata: StreamEventMetadata = {}
            if interaction_id:
                error_done_metadata["provider_metadata"] = GeminiProviderMetadata(
                    interaction_id=interaction_id
                )
            if last_event_id:
                error_done_metadata["last_event_id"] = last_event_id
            yield LLMStreamEvent(type="done", metadata=error_done_metadata)
        finally:
            try:
                await events.aclose()
            finally:
                # A no-op unless the stream ended without reaching a terminal
                # path -- a client that disconnected mid-turn raises through
                # the generator, and the call would otherwise be counted
                # nowhere despite having run.
                telemetry.finish_abandoned()
                span.end()

    async def _generate_response_stream(
        self,
        messages: Sequence[LLMMessage],
        tools: list[ToolDefinition] | None = None,
        tool_choice: str | None = "auto",
    ) -> AsyncIterator[LLMStreamEvent]:
        """Internal async generator for streaming responses using Google GenAI."""
        span = tracer.start_span("llm.provider.generate_stream")
        telemetry = LLMCallTelemetry(
            span,
            provider="google",
            system="google-genai",
            requested_model=self.model_name,
            messages=messages,
            tools=tools,
            tool_choice=tool_choice,
            streaming=True,
        )

        content_yielded = False

        async def stream_events() -> AsyncGenerator[LLMStreamEvent]:
            nonlocal content_yielded
            # Keep messages as typed objects for processing
            typed_messages = list(messages)

            # Debug logging if enabled
            if self.should_debug_messages:
                logger.info(
                    f"=== LLM Streaming Request to {self.model_name} ===\n"
                    f"{_format_messages_for_debug(typed_messages, tools, tool_choice)}"
                )

            # Process tool attachments with typed messages
            processed_typed_messages = self._process_tool_messages(typed_messages)

            # Convert messages to format expected by API
            # _convert_messages_to_genai_format expects typed LLMMessage objects
            contents = self._convert_messages_to_genai_format(processed_typed_messages)

            # Debug: Log post-processed messages if enabled
            if self.should_debug_messages:
                logger.info(
                    f"=== After _process_tool_messages ({len(processed_typed_messages)} messages) ===\n"
                    f"{_format_messages_for_debug(processed_typed_messages, None, None)}"
                )

            generation_config = self._build_base_generation_config()

            # Prepare all tools (function tools + grounding tools)
            # Pass tool_choice to respect "none" mode which returns empty list
            all_tools = self._prepare_all_tools(tools, tool_choice)

            # Add tools to config if any are available
            if all_tools:
                generation_config.tools = all_tools
                # Disable automatic function calling so we can manually handle
                # function calls and thought signatures
                generation_config.automatic_function_calling = (
                    types.AutomaticFunctionCallingConfig(disable=True)
                )

            # Configure tool behavior based on tool_choice setting
            if tool_choice == "none":
                # Explicitly configure the model to not call functions
                # This ensures the model returns text even if tools were provided earlier in conversation
                generation_config.tool_config = types.ToolConfig(
                    function_calling_config=types.FunctionCallingConfig(
                        mode=types.FunctionCallingConfigMode.NONE
                    )
                )
            elif tool_choice == "required":
                # Force the model to call any available tool
                generation_config.tool_config = types.ToolConfig(
                    function_calling_config=types.FunctionCallingConfig(
                        mode=types.FunctionCallingConfigMode.ANY
                    )
                )
            elif tool_choice and tool_choice not in {"auto", "required"}:
                # Specific tool name: restrict to calling only this tool
                generation_config.tool_config = types.ToolConfig(
                    function_calling_config=types.FunctionCallingConfig(
                        mode=types.FunctionCallingConfigMode.ANY,
                        allowed_function_names=[tool_choice],
                    )
                )

            # Make streaming API call using generate_content_stream
            stream_response = await self.client.aio.models.generate_content_stream(
                model=self.model_name,
                contents=contents,
                config=generation_config,
            )

            # Track tool calls and thought summaries being accumulated
            accumulated_tool_calls = []
            thought_summaries: list[dict[str, str | int]] = []
            part_index = 0
            # Gemini reports usage on streaming chunks, with the last one
            # carrying the final cumulative counts. Keep the newest seen rather
            # than reading a single chunk, since not every chunk includes it.
            latest_usage_metadata: Any | None = None
            resolved_model: str | None = None
            response_id: str | None = None
            finish_reason: object = None

            # Process stream chunks
            with trace.use_span(span, end_on_exit=False):
                async for chunk in stream_response:  # type: ignore[misc]
                    if getattr(chunk, "usage_metadata", None):
                        latest_usage_metadata = chunk.usage_metadata
                        # Recorded as it arrives, not only once the stream ends
                        # cleanly: a stream that dies mid-flight still spent
                        # what the provider has already reported, and the
                        # failure finalizer reads whatever telemetry holds.
                        # Gemini's counts are cumulative, so the latest wins.
                        telemetry.record_usage(
                            self._reasoning_info_from_usage_metadata(
                                latest_usage_metadata
                            )
                        )
                    resolved_model = chunk.model_version or resolved_model
                    response_id = chunk.response_id or response_id
                    finish_reason = _first_finish_reason(chunk) or finish_reason
                    # Recorded as it arrives, like the usage above: a stream
                    # that dies later is finalized without reaching the block
                    # below, and a failure filed under the requested alias
                    # cannot be compared with that model's successes.
                    if resolved_model or response_id:
                        telemetry.record_response_metadata(
                            resolved_model=resolved_model, response_id=response_id
                        )

                    # Walk the parts rather than reading ``chunk.text``: that
                    # joins the text parts of a chunk that also carries a
                    # function call, and the call would be lost with it. Only
                    # the first candidate is the answer, as ``chunk.text`` and
                    # the non-streaming path read it; any others are
                    # alternatives to it.
                    if chunk.candidates:
                        for candidate in chunk.candidates[:1]:
                            if (
                                hasattr(candidate, "content")
                                and candidate.content
                                and hasattr(candidate.content, "parts")
                                and candidate.content.parts
                                is not None  # Fix None check
                            ):
                                for part in candidate.content.parts:
                                    # Extract thought summary if present (readable for debugging/introspection)
                                    is_thought = (
                                        hasattr(part, "thought") and part.thought
                                    )
                                    if is_thought:
                                        # When part.thought is True, the thought text is in part.text
                                        thought_text = getattr(part, "text", "")
                                        thought_summaries.append({
                                            "part_index": part_index,
                                            "summary": thought_text,
                                        })

                                    # Handle text parts - but skip thought parts (they're for debugging only)
                                    if (
                                        not is_thought
                                        and hasattr(part, "text")
                                        and part.text
                                    ):
                                        part_event = LLMStreamEvent(
                                            type="content", content=part.text
                                        )
                                        telemetry.observe_event(part_event)
                                        yield part_event  # noqa: ASYNC119
                                        content_yielded = True

                                    # Accumulate function calls with their thought signatures
                                    if (
                                        hasattr(part, "function_call")
                                        and part.function_call
                                    ):
                                        func_call = part.function_call
                                        if func_call.name:
                                            # Generate a unique ID for the tool call
                                            tool_call_id = (
                                                f"call_{uuid.uuid4().hex[:24]}"
                                            )

                                            # Check if this part also has a thought signature
                                            thought_sig = None
                                            if (
                                                hasattr(part, "thought_signature")
                                                and part.thought_signature
                                            ):
                                                # Wrap in opaque GeminiThoughtSignature - no processing
                                                thought_sig = GeminiThoughtSignature(
                                                    part.thought_signature
                                                )
                                                if self.should_debug_messages:
                                                    logger.info(
                                                        "Captured thought_signature for tool_call %s (len=%d)",
                                                        tool_call_id,
                                                        len(part.thought_signature),
                                                    )
                                            elif self.should_debug_messages:
                                                logger.info(
                                                    "No thought_signature present for tool_call %s",
                                                    tool_call_id,
                                                )

                                            # Store func_call with its signature for later emission
                                            accumulated_tool_calls.append((
                                                tool_call_id,
                                                func_call,
                                                thought_sig,
                                            ))

                                    part_index += 1

            # Emit accumulated tool calls, each with its own thought signature if present
            for tool_call_id, func_call, thought_sig in accumulated_tool_calls:
                # Build provider_metadata for this specific tool call if it has a signature
                provider_metadata = None
                if thought_sig:
                    # Create GeminiProviderMetadata object with thought signature
                    provider_metadata = GeminiProviderMetadata(
                        thought_signature=thought_sig
                    )

                # Preserve the original args structure from the SDK to avoid any re-encoding
                args_value = func_call.args if func_call.args is not None else {}
                func_call_id = func_call.id if isinstance(func_call.id, str) else None
                call_id = func_call_id or tool_call_id

                tool_call = ToolCallItem(
                    id=call_id,
                    type="function",
                    function=ToolCallFunction(
                        name=func_call.name,
                        arguments=args_value,
                    ),
                    provider_metadata=provider_metadata,
                )
                tool_call_event = LLMStreamEvent(
                    type="tool_call", tool_call=tool_call, tool_call_id=tool_call_id
                )
                telemetry.observe_event(tool_call_event)
                yield tool_call_event

            # Signal completion
            done_metadata: StreamEventMetadata = {}

            telemetry.record_response_metadata(
                resolved_model=resolved_model,
                response_id=response_id,
                finish_reason=finish_reason,
            )
            if resolved_model:
                done_metadata["resolved_model"] = resolved_model

            stream_reasoning_info: MessageReasoningInfo | None = None
            if latest_usage_metadata is not None:
                stream_reasoning_info = self._reasoning_info_from_usage_metadata(
                    latest_usage_metadata
                )

            # Add thought summaries to reasoning_info for debugging/introspection
            if thought_summaries:
                if stream_reasoning_info is None:
                    stream_reasoning_info = MessageReasoningInfo()
                stream_reasoning_info["thought_summaries"] = thought_summaries

            done_metadata["reasoning_info"] = telemetry.finalize_usage(
                stream_reasoning_info
            )

            telemetry.finish_success({"streaming": True, "metadata": done_metadata})

            yield LLMStreamEvent(type="done", metadata=done_metadata)

        events = stream_events()
        try:
            async for stream_event in events:
                yield stream_event
        except Exception as e:
            telemetry.finish_error(e)

            typed_error = self._map_error_to_typed_exception(e)
            logger.exception(
                f"Google GenAI streaming error ({type(typed_error).__name__}): {e}"
            )

            # If no content has been yielded, raise typed exception so
            # RetryingLLMClient can catch it and retry/fallback
            if not content_yielded:
                raise typed_error from e

            # Content already yielded — can't retry, yield error event instead
            yield LLMStreamEvent(
                type="error",
                error=str(e),
                metadata={
                    "error_id": str(e.__class__.__name__),
                    "error_type": type(typed_error).__name__,
                    "provider": "google",
                    "model": self.model_name,
                },
            )
        finally:
            try:
                await events.aclose()
            finally:
                # A no-op unless the stream ended without reaching a terminal
                # path -- a client that disconnected mid-turn raises through
                # the generator, and the call would otherwise be counted
                # nowhere despite having run.
                telemetry.finish_abandoned()
                span.end()
