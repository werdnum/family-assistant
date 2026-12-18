"""
Gemini Live API router for voice mode integration.

This router provides endpoints for:
- Generating ephemeral tokens for client-side Gemini Live API access
- Returning filtered tool definitions and system context
- Providing configurable voice parameters (voice, VAD, transcription, etc.)
"""

import datetime
import json
import logging
import os
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Annotated, Any, Literal, cast

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from family_assistant.processing import ProcessingService
from family_assistant.processing.household_context import (
    render_live_date_preamble,
    render_live_session_context,
)
from family_assistant.storage.database import Database
from family_assistant.tools.infrastructure import get_tool_definitions_for_advertisement
from family_assistant.tools.types import normalize_json_schema_type
from family_assistant.web.dependencies import (
    get_current_user,
    get_db,
    get_processing_service,
)
from family_assistant.web.live_tools import resolve_live_tools
from family_assistant.web.models import GeminiLiveConfig
from family_assistant.web.user_names import user_display_name

logger = logging.getLogger(__name__)

gemini_live_router = APIRouter(prefix="/gemini", tags=["Gemini Live API"])


def get_gemini_live_config(request: Request) -> GeminiLiveConfig:
    """Get the Gemini Live configuration from app state."""
    return GeminiLiveConfig.from_app_state(request.app.state)


# The model has no clock, so it cannot judge when its silence has gone on long
# enough to need another word to the user. The client times that instead and
# hands the verdict back under this key on a tool result, which is the one
# channel that always reaches the model mid-lookup.
VOICE_SILENCE_REMINDER_KEY = "voice_mode_reminder"
VOICE_SILENCE_REMINDER_AFTER_SECONDS = 20


# Type aliases for dynamic JSON schema structures.
# These must be dict[str, Any] because tool schemas are arbitrary JSON structures
# defined externally (OpenAI function calling format) with variable nested properties.
# ast-grep-ignore-block: no-dict-any - Tool schemas from external APIs (OpenAI, Gemini) have arbitrary nested JSON structure that cannot be statically typed; defining typed dicts for every possible schema variant would be impractical
ToolSchema = dict[str, Any]
GeminiToolDeclaration = dict[str, Any]
PropertySchema = dict[str, Any]
# ast-grep-ignore-end


LiveAPIVersion = Literal["v1alpha", "v1beta"]
LiveInteractionsModel = Literal["gemini-live-1", "gemini-live-duplex-1"]
LiveVADProfile = Literal["default", "car"]
LIVE_INTERACTIONS_MODELS: frozenset[str] = frozenset({
    "gemini-live-1",
    "gemini-live-duplex-1",
})
DUPLEX_LIVE_MODEL = "gemini-live-duplex-1"


class EphemeralTokenResponse(BaseModel):
    """Response model for ephemeral token endpoint."""

    token: str
    expires_at: str
    tools: list[GeminiToolDeclaration]
    system_instruction: str
    model: str
    config: GeminiLiveConfig
    api_version: LiveAPIVersion = Field(
        default="v1alpha",
        description=(
            "Gemini Live API version the ephemeral token was minted against. "
            "Matches the client's requested api_version (defaulting to v1alpha "
            "for older installed iOS builds that omit the field)."
        ),
    )
    voice_reminder_key: str = Field(
        default=VOICE_SILENCE_REMINDER_KEY,
        description=(
            "The key the client adds to a tool result to tell the model its "
            "silence has run long. The system instruction names the same key, "
            "so both sides are served from here rather than agreeing by "
            "coincidence."
        ),
    )
    voice_reminder_after_seconds: int = Field(
        default=VOICE_SILENCE_REMINDER_AFTER_SECONDS,
        description=(
            "How long the assistant may stay silent, in seconds, before the "
            "client attaches that reminder to the next tool result."
        ),
    )
    voice_session_id: str = Field(
        description=(
            "Identifies this call. The server recorded the setup it handed out "
            "under this id; the client attaches it to its voice telemetry, tool "
            "calls and saved transcript so they can all be found together."
        )
    )
    profile_id: str = Field(
        description=(
            "The profile the session actually runs under, after resolving the "
            "request's profile_id (which is absent, or names an unknown profile, "
            "when the default is used). The client sends this back when it "
            "persists the transcript, so the saved conversation is tagged with "
            "the profile whose tools and prompt produced it."
        )
    )


class EphemeralTokenRequest(BaseModel):
    """Request model for ephemeral token endpoint."""

    profile_id: str | None = None
    api_version: LiveAPIVersion = "v1alpha"
    supports_non_blocking_tools: bool = False


class LiveInteractionRequest(BaseModel):
    """Request model for creating a Gemini Live Interactions API session."""

    profile_id: str | None = None
    model: LiveInteractionsModel | None = None
    vad_profile: LiveVADProfile = "default"


class LiveInteractionResponse(BaseModel):
    """Response model for POST /api/gemini/live-interaction."""

    interaction_id: str
    auth_token: str
    expires_at: str
    model: str
    api_version: Literal["v1beta"] = "v1beta"
    transport: Literal["webrtc", "websocket"]
    is_duplex: bool
    config: GeminiLiveConfig
    voice_reminder_key: str = Field(
        default=VOICE_SILENCE_REMINDER_KEY,
        description=(
            "The key the client adds to a tool result to tell the model its "
            "silence has run long."
        ),
    )
    voice_reminder_after_seconds: int = Field(
        default=VOICE_SILENCE_REMINDER_AFTER_SECONDS,
        description=(
            "How long the assistant may stay silent, in seconds, before the "
            "client attaches that reminder to the next tool result."
        ),
    )
    voice_session_id: str = Field(
        description=(
            "Identifies this call. The server recorded the setup it handed out "
            "under this id; the client attaches it to its voice telemetry, tool "
            "calls and saved transcript so they can all be found together."
        )
    )
    profile_id: str = Field(
        description=(
            "The profile the session actually runs under, after resolving the "
            "request's profile_id."
        )
    )


def _convert_json_schema_type_to_gemini(
    schema_type: str | list[str],
) -> tuple[str, bool]:
    """Convert a JSON Schema type to a Gemini API type plus a nullability flag.

    JSON Schema ``type`` may be a list such as ``["string", "null"]`` to express a
    nullable field, so collapse it to a single Gemini type and report whether the
    field is nullable.
    """
    type_map = {
        "object": "OBJECT",
        "string": "STRING",
        "number": "NUMBER",
        "integer": "INTEGER",
        "boolean": "BOOLEAN",
        "array": "ARRAY",
    }
    resolved, nullable = normalize_json_schema_type(schema_type, default="string")
    return type_map.get(resolved.lower(), resolved.upper()), nullable


def _convert_properties_to_gemini(properties: PropertySchema) -> PropertySchema:
    """Recursively convert JSON Schema properties to Gemini format."""
    result: PropertySchema = {}
    for name, prop_schema in properties.items():
        gemini_type, nullable = _convert_json_schema_type_to_gemini(
            prop_schema.get("type", "string")
        )
        converted: PropertySchema = {"type": gemini_type}
        if nullable:
            converted["nullable"] = True
        if "description" in prop_schema:
            converted["description"] = prop_schema["description"]
        if "properties" in prop_schema:
            converted["properties"] = _convert_properties_to_gemini(
                prop_schema["properties"]
            )
        if "items" in prop_schema:
            items = prop_schema["items"]
            item_type, item_nullable = _convert_json_schema_type_to_gemini(
                items.get("type", "string")
            )
            item_converted: PropertySchema = {"type": item_type}
            if item_nullable:
                item_converted["nullable"] = True
            converted["items"] = item_converted
        if "enum" in prop_schema:
            converted["enum"] = prop_schema["enum"]
        result[name] = converted
    return result


def _convert_tool_to_gemini_format(
    tool: ToolSchema, *, non_blocking: bool = False
) -> GeminiToolDeclaration:
    """Convert a single tool from OpenAI function format to Gemini FunctionDeclaration format."""
    func = tool.get("function", tool)
    gemini_func: GeminiToolDeclaration = {
        "name": func["name"],
        "description": func.get("description", ""),
    }
    if non_blocking:
        gemini_func["behavior"] = "NON_BLOCKING"

    if "parameters" in func:
        params = func["parameters"]
        params_type, _ = _convert_json_schema_type_to_gemini(
            params.get("type", "object")
        )
        gemini_params: PropertySchema = {
            "type": params_type,
        }
        if "properties" in params:
            gemini_params["properties"] = _convert_properties_to_gemini(
                params["properties"]
            )
        if "required" in params:
            gemini_params["required"] = params["required"]
        gemini_func["parameters"] = gemini_params

    return gemini_func


def convert_tools_to_gemini_format(
    openai_tools: Sequence[ToolSchema],
    tools_to_exclude: set[str],
    *,
    non_blocking: bool = False,
) -> list[GeminiToolDeclaration]:
    """
    Convert OpenAI function format tools to Gemini FunctionDeclaration format.

    Also filters out tools that require confirmation (not suitable for voice mode).

    Args:
        openai_tools: List of tools in OpenAI function calling format
        tools_to_exclude: Set of tool names to exclude (e.g., tools requiring confirmation)
        non_blocking: Mark every declaration ``behavior: "NON_BLOCKING"`` (required for
            Gemini 4 Live background thinking levels)

    Returns:
        List containing a single dict with functionDeclarations key
    """
    gemini_functions = []
    for tool in openai_tools:
        func = tool.get("function", tool)
        tool_name = func.get("name", "")

        # Skip tools that require confirmation
        if tool_name in tools_to_exclude:
            logger.debug(
                f"Excluding tool '{tool_name}' from voice mode (requires confirmation)"
            )
            continue

        gemini_functions.append(
            _convert_tool_to_gemini_format(tool, non_blocking=non_blocking)
        )

    if not gemini_functions:
        return []

    return [{"functionDeclarations": gemini_functions}]


def _normalize_interactions_schema(schema: PropertySchema) -> PropertySchema:
    """Normalize a JSON Schema object for the Live Interactions API."""
    resolved_type, _ = normalize_json_schema_type(
        schema.get("type", "object"), default="object"
    )
    normalized: PropertySchema = {"type": resolved_type.lower()}
    if "description" in schema:
        normalized["description"] = schema["description"]
    if "properties" in schema and isinstance(schema["properties"], dict):
        normalized["properties"] = {
            prop_name: _normalize_interactions_schema(prop_schema)
            for prop_name, prop_schema in schema["properties"].items()
            if isinstance(prop_schema, dict)
        }
    if "items" in schema and isinstance(schema["items"], dict):
        normalized["items"] = _normalize_interactions_schema(schema["items"])
    if "required" in schema:
        normalized["required"] = schema["required"]
    if "enum" in schema:
        normalized["enum"] = schema["enum"]
    return normalized


def convert_tools_to_interactions_format(
    openai_tools: Sequence[ToolSchema],
    tools_to_exclude: set[str],
) -> list[GeminiToolDeclaration]:
    """Convert OpenAI function definitions to Live Interactions API tool format."""
    interactions_tools: list[GeminiToolDeclaration] = []
    for tool in openai_tools:
        func = tool.get("function", tool)
        tool_name = func.get("name", "")
        if not tool_name or tool_name in tools_to_exclude:
            continue
        declaration: GeminiToolDeclaration = {
            "type": "function",
            "name": tool_name,
            "description": func.get("description", ""),
        }
        if "parameters" in func and isinstance(func["parameters"], dict):
            declaration["parameters"] = _normalize_interactions_schema(
                func["parameters"]
            )
        interactions_tools.append(declaration)
    return interactions_tools


def _map_interactions_vad_sensitivity(raw: str) -> Literal["low", "high"] | None:
    normalized = raw.strip().upper()
    if normalized in {"LOW", "START_SENSITIVITY_LOW", "END_SENSITIVITY_LOW"}:
        return "low"
    if normalized in {"HIGH", "START_SENSITIVITY_HIGH", "END_SENSITIVITY_HIGH"}:
        return "high"
    return None


def _build_live_interaction_generation_config(
    gemini_live_config: GeminiLiveConfig,
    *,
    model: str,
    vad_profile: LiveVADProfile,
) -> PropertySchema:
    """Build ``generation_config`` for ``POST /v1beta/interactions``."""
    speech_entry: PropertySchema = {"voice": gemini_live_config.voice.name}
    if gemini_live_config.voice.language_code:
        speech_entry["language"] = gemini_live_config.voice.language_code

    generation_config: PropertySchema = {
        "speech_config": [speech_entry],
    }

    if gemini_live_config.thinking.thinking_level is not None:
        generation_config["thinking_level"] = (
            gemini_live_config.thinking.thinking_level.lower()
        )

    # Custom VAD knobs are supported on gemini-live-1 only; gemini-live-duplex-1
    # rejects them because full-duplex turn-taking is always automatic.
    if model != DUPLEX_LIVE_MODEL:
        vad = (
            gemini_live_config.car_audio_vad
            if vad_profile == "car"
            else gemini_live_config.vad
        )
        audio_config: PropertySchema = {}
        start_sens = _map_interactions_vad_sensitivity(vad.start_of_speech_sensitivity)
        if start_sens is not None:
            audio_config["start_of_speech_sensitivity"] = start_sens
        end_sens = _map_interactions_vad_sensitivity(vad.end_of_speech_sensitivity)
        if end_sens is not None:
            audio_config["end_of_speech_sensitivity"] = end_sens
        if vad.prefix_padding_ms is not None:
            audio_config["prefix_padding_ms"] = vad.prefix_padding_ms
        if vad.silence_duration_ms is not None:
            audio_config["silence_duration_ms"] = vad.silence_duration_ms
        if audio_config:
            generation_config["audio_config"] = audio_config

    return generation_config


async def _create_live_interaction_response(
    *,
    api_key: str,
    interaction_tools: list[GeminiToolDeclaration],
    system_instruction: str,
    gemini_live_config: GeminiLiveConfig,
    model: str,
    vad_profile: LiveVADProfile,
    profile_id: str,
    voice_session_id: str,
) -> LiveInteractionResponse:
    from family_assistant.llm.genai_sdk import (  # noqa: PLC0415 - Import here to handle missing dependency gracefully
        gemini_http_options,
        new_genai_client,
    )

    client = new_genai_client(
        api_key=api_key, http_options=gemini_http_options(api_version="v1beta")
    )
    generation_config = _build_live_interaction_generation_config(
        gemini_live_config,
        model=model,
        vad_profile=vad_profile,
    )
    now = datetime.datetime.now(tz=datetime.UTC)
    expire_time = now + datetime.timedelta(minutes=30)

    create_kwargs: PropertySchema = {
        "model": model,
        "store": False,
        "system_instruction": system_instruction,
        "generation_config": generation_config,
        "api_version": "v1beta",
    }
    if interaction_tools:
        create_kwargs["tools"] = interaction_tools

    interaction = await client.aio.interactions.create(**create_kwargs)
    interaction_id = getattr(interaction, "id", None)
    if not isinstance(interaction_id, str) or not interaction_id:
        msg = "Gemini Live Interactions API did not return an interaction id"
        raise RuntimeError(msg)

    token_response = await client.aio.interactions.auth_tokens.create(
        interaction_id,
        expire_time=expire_time,
        api_version="v1beta",
    )
    auth_token = getattr(token_response, "auth_token", None)
    if not isinstance(auth_token, str) or not auth_token:
        msg = "Gemini Live Interactions API did not return an auth token"
        raise RuntimeError(msg)

    raw_expires = getattr(token_response, "expires_at", None)
    if isinstance(raw_expires, datetime.datetime):
        expires_at = raw_expires.isoformat()
    elif isinstance(raw_expires, str) and raw_expires:
        expires_at = raw_expires
    else:
        expires_at = expire_time.isoformat()
    effective_config = gemini_live_config.model_copy(
        update={"model": model, "api_mode": "interactions"}
    )
    logger.info(
        "Successfully created Gemini Live Interaction (model=%s, transport=%s)",
        model,
        gemini_live_config.transport,
    )
    return LiveInteractionResponse(
        interaction_id=interaction_id,
        auth_token=auth_token,
        expires_at=expires_at,
        model=model,
        api_version="v1beta",
        transport=gemini_live_config.transport,
        is_duplex=model == DUPLEX_LIVE_MODEL,
        config=effective_config,
        profile_id=profile_id,
        voice_session_id=voice_session_id,
    )


def _resolve_target_service(
    request: Request,
    processing_service: ProcessingService,
    profile_id: str | None,
) -> ProcessingService:
    """Resolve the ProcessingService for a voice session request."""
    if not profile_id:
        return processing_service
    processing_services_registry = getattr(request.app.state, "processing_services", {})
    candidate = processing_services_registry.get(profile_id)
    if candidate is not None and candidate.kind == "remote":
        raise HTTPException(
            status_code=400,
            detail=f"Profile '{profile_id}' is a remote delegation-only profile and cannot be used for live audio.",
        )
    if candidate is not None:
        logger.info(f"Using ProcessingService for profile_id: '{profile_id}'")
        return candidate
    logger.warning(f"Profile ID '{profile_id}' not found, using default service")
    return processing_service


@dataclass(frozen=True, slots=True)
class VoicePrompt:
    """A system instruction and the session time line stated in it."""

    text: str
    session_time_line: str | None


async def _get_formatted_system_prompt(
    processing_service: ProcessingService,
    *,
    acting_user_id: str | None,
    user_name: str,
    tools_addition: str | None = None,
) -> VoicePrompt:
    """Get the formatted system prompt with context injected."""
    try:
        return await _format_system_prompt(
            processing_service,
            acting_user_id=acting_user_id,
            user_name=user_name,
            tools_addition=tools_addition,
        )

    except Exception as e:
        logger.exception(f"Error getting system prompt: {e}")
        return VoicePrompt(
            text="You are a helpful voice assistant. Keep responses concise and conversational.",
            session_time_line=None,
        )


async def _format_system_prompt(
    processing_service: ProcessingService,
    *,
    acting_user_id: str | None,
    user_name: str,
    tools_addition: str | None = None,
) -> VoicePrompt:
    service_config = processing_service.service_config

    aggregated_context = ""
    if service_config.include_aggregated_context:
        aggregated_context = (
            await processing_service.context_preparer.aggregate_context(acting_user_id)
        )

    # A profile with no prompt of its own for voice falls back to its chat one.
    system_prompt_template = service_config.prompts.get(
        "voice_system_prompt"
    ) or service_config.prompts.get("system_prompt", "You are a helpful assistant.")
    format_args = {
        "user_name": user_name,
        "server_url": processing_service.server_url,
        "profile_id": service_config.id,
    }

    formatted = system_prompt_template
    for key, value in format_args.items():
        formatted = formatted.replace(f"{{{key}}}", str(value))

    delegation_addition = await processing_service.delegation_catalog_addition(
        only=processing_service.app_config.gemini_live_config.tools.delegation_targets
    )
    if delegation_addition:
        formatted = f"{formatted}\n\n{delegation_addition}"
    if tools_addition:
        formatted = f"{formatted}\n\n{tools_addition}"

    voice_instruction = (
        "[Voice Mode Active] You are currently in voice conversation mode. "
        "Keep responses concise and conversational. Speak naturally as if talking to the user.\n"
        "You are a professional assistant. Speak with a calm, composed, and measured "
        "tone at a steady pace. Avoid artificial enthusiasm. Speak with a neutral "
        "General Australian accent without exaggerated Australian features.\n"
        "The user hears nothing while you look things up, and silence sounds like a "
        "dropped call. So when a request needs work, say one short thing before you "
        'start -- "I\'m on it", "let me check the pool" -- and then work quietly. Do '
        "NOT narrate each step: no announcement before every tool call, and no running "
        "commentary between them. Most lookups finish in a few seconds, and back-to-back "
        "narration leaves the user no room to speak while making a quick answer feel "
        "slower than it was.\n"
        "Answering is never held back by any of this: the moment you have what the "
        "user asked for, tell them. What waits is the progress update in between. "
        "You cannot tell how much time has passed, so do not try to judge when one is "
        f"due -- a `{VOICE_SILENCE_REMINDER_KEY}` field appears alongside a tool result "
        "when it is. Give a progress update when that field appears and not otherwise, "
        "keep it to a few words, and never read the field aloud or mention that you "
        "were prompted.\n"
        "If the user asks whether you are still there while you are working, tell them "
        "you are still on it rather than starting the lookup again. Never state a "
        "result, progress or estimate you do not actually have."
        " If you delegate work that continues after your spoken turn, tell the user "
        "the specialist's result will appear directly in this call's Chat conversation, "
        "with a notification when available. You will not be woken to handle that "
        "result. Do not promise to resume speaking in this live call."
    )
    local_now = processing_service.local_now()
    text = render_live_session_context(
        local_now=local_now,
        aggregated_context=aggregated_context,
        instruction=f"{formatted.strip()}\n\n{voice_instruction}",
    )
    return VoicePrompt(
        text=text,
        session_time_line=render_live_date_preamble(local_now),
    )


def _create_token_response(
    *,
    api_key: str,
    gemini_tools: list[GeminiToolDeclaration],
    system_instruction: str,
    gemini_live_config: GeminiLiveConfig,
    profile_id: str,
    voice_session_id: str,
    api_version: LiveAPIVersion = "v1alpha",
) -> EphemeralTokenResponse:
    from family_assistant.llm.genai_sdk import (  # noqa: PLC0415 - Import here to handle missing dependency gracefully
        gemini_http_options,
        new_genai_client,
    )

    client = new_genai_client(
        api_key=api_key, http_options=gemini_http_options(api_version=api_version)
    )

    now = datetime.datetime.now(tz=datetime.UTC)
    token_response = client.auth_tokens.create(
        config={
            "uses": 1,
            "expire_time": now + datetime.timedelta(minutes=30),
            "new_session_expire_time": now + datetime.timedelta(minutes=1),
        }
    )
    expires_at = (now + datetime.timedelta(minutes=30)).isoformat()

    logger.info(
        "Successfully created Gemini Live ephemeral token (api_version=%s)",
        api_version,
    )
    return EphemeralTokenResponse(
        token=token_response.name,
        expires_at=expires_at,
        tools=gemini_tools,
        system_instruction=system_instruction,
        model=gemini_live_config.model,
        config=gemini_live_config.model_copy(update={"api_mode": "bidi"}),
        api_version=api_version,
        profile_id=profile_id,
        voice_session_id=voice_session_id,
    )


def _tool_names(gemini_tools: list[GeminiToolDeclaration]) -> list[str]:
    return [
        declaration["name"]
        for group in gemini_tools
        for declaration in group.get("functionDeclarations", [])
    ]


@gemini_live_router.post("/ephemeral-token")
async def create_ephemeral_token(
    request: Request,
    payload: EphemeralTokenRequest,
    processing_service: Annotated[ProcessingService, Depends(get_processing_service)],
    current_user: Annotated[dict, Depends(get_current_user)],
    db: Annotated[Database, Depends(get_db)],
) -> EphemeralTokenResponse:
    """
    Generate an ephemeral token for Gemini Live API access.

    This endpoint creates a short-lived token that can be safely used
    client-side for direct WebSocket connections to Gemini Live API.

    The token is valid for:
    - 1 minute to initiate a new session
    - 30 minutes for sending data once a session is established

    Returns filtered tools (excluding those requiring confirmation) and
    the formatted system prompt with context.
    """
    # Get API key from environment
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        logger.error("GEMINI_API_KEY environment variable not set")
        raise HTTPException(
            status_code=500,
            detail="Voice mode is not configured. GEMINI_API_KEY is required.",
        )

    # Get the target processing service (handle profile_id)
    target_service = processing_service
    profile_id = payload.profile_id
    if profile_id:
        processing_services_registry = getattr(
            request.app.state, "processing_services", {}
        )
        candidate = processing_services_registry.get(profile_id)
        if candidate is not None and candidate.kind == "remote":
            raise HTTPException(
                status_code=400,
                detail=f"Profile '{profile_id}' is a remote delegation-only profile and cannot be used for live audio.",
            )
        if candidate is not None:
            target_service = candidate
            logger.info(f"Using ProcessingService for profile_id: '{profile_id}'")
        else:
            logger.warning(
                f"Profile ID '{profile_id}' not found, using default service"
            )

    # Get Gemini Live configuration from app state
    gemini_live_config = get_gemini_live_config(request)

    # Background thinking levels require NON_BLOCKING tool declarations and
    # interactionStatus lifecycle handling on the client. Older installed iOS
    # builds omit supports_non_blocking_tools, so keep them in fast default
    # blocking mode rather than handing them NON_BLOCKING declarations they
    # cannot track properly.
    use_non_blocking_thinking = (
        gemini_live_config.thinking.thinking_level is not None
        and payload.supports_non_blocking_tools
    )
    if (
        gemini_live_config.thinking.thinking_level is not None
        and not payload.supports_non_blocking_tools
    ):
        gemini_live_config = gemini_live_config.model_copy(
            update={
                "thinking": gemini_live_config.thinking.model_copy(
                    update={"thinking_level": None}
                )
            }
        )

    # A Live session cannot be handed a new tool declaration once it has
    # started, so on-demand tools are reached through search_tools/call_tool
    # rather than being flattened into the declaration list.
    live_provider, tools_addition = await resolve_live_tools(
        target_service, on_demand=gemini_live_config.tools.on_demand
    )
    tool_definitions = await get_tool_definitions_for_advertisement(
        live_provider,
        can_confirm=False,
    )

    # Convert tools to Gemini format after capability-aware advertisement filtering
    gemini_tools = convert_tools_to_gemini_format(
        cast("Sequence[ToolSchema]", tool_definitions),
        set(),
        non_blocking=use_non_blocking_thinking,
    )
    tool_count = len(gemini_tools[0]["functionDeclarations"]) if gemini_tools else 0
    logger.info(f"Converted {tool_count} tools to Gemini format for voice mode")

    # Get formatted system prompt with context
    prompt = await _get_formatted_system_prompt(
        target_service,
        acting_user_id=current_user["user_identifier"],
        user_name=user_display_name(current_user),
        tools_addition=tools_addition,
    )

    voice_session_id = str(uuid.uuid4())
    # Create ephemeral token via Google GenAI SDK
    try:
        response = _create_token_response(
            api_key=api_key,
            gemini_tools=gemini_tools,
            system_instruction=prompt.text,
            gemini_live_config=gemini_live_config,
            profile_id=target_service.service_config.id,
            voice_session_id=voice_session_id,
            api_version=payload.api_version,
        )
    except Exception as e:
        logger.exception(f"Error creating ephemeral token: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Failed to create voice session: {e!s}",
        ) from e

    # Recorded only once a token exists: a session id the client never
    # received would be a record of a call that cannot have happened.
    await db.voice_sessions.create(
        session_id=voice_session_id,
        user_id=current_user["user_identifier"],
        profile_id=response.profile_id,
        model=response.model,
        live_config=gemini_live_config.model_dump(mode="json"),
        tool_names=_tool_names(gemini_tools),
        session_time_line=prompt.session_time_line,
        timezone=str(target_service.service_config.timezone),
        system_instruction=prompt.text,
        created_at=datetime.datetime.now(tz=datetime.UTC),
    )
    logger.info(
        "voice_session issued voice_session_id=%s profile_id=%s model=%s "
        "session_time_line=%r tools=%d tool_declaration_bytes=%d "
        "system_instruction_bytes=%d",
        voice_session_id,
        response.profile_id,
        response.model,
        prompt.session_time_line,
        len(_tool_names(gemini_tools)),
        len(json.dumps(gemini_tools).encode()),
        len(prompt.text.encode()),
    )
    return response


@gemini_live_router.post("/live-interaction")
async def create_live_interaction(
    request: Request,
    payload: LiveInteractionRequest,
    processing_service: Annotated[ProcessingService, Depends(get_processing_service)],
    current_user: Annotated[dict, Depends(get_current_user)],
    db: Annotated[Database, Depends(get_db)],
) -> LiveInteractionResponse:
    """Create a Gemini Live Interactions session and mint an ephemeral auth token."""
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        logger.error("GEMINI_API_KEY environment variable not set")
        raise HTTPException(
            status_code=500,
            detail="Voice mode is not configured. GEMINI_API_KEY is required.",
        )

    target_service = _resolve_target_service(
        request, processing_service, payload.profile_id
    )
    gemini_live_config = get_gemini_live_config(request)
    if payload.model is not None:
        resolved_model = payload.model
    elif gemini_live_config.model in LIVE_INTERACTIONS_MODELS:
        resolved_model = gemini_live_config.model
    else:
        resolved_model = "gemini-live-1"

    live_provider, tools_addition = await resolve_live_tools(
        target_service, on_demand=gemini_live_config.tools.on_demand
    )
    tool_definitions = await get_tool_definitions_for_advertisement(
        live_provider,
        can_confirm=False,
    )
    interaction_tools = convert_tools_to_interactions_format(
        cast("Sequence[ToolSchema]", tool_definitions),
        set(),
    )
    tool_names = [t["name"] for t in interaction_tools]

    prompt = await _get_formatted_system_prompt(
        target_service,
        acting_user_id=current_user["user_identifier"],
        user_name=user_display_name(current_user),
        tools_addition=tools_addition,
    )

    voice_session_id = str(uuid.uuid4())
    try:
        response = await _create_live_interaction_response(
            api_key=api_key,
            interaction_tools=interaction_tools,
            system_instruction=prompt.text,
            gemini_live_config=gemini_live_config,
            model=resolved_model,
            vad_profile=payload.vad_profile,
            profile_id=target_service.service_config.id,
            voice_session_id=voice_session_id,
        )
    except Exception as e:
        logger.exception(f"Error creating live interaction: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Failed to create live voice interaction: {e!s}",
        ) from e

    await db.voice_sessions.create(
        session_id=voice_session_id,
        user_id=current_user["user_identifier"],
        profile_id=response.profile_id,
        model=response.model,
        live_config=response.config.model_dump(mode="json"),
        tool_names=tool_names,
        session_time_line=prompt.session_time_line,
        timezone=str(target_service.service_config.timezone),
        system_instruction=prompt.text,
        created_at=datetime.datetime.now(tz=datetime.UTC),
    )
    logger.info(
        "voice_session issued (live_interactions) voice_session_id=%s profile_id=%s "
        "model=%s transport=%s session_time_line=%r tools=%d tool_declaration_bytes=%d "
        "system_instruction_bytes=%d",
        voice_session_id,
        response.profile_id,
        response.model,
        response.transport,
        prompt.session_time_line,
        len(tool_names),
        len(json.dumps(interaction_tools).encode()),
        len(prompt.text.encode()),
    )
    return response


class GeminiLiveStatus(BaseModel):
    """Response model for status endpoint."""

    available: bool
    model: str
    api_mode: Literal["bidi", "interactions"]
    transport: Literal["webrtc", "websocket"]
    features: dict[str, bool]
    limits: dict[str, int]
    config: GeminiLiveConfig


@gemini_live_router.get("/status")
async def get_gemini_live_status(request: Request) -> GeminiLiveStatus:
    """Check if Gemini Live API is available and configured."""
    api_key = os.environ.get("GEMINI_API_KEY")
    gemini_live_config = get_gemini_live_config(request)
    resolved_api_mode = gemini_live_config.resolved_api_mode()
    return GeminiLiveStatus(
        available=bool(api_key),
        model=gemini_live_config.model,
        api_mode=resolved_api_mode,
        transport=gemini_live_config.transport,
        features={
            "voice_input": True,
            "voice_output": True,
            "function_calling": True,
            "transcription": gemini_live_config.transcription.input_enabled
            or gemini_live_config.transcription.output_enabled,
            "live_interactions": True,
        },
        limits={
            "session_duration_minutes": gemini_live_config.session.max_duration_minutes,
            "token_validity_minutes": 30,
        },
        config=gemini_live_config.model_copy(update={"api_mode": resolved_api_mode}),
    )
