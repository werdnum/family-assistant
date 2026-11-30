import contextlib
import json
import logging
import uuid
from datetime import UTC, datetime
from typing import Annotated, Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationError

from family_assistant.llm.messages import UserMessage
from family_assistant.processing import ProcessingService
from family_assistant.security.taint import (
    InMemoryTurnTaintTracker,
    TaintMetadata,
    TurnTaintState,
)
from family_assistant.storage.database import Database
from family_assistant.tools.infrastructure import (
    ToolNotFoundError,
    ToolPolicyDeniedError,
    ToolsProvider,
)
from family_assistant.tools.types import ToolExecutionContext, ToolResult
from family_assistant.web.dependencies import (
    get_current_user,
    get_db,
    get_tools_provider_dependency,
)
from family_assistant.web.live_tools import execute_live_tool

logger = logging.getLogger(__name__)
tools_api_router = APIRouter()


# --- Pydantic model for Tool Execution API ---
class ToolExecutionRequest(BaseModel):
    # ast-grep-ignore: no-dict-any - Tool arguments vary per tool and cannot be statically typed
    arguments: dict[str, Any]
    taint_metadata: TaintMetadata | None = None
    profile_id: str | None = None
    voice_conversation_id: str | None = None
    # The voice call this tool call belongs to, as issued with its token. Only
    # read together with voice_conversation_id.
    voice_session_id: str | None = Field(default=None, max_length=36)


def _serialize_tool_result(result: object) -> object:
    if isinstance(result, ToolResult):
        final_result: dict[str, object] = {}
        if result.text is not None:
            final_result["text"] = result.text
        if result.data is not None:
            final_result["data"] = result.data
        if result.attachments:
            final_result["attachments"] = [
                {
                    "mime_type": attachment.mime_type,
                    "description": attachment.description,
                    "has_content": attachment.content is not None,
                    "content_length": len(attachment.content)
                    if attachment.content
                    else 0,
                }
                for attachment in result.attachments
            ]
        return final_result

    if isinstance(result, str):
        with contextlib.suppress(json.JSONDecodeError):
            return json.loads(result)
    return result


async def _dispatch_tool(
    processing_service: ProcessingService | None,
    tools_provider: ToolsProvider,
    tool_name: str,
    # ast-grep-ignore: no-dict-any - Tool arguments vary per tool and cannot be statically typed
    arguments: dict[str, Any],
    context: ToolExecutionContext,
) -> object:
    if processing_service is None:
        if context.interface_type == "voice":
            raise RuntimeError("A voice tool call needs a processing service.")
        return await tools_provider.execute_tool(
            name=tool_name, arguments=arguments, context=context
        )
    if context.interface_type == "voice":
        return await execute_live_tool(
            processing_service, tool_name, arguments, context
        )
    # The live view resolves `call_tool`, while the context keeps the plain
    # provider: a script started from here must still see every tool policy
    # allows, not the voice declaration list.
    return await processing_service.live_tools_provider.execute_tool(
        name=tool_name, arguments=arguments, context=context
    )


@tools_api_router.post("/execute/{tool_name}", response_class=JSONResponse)
async def execute_tool_api(
    tool_name: str,
    request: Request,  # Keep request for potential context later
    payload: ToolExecutionRequest,
    current_user: Annotated[dict, Depends(get_current_user)],
    tools_provider: Annotated[ToolsProvider, Depends(get_tools_provider_dependency)],
    db_context: Annotated[
        Database, Depends(get_db)
    ],  # Inject DB context if tools need it
) -> JSONResponse:
    """Executes a specified tool with the given arguments."""
    logger.info("Received execution request for tool: %s", tool_name)

    # --- Retrieve necessary config and services from app state ---
    app_config = getattr(request.app.state, "config", None)
    if not app_config:
        raise HTTPException(
            status_code=500,
            detail="Main application configuration not found in app state.",
        )
    # Get infrastructure dependencies from app state
    processing_service = getattr(request.app.state, "processing_service", None)
    clock = getattr(request.app.state, "clock", None)
    event_sources = getattr(request.app.state, "event_sources", None)
    attachment_registry = getattr(request.app.state, "attachment_registry", None)

    processing_services = getattr(request.app.state, "processing_services", {})
    if payload.profile_id is not None:
        selected_service = processing_services.get(payload.profile_id)
        if selected_service is None:
            raise HTTPException(
                status_code=404,
                detail=f"Processing profile '{payload.profile_id}' not found.",
            )
        if getattr(selected_service, "kind", None) == "remote":
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Processing profile '{payload.profile_id}' is remote and "
                    "cannot execute direct tools."
                ),
            )
        processing_service = selected_service

    timezone = (
        processing_service.service_config.timezone
        if processing_service
        else ZoneInfo(app_config.default_profile_settings.processing_config.timezone)
    )
    selected_tools_provider = (
        processing_service.tools_provider if processing_service else tools_provider
    )

    # --- Create Execution Context ---
    # We need some context, minimum placeholders for now
    # Generate a unique ID for this specific API call context
    # This isn't a persistent conversation like Telegram

    taint_tracker = InMemoryTurnTaintTracker(
        TurnTaintState.from_metadata(payload.taint_metadata or {})
    )

    conversation_id = str(uuid.uuid4())
    interface_type = "api"
    if payload.voice_conversation_id is not None:
        voice_conversation_id = payload.voice_conversation_id
        try:
            if not voice_conversation_id.startswith("web_conv_"):
                raise ValueError
            uuid.UUID(voice_conversation_id.removeprefix("web_conv_"))
        except ValueError, TypeError:
            raise HTTPException(
                status_code=400, detail="Invalid voice conversation ID."
            ) from None
        owner_ids = await db_context.message_history.get_conversation_owner_ids(
            voice_conversation_id
        )
        existing_interface = (
            await db_context.message_history.get_interface_type_for_conversation(
                voice_conversation_id
            )
        )
        if (
            (owner_ids and owner_ids != {current_user["user_identifier"]})
            or (existing_interface is not None and existing_interface != "web")
            or (existing_interface is not None and not owner_ids)
        ):
            raise HTTPException(status_code=404, detail="Voice conversation not found.")
        if not owner_ids:
            await db_context.message_history.add_message(
                UserMessage(
                    content="",
                    authorship_taint_metadata=TurnTaintState.empty().to_metadata(),
                ),
                interface_type="web",
                conversation_id=voice_conversation_id,
                timestamp=datetime.now(UTC),
                user_id=current_user["user_identifier"],
                is_internal=True,
            )
        conversation_id = voice_conversation_id
        interface_type = "voice"
        if payload.voice_session_id is not None:
            await db_context.voice_sessions.link_conversation(
                session_id=payload.voice_session_id,
                user_id=current_user["user_identifier"],
                conversation_id=voice_conversation_id,
            )
            logger.info(
                "voice_session tool_call voice_session_id=%s conversation_id=%s tool=%s",
                payload.voice_session_id,
                voice_conversation_id,
                tool_name,
            )

    async def error_response(*, status_code: int, detail: str) -> JSONResponse:
        return JSONResponse(
            content={
                "detail": detail,
                "taint_metadata": taint_tracker.snapshot().to_metadata(),
            },
            status_code=status_code,
        )

    execution_context = ToolExecutionContext(
        interface_type=interface_type,
        conversation_id=conversation_id,
        user_name=current_user.get("user_label") or current_user["user_identifier"],
        user_id=current_user["user_identifier"],
        turn_id=str(uuid.uuid4()),
        db_context=db_context,
        # Infrastructure fields (required - no defaults)
        processing_service=processing_service,
        # A direct tool call is not a turn, so there is no run binding for a
        # tool that calls a model to inherit: the profile's default tier.
        llm_client=processing_service.llm_client if processing_service else None,
        clock=clock,
        plugins=processing_service.plugins if processing_service else None,
        event_sources=event_sources,
        attachment_registry=attachment_registry,
        # Optional fields (with defaults)
        chat_interface=None,
        chat_interfaces=getattr(request.app.state, "chat_interfaces", None),
        timezone=timezone,  # Pass fetched timezone
        request_confirmation_callback=None,  # No confirmation from API for now
        tools_provider=selected_tools_provider,
        calendar_config=(
            processing_service.service_config.calendar_config
            if processing_service
            else None
        ),
        processing_profile_id=(
            processing_service.service_config.id if processing_service else None
        ),
        visibility_grants=(
            set(processing_service.service_config.visibility_grants)
            if processing_service
            and processing_service.service_config.visibility_grants
            else None
        ),
        default_note_visibility_labels=(
            processing_service.service_config.default_note_visibility_labels
            if processing_service
            else None
        ),
        required_note_visibility_labels=(
            processing_service.service_config.required_note_visibility_labels
            if processing_service
            else None
        ),
        required_note_read_labels=(
            processing_service.service_config.required_note_read_labels
            if processing_service
            else None
        ),
        memory_read=(
            processing_service.service_config.memory_read
            if processing_service
            else False
        ),
        allowed_note_visibility_labels=(
            processing_service.service_config.allowed_note_visibility_labels
            if processing_service
            else None
        ),
        allow_wake_llm=(
            processing_service.service_config.allow_wake_llm
            if processing_service
            else True
        ),
        credential_resolvers=(
            processing_service.credential_resolvers if processing_service else None
        ),
        api_backend=(processing_service.api_backend if processing_service else None),
        # Native voice threads this snapshot through consecutive calls. Missing
        # or malformed state is treated conservatively as unknown external so a
        # client cannot silently reset a tainted session to trusted.
        taint_tracker=taint_tracker,
    )

    try:
        result = await _dispatch_tool(
            processing_service,
            selected_tools_provider,
            tool_name,
            payload.arguments,
            execution_context,
        )
        logger.info(f"Tool '{tool_name}' executed successfully.")
        final_result = _serialize_tool_result(result)

        return JSONResponse(
            content={
                "success": True,
                "result": final_result,
                "taint_metadata": taint_tracker.snapshot().to_metadata(),
            },
            status_code=200,
        )
    except ToolPolicyDeniedError as e:
        logger.warning("Tool '%s' denied by policy: %s", tool_name, e.reason)
        return await error_response(
            status_code=403,
            detail=f"Tool '{tool_name}' denied by policy: {e.reason}",
        )
    except ToolNotFoundError:
        logger.warning(f"Tool '{tool_name}' not found for execution request.")
        return await error_response(
            status_code=404,
            detail=f"Tool '{tool_name}' not found.",
        )
    except (
        ValidationError
    ) as ve:  # Catch Pydantic validation errors if execute_tool raises them
        logger.warning(f"Argument validation error for tool '{tool_name}': {ve}")
        return await error_response(
            status_code=400, detail=f"Invalid arguments for tool '{tool_name}': {ve}"
        )
    except (
        TypeError
    ) as te:  # Catch potential argument mismatches within the tool function
        logger.exception(f"Type error during execution of tool '{tool_name}': {te}")
        return await error_response(
            status_code=400,
            detail=f"Argument mismatch or type error in tool '{tool_name}': {te}",
        )
    except Exception as e:
        logger.exception(f"Error executing tool '{tool_name}': {e}")
        return await error_response(
            status_code=500,
            detail=f"An error occurred while executing tool '{tool_name}'.",
        )


@tools_api_router.get("/definitions")
async def get_tool_definitions(
    request: Request,
    tools_provider: Annotated[ToolsProvider, Depends(get_tools_provider_dependency)],
) -> JSONResponse:
    """Development endpoint to list all available tools with their schemas."""
    try:
        # Use the tools provider to get the latest definitions, including MCP tools
        tool_definitions = await tools_provider.get_tool_definitions()
    except Exception:
        # Log error but fallback. Catching Exception is necessary because tool discovery
        # involves external MCP servers and should not crash the endpoint.
        logger.exception("Error fetching tool definitions from provider")
        # Fallback to app state if provider fails
        tool_definitions = (
            request.app.state.tool_definitions
            if hasattr(request.app.state, "tool_definitions")
            else []
        )

    return JSONResponse(
        content={"tools": tool_definitions, "count": len(tool_definitions)}
    )
