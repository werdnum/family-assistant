import asyncio
import base64
import binascii
import hashlib
import json
import logging
import mimetypes
import secrets
import uuid
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Annotated, Any, Literal, cast

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from family_assistant.llm import ToolCallFunction, ToolCallItem
from family_assistant.llm.messages import (
    AssistantMessage,
    ContentPartDict,
    MessageAttachmentMetadata,
    MessageReasoningInfo,
    ToolMessage,
    UserMessage,
    text_content,
)
from family_assistant.llm.model_selection import (
    ModelSelectionRequest,
    ModelTierNotPermitted,
    ResolvedModelSelection,
)
from family_assistant.processing import DelegatableService, ProcessingService
from family_assistant.processing.types import MidTurnUserInput
from family_assistant.security.taint import (
    SourceTrustTier,
    TaintMetadata,
    TaintSource,
    TaintSourceType,
    TurnTaintState,
)
from family_assistant.services.browser_live_view import (
    BrowserBackendKind,
    browser_view_frame_url,
)
from family_assistant.services.confirmation_service import (
    ConfirmationAlreadyResolvedError,
    ConfirmationAuthorizationError,
    ConfirmationError,
    ConfirmationExpiredError,
    ConfirmationNotFoundError,
    ConfirmationService,
    create_durable_confirmation,
)
from family_assistant.services.confirmation_waiters import (
    ConfirmationResultWaiterRegistry,
)
from family_assistant.services.deferred_tool_confirmation import (
    DeferredConfirmationCallbackAdapter,
)
from family_assistant.services.turn_resumption import (
    TurnLease,
    TurnLeaseRegistry,
    TurnResumePayload,
    persist_interrupted_marker,
)
from family_assistant.services.user_identity import (
    UserIdentityResolver,
)
from family_assistant.services.user_question_service import (
    UserQuestionAlreadyResolvedError,
    UserQuestionNotFoundError,
    UserQuestionService,
    serialize_user_question,
)
from family_assistant.services.video_thumbnails import ensure_video_thumbnail
from family_assistant.storage.artifact_review_status import ArtifactKind, review_path
from family_assistant.storage.database import Database
from family_assistant.storage.repositories.confirmation_requests import (
    ConfirmationRequestRow,
)
from family_assistant.storage.repositories.conversation_shares import ConversationShare
from family_assistant.storage.repositories.conversation_threads import (
    ConversationThread,
)
from family_assistant.storage.repositories.delegation_runs import (
    DelegationRunDict,
    PendingDelegationSummary,
)
from family_assistant.storage.repositories.turn_feedback import (
    TurnFeedback,
    TurnRating,
)
from family_assistant.storage.repositories.user_questions import UserQuestionRow
from family_assistant.storage.repositories.voice_sessions import (
    InterruptedVoiceTurn,
    VoiceSessionOutcome,
)
from family_assistant.storage.types import (
    MessageHistoryRow,
    ReviewRejectionNoticeDict,
    ReviewRejectionStage,
)
from family_assistant.threads.home import viewer_for
from family_assistant.threads.listing import (
    ThreadSummary,
    is_quiet,
    summarize_threads,
)
from family_assistant.tools.computer_use_names import COMPUTER_USE_FUNCTION_NAMES
from family_assistant.tools.confirmation import render_tool_confirmation
from family_assistant.tools.infrastructure import (
    ToolDescriptorProvider,
    find_provider_by_type,
)
from family_assistant.tools.mcp import MCPToolsProvider
from family_assistant.tools.outcomes import (
    NOT_RUN_YET_NOTE,
    ToolOutcome,
    classify_tool_outcome,
)
from family_assistant.tools.types import ConfirmationOutcome, ToolExecutionContext
from family_assistant.web.chat_telemetry import log_turn_event, observed_stream
from family_assistant.web.confirmation_manager import web_confirmation_manager
from family_assistant.web.conversation_stream_hub import (
    ConversationStreamHub,
    ConversationTurnRunningError,
    OutOfBufferError,
    StreamEvent,
    TurnAlreadyExistsError,
    TurnRecord,
    TurnStatus,
)
from family_assistant.web.dependencies import (
    get_attachment_registry,
    get_current_user,
    get_db,
    get_diagnostics_reader,
    get_processing_service,
    get_user_identity_resolver,
    get_web_chat_interface,
)
from family_assistant.web.models import (
    ChatAttachmentRequest,
    ChatMessageResponse,
    ChatPromptRequest,
    ToolCallResponseItem,
    VoiceSessionOutcomeReport,
    VoiceSessionRequest,
    VoiceSessionResponse,
)
from family_assistant.web.tool_call_serialization import serialize_tool_call
from family_assistant.web.turn_producer import (
    confirmation_result_waiters_for_state,
    confirmation_service_for_state,
    content_part_for_attachment,
    format_sse_event,
    initial_turn_taint,
    launch_turn_producer,
    persist_stopped_reply,
)
from family_assistant.web.turn_resumption import WEB_STREAM_RESUMER
from family_assistant.web.user_names import user_display_name
from family_assistant.web.web_mid_turn_controller import WebMidTurnController

if TYPE_CHECKING:
    from pathlib import Path

    from family_assistant.services.attachment_registry import (
        AttachmentMetadata,
        AttachmentRegistry,
    )
    from family_assistant.web.web_chat_interface import WebChatInterface


logger = logging.getLogger(__name__)
chat_api_router = APIRouter()


def _attachment_type_label(mime_type: str) -> str:
    """Label a stored attachment for message history and client rendering.

    The MIME type decides rather than the label the client sent: a client
    labels what it recognises and falls back to something generic for the rest,
    and a generic label is the one history reconstruction drops. Anything that
    is not recognisable media is a document, the bucket that is kept, so a file
    of a type no client has a case for still comes back on later turns.
    """
    for prefix in ("image/", "audio/", "video/"):
        if mime_type.startswith(prefix):
            return prefix.rstrip("/")
    return "document"


def _get_confirmation_service(request: Request) -> ConfirmationService:
    return confirmation_service_for_state(request.app.state)


def _get_confirmation_result_waiters(
    request: Request,
) -> ConfirmationResultWaiterRegistry:
    return confirmation_result_waiters_for_state(request.app.state)


async def enrich_persisted_attachments(
    messages: list[MessageHistoryRow],
    *,
    db_context: Database,
    attachment_registry: "AttachmentRegistry",
    acting_user_id: str | None,
) -> None:
    """Fill in the mime type and content URL of persisted attachment metadata.

    History rows record attachments in whatever shape their producer had at write
    time: a tool result keeps the mime type but not always a content URL, and a
    reply delivered through a chat interface records a bare
    ``attachment_reference`` carrying only an id. Clients need the mime type to
    decide whether an attachment is an image they should show inline, and a URL to
    fetch it, so resolve every referenced id against the registry here instead of
    making each client guess. Attachments the caller cannot see are left exactly
    as stored.
    """
    referenced_ids: set[str] = set()
    for message in messages:
        for attachment in message.get("attachments") or []:
            attachment_id = attachment.get("attachment_id")
            if attachment_id:
                referenced_ids.add(attachment_id)
    if not referenced_ids:
        return

    resolved = await attachment_registry.get_attachments(
        db_context, sorted(referenced_ids), acting_user_id=acting_user_id
    )
    missing = referenced_ids - resolved.keys()
    if missing:
        # Expected for attachments that have been cleaned up or that belong to
        # another user, and /messages is polled, so this stays at debug level.
        logger.debug(
            "History attachments not resolvable for this caller, left unenriched: %s",
            ", ".join(sorted(missing)),
        )

    for message in messages:
        for attachment in message.get("attachments") or []:
            attachment_id = attachment.get("attachment_id")
            if attachment_id is None:
                continue
            metadata = resolved.get(attachment_id)
            if metadata is None:
                continue
            content_url = (
                attachment.get("content_url")
                or metadata.content_url
                or f"/api/attachments/{attachment_id}"
            )
            attachment["content_url"] = content_url
            if not attachment.get("url"):
                attachment["url"] = content_url
            if not attachment.get("mime_type"):
                attachment["mime_type"] = metadata.mime_type
            if not attachment.get("description"):
                fallback_name = metadata.metadata.get("original_filename")
                attachment["description"] = metadata.description or (
                    fallback_name
                    if isinstance(fallback_name, str) and fallback_name
                    else None
                )
            if attachment.get("size") is None:
                attachment["size"] = metadata.size


async def _process_user_attachments(
    payload: ChatPromptRequest,
    conversation_id: str,
    attachment_registry: "AttachmentRegistry",
    db_context: Database,
    user_id: str,
) -> tuple[list[ContentPartDict], list[MessageAttachmentMetadata] | None]:
    """
    Process user attachments from the request payload.

    Args:
        payload: Chat request with potential attachments
        conversation_id: Conversation ID for attachment association
        attachment_registry: Registry for storing attachments
        db_context: Database context

    Returns:
        Tuple of (trigger_content_parts, trigger_attachments)
    """
    trigger_content_parts: list[ContentPartDict] = [text_content(payload.prompt)]
    trigger_attachments: list[MessageAttachmentMetadata] | None = None

    if payload.attachments:
        trigger_attachments = []
        for attachment in payload.attachments:
            # Every attachment the client sends reaches the model: an image
            # inline, anything else as an attachment reference the assistant
            # can open with its attachment tools. The type the client declared
            # is not consulted, so a client that has no case for a file's type
            # cannot silently drop it from the turn.
            # Validate that content is present and not empty
            content_data = attachment.get("content")
            if not content_data:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Attachment content is required",
                )
            if not content_data.strip():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Attachment content cannot be empty",
                )
            # Handle attachment content - either URL reference or base64 data

            async def process_attachment(
                current_attachment: ChatAttachmentRequest,
                current_content_data: str,
            ) -> None:
                # New flow: Handle URL references to uploaded attachments
                if current_content_data.startswith("/api/attachments/"):
                    # Content is a URL reference to an already uploaded attachment
                    # Extract attachment ID from URL like "/api/attachments/12345"
                    attachment_id = current_content_data.rsplit("/", maxsplit=1)[-1]

                    # First try to atomically claim unlinked attachment for this conversation
                    attachment_record: (
                        AttachmentMetadata | None
                    ) = await attachment_registry.claim_unlinked_attachment(
                        db_context=db_context,
                        attachment_id=attachment_id,
                        conversation_id=conversation_id,
                        acting_user_id=user_id,
                        required_source_id=user_id,
                    )

                    # If not claimed (already linked), get existing attachment record
                    if not attachment_record:
                        attachment_record = await attachment_registry.get_attachment(
                            db_context=db_context,
                            attachment_id=attachment_id,
                            acting_user_id=user_id,
                        )

                    if not attachment_record or not attachment_record.content_url:
                        raise HTTPException(
                            status_code=status.HTTP_404_NOT_FOUND,
                            detail="Attachment not found or missing content URL",
                        )
                    if (
                        attachment_record.source_id != user_id
                        and attachment_record.conversation_id != conversation_id
                    ):
                        raise HTTPException(
                            status_code=status.HTTP_404_NOT_FOUND,
                            detail="Attachment not found",
                        )

                    trigger_content_parts.append(
                        content_part_for_attachment(
                            attachment_record.attachment_id,
                            attachment_record.content_url,
                            attachment_record.mime_type,
                        )
                    )

                    # Store attachment metadata for message history
                    trigger_attachments.append({
                        "type": _attachment_type_label(attachment_record.mime_type),
                        "attachment_id": attachment_record.attachment_id,
                        "url": attachment_record.content_url,
                        "content_url": attachment_record.content_url,
                        "mime_type": attachment_record.mime_type,
                        "description": attachment_record.description,
                        "filename": attachment_record.metadata.get(
                            "original_filename", "unknown"
                        ),
                        "size": attachment_record.size,
                    })

                else:
                    # Legacy flow: Handle base64 data (for backwards compatibility)
                    if current_content_data.startswith("data:"):
                        # Extract MIME type and base64 data
                        header, b64_data = current_content_data.split(",", 1)
                        mime_type = header.split(":")[1].split(";")[0]
                        content_bytes = base64.b64decode(b64_data)
                        base_filename = current_attachment.get(
                            "filename", f"upload_{uuid.uuid4().hex[:8]}"
                        )
                        # Ensure filename has correct extension based on MIME type
                        ext = mimetypes.guess_extension(mime_type) or ""
                        if ext and not base_filename.lower().endswith(ext):
                            filename = f"{base_filename}{ext}"
                        else:
                            filename = base_filename
                    else:
                        # Assume direct base64 content
                        content_bytes = base64.b64decode(current_content_data)
                        # For security, don't trust client-provided filenames for MIME type
                        # Instead, try to detect from content magic bytes or use safe default
                        base_filename = current_attachment.get(
                            "filename", f"upload_{uuid.uuid4().hex[:8]}"
                        )

                        # Basic content-based MIME type detection for common image formats
                        # Check magic bytes at the beginning of the content
                        if content_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
                            mime_type = "image/png"
                        elif content_bytes.startswith(b"\xff\xd8\xff"):
                            mime_type = "image/jpeg"
                        elif content_bytes.startswith(b"GIF8"):
                            mime_type = "image/gif"
                        elif (
                            content_bytes.startswith(b"RIFF")
                            and b"WEBP" in content_bytes[:12]
                        ):
                            mime_type = "image/webp"
                        elif content_bytes.startswith(b"BM"):
                            mime_type = "image/bmp"
                        else:
                            # Unknown format, use safe generic type
                            mime_type = "application/octet-stream"

                        # Ensure filename has correct extension based on MIME type
                        ext = mimetypes.guess_extension(mime_type) or ""
                        if ext and not base_filename.lower().endswith(ext):
                            filename = f"{base_filename}{ext}"
                        else:
                            filename = base_filename

                    # Store attachment via AttachmentRegistry
                    attachment_record = (
                        await attachment_registry.register_user_attachment(
                            db_context=db_context,
                            content=content_bytes,
                            filename=filename,
                            mime_type=mime_type,
                            conversation_id=conversation_id,
                            message_id=None,  # Will be set when message is stored
                            user_id=user_id,
                            description=current_attachment.get(
                                "description", f"User uploaded: {filename}"
                            ),
                        )
                    )

                    if not attachment_record.content_url:
                        raise HTTPException(
                            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                            detail="Failed to generate content URL for attachment",
                        )

                    trigger_content_parts.append(
                        content_part_for_attachment(
                            attachment_record.attachment_id,
                            attachment_record.content_url,
                            attachment_record.mime_type,
                        )
                    )

                    # Store attachment metadata for message history with stable attachment_id
                    trigger_attachments.append({
                        "type": _attachment_type_label(attachment_record.mime_type),
                        "attachment_id": attachment_record.attachment_id,
                        "url": attachment_record.content_url,
                        "content_url": attachment_record.content_url,
                        "mime_type": attachment_record.mime_type,
                        "description": attachment_record.description,
                        "filename": filename,
                        "size": attachment_record.size,
                    })

            try:
                await process_attachment(attachment, content_data)
            except (ValueError, binascii.Error) as e:
                # Invalid base64 or data URL format
                logger.error(f"Invalid attachment content: {e}")
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Invalid base64 attachment content: {e!s}",
                ) from e
            except HTTPException:
                raise
            except Exception as e:
                logger.exception(f"Error processing user attachment: {e}")
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="Failed to process attachment",
                ) from e

    return trigger_content_parts, trigger_attachments


class ConversationSummary(BaseModel):
    """Summary of a conversation for listing."""

    conversation_id: str = Field(..., description="Unique conversation identifier")
    last_message: str = Field(..., description="Preview of the last message")
    summary: str | None = Field(
        None,
        description=(
            "Generated one-line summary of the conversation, shown in place of "
            "the last-message preview. Absent until the conversation has been "
            "summarized"
        ),
    )
    last_timestamp: datetime = Field(..., description="Timestamp of the last message")
    message_count: int = Field(..., description="Total number of messages")
    match_excerpt: str | None = Field(
        None,
        description="When the list was searched, a snippet of a message that matched",
    )
    kind: Literal["home", "thread", "conversation"] = Field(
        "conversation",
        description="The caller's Home, a thread of it, or an ordinary conversation",
    )


class ConversationListResponse(BaseModel):
    """Response containing list of conversations."""

    conversations: list[ConversationSummary] = Field(
        ..., description="List of conversation summaries"
    )
    count: int | None = Field(
        ...,
        description=(
            "Total number of conversations, or null when the request passed"
            " include_count=false"
        ),
    )


class ReviewRejectedArtifact(BaseModel):
    """An artifact a review-rejection card links to."""

    kind: ArtifactKind
    id: int
    name: str
    review_url: str = Field(
        description="App-relative link to the artifact review page, opened at it"
    )


class ReviewRejectionNotice(BaseModel):
    """Script review would not vouch for an automation; what the user can do about it."""

    stage: ReviewRejectionStage = Field(
        description=(
            "admission: review did not approve it as it was saved; "
            "firing: review stopped it from running"
        )
    )
    automation_name: str
    reason: str = Field(description="The reviewer's stated reason, for display")
    artifacts: list[ReviewRejectedArtifact] = Field(
        description="Artifacts still needing review; confirming them lets it run"
    )

    @classmethod
    def from_stored(cls, stored: ReviewRejectionNoticeDict) -> "ReviewRejectionNotice":
        """The card from what was stored, linking each artifact to its review."""
        return cls(
            stage=stored["stage"],
            automation_name=stored["automation_name"],
            reason=stored["reason"],
            artifacts=[
                ReviewRejectedArtifact(
                    kind=cast("ArtifactKind", artifact["kind"]),
                    id=artifact["id"],
                    name=artifact["name"],
                    review_url=review_path(
                        cast("ArtifactKind", artifact["kind"]), artifact["id"]
                    ),
                )
                for artifact in stored["artifacts"]
            ],
        )


class UserQuestionOptionModel(BaseModel):
    """One selectable option in an AskUserQuestion prompt."""

    label: str
    description: str | None = None


class UserQuestionItemModel(BaseModel):
    """One structured question inside an AskUserQuestion prompt."""

    id: str
    header: str
    question: str
    options: list[UserQuestionOptionModel]
    multi_select: bool = False
    allow_other: bool = True


class UserQuestionResponse(BaseModel):
    """Serialized durable AskUserQuestion request/answer."""

    request_id: str
    status: Literal["pending", "answered", "superseded", "cancelled"]
    conversation_id: str
    turn_id: str | None = None
    tool_call_id: str | None = None
    processing_profile_id: str | None = None
    title: str | None = None
    questions: list[UserQuestionItemModel]
    answers: dict[str, list[str]] | None = None
    answer_text: str | None = None
    answer_turn_id: str | None = None
    answered_at: datetime | None = None
    answered_via_interface: str | None = None
    created_at: datetime
    updated_at: datetime


class PendingUserQuestionsResponse(BaseModel):
    """Pending AskUserQuestion requests for the current user."""

    questions: list[UserQuestionResponse]


class AnswerUserQuestionRequest(BaseModel):
    """Submission answering a pending AskUserQuestion."""

    answers: dict[str, list[str] | str] | None = None
    free_text: str | None = None
    option_index: int | None = None
    interface: str = "web"


class AnswerUserQuestionResponse(BaseModel):
    """Response after recording an AskUserQuestion answer and starting continuation."""

    status: str
    question: UserQuestionResponse
    turn_id: str | None = None
    conversation_id: str


def user_question_response(row: UserQuestionRow) -> UserQuestionResponse:
    """Convert a ``UserQuestionRow`` into its API response model."""
    return UserQuestionResponse(
        request_id=row["id"],
        status=row["status"],
        conversation_id=row["conversation_id"],
        turn_id=row["turn_id"],
        tool_call_id=row["tool_call_id"],
        processing_profile_id=row["processing_profile_id"],
        title=row["title"],
        questions=[
            UserQuestionItemModel(
                id=item["id"],
                header=item["header"],
                question=item["question"],
                options=[
                    UserQuestionOptionModel(
                        label=opt["label"],
                        description=opt.get("description"),
                    )
                    for opt in item["options"]
                ],
                multi_select=bool(item.get("multi_select", False)),
                allow_other=bool(item.get("allow_other", True)),
            )
            for item in row["questions_json"]
        ],
        answers=row["answers_json"],
        answer_text=row["answer_text"],
        answer_turn_id=row["answer_turn_id"],
        answered_at=row["answered_at"],
        answered_via_interface=row["answered_via_interface"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


class ConversationMessage(BaseModel):
    """A single message in a conversation."""

    internal_id: int = Field(..., description="Internal database ID")
    turn_id: str | None = Field(
        None,
        description=(
            "ID of the turn that produced this message. Groups the rows of a "
            "single turn (user message, assistant reply, tool messages share it). "
            "Nullable: legacy rows and non-turn writes (e.g. a plain note save) "
            "have none. Not unique: one turn owns several rows."
        ),
    )
    role: str = Field(..., description="Message role (user/assistant/system/tool)")
    content: str | list[dict] | None = Field(
        None, description="Message content (string or list for multimodal)"
    )
    timestamp: datetime = Field(..., description="Message timestamp")
    tool_calls: list[ToolCallResponseItem] | None = Field(
        None, description="Tool calls if any"
    )
    tool_call_id: str | None = Field(None, description="Tool call ID for tool messages")
    error_traceback: str | None = Field(None, description="Error traceback if any")
    tool_outcome: ToolOutcome | None = Field(
        None,
        description=(
            "For tool messages: whether the call succeeded, failed, or was not "
            "run because its confirmation was declined, cancelled or timed out"
        ),
    )
    attachments: list[MessageAttachmentMetadata] | None = Field(
        None, description="Attachment metadata if any"
    )
    processing_profile_id: str | None = Field(
        None, description="ID of the processing profile that generated this message"
    )
    reasoning_info: MessageReasoningInfo | None = Field(
        None, description="LLM reasoning/usage information (token counts, model, etc.)"
    )
    echoed_from_thread: str | None = Field(
        None,
        description=(
            "On a Home message echoing a finished thread's outcome: the "
            "thread's conversation id, so the message is shown attributed to it"
        ),
    )
    moved_to_thread: str | None = Field(
        None,
        description=(
            "On a Home message marking a turn the user moved into a thread: "
            "that thread's conversation id. Render it as 'Moved to <thread "
            "title>' rather than showing its content; the turn itself is now "
            "in the thread"
        ),
    )
    started_thread: str | None = Field(
        None,
        description=(
            "On a Home message marking a thread the user started: that "
            "thread's conversation id. Render it as the thread's card rather "
            "than showing its content"
        ),
    )
    review_rejection: ReviewRejectionNotice | None = Field(
        None,
        description=(
            "On a message telling the user script review would not vouch for "
            "one of their automations: what to review. Render it as a card "
            "linking each artifact's review_url rather than showing its content"
        ),
    )
    feedback: TurnRating | None = Field(
        None,
        description=(
            "The caller's thumbs up/down rating of the turn this message "
            "belongs to, if they gave one. Every row of a rated turn carries it"
        ),
    )
    suggested_responses: list[str] | None = Field(
        None,
        description="Optional one-tap suggested response chips attached to an assistant reply",
    )
    user_question_id: str | None = Field(
        None,
        description="Durable AskUserQuestion id for a question-bearing terminal assistant row",
    )
    user_question: UserQuestionResponse | None = Field(
        None,
        description="Hydrated AskUserQuestion payload when user_question_id is present",
    )
    metadata: dict | None = Field(None, description="Additional message metadata")


class ThreadSummaryResponse(BaseModel):
    """One thread of a Home, as its card shows it."""

    conversation_id: str
    home_conversation_id: str
    title: str
    summary: str | None = Field(
        default=None,
        description=(
            "Generated one-line summary of the thread, shown in place of "
            "title once the conversation has been summarized"
        ),
    )
    profile_id: str
    state: Literal["working", "waiting", "done", "failed"] = Field(
        ...,
        description=(
            "working while a turn, the starting run or background work is in "
            "progress; done or failed when the thread was closed, or failed "
            "when its latest turn or starting run failed, and nothing visible "
            "has arrived since -- anything that does reopens it; waiting "
            "otherwise"
        ),
    )
    closed_by: Literal["assistant", "user"] | None = Field(
        default=None,
        description=(
            "Who closed the thread, while that close is what its state shows. "
            "None when the state comes from anything else, including a starting "
            "run that failed"
        ),
    )
    closed_at: datetime | None = Field(
        default=None, description="When the close closed_by describes was made"
    )
    echo_message_id: int | None = Field(
        default=None,
        description=(
            "The Home message echoing the outcome of the close closed_by "
            "describes. None when the user closed the thread, which echoes "
            "nothing, or while the closing turn has not ended"
        ),
    )
    unread_count: int = Field(
        default=0,
        description=(
            "Visible messages in the thread after the caller's read marker that "
            "the caller did not write"
        ),
    )
    quiet: bool = Field(
        default=False,
        description=(
            "A waiting thread the caller has read and that has been idle for "
            "days: listed apart and not counted as waiting on them"
        ),
    )
    source_tool_call_id: str | None = Field(
        default=None, description="The Home tool call that started the thread, if any"
    )
    anchor_message_id: int | None = Field(
        default=None,
        description=(
            "The Home message the user continued the thread from, for its "
            "'Started from' quote. Display only: the message may since have "
            "been moved out of Home"
        ),
    )
    seed_request: str | None = Field(
        default=None, description="The request the thread was started with"
    )
    preview: str | None = Field(
        default=None, description="The thread's latest visible message"
    )
    preview_role: str | None = Field(
        default=None,
        description=(
            "Who wrote the preview: 'assistant' for a reply, 'user', or 'error' "
            "for a turn that failed"
        ),
    )
    latest_visible_message_id: int | None = Field(
        default=None,
        description="Internal ID of the thread's latest visible message, if any",
    )
    one_shot: bool = Field(
        default=False,
        description=(
            "The thread is still the single exchange the user started it with: "
            "one message from them, and no delegation, worker or approval since. "
            "Clients show it in Home as the question and its answer, with the "
            "preview as the answer, and as a thread card once this turns false. "
            "It never turns back"
        ),
    )
    question: str | None = Field(
        default=None,
        description=(
            "The message the user opened a one_shot thread with; None for any "
            "other thread"
        ),
    )
    created_at: datetime
    updated_at: datetime


_THREAD_PREVIEW_MAX_CHARS = 500


def _truncate_thread_preview(preview: str | None, *, one_shot: bool) -> str | None:
    if preview is None or one_shot or len(preview) <= _THREAD_PREVIEW_MAX_CHARS:
        return preview
    return f"{preview[: _THREAD_PREVIEW_MAX_CHARS - 1]}…"


def thread_summary_response(
    summary: ThreadSummary,
    home_conversation_id: str,
    *,
    truncate_preview: bool = False,
) -> ThreadSummaryResponse:
    """The API shape of a thread summary."""
    preview = (
        _truncate_thread_preview(summary.preview, one_shot=summary.one_shot)
        if truncate_preview
        else summary.preview
    )
    return ThreadSummaryResponse(
        conversation_id=summary.conversation_id,
        home_conversation_id=home_conversation_id,
        title=summary.title,
        summary=summary.summary,
        profile_id=summary.profile_id,
        state=summary.state,
        closed_by=summary.closed_by,
        closed_at=summary.closed_at,
        echo_message_id=summary.echo_message_id,
        unread_count=summary.unread_count or 0,
        quiet=is_quiet(summary.state, unread_count=summary.unread_count),
        source_tool_call_id=summary.source_tool_call_id,
        anchor_message_id=summary.anchor_message_id,
        seed_request=summary.seed_request,
        preview=preview,
        preview_role=summary.preview_role,
        latest_visible_message_id=summary.latest_visible_message_id,
        one_shot=summary.one_shot,
        question=summary.question,
        created_at=summary.created_at,
        updated_at=summary.updated_at,
    )


def turn_running_in(hub: ConversationStreamHub) -> Callable[[str], bool]:
    """Whether the hub has a turn in progress in a conversation."""
    return hub.has_running_turn


class BrowserViewFrameInfo(BaseModel):
    """Metadata for the latest ephemeral live browser screenshot."""

    frame_id: str = Field(
        ..., description="Monotonic frame identifier for cache busting"
    )
    url: str = Field(default="", description="Current browser URL when captured")
    captured_at: datetime = Field(..., description="UTC timestamp when captured")
    tool_name: str | None = Field(
        default=None, description="Browser tool that produced this frame"
    )
    backend_kind: BrowserBackendKind = Field(
        default="local", description="Whether the session runs locally or remotely"
    )
    width: int | None = Field(default=None, description="Browser viewport width")
    height: int | None = Field(default=None, description="Browser viewport height")
    image_url: str = Field(
        ..., description="Authenticated URL to fetch the frame image"
    )


class BrowserViewResponse(BaseModel):
    """Live browser preview status for a conversation or subconversation."""

    available: bool = Field(
        ..., description="Whether a live browser screenshot is currently available"
    )
    frame: BrowserViewFrameInfo | None = Field(
        default=None, description="Latest captured browser frame metadata, if available"
    )


def _browser_view_frame_info(
    hub: ConversationStreamHub,
    conversation_id: str,
    subconversation_id: str | None = None,
) -> BrowserViewFrameInfo | None:
    frame = hub.browser_live_view.get_frame(conversation_id, subconversation_id)
    if frame is None:
        return None
    return BrowserViewFrameInfo(
        frame_id=frame.frame_id,
        url=frame.url,
        captured_at=frame.captured_at,
        tool_name=frame.tool_name,
        backend_kind=frame.backend_kind,
        width=frame.width,
        height=frame.height,
        image_url=browser_view_frame_url(
            conversation_id, subconversation_id, frame.frame_id
        ),
    )


class ConversationMessagesResponse(BaseModel):
    """Response containing messages for a specific conversation."""

    conversation_id: str = Field(..., description="Conversation identifier")
    messages: list[ConversationMessage] = Field(..., description="List of messages")
    count: int = Field(..., description="Number of messages in current batch")
    total_messages: int = Field(
        ..., description="Total number of messages in conversation"
    )
    has_more_before: bool = Field(
        default=False,
        description="Whether there are more messages before the current batch",
    )
    has_more_after: bool = Field(
        default=False,
        description="Whether there are more messages after the current batch",
    )
    latest_user_profile_id: str | None = Field(
        default=None,
        description=(
            "Processing profile of the most recent user message in the whole "
            "conversation (independent of the returned message page). Populated "
            "only when the request sets include_conversation_profile=true. The "
            "client adopts it when reopening a conversation so the follow-up turn "
            "loads the matching profile-partitioned history."
        ),
    )
    conversation_model_tier: str | None = Field(
        default=None,
        description=(
            "The model tier the conversation is on for latest_user_profile_id: "
            "a tier chosen earlier that later turns naming none still run at. "
            "Null when the conversation is on the profile's default. Populated "
            "only alongside latest_user_profile_id. A client shows it as the "
            "current selection, and sends the profile's default tier to leave it."
        ),
    )
    conversation_kind: Literal["home", "thread", "conversation"] | None = Field(
        default=None,
        description=(
            "Whether this is the caller's Home, a thread of it, or an ordinary "
            "conversation. Populated only alongside latest_user_profile_id."
        ),
    )
    thread: ThreadSummaryResponse | None = Field(
        default=None,
        description=(
            "When the conversation is a thread, what its card shows. A thread "
            "always runs on its own profile, which latest_user_profile_id "
            "reports. Populated only alongside latest_user_profile_id."
        ),
    )
    active_turns: list["ActiveTurnInfo"] = Field(
        default_factory=list,
        description=(
            "Recently retained turn state for this conversation. Running turns "
            "let the web/iOS UI render an 'assistant is still thinking' "
            "placeholder and resume SSE; completed turns let a reconnecting "
            "client distinguish durable tool-only replies from partial rows."
        ),
    )
    browser_view: BrowserViewFrameInfo | None = Field(
        default=None,
        description="Latest ephemeral live browser screenshot metadata, when present.",
    )


class PendingDelegation(BaseModel):
    """Background work a conversation is waiting to hear back from."""

    delegation_id: str
    target_profile_id: str
    status: str = Field(
        description=(
            "queued | running | awaiting_remote | awaiting_children, or "
            "completed | failed while the reply about it is still being written."
        )
    )
    request_preview: str = Field(
        description="The start of what the assistant asked the delegate to do."
    )
    created_at: datetime
    started_at: datetime | None
    completed_at: datetime | None
    cancel_requested: bool
    children_total: int = Field(
        description="Delegations this one started itself, e.g. council members."
    )
    children_finished: int
    subconversation_id: str | None = Field(
        default=None,
        description="Subconversation identifier for read-only live peeking.",
    )


class PendingDelegationsResponse(BaseModel):
    conversation_id: str
    delegations: list[PendingDelegation]


class SubconversationMessagesResponse(BaseModel):
    """Read-only transcript and live status for a delegated subconversation."""

    conversation_id: str
    subconversation_id: str
    delegation: PendingDelegation | None = None
    delegation_error: str | None = None
    request_text: str | None = None
    child_delegations: list[PendingDelegation] = Field(default_factory=list)
    messages: list[ConversationMessage]
    count: int
    total_messages: int
    has_more_before: bool = False
    has_more_after: bool = False
    active_turns: list["SubconversationActiveTurnInfo"] = Field(default_factory=list)
    browser_view: BrowserViewFrameInfo | None = None


class SharedConversationMessagesResponse(ConversationMessagesResponse):
    """What a share link shows, and whether that is a conversation or a message."""

    share_scope: Literal["conversation", "message"] = Field(
        ..., description="Whether the link shares a whole conversation or one message"
    )


class ConversationShareResponse(BaseModel):
    """New active share link for a conversation or a message."""

    share_url: str


class ConversationShareStatusResponse(BaseModel):
    """Whether a conversation or message currently has an active share."""

    active: bool


class PendingSteerInfo(BaseModel):
    """A steering message queued on a running turn, awaiting injection into the LLM loop."""

    content: str = Field(..., description="The queued steering prompt text")
    input_id: str | None = Field(
        default=None,
        description="Client-supplied submission id, when provided on /steer",
    )


class ActiveTurnInfo(BaseModel):
    """Snapshot of retained turn state surfaced via /messages and 410 responses."""

    turn_id: str = Field(..., description="Turn identifier")
    started_at: datetime = Field(..., description="When the turn was registered")
    latest_seq: int = Field(
        ..., description="Highest seq published so far for this turn"
    )
    status: str = Field(
        ...,
        description="Turn status: 'running', 'complete', 'failed', or 'cancelled'",
    )
    steerable: bool = Field(
        default=True,
        description=(
            "Whether mid-turn steering messages can currently be injected into this turn"
        ),
    )
    pending_steers: list[PendingSteerInfo] = Field(
        default_factory=list,
        description="Steering messages queued on this turn and not yet drained into the model loop",
    )


class ChatTurnConflictDetail(BaseModel):
    """Structured detail returned on 409 when a conversation already has a running turn."""

    message: str
    active_turn_id: str
    active_turn_first_seq: int
    steerable: bool = True


class SubconversationActiveTurnInfo(ActiveTurnInfo):
    """Retained turn state for a delegated subconversation, including ``first_seq``."""

    first_seq: int = Field(
        ..., description="First seq published for this turn, for clean mid-turn replay"
    )


class ChatTurnRequest(BaseModel):
    """Body for POST /v1/chat/turns.

    The client supplies ``turn_id`` (a fresh UUIDv4) so the request is
    idempotent: retrying the same POST returns the existing turn instead of
    starting a second producer.
    """

    turn_id: str = Field(
        ...,
        description=(
            "Client-supplied UUIDv4 identifying this turn. Retries with the "
            "same turn_id are idempotent."
        ),
    )
    conversation_id: str | None = Field(
        default=None,
        description="Conversation identifier (auto-generated if omitted)",
    )
    prompt: str = Field(..., description="User prompt for this turn")
    profile_id: str | None = Field(
        default=None, description="Processing profile to use"
    )
    interface_type: str | None = Field(
        default=None, description="Originating interface (web, ios, api)"
    )
    attachments: list["ChatAttachmentRequest"] | None = Field(
        default=None, description="User-supplied attachments"
    )
    model_tier: str | None = Field(
        default=None,
        description=(
            "Optional model tier to run this turn on, from the profile's "
            "model_tiers. Omit to use the profile's default. A tier the profile "
            "does not accept is a 400, so the client can say which choice to "
            "change rather than showing a generic failure."
        ),
    )


class ChatTurnResponse(BaseModel):
    """Response from POST /v1/chat/turns. The client uses ``first_seq`` as the
    starting cursor for the follow-up GET /stream subscription."""

    turn_id: str = Field(..., description="Turn identifier")
    conversation_id: str = Field(..., description="Conversation identifier")
    first_seq: int = Field(
        ...,
        description=(
            "Sequence number of the turn_started event. Pass this as "
            "?from_seq= when subscribing to the conversation stream."
        ),
    )
    already_complete: bool = Field(
        default=False,
        description=(
            "True when the turn was resolved from the durable record (turn_id "
            "found in the DB but not in the in-memory hub: restart / pruned / "
            "evicted). The turn already finished and is NOT replayable from the "
            "hub, so clients must reload history instead of opening /stream."
        ),
    )
    incomplete: bool = Field(
        default=False,
        description=(
            "Only meaningful with already_complete=True. True when the durable "
            "record has the user prompt but NO assistant reply — the turn was "
            "interrupted (crash/restart) before producing a result. The client "
            "should surface a recovery path rather than silently showing the "
            "prompt alone."
        ),
    )


class AckRequest(BaseModel):
    """Body for POST /v1/chat/ack. The client uses this to tell the server it
    has received events up to ``ack_seq`` so the disconnect-push fallback can
    suppress redundant pushes for already-delivered replies."""

    conversation_id: str
    ack_seq: int


class AckResponse(BaseModel):
    ok: bool = True


class ChatTurnCancelRequest(BaseModel):
    """Body for POST /v1/chat/turns/{turn_id}/cancel."""

    conversation_id: str = Field(
        ..., description="Conversation the turn belongs to (for ownership checks)"
    )


class ChatTurnCancelResponse(BaseModel):
    """Response from the cancel endpoint.

    ``status`` is ``"cancelling"`` when a stop was requested for a running turn;
    the authoritative terminal state (``cancelled``) arrives later via the SSE
    ``turn_ended`` event. For an already-finished turn it echoes the terminal
    status and ``already_complete`` is True (idempotent no-op)."""

    turn_id: str = Field(..., description="Turn identifier")
    conversation_id: str = Field(..., description="Conversation identifier")
    status: str = Field(..., description="'cancelling' or the terminal turn status")
    already_complete: bool = Field(
        default=False, description="True when the turn had already finished"
    )


class ChatTurnSteerRequest(BaseModel):
    """Body for POST /v1/chat/turns/{turn_id}/steer."""

    conversation_id: str = Field(
        ..., description="Conversation the turn belongs to (for ownership checks)"
    )
    prompt: str = Field(
        ..., description="Steering message to inject into the running turn"
    )
    input_id: str | None = Field(
        default=None,
        description=(
            "Client-generated identifier for this submission. The turn's echo of "
            "the message carries it back on the ``user_input`` event, so a client "
            "whose steer response was lost can tell whether the turn consumed "
            "*its* message rather than an identical one from another client."
        ),
    )


class ChatTurnSteerResponse(BaseModel):
    """Response from the steer endpoint."""

    turn_id: str = Field(..., description="Turn identifier")
    conversation_id: str = Field(..., description="Conversation identifier")
    accepted: bool = Field(
        ..., description="True once the steering message was queued for injection"
    )
    queued_after_seq: int = Field(
        ...,
        description=(
            "Seq of the conversation's most recent event when the steer was "
            "queued (-1 if none). The turn's echo of this message is published "
            "later, so it carries a strictly greater seq — a client replaying "
            "the turn uses this to tell the echo from identical earlier input."
        ),
    )


# ----------------------------------------------------------------------- #
# Resumable streaming helpers
# ----------------------------------------------------------------------- #


def get_stream_hub(request: Request) -> ConversationStreamHub:
    """Return the per-app ConversationStreamHub, creating one if needed.

    The hub holds in-flight turn state and producer task strong references.
    It replaces the older anonymous ``background_chat_tasks`` set.
    """
    hub = getattr(request.app.state, "conversation_stream_hub", None)
    if isinstance(hub, ConversationStreamHub):
        return hub
    hub = ConversationStreamHub()
    request.app.state.conversation_stream_hub = hub
    return hub


def resolve_requested_model_tier(
    service: ProcessingService,
    model_tier: str | None,
) -> ResolvedModelSelection:
    """Admit a client's tier choice, or refuse the request with a 400.

    An authenticated user's explicit selection is its own authorization, within
    what the profile may be run on -- so the source is ``user`` rather than the
    narrower ``model``. The refusal text names the eligible tiers, because the
    client's remedy is to change the choice rather than to retry.
    """
    try:
        return service.resolve_model_selection(
            ModelSelectionRequest(tier=model_tier, source="user")
            if model_tier is not None
            else None
        )
    except ModelTierNotPermitted as refusal:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(refusal)
        ) from refusal


def _running_turn_conflict(
    conversation_id: str, rejected_turn_id: str, running_turn: TurnRecord
) -> HTTPException:
    """Build the 409 that refuses a rival turn and names the running one.

    Raised from three places — the early check in ``POST /turns``, the
    authoritative one inside ``start_turn``, and the reservation taken by
    ``POST /send_message`` — so the client sees one shape regardless of where
    the rival lost, and regardless of which endpoint holds the conversation.

    A running turn started by ``/send_message`` carries no mid-turn controller,
    so steering it answers 409 and the client falls back to holding the prompt.
    That is the intended outcome: a non-streaming turn is short-lived and has no
    event stream to carry a steer echo, so its rivals wait rather than steer.
    """
    logger.info(
        "Rejecting turn %s: conversation %s already has running turn %s.",
        rejected_turn_id,
        conversation_id,
        running_turn.turn_id,
    )
    steerable = _turn_is_steerable(running_turn)
    detail = ChatTurnConflictDetail(
        message=(
            "This conversation already has a running turn. Steer that "
            "turn instead of starting a new one."
            if steerable
            else "This conversation already has a running turn that cannot be "
            "steered. Wait for it to finish."
        ),
        active_turn_id=running_turn.turn_id,
        # Where that turn's events start in the hub buffer, so a client
        # that lost its stream resubscribes to the running turn alone
        # rather than replaying the whole conversation from seq 0.
        active_turn_first_seq=running_turn.first_seq,
        steerable=steerable,
    )
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=detail.model_dump(mode="json"),
    )


def _duplicate_turn_conflict(
    conversation_id: str, turn_id: str, existing_turn: TurnRecord
) -> HTTPException:
    """Build the 409 that refuses a ``turn_id`` this process already finished.

    ``POST /send_message`` is idempotent on ``turn_id`` via the persisted reply,
    so a retry of a turn that produced one never reaches here. What does is a
    retry of a turn that ended WITHOUT a reply (it failed, or it was a streaming
    turn of the same id that failed): re-driving it under the same id would
    collide with the finished record, so the client is told to retry under a new
    one rather than being handed a misleading "a turn is running" conflict.
    """
    logger.info(
        "Rejecting send_message turn %s in conversation %s: turn id already used "
        "(status=%s).",
        turn_id,
        conversation_id,
        existing_turn.status,
    )
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={
            "message": (
                "This turn id has already been used and produced no reply. "
                "Retry with a new turn id."
            ),
            "turn_id": turn_id,
            "turn_status": existing_turn.status,
        },
    )


@dataclass(slots=True)
class _NonStreamingTurnReservation:
    """Mutable outcome handle for a ``/send_message`` hub reservation.

    The turn is assumed to have failed until the endpoint says otherwise, so an
    exception (or a return path that never reached the reply) ends the hub turn
    with a terminal ``failed`` status rather than leaving it wedged at
    ``running`` and blocking the conversation.
    """

    turn: TurnRecord
    status: TurnStatus = "failed"
    error: str | None = "An internal error occurred."

    def mark_complete(self) -> None:
        """Record that the turn produced a reply."""
        self.status = "complete"
        self.error = None


@asynccontextmanager
async def _reserve_non_streaming_turn(
    hub: ConversationStreamHub,
    conversation_id: str,
    *,
    turn_id: str,
    user_id: str,
) -> AsyncGenerator[_NonStreamingTurnReservation]:
    """Hold the one-turn-per-conversation reservation across a non-streaming send.

    ``POST /send_message`` drives a full LLM loop over the same history as the
    streaming path, so it must take the same reservation: two loops on one
    conversation interleave their writes, and a turn that rebuilds history while
    another's tool call is in flight answers that call with the "abandoned"
    placeholder even though the real result is about to be written.

    The record is created before any of the turn's work, ended with a terminal
    status in a ``finally`` (so a failure or a client disconnect mid-turn
    releases it), and then discarded — it exists only as the reservation, and
    keeping it would burn its ``turn_id`` for retries.
    """
    try:
        turn = await hub.start_turn(
            conversation_id,
            turn_id=turn_id,
            user_id=user_id,
            started_at=datetime.now(UTC),
            reject_if_running=True,
        )
    except ConversationTurnRunningError as exc:
        raise _running_turn_conflict(conversation_id, turn_id, exc.turn) from exc
    except TurnAlreadyExistsError as exc:
        if exc.turn.user_id != user_id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND) from exc
        if exc.turn.status == "running":
            # A concurrent request carrying the same turn_id is still driving it.
            raise _running_turn_conflict(conversation_id, turn_id, exc.turn) from exc
        raise _duplicate_turn_conflict(conversation_id, turn_id, exc.turn) from exc

    reservation = _NonStreamingTurnReservation(turn=turn)
    try:
        yield reservation
    except asyncio.CancelledError:
        # The client hung up (an App Intent timing out, say). The turn stopped
        # where it stood; say so rather than reporting a failure.
        reservation.status = "cancelled"
        reservation.error = None
        raise
    finally:
        # ``discard_turn`` sits in its own ``finally``: if ``end_turn`` is
        # interrupted (it can await a contended lock while this task is being
        # cancelled), the record must still be released or the conversation
        # would refuse every later turn.
        try:
            await hub.end_turn(
                conversation_id,
                turn_id=turn_id,
                status=reservation.status,
                error=reservation.error,
            )
        finally:
            await hub.discard_turn(conversation_id, turn_id)


# Lifecycle/control frames that an ``event_types`` allow-list must never filter
# out: they are how the client knows when to stop, reload, or reconnect.
_ALWAYS_EMITTED_EVENT_TYPES = frozenset({"turn_ended", "heartbeat", "stream_dropped"})


def _parse_event_types(event_types: str | None) -> frozenset[str] | None:
    """Parse the comma-separated ``event_types`` query param into a set.

    Returns ``None`` (no filtering) when unset or effectively empty; otherwise a
    frozenset of the requested event-type names.
    """
    if event_types is None:
        return None
    requested = {part.strip() for part in event_types.split(",") if part.strip()}
    return frozenset(requested) if requested else None


def _should_emit(event_type: str, allowed_event_types: frozenset[str] | None) -> bool:
    """Whether an event of ``event_type`` passes the ``event_types`` filter."""
    if allowed_event_types is None:
        return True
    return (
        event_type in allowed_event_types or event_type in _ALWAYS_EMITTED_EVENT_TYPES
    )


async def turn_was_moved_out(
    db_context: Database, conversation_id: str, turn_id: str
) -> bool:
    """Whether ``turn_id`` names a turn the user moved out of this conversation.

    Part of the durable turn-id idempotency both turn endpoints apply: a moved
    turn's own rows are gone, so without this a retry of the request that
    started it would run it a second time. A turn moved out of some other
    conversation is not the caller's to name here: 404, as for a turn whose
    user row lives elsewhere.
    """
    moved_from = await db_context.message_history.moved_turn_conversation(turn_id)
    if moved_from is None:
        return False
    if moved_from != conversation_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return True


async def _existing_send_message_response(
    db_context: Database,
    conversation_id: str,
    turn_id: str,
) -> ChatMessageResponse | None:
    """Return the persisted reply for a previously-handled ``turn_id``, if any.

    ``/send_message`` is idempotent on ``turn_id`` (durable fallback, mirroring
    ``/turns``): a retried request reads the already-persisted assistant reply
    instead of re-driving the LLM and double-persisting. Returns ``None`` when no
    assistant reply exists yet for the turn (so the caller drives it fresh).
    """
    messages = await db_context.message_history.get_by_turn_id(turn_id)
    assistant_message = next(
        (
            msg
            for msg in reversed(messages)
            if isinstance(msg, AssistantMessage) and msg.content
        ),
        None,
    )
    if assistant_message is None or not isinstance(assistant_message.content, str):
        return None

    tool_calls_response: list[ToolCallResponseItem] | None = (
        [serialize_tool_call(tc) for tc in assistant_message.tool_calls]
        if assistant_message.tool_calls
        else None
    )

    return ChatMessageResponse(
        reply=assistant_message.content,
        conversation_id=conversation_id,
        turn_id=turn_id,
        attachments=None,
        tool_calls=tool_calls_response,
        already_complete=True,
    )


def _get_shutdown_event(request: Request) -> asyncio.Event:
    """Return the app-wide shutdown event, creating an unset one if absent.

    ``assistant.py`` installs the real event on ``app.state.shutdown_event`` and
    sets it on SIGTERM; the SSE generator races ``queue.get()`` against it so a
    follow stream closes promptly instead of heartbeating forever during a
    graceful shutdown. Tests that build a bare app get an inert event.
    """
    shutdown_event = getattr(request.app.state, "shutdown_event", None)
    if isinstance(shutdown_event, asyncio.Event):
        return shutdown_event
    shutdown_event = asyncio.Event()
    request.app.state.shutdown_event = shutdown_event
    return shutdown_event


_DEFAULT_STREAM_HEARTBEAT_INTERVAL_SECONDS = 30.0


def _get_heartbeat_interval(request: Request) -> float:
    """Return the SSE heartbeat interval in seconds for the stream endpoints.

    Defaults to 30s. ``assistant.py`` may install a different value on
    ``app.state.stream_heartbeat_interval_seconds`` (it is also the seam tests
    use to drive the heartbeat path deterministically with a short interval
    instead of waiting the production cadence). The value is the ``asyncio.wait``
    timeout that fires a ``heartbeat`` frame when no real event arrives, so it
    doubles as the shutdown-event poll cadence.
    """
    interval = getattr(request.app.state, "stream_heartbeat_interval_seconds", None)
    if isinstance(interval, (int, float)) and interval > 0:
        return float(interval)
    return _DEFAULT_STREAM_HEARTBEAT_INTERVAL_SECONDS


def _notify_heartbeat_observer(request: Request) -> None:
    """Invoke the heartbeat-emission observer seam, if installed.

    ``app.state.stream_heartbeat_observer`` is a zero-argument callable invoked
    every time a stream endpoint emits a ``heartbeat`` frame; absent in
    production. Buffered ASGI test transports cannot observe frames before the
    stream closes, so tests install a counter here and wait on actual emissions
    instead of sleeping a wall-clock multiple of the interval.
    """
    observer = getattr(request.app.state, "stream_heartbeat_observer", None)
    if observer is not None:
        observer()


def _turn_is_steerable(turn: TurnRecord) -> bool:
    """Whether a turn can currently accept mid-turn steering messages."""
    return turn.status == "running" and isinstance(
        turn.mid_turn_controller, WebMidTurnController
    )


def pending_steers_for_turn(turn: TurnRecord) -> list[PendingSteerInfo]:
    """Snapshot undrained steering messages queued on a running turn."""
    controller = turn.mid_turn_controller
    if turn.status != "running" or not isinstance(controller, WebMidTurnController):
        return []
    return [
        PendingSteerInfo(
            content=user_input.content,
            input_id=user_input.interface_message_id,
        )
        for user_input in controller.pending_inputs()
    ]


def _serialize_active_turn(turn: TurnRecord) -> ActiveTurnInfo:
    return ActiveTurnInfo(
        turn_id=turn.turn_id,
        started_at=turn.started_at,
        latest_seq=turn.latest_seq,
        status=turn.status,
        steerable=_turn_is_steerable(turn),
        pending_steers=pending_steers_for_turn(turn),
    )


def _serialize_subconversation_active_turn(
    turn: TurnRecord,
) -> SubconversationActiveTurnInfo:
    return SubconversationActiveTurnInfo(
        turn_id=turn.turn_id,
        started_at=turn.started_at,
        first_seq=turn.first_seq,
        latest_seq=turn.latest_seq,
        status=turn.status,
        steerable=_turn_is_steerable(turn),
        pending_steers=pending_steers_for_turn(turn),
    )


def _owned_turns(
    hub: ConversationStreamHub, conversation_id: str, user_id: str
) -> list[ActiveTurnInfo]:
    """Return retained turn state for every turn the user owns."""
    return [
        _serialize_active_turn(turn)
        for turn in hub.active_turns(conversation_id)
        if turn.user_id == user_id
    ]


def _subconversation_turns(
    request: Request,
    sub_hub: ConversationStreamHub,
    subconversation_id: str,
    user_id: str,
) -> list[SubconversationActiveTurnInfo]:
    """Return retained turn state for a subconversation owned by ``user_id``."""
    resolver = get_user_identity_resolver(request)
    canonical_caller = _canonicalize_owner_id(resolver, user_id)
    return [
        _serialize_subconversation_active_turn(turn)
        for turn in sub_hub.active_turns(subconversation_id)
        if not turn.user_id
        or _canonicalize_owner_id(resolver, turn.user_id) == canonical_caller
    ]


async def _ensure_subconversation_in_conversation(
    db_context: Database,
    conversation_id: str,
    subconversation_id: str,
) -> DelegationRunDict | None:
    """Verify ``subconversation_id`` belongs to ``conversation_id``; 404 otherwise."""
    run = await db_context.delegation_runs.get_latest_for_subconversation(
        conversation_id=conversation_id,
        subconversation_id=subconversation_id,
    )
    if run is not None:
        return run
    count = await db_context.message_history.get_subconversation_message_count(
        conversation_id,
        subconversation_id,
    )
    if count == 0:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return None


def _canonicalize_owner_id(
    resolver: UserIdentityResolver | None, raw_owner_id: str
) -> str:
    """Map a stored ``user_id`` to its canonical application user id.

    ``get_conversation_owner_ids`` returns the raw ``user_id`` persisted on each
    user message. Most interfaces already store the canonical id, but a Telegram
    conversation may be stored under the numeric Telegram user id, which must map
    to the same canonical id the web/API session resolves to so a user's own
    Telegram conversation stays visible and openable. Unresolvable ids are
    returned unchanged so distinct unknown owners stay distinct (rather than
    collapsing together and hiding a genuine multi-owner conversation).
    """
    if resolver is None:
        return raw_owner_id
    return resolver.canonicalize_owner_id(raw_owner_id)


def _canonical_owners(
    resolver: UserIdentityResolver | None, owners: set[str]
) -> set[str]:
    """Canonicalize a set of stored owner ids (see ``_canonicalize_owner_id``)."""
    return {_canonicalize_owner_id(resolver, owner) for owner in owners}


def _caller_is_sole_canonical_owner(
    resolver: UserIdentityResolver | None,
    owners: set[str],
    caller_user_id: str,
) -> bool:
    """Return whether ``caller_user_id`` is the single canonical owner.

    An empty owner set (brand-new / empty conversation) counts as owned: the id
    is an unguessable UUID and an empty read leaks nothing. A conversation with
    more than one distinct canonical owner (e.g. a Telegram group) is NOT solely
    owned and cannot be streamed through the single-user hub.
    """
    canonical_owners = _canonical_owners(resolver, owners)
    if not canonical_owners:
        return True
    return canonical_owners == {_canonicalize_owner_id(resolver, caller_user_id)}


async def _ensure_user_owns_conversation(
    request: Request,
    current_user: Mapping[str, object],
    conversation_id: str,
    *,
    allow_new: bool,
) -> str:
    """Verify ``current_user`` may act on ``conversation_id``. Returns the
    authoritative user_id. 404 (not 403) on mismatch so the API doesn't leak
    the existence of other users' conversations. This ownership check is the
    *only* authorization boundary for the stream — the hub does no per-subscriber
    filtering — so it also enforces the hub's single-user invariant.

    Ownership is identity-aware: stored owner ids are canonicalized via the
    ``UserIdentityResolver`` before comparison, so the same human acting through
    web, API and Telegram resolves to one canonical owner. The predicate is the
    same across every endpoint (create, read, subscribe, ack): the caller must
    be the conversation's **sole** canonical owner. A genuine multi-canonical-
    owner conversation (a Telegram group) is refused everywhere, since the hub
    fans out every event to every subscriber with no per-user isolation. This
    resolves the create/subscribe asymmetry where a turn could be started on a
    conversation that then could not be watched or acked.

    ``allow_new`` governs only the hub fast path: endpoints that *create* into
    the conversation (``POST /turns``, ``POST /send_message``) and the
    point-in-time ``GET /messages`` read may short-circuit on an in-memory hub
    turn the caller owns. Brand-new / empty conversations are allowed for every
    endpoint regardless of ``allow_new`` (the always-on live-update stream
    attaches to the user's own freshly-created conversation before any message).
    """
    raw_user_id = current_user.get("user_identifier")
    if not isinstance(raw_user_id, str) or not raw_user_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)

    resolver = get_user_identity_resolver(request)

    # Fast path (create/read only): if the hub already has a turn for this
    # conversation owned by the caller, they own it — no DB hit needed. The
    # subscribe/ack path needs the full owner set for the sole-owner check, so
    # it always queries below.
    hub = get_stream_hub(request)
    caller_owns_hub_turn = any(
        turn.user_id == raw_user_id for turn in hub.active_turns(conversation_id)
    )
    if allow_new and caller_owns_hub_turn:
        return raw_user_id

    # Persisted owners across ALL interface types.
    db_context = Database(request.app.state.database_engine)
    owners = await db_context.message_history.get_conversation_owner_ids(
        conversation_id
    )
    if not owners:
        # Brand-new / empty conversation: allowed for everyone, including the
        # subscribe path. The always-on live-update stream attaches to the
        # user's own freshly-created conversation BEFORE any message is sent, so
        # this must not 404. Conversation ids are unguessable UUIDs, so an empty
        # subscribe is not a meaningful way to wait on someone else's future
        # conversation.
        return raw_user_id
    if not _caller_is_sole_canonical_owner(resolver, owners, raw_user_id):
        # The caller is not the conversation's sole canonical owner: either they
        # are not an owner at all, or it is a genuine multi-owner conversation
        # which fans out every event to every subscriber with no per-user
        # isolation. (Empty conversations are handled above.)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return raw_user_id


async def _ensure_user_owns_persisted_conversation(
    request: Request,
    current_user: Mapping[str, object],
    conversation_id: str,
) -> str:
    """Return the owner id for a non-empty conversation owned by the caller."""
    user_id = await _ensure_user_owns_conversation(
        request, current_user, conversation_id, allow_new=False
    )
    db_context = Database(request.app.state.database_engine)
    if not await db_context.message_history.get_conversation_owner_ids(conversation_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return user_id


async def ensure_caller_owns_conversation(
    request: Request,
    current_user: Mapping[str, object],
    conversation_id: str,
) -> str:
    """The ownership check the conversation endpoints apply, for other routers.

    Identity-aware like every endpoint here: stored owner ids are
    canonicalized, so a conversation written under a login's own id before an
    operator mapped it stays its owner's. Returns the caller's raw login id,
    which is also the id their activity stream subscribes under.
    """
    return await _ensure_user_owns_persisted_conversation(
        request, current_user, conversation_id
    )


def _share_token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def _get_active_conversation_share(
    request: Request,
    db_context: Database,
    token: str,
) -> ConversationShare:
    """Resolve an active token without revealing why an invalid share failed."""
    if len(token) != 43:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    share = await db_context.conversation_shares.get_by_token_hash(
        _share_token_hash(token)
    )
    if share is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    owners = await db_context.message_history.get_conversation_owner_ids(
        share.conversation_id
    )
    resolver = get_user_identity_resolver(request)
    if not owners or not _caller_is_sole_canonical_owner(
        resolver, owners, share.owner_user_id
    ):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return share


async def _shareable_message_row(
    db_context: Database, conversation_id: str, message_id: int
) -> MessageHistoryRow:
    """A message that can be shared on its own, or 404.

    Only what a reader takes for the message itself: a user or assistant row of
    the conversation's main history with something to show. A tool row, a
    delegate's working row, and the markers Home draws as thread cards are
    not. Both ends of a link apply this, so a row that stops qualifying (a moved
    turn's row is deleted) stops resolving.
    """
    row = await db_context.message_history.get_row_by_internal_id(message_id)
    if (
        row is None
        or row["conversation_id"] != conversation_id
        or row["subconversation_id"] is not None
        or row["is_internal"]
        or row["role"] not in {"user", "assistant"}
        or row["moved_to_conversation_id"] is not None
        or row["started_thread_conversation_id"] is not None
        or row["review_rejection_key"] is not None
        or not (row["content"] or row["attachments"])
    ):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return row


def _message_only(row: MessageHistoryRow) -> MessageHistoryRow:
    """A row without what its turn did to produce it.

    Sharing a message shares what it says. Tool calls carry arguments read from
    wherever the turn looked, reasoning is the model's working, and neither is
    part of the message the owner picked.
    """
    return {
        **row,
        "tool_calls": None,
        "reasoning_info": None,
        "error_traceback": None,
    }


# ----------------------------------------------------------------------- #
# Resumable streaming endpoints (M0)
# ----------------------------------------------------------------------- #


@chat_api_router.post("/v1/chat/turns")
async def api_chat_create_turn(
    payload: ChatTurnRequest,
    request: Request,
    current_user: Annotated[dict, Depends(get_current_user)],
    default_processing_service: Annotated[
        ProcessingService, Depends(get_processing_service)
    ],
    web_chat_interface: Annotated["WebChatInterface", Depends(get_web_chat_interface)],
) -> ChatTurnResponse:
    """Kick off a new chat turn.

    Idempotent on ``payload.turn_id``. If a turn with the same id already
    exists for this conversation, the existing identity is returned and no
    new producer is started.
    """
    return await start_chat_turn(
        payload,
        request,
        current_user,
        default_processing_service=default_processing_service,
        web_chat_interface=web_chat_interface,
    )


async def start_chat_turn(
    payload: ChatTurnRequest,
    request: Request,
    current_user: Mapping[str, object],
    *,
    default_processing_service: ProcessingService,
    web_chat_interface: "WebChatInterface",
) -> ChatTurnResponse:
    """Start a streaming turn, as ``POST /v1/chat/turns`` does.

    For other routers whose action begins with a user turn -- a thread the user
    starts runs its first turn through here -- so it streams, steers and
    resumes exactly like any turn the user sends.
    """
    conversation_id = payload.conversation_id or str(uuid.uuid4())
    pinned_thread = await _thread_for(request, conversation_id)
    interface_type = (
        pinned_thread.interface_type
        if pinned_thread is not None
        else payload.interface_type or "api"
    )
    user_name = user_display_name(current_user)
    hub = get_stream_hub(request)

    # Enforce ownership before persisting anything: a brand-new conversation is
    # allowed through, but posting into a conversation that already belongs to
    # another user is rejected (404, not 403). This must run before the user
    # message is written, otherwise an attacker could "self-add" to a victim's
    # conversation and then pass the owner check on subsequent calls.
    user_id = await _ensure_user_owns_conversation(
        request, current_user, conversation_id, allow_new=True
    )

    log_turn_event(
        "request_received", conversation_id=conversation_id, turn_id=payload.turn_id
    )

    # Idempotency short-circuit: if we already have this turn registered,
    # return its identity instead of starting a second producer.
    existing = hub.get_turn(conversation_id, payload.turn_id)
    if existing is not None:
        if existing.user_id != user_id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
        log_turn_event(
            "retry_matched",
            conversation_id=conversation_id,
            turn_id=payload.turn_id,
            source="hub",
        )
        return ChatTurnResponse(
            turn_id=existing.turn_id,
            conversation_id=conversation_id,
            first_seq=existing.first_seq,
        )

    # Durable idempotency: the hub is in-memory, so a turn_id retried after a
    # backend restart (or after the completed turn was pruned from the hub) is
    # invisible to the fast-path above. Without this the producer would persist
    # a SECOND user message under the same turn_id and re-drive the LLM. Consult
    # the database — the user message is the durable record of "this turn was
    # already started" — and return the existing identity instead of starting a
    # duplicate producer.
    idem_db = Database(request.app.state.database_engine)
    existing_user_row = await idem_db.message_history.get_user_row_by_turn_id(
        payload.turn_id
    )
    # The user row is now written before the producer runs (so a pre-start
    # Stop keeps the prompt durable), so its mere existence no longer implies
    # the turn produced a reply. Check for a TERMINAL assistant row to tell a
    # finished turn (reload shows the reply) from one interrupted by a
    # crash/restart mid-turn — including one that crashed after an
    # intermediate tool-calling row but before its final reply (those rows
    # carry tool_calls and are not terminal). The client surfaces a recovery
    # path for an interrupted turn instead of silently showing the prompt.
    turn_has_terminal_reply = (
        await idem_db.message_history.has_terminal_reply_for_turn(payload.turn_id)
        if existing_user_row is not None
        else False
    )
    if existing_user_row is not None:
        if (
            existing_user_row.get("conversation_id") != conversation_id
            or existing_user_row.get("user_id") != user_id
        ):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
        # Re-check the hub before declaring the turn finished/interrupted from
        # DB state alone: a racing first POST can register in the hub and commit
        # its user row while this retry awaited the DB query above, in which
        # case the turn is live in the hub rather than interrupted.
        live_existing = hub.get_turn(conversation_id, payload.turn_id)
        if live_existing is not None:
            if live_existing.user_id != user_id:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
            log_turn_event(
                "retry_matched",
                conversation_id=conversation_id,
                turn_id=payload.turn_id,
                source="hub",
            )
            return ChatTurnResponse(
                turn_id=live_existing.turn_id,
                conversation_id=conversation_id,
                first_seq=live_existing.first_seq,
            )
        log_turn_event(
            "retry_matched",
            conversation_id=conversation_id,
            turn_id=payload.turn_id,
            source="database",
            has_reply=turn_has_terminal_reply,
        )
        return ChatTurnResponse(
            turn_id=payload.turn_id,
            conversation_id=conversation_id,
            first_seq=0,
            already_complete=True,
            incomplete=not turn_has_terminal_reply,
        )
    if await turn_was_moved_out(idem_db, conversation_id, payload.turn_id):
        return ChatTurnResponse(
            turn_id=payload.turn_id,
            conversation_id=conversation_id,
            first_seq=0,
            already_complete=True,
        )

    # One turn at a time per conversation. A second turn started while the first
    # is mid-tool overlaps two LLM loops on one history: they interleave their
    # writes, and the new turn replays a tool call whose result the running turn
    # has not written yet. Clients reach here by mistake, not by intent — the
    # composer means to STEER a running turn, and falls back to a plain send only
    # when it has lost track of the turn (e.g. across an app suspend). Hand back
    # the turn id it lost so it can steer that instead of starting a rival turn.
    #
    # This is the early, cheap rejection: it spares the attachment upload work
    # below in the common case. It is NOT the guarantee — the setup between here
    # and ``start_turn`` awaits, so a rival POST can pass this check too. The
    # authoritative check is ``reject_if_running`` on ``start_turn``, which runs
    # under the same lock as the registration; both raise the same 409.
    # Any running turn blocks, not just one whose raw user_id matches: ownership
    # was already settled above (sole canonical owner), and one person reaching
    # the conversation through two linked raw identities would otherwise slip a
    # rival turn past this.
    running_turn = next(
        (
            turn
            for turn in hub.active_turns(conversation_id)
            if turn.status == "running"
        ),
        None,
    )
    if running_turn is not None:
        if running_turn.turn_id == payload.turn_id:
            if running_turn.user_id != user_id:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
            log_turn_event(
                "retry_matched",
                conversation_id=conversation_id,
                turn_id=payload.turn_id,
                source="hub",
            )
            return ChatTurnResponse(
                turn_id=running_turn.turn_id,
                conversation_id=conversation_id,
                first_seq=running_turn.first_seq,
            )
        raise _running_turn_conflict(conversation_id, payload.turn_id, running_turn)

    # Resolve processing service profile.
    selected_processing_service: ProcessingService = (
        _thread_profile(request, pinned_thread)
        if pinned_thread is not None
        else default_processing_service
    )
    if (
        pinned_thread is None
        and payload.profile_id
        and not await _is_home(request, conversation_id)
    ):
        registry = getattr(request.app.state, "processing_services", {})
        candidate = registry.get(payload.profile_id)
        if candidate and candidate.kind == "remote":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Profile '{payload.profile_id}' is remote-only and cannot "
                    "be used for direct chat."
                ),
            )
        if candidate:
            selected_processing_service = candidate

    # Resolved here rather than inside the producer: the producer's refusals
    # can only reach the client as a stream error, and a tier the profile does
    # not accept is an answer about the request itself.
    resolved_model_selection = resolve_requested_model_tier(
        selected_processing_service, payload.model_tier
    )

    # Process attachments (uses a short-lived DB context just for the upload
    # bookkeeping; the producer task gets its own context for streaming).
    trigger_content_parts: list[ContentPartDict] = [text_content(payload.prompt)]
    trigger_attachments: list[MessageAttachmentMetadata] | None = None
    if payload.attachments:
        attachment_registry = await get_attachment_registry(request)
        setup_db = Database(request.app.state.database_engine)
        # Reuse the existing helper from this module; it expects a
        # ChatPromptRequest-shaped payload.
        shim_payload = ChatPromptRequest(
            prompt=payload.prompt,
            conversation_id=conversation_id,
            profile_id=payload.profile_id,
            interface_type=interface_type,
            attachments=payload.attachments,
        )
        (
            trigger_content_parts,
            trigger_attachments,
        ) = await _process_user_attachments(
            shim_payload,
            conversation_id,
            attachment_registry,
            setup_db,
            user_id,
        )

    # Fetch the attachment registry without raising: the producer only needs
    # it to resolve attachment metadata for attach_to_response tool calls, so
    # a turn with no such tool calls works fine without one.
    attachment_registry = getattr(request.app.state, "attachment_registry", None)
    confirmation_service = _get_confirmation_service(request)
    confirmation_result_waiters = _get_confirmation_result_waiters(request)

    # Cooperative interrupt/steer handle for this turn. Stored on the TurnRecord
    # (atomically, inside start_turn) and passed to the producer so the
    # cancel/steer endpoints can reach the running LLM loop.
    mid_turn_controller = WebMidTurnController()

    # Register the turn synchronously and publish turn_started into the hub
    # buffer BEFORE the producer task starts. This closes the start-of-turn
    # race: a follow-up GET /stream?from_seq=0 will always see turn_started.
    try:
        turn = await hub.start_turn(
            conversation_id,
            turn_id=payload.turn_id,
            user_id=user_id,
            started_at=datetime.now(UTC),
            mid_turn_controller=mid_turn_controller,
            reject_if_running=True,
        )
    except ConversationTurnRunningError as exc:
        # A rival turn was admitted while this request did its setup (attachment
        # processing awaits above). The hub refused registration under its lock,
        # so exactly one of the two racing kickoffs proceeds.
        raise _running_turn_conflict(
            conversation_id, payload.turn_id, exc.turn
        ) from exc
    except TurnAlreadyExistsError as exc:
        # Lost a race with another concurrent POST: treat it as idempotent. The
        # loser returns here WITHOUT inserting the user message (the winner does
        # that below), so concurrent retries can't double-insert the prompt.
        if exc.turn.user_id != user_id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND) from exc
        return ChatTurnResponse(
            turn_id=exc.turn.turn_id,
            conversation_id=conversation_id,
            first_seq=exc.turn.first_seq,
        )

    # Persist the user message durably now — serialized by start_turn (only the
    # winner reaches here) and BEFORE the cancellable producer task is launched,
    # so a Stop that cancels the producer before its coroutine runs still leaves
    # the prompt durable. The producer's _prepare_turn_messages_for_llm is
    # idempotent on turn_id, so it reuses this row instead of inserting a
    # duplicate. ``payload.prompt`` matches what the producer would store (the
    # first text part of the trigger content).
    lease_registry: TurnLeaseRegistry | None = getattr(
        request.app.state, "turn_lease_registry", None
    )
    resume_payload = TurnResumePayload(
        resumer=WEB_STREAM_RESUMER,
        interface_type=interface_type,
        conversation_id=conversation_id,
        turn_id=payload.turn_id,
        user_id=user_id,
        user_name=user_name,
        processing_profile_id=selected_processing_service.service_config.id,
        model_selection=resolved_model_selection.to_json(),
    )

    entered_commit = False
    armed_lease: TurnLease | None = None

    async def _persist_failed_turn_marker(db: Database) -> None:
        if await db.message_history.has_terminal_reply_for_turn(payload.turn_id):
            return
        await persist_interrupted_marker(
            db,
            resume_payload,
            content=(
                "_Failed: an internal error occurred before the assistant could "
                "respond. Ask again if you still need it._"
            ),
        )

    async def _cleanup_failed_post_commit_launch(
        lease_to_release: TurnLease | None,
    ) -> None:
        # The prompt is already durable in the DB, so do NOT discard_turn (a
        # retry with the same turn_id must not re-run persistence). Persist a
        # terminal failure marker before publishing turn_ended (matching the
        # commit-before-turn_ended contract so history reloads and _at_rest()
        # see a finished turn), end the hub turn so the conversation never
        # wedges at 'running', and release the untracked recovery lease.
        cleanup_db = Database(request.app.state.database_engine)
        try:
            try:
                await asyncio.wait_for(
                    _persist_failed_turn_marker(cleanup_db),
                    timeout=5.0,
                )
            except Exception:
                logger.exception(
                    "Failed to persist failed-turn marker for turn %s in conv=%s",
                    payload.turn_id,
                    conversation_id,
                )
        finally:
            try:
                await hub.end_turn(
                    conversation_id,
                    turn_id=payload.turn_id,
                    status="failed",
                    error="An internal error occurred.",
                )
            except Exception:
                logger.exception(
                    "Failed to end turn %s after post-commit launch failure in conv=%s",
                    payload.turn_id,
                    conversation_id,
                )
            finally:
                if lease_registry is not None and lease_to_release is not None:
                    try:
                        await asyncio.wait_for(
                            lease_registry.release_untracked(
                                cleanup_db, lease_to_release
                            ),
                            timeout=5.0,
                        )
                    except Exception:
                        logger.warning(
                            "Failed to release untracked lease %s for turn %s",
                            lease_to_release.task_id,
                            payload.turn_id,
                            exc_info=True,
                        )

    async def _end_and_discard_uncommitted_turn() -> None:
        try:
            await hub.end_turn(
                conversation_id,
                turn_id=payload.turn_id,
                status="failed",
                error="An internal error occurred.",
            )
        finally:
            await hub.discard_turn(conversation_id, payload.turn_id)

    async def _cleanup_failed_persist() -> None:
        if not entered_commit:
            # Exception/cancellation occurred before transaction __aexit__
            # attempted commit, so rollback is guaranteed. End the turn to wake
            # any subscriber / concurrent same-id POST that saw turn_started,
            # then discard the record so retries can re-drive persistence.
            await _end_and_discard_uncommitted_turn()
            return

        # Failure or cancellation happened inside transaction.__aexit__ (during
        # commit or post-commit connection check-in). Verify whether the prompt
        # committed before deciding whether the turn_id reservation can be
        # discarded; discarding a committed turn lets a racing retry duplicate
        # the prompt and recovery lease.
        check_db = Database(request.app.state.database_engine)
        try:
            persisted = (
                await asyncio.wait_for(
                    check_db.message_history.get_user_row_by_turn_id(payload.turn_id),
                    timeout=5.0,
                )
                is not None
            )
        except BaseException:
            logger.exception(
                "Could not verify commit outcome for turn %s in conv=%s; keeping reservation",
                payload.turn_id,
                conversation_id,
            )
            try:
                await hub.end_turn(
                    conversation_id,
                    turn_id=payload.turn_id,
                    status="failed",
                    error="An internal error occurred.",
                )
            except Exception:
                logger.exception(
                    "Failed to end turn %s after uncertain commit outcome in conv=%s",
                    payload.turn_id,
                    conversation_id,
                )
            return

        if persisted:
            await _cleanup_failed_post_commit_launch(armed_lease)
            return

        await _end_and_discard_uncommitted_turn()

    async def persist_user_message() -> tuple[
        "TaintMetadata",
        "TaintMetadata",
        "TaintMetadata",
        TurnLease | None,
        list[UserQuestionRow],
    ]:
        nonlocal entered_commit, armed_lease
        user_msg_db = Database(request.app.state.database_engine)
        # Read the pre-turn history and context taint BEFORE the prompt is
        # committed. Anything failing after that write strands the prompt: the
        # retry carries the same turn_id, matches the durable idempotency branch
        # above, and returns already_complete instead of running the turn.
        # Taint-wise this ordering is also the conservative one — the prompt
        # carries empty taint, so including it could only push an older (and
        # possibly tainted) row out of the history window.
        initial_taint = await initial_turn_taint(
            user_msg_db,
            selected_processing_service,
            interface_type=interface_type,
            conversation_id=conversation_id,
            request_text=payload.prompt,
        )

        # The prompt, pending question superseding, and lease commit together:
        # a failure rolls all three back cleanly, and a committed prompt can
        # always be resumed if this process goes away mid-turn.
        superseded: list[UserQuestionRow] = []
        async with user_msg_db.transaction() as txn:
            # A message sent into a thread before its first turn has started
            # becomes that turn, so the queued run must not run as well. This
            # turn already holds the conversation in the hub, so the worker
            # cannot claim the run in the meantime.
            if pinned_thread is not None:
                await txn.delegation_runs.absorb_queued_thread_run(
                    conversation_id, datetime.now(UTC)
                )
            await txn.message_history.add_message(
                UserMessage(
                    content=payload.prompt,
                    taint_metadata=TurnTaintState.empty().to_metadata(),
                    authorship_taint_metadata=TurnTaintState.empty().to_metadata(),
                ),
                interface_type=interface_type,
                conversation_id=conversation_id,
                interface_message_id=f"temp_{payload.turn_id}",
                turn_id=payload.turn_id,
                timestamp=datetime.now(UTC),
                user_id=user_id,
                attachments=trigger_attachments,
                processing_profile_id=selected_processing_service.service_config.id,
            )
            # A direct user message supersedes any pending AskUserQuestion
            # prompts in this conversation so stale cards never linger and the
            # reviewer still sees what the user replied directly.
            superseded = await txn.user_questions.supersede_pending_for_conversation(
                conversation_id=conversation_id,
                answered_by_user_id=user_id,
                answer_text=payload.prompt,
                answered_via_interface="chat",
                answer_turn_id=payload.turn_id,
            )
            if lease_registry is not None:
                armed_lease = await lease_registry.arm(txn.tasks, resume_payload)
            entered_commit = True

        return (
            initial_taint.history,
            initial_taint.context,
            initial_taint.live,
            armed_lease,
            superseded,
        )

    try:
        (
            initial_history_taint_metadata,
            initial_context_taint_metadata,
            initial_live_taint_metadata,
            turn_lease,
            superseded_questions,
        ) = await persist_user_message()
    except BaseException:
        await _cleanup_failed_persist()
        raise

    log_turn_event(
        "user_message_saved", conversation_id=conversation_id, turn_id=payload.turn_id
    )

    # If the producer task is cancelled before its coroutine ever runs (a Stop
    # in the window before its first slice), it never persists the stopped
    # assistant marker. The hub's safety net invokes this so a refresh still
    # shows the stopped turn rather than a prompt with no reply.
    async def _persist_orphan_stopped_reply() -> None:
        await persist_stopped_reply(
            request.app.state.database_engine,
            interface_type=interface_type,
            conversation_id=conversation_id,
            turn_id=payload.turn_id,
            user_id=user_id,
            reply_text="",
            processing_profile_id=selected_processing_service.service_config.id,
            initial_history_taint_metadata=initial_history_taint_metadata,
            initial_context_taint_metadata=initial_context_taint_metadata,
            live_taint_metadata=initial_live_taint_metadata,
        )

    async def _finish_turn_launch() -> None:
        for item in superseded_questions:
            await hub.publish(
                conversation_id,
                "user_question_answered",
                turn_id=payload.turn_id,
                payload=serialize_user_question(item),
            )

        # Now that the user message is committed, ping the owner's activity stream so
        # the conversation surfaces (or bumps) in their list. Done here rather than in
        # hub.start_turn because the list endpoint only lists persisted messages — a
        # ping before this commit would have a client refetch a list that doesn't yet
        # include the conversation (and clobber any optimistic row).
        await hub.publish_activity(
            conversation_id,
            user_id=user_id,
            reason="turn_started",
        )

        launch_turn_producer(
            app_state=request.app.state,
            hub=hub,
            processing_service=selected_processing_service,
            web_chat_interface=web_chat_interface,
            confirmation_service=confirmation_service,
            confirmation_result_waiters=confirmation_result_waiters,
            attachment_registry=attachment_registry,
            conversation_id=conversation_id,
            turn_id=payload.turn_id,
            user_id=user_id,
            user_name=user_name,
            interface_type=interface_type,
            trigger_content_parts=trigger_content_parts,
            trigger_attachments=trigger_attachments,
            initial_history_taint_metadata=initial_history_taint_metadata,
            initial_context_taint_metadata=initial_context_taint_metadata,
            mid_turn_controller=mid_turn_controller,
            model_selection=resolved_model_selection,
            on_orphan_cancel=_persist_orphan_stopped_reply,
            lease_registry=lease_registry,
            lease=turn_lease,
        )

    try:
        await _finish_turn_launch()
    except BaseException:
        await _cleanup_failed_post_commit_launch(turn_lease)
        raise

    return ChatTurnResponse(
        turn_id=payload.turn_id,
        conversation_id=conversation_id,
        first_seq=turn.first_seq,
    )


async def _build_hub_sse_response(
    *,
    request: Request,
    hub: ConversationStreamHub,
    stream_key: str,
    observed_conversation_id: str,
    stream_kind: str,
    from_seq: int,
    ack_seq: int,
    follow: bool,
    event_types: str | None,
    active_turns_fn: Callable[[], Sequence[ActiveTurnInfo]],
    has_running_turn_fn: Callable[[], bool],
) -> StreamingResponse | JSONResponse:
    """Shared resumable SSE responder for conversation and subconversation hubs."""
    allowed_event_types = _parse_event_types(event_types)
    shutdown_event = _get_shutdown_event(request)
    heartbeat_interval = _get_heartbeat_interval(request)

    try:
        handle = await hub.subscribe(stream_key, from_seq=from_seq, ack_seq=ack_seq)
    except OutOfBufferError as exc:
        return JSONResponse(
            status_code=status.HTTP_410_GONE,
            content={
                "reason": "out_of_buffer",
                "requested_from_seq": exc.requested_from_seq,
                "min_available_seq": exc.min_available_seq,
                "active_turns": [
                    info.model_dump(mode="json") for info in active_turns_fn()
                ],
            },
        )

    def _drain_queue() -> list[StreamEvent]:
        """Pop everything currently sitting in the live queue, non-blocking.

        ``subscribe`` atomically splits events into the replay snapshot and the
        live queue, and ``end_turn`` flips the turn non-running while enqueuing
        ``turn_ended``. A turn that ends in the window between the snapshot and
        the running-turn check leaves its tail + ``turn_ended`` ONLY in the
        queue, so a non-follow early return must flush the queue first or it
        silently drops the reply's tail and the turn_ended frame.
        """
        drained: list[StreamEvent] = []
        while True:
            try:
                drained.append(handle.queue.get_nowait())
            except asyncio.QueueEmpty:
                break
        return drained

    async def event_generator() -> AsyncGenerator[str]:
        # NOTE: writing an event to this SSE socket is NOT proof the client read
        # and handled it. Delivery (which suppresses the disconnect push) is only
        # recorded on an *explicit* client ack — the ``ack_seq`` query param on
        # (re)subscribe or ``POST /v1/chat/ack`` after the client processes
        # turn_ended — never here on send.
        async def generate_events() -> AsyncGenerator[str]:
            # Flush the response head immediately with an initial heartbeat. An idle
            # ``follow=true`` stream's first real byte is otherwise the 30s heartbeat,
            # and the production front door (Envoy) does not forward the response
            # headers to the client until it receives that first upstream byte. iOS
            # ``URLSession.bytes`` resolves on headers, so without an immediate byte
            # the resync's stream establishment stalls until it times out (~8s) and
            # the connection indicator is stuck degraded. A ``heartbeat`` frame (not a
            # bare ``:`` comment) is used deliberately: the iOS SSE parser dispatches a
            # default ``message`` event for a comment-only frame, which would trigger a
            # spurious history/list reload on every reconnect, whereas ``heartbeat`` is
            # an explicit no-op control frame every client already ignores.
            yield "event: heartbeat\ndata: {}\n\n"
            # Replay the snapshot first; then tail live events from the queue.
            for replayed in handle.replayed_events:
                if _should_emit(replayed.type, allowed_event_types):
                    yield format_sse_event(replayed)

            # In non-follow mode, if nothing is running after the replay there
            # is nothing left to watch. Drain anything that landed in the queue
            # in the snapshot/check window (a turn that just ended leaves its
            # tail + turn_ended there) before closing, or those events are lost.
            if not follow and not has_running_turn_fn():
                for drained in _drain_queue():
                    if _should_emit(drained.type, allowed_event_types):
                        yield format_sse_event(drained)
                return

            while True:
                queue_get = asyncio.ensure_future(handle.queue.get())
                shutdown_wait = asyncio.ensure_future(shutdown_event.wait())
                try:
                    done, _pending = await asyncio.wait(
                        {queue_get, shutdown_wait},
                        timeout=heartbeat_interval,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    if not queue_get.done():
                        queue_get.cancel()
                    shutdown_wait.cancel()

                if shutdown_event.is_set():
                    # Graceful SIGTERM: close promptly so the server can drain.
                    # The client reconnects (or reloads history) once the backend
                    # is back, rather than holding a heartbeat stream open forever.
                    yield (
                        'event: stream_dropped\ndata: {"reason": "server_shutdown"}\n\n'
                    )
                    return

                if queue_get not in done:
                    # Heartbeat timeout. If the hub dropped this subscriber (its
                    # queue overflowed), tell the client to reconnect instead of
                    # silently heartbeating into a discarded subscription.
                    if not hub.is_subscribed(stream_key, handle.queue):
                        yield (
                            "event: stream_dropped\n"
                            'data: {"reason": "queue_overflow"}\n\n'
                        )
                        return
                    _notify_heartbeat_observer(request)
                    yield "event: heartbeat\ndata: {}\n\n"
                    if not follow and not has_running_turn_fn():
                        for drained in _drain_queue():
                            if _should_emit(drained.type, allowed_event_types):
                                yield format_sse_event(drained)
                        return
                    continue

                event = queue_get.result()
                if _should_emit(event.type, allowed_event_types):
                    yield format_sse_event(event)
                if (
                    event.type == "turn_ended"
                    and not follow
                    and not has_running_turn_fn()
                ):
                    return

        events = generate_events()
        try:
            async for payload_text in events:
                yield payload_text
        except asyncio.CancelledError:
            raise
        finally:
            try:
                await events.aclose()
            finally:
                # Synchronous + lock-free so it still runs when the ASGI server
                # cancels this generator on client disconnect.
                hub.unsubscribe(stream_key, handle.queue)

    return StreamingResponse(
        observed_stream(
            event_generator(),
            kind=stream_kind,
            conversation_id=observed_conversation_id,
            follow=follow,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@chat_api_router.get(
    "/v1/chat/conversations/{conversation_id}/stream", response_model=None
)
async def api_chat_conversation_stream(
    conversation_id: str,
    request: Request,
    current_user: Annotated[dict, Depends(get_current_user)],
    from_seq: int = 0,
    ack_seq: int = -1,
    follow: bool = False,
    event_types: str | None = None,
) -> StreamingResponse | JSONResponse:
    """Subscribe to a conversation's resumable event stream from ``from_seq``.

    * Replays buffered events ``>= from_seq`` then tails live ones.
    * On buffer underrun (``from_seq`` below the oldest cached seq) returns
      410 Gone with ``active_turns`` populated, so the client can render a
      "still thinking" placeholder while falling back to history reload.
    * ``ack_seq`` lets a reconnecting client tell the server it already
      received events up to that seq; the hub uses this to suppress redundant
      disconnect-push notifications.
    * ``event_types`` is an optional comma-separated allow-list (e.g.
      ``event_types=message,turn_ended``). When set, only events whose type is
      in the set are emitted — EXCEPT the lifecycle/control frames
      ``turn_ended``, ``heartbeat`` and ``stream_dropped``, which are always
      emitted so the client still knows when to stop / reload / reconnect. The
      filter applies to both replayed and live events. Follow clients that only
      reload history use this to skip the token firehose.
    * ``follow`` controls lifetime:
        - ``false`` (default): "watch my reply / resume" mode. Drain the
          buffer and stream any in-flight turn through its ``turn_ended``,
          then close once no turn is still running. This is the dominant flow
          (send-then-watch, refresh-mid-turn resume) and terminates cleanly.
        - ``true``: always-on live-updates mode. Stay open with periodic
          heartbeats so the connection also surfaces turns that start later
          (e.g. a reply triggered from another device). Clients that prefer
          a reconnect loop can keep using ``follow=false`` and re-subscribe.
    """
    user_id = await _ensure_user_owns_conversation(
        request, current_user, conversation_id, allow_new=False
    )
    hub = get_stream_hub(request)
    return await _build_hub_sse_response(
        request=request,
        hub=hub,
        stream_key=conversation_id,
        observed_conversation_id=conversation_id,
        stream_kind="conversation",
        from_seq=from_seq,
        ack_seq=ack_seq,
        follow=follow,
        event_types=event_types,
        active_turns_fn=lambda: _owned_turns(hub, conversation_id, user_id),
        has_running_turn_fn=lambda: any(
            turn.user_id == user_id and turn.status == "running"
            for turn in hub.active_turns(conversation_id)
        ),
    )


@chat_api_router.get(
    "/v1/chat/conversations/{conversation_id}/subconversations/{subconversation_id}/stream",
    response_model=None,
)
async def api_chat_subconversation_stream(
    conversation_id: str,
    subconversation_id: str,
    request: Request,
    current_user: Annotated[dict, Depends(get_current_user)],
    db_context: Annotated[Database, Depends(get_db)],
    from_seq: int = 0,
    ack_seq: int = -1,
    follow: bool = True,
    event_types: str | None = None,
) -> StreamingResponse | JSONResponse:
    """Read-only resumable SSE stream for peeking into a delegated subconversation."""
    user_id = await _ensure_user_owns_conversation(
        request, current_user, conversation_id, allow_new=False
    )
    await _ensure_subconversation_in_conversation(
        db_context, conversation_id, subconversation_id
    )
    sub_hub = get_stream_hub(request).subconversations

    def _active() -> Sequence[ActiveTurnInfo]:
        return _subconversation_turns(request, sub_hub, subconversation_id, user_id)

    return await _build_hub_sse_response(
        request=request,
        hub=sub_hub,
        stream_key=subconversation_id,
        observed_conversation_id=f"{conversation_id}/{subconversation_id}",
        stream_kind="subconversation",
        from_seq=from_seq,
        ack_seq=ack_seq,
        follow=follow,
        event_types=event_types,
        active_turns_fn=_active,
        has_running_turn_fn=lambda: any(turn.status == "running" for turn in _active()),
    )


@chat_api_router.get("/v1/chat/activity/stream", response_model=None)
async def api_chat_activity_stream(
    request: Request,
    current_user: Annotated[dict, Depends(get_current_user)],
) -> StreamingResponse:
    """Account-global stream of conversation-list change pings.

    Emits a compact ``conversation_activity`` frame whenever a conversation the
    caller owns gains new visible activity (a turn starts or ends, or a
    delegated/scheduled reply lands). The payload carries no message content —
    only the conversation id, a coarse reason, and a timestamp — so the client
    reacts by re-fetching the authoritative, ownership-filtered conversation
    list (``GET /v1/chat/conversations``). It is the live counterpart to
    pull-to-refresh: it keeps the list fresh for activity happening outside
    whichever thread the user currently has open.

    Always-on: stays open with 30s heartbeats and is resumed by the client on
    disconnect. Scoped to the caller by an exact ``user_identifier`` match; a
    missed or mis-scoped ping is harmless because the authoritative list fetch
    does the real ownership filtering.
    """
    raw_user_id = current_user.get("user_identifier")
    if not isinstance(raw_user_id, str) or not raw_user_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)

    hub = get_stream_hub(request)
    shutdown_event = _get_shutdown_event(request)
    heartbeat_interval = _get_heartbeat_interval(request)
    handle = hub.subscribe_activity(raw_user_id)

    async def event_generator() -> AsyncGenerator[str]:
        async def generate_events() -> AsyncGenerator[str]:
            # Flush the response head immediately with an initial heartbeat so a
            # buffering front door forwards the headers to the client without waiting
            # for the first real heartbeat (see the follow-stream endpoint for the
            # full rationale, including why a ``heartbeat`` frame is used rather than a
            # bare ``:`` comment). The activity stream is idle even more often than the
            # follow stream, so this matters here too.
            yield "event: heartbeat\ndata: {}\n\n"
            while True:
                queue_get = asyncio.ensure_future(handle.queue.get())
                shutdown_wait = asyncio.ensure_future(shutdown_event.wait())
                try:
                    done, _pending = await asyncio.wait(
                        {queue_get, shutdown_wait},
                        timeout=heartbeat_interval,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    if not queue_get.done():
                        queue_get.cancel()
                    shutdown_wait.cancel()

                # Deliver a ready activity event before honoring shutdown so a
                # ping that landed in the same wait cycle as a shutdown signal is
                # not dropped.
                if queue_get not in done:
                    if shutdown_event.is_set():
                        yield (
                            "event: stream_dropped\n"
                            'data: {"reason": "server_shutdown"}\n\n'
                        )
                        return
                    # Heartbeat tick. If the hub dropped this subscriber (its
                    # queue overflowed), tell the client to reconnect instead of
                    # heartbeating into a discarded subscription.
                    if not hub.is_activity_subscribed(handle.queue):
                        yield (
                            "event: stream_dropped\n"
                            'data: {"reason": "queue_overflow"}\n\n'
                        )
                        return
                    _notify_heartbeat_observer(request)
                    yield "event: heartbeat\ndata: {}\n\n"
                    continue

                activity = queue_get.result()
                payload = json.dumps({
                    "conversation_id": activity.conversation_id,
                    "reason": activity.reason,
                    "timestamp": activity.timestamp.isoformat(),
                })
                yield f"event: conversation_activity\ndata: {payload}\n\n"

        events = generate_events()
        try:
            async for payload_text in events:
                yield payload_text
        except asyncio.CancelledError:
            raise
        finally:
            try:
                await events.aclose()
            finally:
                # Synchronous + lock-free so it still runs when the ASGI server
                # cancels this generator on client disconnect.
                hub.unsubscribe_activity(handle.queue)

    return StreamingResponse(
        observed_stream(event_generator(), kind="activity"),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@chat_api_router.post("/v1/chat/ack")
async def api_chat_ack(
    payload: AckRequest,
    request: Request,
    current_user: Annotated[dict, Depends(get_current_user)],
) -> AckResponse:
    """Record a client acknowledgement of received events.

    Used by clients that want explicit push suppression without keeping an
    SSE stream open: send the highest received seq after handling a notify
    push, and the hub will mark any covered turn as delivered.
    """
    await _ensure_user_owns_conversation(
        request, current_user, payload.conversation_id, allow_new=False
    )
    hub = get_stream_hub(request)
    await hub.ack_conversation(payload.conversation_id, payload.ack_seq)
    return AckResponse(ok=True)


@chat_api_router.post("/v1/chat/turns/{turn_id}/cancel")
async def api_chat_cancel_turn(
    turn_id: str,
    payload: ChatTurnCancelRequest,
    request: Request,
    current_user: Annotated[dict, Depends(get_current_user)],
) -> ChatTurnCancelResponse:
    """Stop a running turn (the web "Stop generating" button).

    Graceful-then-hard, mirroring Telegram's ``/interrupt``: request a
    cooperative interrupt (so the loop halts cleanly at its next boundary and
    the turn is marked ``cancelled``), then cancel the producer task to also
    interrupt a long in-flight LLM/tool call. Idempotent: cancelling an
    already-finished turn is a no-op that echoes the terminal status.
    """
    await _ensure_user_owns_conversation(
        request, current_user, payload.conversation_id, allow_new=False
    )
    hub = get_stream_hub(request)
    turn = hub.get_turn(payload.conversation_id, turn_id)
    if turn is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    running = turn.status == "running"

    if running:
        # Request a cooperative interrupt first so the producer resolves the turn
        # to 'cancelled' (not 'failed') when the CancelledError surfaces.
        controller = turn.mid_turn_controller
        if isinstance(controller, WebMidTurnController):
            controller.request_interrupt()
        if turn.task is not None and not turn.task.done():
            turn.task.cancel()

    # Reject any tool confirmations this turn was waiting on. Cancelling the
    # producer task unblocks the in-memory waiter but leaves the durable
    # confirmation request 'pending' — the pending-confirmations UI could still
    # approve it later, enqueueing a state-changing tool with no turn left to
    # receive the result. This runs on the already-finished path too so a retry
    # after a transient failure re-attempts; a failure to fully secure the turn
    # propagates (503) rather than reporting a clean stop.
    # Reject under the turn's OWNER (turn.user_id), not the caller's raw
    # identifier: confirmations were targeted at whoever started the turn, and
    # the same canonical user may be cancelling through a different raw identity
    # (the ownership check above already authorized them).
    await _reject_pending_confirmations_for_turn(
        request,
        turn_id=turn_id,
        user_id=turn.user_id,
    )

    if not running:
        return ChatTurnCancelResponse(
            turn_id=turn_id,
            conversation_id=payload.conversation_id,
            status=turn.status,
            already_complete=True,
        )
    return ChatTurnCancelResponse(
        turn_id=turn_id,
        conversation_id=payload.conversation_id,
        status="cancelling",
    )


async def _reject_pending_confirmations_for_turn(
    request: Request,
    *,
    turn_id: str,
    user_id: str,
) -> None:
    """Reject the cancelled turn's still-pending durable tool confirmations.

    Since Stop's safety relies on this, a confirmation we cannot reject (or a
    failure to even list them) raises 503 so the caller retries rather than
    treating the turn as safely stopped.
    """
    confirmation_service = _get_confirmation_service(request)
    try:
        db = Database(request.app.state.database_engine)
        user_row = await db.message_history.get_user_row_by_turn_id(turn_id)
        if user_row is None:
            return
        unrejected = await confirmation_service.withdraw_pending_for_messages(
            user_id=user_id,
            source_message_internal_ids={user_row["internal_id"]},
            interface="web",
        )
    except Exception as exc:
        logger.warning(
            "Failed to list pending confirmations for cancelled turn=%s",
            turn_id,
            exc_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Could not verify the stopped turn's tool confirmations; retry.",
        ) from exc

    if unrejected:
        # Some state-changing confirmation is still approvable; don't report a
        # clean stop. The producer is already cancelled, so a retry only re-runs
        # this rejection (idempotent) until it succeeds.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Could not reject all of the stopped turn's tool confirmations; retry.",
        )


async def _publish_steer_queued_if_pending(
    hub: ConversationStreamHub,
    conversation_id: str,
    turn: TurnRecord,
    controller: WebMidTurnController,
    user_input: MidTurnUserInput,
) -> int | None:
    """Publish a ``steer_queued`` event if ``user_input`` is still queued on a running turn.

    Uses the ``prompt`` field (not ``content``) so clients that predate
    ``steer_queued`` never mistake it for assistant reply text.
    """
    if turn.status != "running" or not controller.is_pending(user_input):
        return None
    event_payload: dict[str, str] = {
        "type": "steer_queued",
        "prompt": user_input.content,
    }
    if user_input.interface_message_id is not None:
        event_payload["input_id"] = user_input.interface_message_id
    event = await hub.publish(
        conversation_id,
        "steer_queued",
        turn_id=turn.turn_id,
        payload=event_payload,
    )
    return event.seq


@chat_api_router.post("/v1/chat/turns/{turn_id}/steer")
async def api_chat_steer_turn(
    turn_id: str,
    payload: ChatTurnSteerRequest,
    request: Request,
    current_user: Annotated[dict, Depends(get_current_user)],
) -> ChatTurnSteerResponse:
    """Inject a steering message into a running turn without restarting it.

    The message is queued on the turn's controller; the LLM loop drains it after
    the next tool round and appends it to the model's messages as a user
    message stamped with its send time. Returns 409 if the turn has already finished or is not
    steerable, so the client can fall back to starting a new turn.
    """
    await _ensure_user_owns_conversation(
        request, current_user, payload.conversation_id, allow_new=False
    )
    hub = get_stream_hub(request)
    turn = hub.get_turn(payload.conversation_id, turn_id)
    if turn is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    if payload.input_id is not None and payload.input_id in turn.accepted_steer_inputs:
        # A retry of a submission this turn already accepted, arriving after it
        # finished. Answering 409 would send the client down the resend path and
        # repeat an instruction the turn has already acted on. It gets the floor
        # the original request was told, not the current head: the turn may have
        # published this message's echo since, and a client replaying from the
        # head would start after the very event it is waiting for.
        return ChatTurnSteerResponse(
            turn_id=turn_id,
            conversation_id=payload.conversation_id,
            accepted=True,
            queued_after_seq=turn.accepted_steer_inputs[payload.input_id],
        )
    controller = turn.mid_turn_controller
    if turn.status != "running":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Turn is not running; start a new turn instead.",
            headers={"X-Steer-Error-Code": "turn_not_running"},
        )
    if not isinstance(controller, WebMidTurnController):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Turn is running but cannot be steered; wait for it to finish.",
            headers={"X-Steer-Error-Code": "turn_not_steerable"},
        )

    # Read the stream head BEFORE queueing, so the floor is conservative: the
    # echo of this message is published strictly after it, while every event
    # already on the stream sits at or below it.
    queued_after_seq = hub.latest_seq(payload.conversation_id)
    user_input = MidTurnUserInput(
        content=payload.prompt,
        user_name=user_display_name(current_user),
        interface_message_id=payload.input_id,
    )
    queued = await controller.add_input(user_input)
    if queued and turn.status == "running":
        published_seq = await _publish_steer_queued_if_pending(
            hub, payload.conversation_id, turn, controller, user_input
        )
        if published_seq is not None:
            queued_after_seq = published_seq
    if payload.input_id is not None and turn.status == "running":
        # Recorded on the turn, which outlives the controller, so a retry that
        # arrives after the turn ends is still recognised as already delivered.
        # setdefault, not assignment: a retry the controller deduped must keep
        # the floor its first attempt was given.
        #
        # Re-checked after the enqueue, because the producer can finish between
        # the status check above and this point — the message then sits on a
        # controller nobody will drain. Recording it anyway would have a later
        # retry told "delivered" for something that will never be acted on;
        # leaving it unrecorded lets that retry take the 409 that starts a new
        # turn. This narrows the window rather than closing it: a turn can also
        # be inside its final, tool-free iteration, past the drain but not yet
        # ended. The client's un-echoed-steer recovery is the guarantee there,
        # which is why an echo — not this 200 — is what settles a submission.
        turn.accepted_steer_inputs.setdefault(payload.input_id, queued_after_seq)
    if not queued:
        # A retry that raced the turn rather than outliving it: the controller
        # is still live and had already taken this submission. Answering 200
        # without queueing it again is what the client is asking for — it is
        # retrying because the first response was lost, not because it wants to
        # say the same thing twice.
        logger.info(
            "Steer input %s already queued for turn %s; not queueing it again",
            payload.input_id,
            turn_id,
        )
    return ChatTurnSteerResponse(
        turn_id=turn_id,
        conversation_id=payload.conversation_id,
        accepted=True,
        queued_after_seq=queued_after_seq,
    )


ApprovingInterface = Literal["web", "ios", "telegram"]


class ToolConfirmationRequest(BaseModel):
    """Request to confirm or reject a tool execution."""

    request_id: str = Field(..., description="Confirmation request ID")
    approved: bool = Field(..., description="Whether the tool execution is approved")
    conversation_id: str | None = Field(
        None, description="Optional conversation ID for validation"
    )
    approving_interface: ApprovingInterface = Field(
        "web",
        description="Interface that submitted the approval or rejection.",
    )


class ToolConfirmationResponse(BaseModel):
    """Response for tool confirmation request."""

    success: bool = Field(
        ..., description="Whether the confirmation was processed successfully"
    )
    message: str | None = Field(None, description="Optional status message")


class PendingToolConfirmation(BaseModel):
    """Pending durable tool confirmation visible to the current user."""

    request_id: str = Field(..., description="Confirmation request ID")
    tool_name: str = Field(..., description="Tool awaiting approval")
    tool_call_id: str | None = Field(None, description="Associated LLM tool call ID")
    confirmation_prompt: str = Field(..., description="Prompt shown to the user")
    # ast-grep-ignore: no-dict-any - Tool arguments vary per tool and cannot be statically typed
    args: dict[str, Any] = Field(..., description="Tool arguments awaiting approval")
    created_at: datetime = Field(..., description="Request creation timestamp")
    expires_at: datetime = Field(..., description="Request expiration timestamp")
    timeout_seconds: float = Field(
        ..., description="Seconds from creation until expiration"
    )
    time_remaining_seconds: float = Field(
        ..., description="Seconds from response generation until expiration"
    )
    origin_interface_type: str | None = Field(
        None, description="Interface the request originated from, if known"
    )
    conversation_id: str | None = Field(
        None, description="Conversation the request originated from, if known"
    )


class PendingToolConfirmationsResponse(BaseModel):
    """Response containing pending durable tool confirmations."""

    confirmations: list[PendingToolConfirmation] = Field(
        ..., description="Pending confirmations for the current user"
    )


class ToolConfirmationDetail(BaseModel):
    """A single durable tool confirmation, including its current status.

    Unlike :class:`PendingToolConfirmation`, this is returned regardless of status so a client (for
    example the iOS confirmation modal opened from a push notification) can render the request even
    when it has already been approved, rejected, or expired.
    """

    request_id: str = Field(..., description="Confirmation request ID")
    tool_name: str = Field(..., description="Tool awaiting approval")
    tool_call_id: str | None = Field(None, description="Associated LLM tool call ID")
    confirmation_prompt: str = Field(..., description="Prompt shown to the user")
    # ast-grep-ignore: no-dict-any - Tool arguments vary per tool and cannot be statically typed
    args: dict[str, Any] = Field(..., description="Tool arguments awaiting approval")
    status: str = Field(
        ..., description="Current status: pending, approved, rejected, or expired"
    )
    created_at: datetime = Field(..., description="Request creation timestamp")
    expires_at: datetime = Field(..., description="Request expiration timestamp")
    time_remaining_seconds: float = Field(
        ..., description="Seconds from response generation until expiration"
    )


class ModelTierSummary(BaseModel):
    """One intelligence level a profile can be run at, as a client shows it."""

    id: str = Field(..., description="Tier identifier, as sent in model_tier")
    label: str = Field(
        ..., description="User-facing name for the tier; falls back to its id"
    )
    description: str | None = Field(
        None, description="One line on when this tier is worth its cost"
    )


class ServiceProfile(BaseModel):
    """Information about an available service profile."""

    id: str = Field(..., description="Profile identifier")
    description: str = Field(..., description="Profile description")
    llm_model: str | None = Field(None, description="LLM model used by this profile")
    model_tiers: list[ModelTierSummary] = Field(
        default_factory=list,
        description=(
            "Tiers this profile may be run at, in configured order. Empty for a "
            "profile pinned to one model, which is how a client knows to offer "
            "no intelligence control for it."
        ),
    )
    model_presets: list[ModelTierSummary] = Field(
        default_factory=list,
        description=(
            "Specific models this profile may also be run on, in configured "
            "order: exact-model presets with no fallback, so a turn sent with "
            "one as its model_tier is answered by that model or fails visibly. "
            "Kept apart from model_tiers because they are not capability "
            "levels; a client offers them out of the way of the tier choice."
        ),
    )
    default_model_tier: str | None = Field(
        default=None,
        description=(
            "The tier used when the request names none. Null for a pinned profile."
        ),
    )
    model_selection: Literal["explicit", "auto"] = Field(
        default="explicit",
        description=(
            "Whether a request that names no tier runs on default_model_tier "
            "('explicit') or has one chosen for it per request ('auto'). "
            "Reports effective behaviour: a profile configured for Auto while "
            "the deployment's routing is in shadow mode reads as 'explicit', "
            "because that is what its requests do."
        ),
    )
    available_tools: list[str] = Field(
        default_factory=list, description="Available tools for this profile"
    )
    enabled_mcp_servers: list[str] = Field(
        default_factory=list, description="Enabled MCP servers"
    )
    delegation_only: bool = Field(
        default=False,
        description="If true, this profile is a remote delegation target and cannot be used for direct chat",
    )
    user_selectable: bool = Field(
        default=False,
        description=(
            "Whether a profile picker should offer this profile. False for "
            "internal profiles, which are listed so a client can still name "
            "one recorded on a past message. The default profile is always true."
        ),
    )
    receives_household_context: bool = Field(
        default=False,
        description=(
            "Whether Home conversation turns may enter this profile. A client "
            "offers 'Continue in a thread' with context, and 'Move to thread...' "
            "into a thread, only on a profile where this is true; elsewhere the "
            "server refuses them with 409"
        ),
    )
    has_browser_view: bool = Field(
        default=False,
        description=(
            "Whether this profile drives a local or remote browser that emits "
            "live viewport screenshots."
        ),
    )


class ProfilesResponse(BaseModel):
    """Response containing available service profiles."""

    profiles: list[ServiceProfile] = Field(
        ..., description="List of available service profiles"
    )
    default_profile_id: str = Field(..., description="ID of the default profile")


async def _thread_for(
    request: Request, conversation_id: str
) -> ConversationThread | None:
    """The thread record for a conversation, or None if it is not a thread."""
    db_context = Database(request.app.state.database_engine)
    return await db_context.conversation_threads.get_thread(conversation_id)


async def _is_home(request: Request, conversation_id: str) -> bool:
    """Whether a conversation is a Home, which always runs on the default profile.

    History is partitioned by profile, so a Home turn on any other profile would
    not see Home's history. Choosing another profile from Home starts a thread.
    """
    db_context = Database(request.app.state.database_engine)
    return await db_context.conversation_threads.is_home(conversation_id)


def _thread_profile(request: Request, thread: ConversationThread) -> ProcessingService:
    """The profile a thread runs on, whatever the request names.

    A turn in a thread runs on the thread's profile and under its interface:
    history is partitioned by both, so a turn under any other would not see the
    request the thread was started with. Callers resolve this before looking at
    the requested profile at all, so a stale selection on the client can
    neither redirect nor refuse a thread's turn.
    """
    registry = getattr(request.app.state, "processing_services", {})
    pinned = registry.get(thread.profile_id)
    if not isinstance(pinned, ProcessingService):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"This thread runs on profile '{thread.profile_id}', which is "
                "not available."
            ),
        )
    return pinned


def _select_processing_service(
    request: Request,
    payload: ChatPromptRequest,
    default_processing_service: ProcessingService,
    conversation_id: str,
) -> ProcessingService:
    """The service a REST send runs under: ``payload.profile_id`` or the default.

    A remote delegation-only profile is a 400; an unknown profile id falls back
    to the default profile with a warning.
    """
    profile_id_requested = payload.profile_id
    if not profile_id_requested:
        logger.info(
            f"API chat request (no profile_id specified). Using default profile: '{default_processing_service.service_config.id}'. Conversation ID: {conversation_id}, Prompt: '{payload.prompt[:100]}...'"
        )
        return default_processing_service

    logger.info(
        f"API chat request for profile_id: '{profile_id_requested}'. Conversation ID: {conversation_id}, Prompt: '{payload.prompt[:100]}...'"
    )
    processing_services_registry = getattr(request.app.state, "processing_services", {})
    candidate = processing_services_registry.get(profile_id_requested)
    if candidate and candidate.kind == "remote":
        raise HTTPException(
            status_code=400,
            detail=f"Profile '{profile_id_requested}' is a remote delegation-only profile and cannot be used for direct chat.",
        )
    if candidate:
        logger.info(
            f"Using ProcessingService for profile_id: '{profile_id_requested}'."
        )
        return candidate
    logger.warning(
        f"Profile_id '{profile_id_requested}' not found in registry. Falling back to default profile: '{default_processing_service.service_config.id}'."
    )
    return default_processing_service


async def _tool_calls_for_response(
    db_context: Database, interface_type: str, conversation_id: str
) -> list[ToolCallResponseItem] | None:
    """Tool calls from the most recent assistant message that made any.

    The repository returns typed messages without database metadata, so the
    reply's own row cannot be matched by internal id; the newest assistant
    message with tool calls stands in for it.
    """
    recent_messages = await db_context.message_history.get_recent(
        interface_type=interface_type,
        conversation_id=conversation_id,
        limit=5,
        max_age=timedelta(minutes=5),
    )
    assistant_msg = next(
        (
            msg
            for msg in reversed(recent_messages)
            if isinstance(msg, AssistantMessage) and msg.tool_calls
        ),
        None,
    )
    if assistant_msg is None or not assistant_msg.tool_calls:
        return None
    return [serialize_tool_call(tc) for tc in assistant_msg.tool_calls]


async def latest_reply(
    request: Request,
    current_user: Mapping[str, object],
    db_context: Database,
    conversation_id: str,
    *,
    interface_type: str,
) -> str | None:
    """The assistant's reply to the latest user message in ``conversation_id``.

    ``None`` when the latest user message has no text reply after it: the turn
    is still running, or ended without one. Raises the same 404 as the other
    conversation endpoints for a conversation the caller does not own.
    """
    await _ensure_user_owns_conversation(
        request, current_user, conversation_id, allow_new=False
    )
    # Not get_recent: it drops messages older than a day, and a reply collected
    # the next day is still the reply.
    (
        rows,
        _has_more_before,
        _has_more_after,
    ) = await db_context.message_history.get_conversation_messages_paginated(
        conversation_id, limit=50, include_subconversations=False
    )
    reply: str | None = None
    for row in rows:
        if row.get("interface_type") != interface_type:
            continue
        content = row.get("content")
        if row.get("role") == "user":
            reply = None
        elif row.get("role") == "assistant" and isinstance(content, str) and content:
            reply = content
    return reply


async def run_non_streaming_turn(
    request: Request,
    current_user: Mapping[str, object],
    db_context: Database,
    payload: ChatPromptRequest,
    *,
    processing_service: ProcessingService,
    web_chat_interface: "WebChatInterface",
    initial_taint_sources: Sequence[TaintSource] = (),
) -> ChatMessageResponse:
    """Run one complete non-streaming turn and return the reply.

    Shared by ``POST /v1/chat/send_message`` and the MCP adapter's
    ``ask_family_assistant`` tool, so both inherit conversation ownership, turn
    idempotency, model tier resolution, the one-turn-per-conversation
    reservation and durable deferred confirmations. Failures are raised as
    ``HTTPException`` (404 for a conversation the caller does not own, 409 for a
    conversation with a turn in flight, 400 for a tier the profile refuses);
    callers that are not HTTP endpoints translate them.

    ``initial_taint_sources`` is the trust the prompt text arrives with beyond
    that of the authenticated user, for callers that are machines acting for
    the user rather than the user themselves.
    """
    conversation_id = payload.conversation_id or str(uuid.uuid4())
    acting_user_id = str(current_user["user_identifier"])

    # Enforce conversation ownership before processing: a client may not post
    # into a conversation that already belongs to another user (404, not 403).
    user_id = await _ensure_user_owns_conversation(
        request, current_user, conversation_id, allow_new=True
    )

    # turn_id idempotency (minimal): the client may supply a UUID so a retried
    # /send_message returns the already-persisted reply instead of re-driving
    # the LLM and double-persisting. Mirrors /turns — in-memory hub fast path
    # plus durable DB fallback. The hub turn taken below is the reservation, not
    # the idempotency record: it is discarded when the send ends, so a turn that
    # produced a reply is recognised from the database rather than from memory.
    response_turn_id = payload.turn_id or str(uuid.uuid4())
    hub = get_stream_hub(request)
    if payload.turn_id is not None:
        existing_turn = hub.get_turn(conversation_id, payload.turn_id)
        if existing_turn is not None and existing_turn.user_id != user_id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
        existing_user_row = await db_context.message_history.get_user_row_by_turn_id(
            payload.turn_id
        )
        if existing_user_row is not None and (
            existing_user_row.get("conversation_id") != conversation_id
            or existing_user_row.get("user_id") != user_id
        ):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
        # A moved turn's reply is in a thread now; the marker left here, under
        # the turn's id, is what a retry is answered with.
        await turn_was_moved_out(db_context, conversation_id, payload.turn_id)
        existing_response = await _existing_send_message_response(
            db_context, conversation_id, payload.turn_id
        )
        if existing_response is not None:
            return existing_response

    resolved_model_selection = resolve_requested_model_tier(
        processing_service, payload.model_tier
    )

    # One turn at a time per conversation: hold the same hub reservation the
    # streaming path takes, so a non-streaming send (an iOS App Intent, Siri, or
    # an API client) cannot drive a second LLM loop over a history a running turn
    # is still writing to. Rivals in either direction get the same 409.
    async with _reserve_non_streaming_turn(
        hub, conversation_id, turn_id=response_turn_id, user_id=user_id
    ) as reservation:
        trigger_content_parts: list[ContentPartDict] = [
            {"type": "text", "text": payload.prompt}  # type: ignore[typeddict-item]  # Runtime dict matches TypedDict structure
        ]
        trigger_attachments: list[MessageAttachmentMetadata] | None = None

        if payload.attachments:
            # Only get attachment registry when we actually have attachments
            attachment_registry = await get_attachment_registry(request)
            (
                trigger_content_parts,
                trigger_attachments,
            ) = await _process_user_attachments(
                payload,
                conversation_id,
                attachment_registry,
                db_context,
                acting_user_id,
            )

        interface_type = payload.interface_type or "api"

        # user_name surfaces in the system prompt and message history, so derive it
        # from the authenticated user rather than a generic placeholder.
        user_name_for_api = user_display_name(current_user)

        # Get chat_interfaces registry from app state for cross-interface messaging
        chat_interfaces = getattr(request.app.state, "chat_interfaces", None)
        confirmation_ui_managers = getattr(
            request.app.state,
            "confirmation_ui_managers",
            None,
        )

        # Non-streaming callers (e.g. iOS App Intents / Siri) cannot wait on a live
        # confirmation channel, so a tool needing approval records a durable pending
        # confirmation the user can approve later from another client (the
        # confirmation service push-notifies them). The deferred tool result tells
        # the model the action is awaiting approval so the reply reflects that.
        api_confirmation_service = _get_confirmation_service(request)

        async def api_confirmation_callback(
            interface_type: str,
            conversation_id: str,
            turn_id: str | None,
            tool_name: str,
            call_id: str,
            # ast-grep-ignore: no-dict-any - Tool arguments vary per tool and cannot be statically typed
            tool_args: dict[str, Any],
            timeout_seconds: float,
            context: ToolExecutionContext,
        ) -> ConfirmationOutcome:
            taint_state_json = (
                context.taint_tracker.snapshot().to_metadata()
                if context.taint_tracker is not None
                else None
            )
            durable = await create_durable_confirmation(
                confirmation_service=api_confirmation_service,
                db_context=context.db_context,
                target_user_id=acting_user_id,
                tool_name=tool_name,
                tool_call_id=call_id,
                tool_args=tool_args,
                confirmation_prompt=await render_tool_confirmation(
                    tool_name, tool_args, context
                ),
                timeout_seconds=timeout_seconds,
                turn_id=turn_id,
                now=datetime.now(UTC),
                processing_profile_id=context.processing_profile_id,
                origin_interface_type=context.interface_type,
                origin_conversation_id=context.conversation_id,
                origin_subconversation_id=context.subconversation_id,
                taint_state_json=taint_state_json,
                tool_call_review_authorization=(context.tool_call_review_authorization),
            )
            durable_request = durable.request
            return ConfirmationOutcome(
                kind="completed",
                result=(
                    f"I've requested your approval to run '{tool_name}' "
                    f"(request {durable_request['id']}). {NOT_RUN_YET_NOTE} — approve it "
                    "from your pending confirmations to continue."
                ),
            )

        result = await processing_service.handle_chat_interaction(
            db_context=db_context,
            interface_type=interface_type,
            conversation_id=conversation_id,
            trigger_content_parts=trigger_content_parts,
            trigger_interface_message_id=None,  # API prompts don't have a prior interface ID
            user_name=user_name_for_api,
            user_id=acting_user_id,
            replied_to_interface_id=None,  # payload.replied_to_message_id is not available on ChatPromptRequest
            chat_interface=web_chat_interface,  # Use WebChatInterface for message delivery
            chat_interfaces=chat_interfaces,  # Pass all registered chat interfaces
            confirmation_ui_managers=confirmation_ui_managers,
            request_confirmation_callback=DeferredConfirmationCallbackAdapter(
                api_confirmation_callback
            ),
            trigger_attachments=trigger_attachments,
            turn_id=response_turn_id,  # Persist under the (idempotency) turn_id
            model_selection=resolved_model_selection,
            initial_taint_sources=initial_taint_sources or None,
        )

        if result.error_traceback:
            logger.error(
                f"Error processing API chat request for Conversation ID {conversation_id}: {result.error_traceback}"
            )
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Error processing request: {result.error_traceback if getattr(request.app.state, 'debug_mode', False) else 'An internal error occurred.'}",
            )

        tool_calls_response = None
        if result.assistant_message_internal_id:
            tool_calls_response = await _tool_calls_for_response(
                db_context, interface_type, conversation_id
            )

        # A follower of this conversation learns about the reply from the
        # reservation's ``turn_ended``, published as the ``async with`` exits:
        # the web and iOS follow-streams treat it exactly as they treat the
        # content-free ``message`` nudge — refetch history, refresh the
        # conversation list, ack the seq — and ``end_turn`` broadcasts the
        # account-global activity ping alongside it. Publishing a ``message``
        # nudge here as well would have every connected client fetch history and
        # the conversation list twice per send.
        reservation.mark_complete()
        return ChatMessageResponse(
            reply=result.text_reply,
            conversation_id=conversation_id,
            turn_id=response_turn_id,
            attachments=trigger_attachments,
            tool_calls=tool_calls_response,
        )


@chat_api_router.post("/v1/chat/send_message")  # Path relative to the prefix in api.py
async def api_chat_send_message(
    payload: ChatPromptRequest,
    request: Request,  # To access app.state for config and service registry
    current_user: Annotated[dict, Depends(get_current_user)],
    default_processing_service: Annotated[
        ProcessingService, Depends(get_processing_service)
    ],
    db_context: Annotated[Database, Depends(get_db)],
    web_chat_interface: Annotated["WebChatInterface", Depends(get_web_chat_interface)],
) -> ChatMessageResponse:
    """
    Receives a user prompt via API, processes it using the specified or default
    ProcessingService, and returns the assistant's reply.
    """
    conversation_id = payload.conversation_id or str(uuid.uuid4())
    thread = await _thread_for(request, conversation_id)
    if thread is not None:
        selected_processing_service = _thread_profile(request, thread)
        payload = payload.model_copy(
            update={
                "conversation_id": conversation_id,
                "interface_type": thread.interface_type,
            }
        )
    elif await _is_home(request, conversation_id):
        selected_processing_service = default_processing_service
        payload = payload.model_copy(update={"conversation_id": conversation_id})
    else:
        selected_processing_service = _select_processing_service(
            request, payload, default_processing_service, conversation_id
        )
        payload = payload.model_copy(update={"conversation_id": conversation_id})
    return await run_non_streaming_turn(
        request,
        current_user,
        db_context,
        payload,
        processing_service=selected_processing_service,
        web_chat_interface=web_chat_interface,
    )


async def caller_owner_user_ids(
    resolver: UserIdentityResolver | None, db_context: Database, raw_user_id: str
) -> set[str]:
    """Every stored owner id that canonicalizes to the caller's identity.

    The configured aliases (own id plus Telegram/OIDC ids), widened by
    canonicalizing every distinct stored owner id so historical un-normalized
    forms (mixed case, padded ``Name <email>``) attribute exactly as the old
    canonicalize-then-compare post-filter did.
    """
    if resolver is None:
        return {raw_user_id}
    owner_user_ids = resolver.owner_ids_canonicalizing_to(raw_user_id)
    stored_owner_ids = (
        await db_context.message_history.list_distinct_user_message_owner_ids()
    )
    return owner_user_ids | {
        stored_id
        for stored_id in stored_owner_ids
        if resolver.canonicalize_owner_id(stored_id) == raw_user_id
    }


@chat_api_router.get("/v1/chat/conversations")
async def get_conversations(
    request: Request,
    current_user: Annotated[dict, Depends(get_current_user)],
    db_context: Annotated[Database, Depends(get_db)],
    limit: int = 20,
    offset: int = 0,
    interface_type: str | None = None,
    conversation_id: str | None = None,
    date_from: str | None = None,  # Expected as YYYY-MM-DD string
    date_to: str | None = None,  # Expected as YYYY-MM-DD string
    q: str | None = None,
    kind: Literal["ordinary"] | None = None,
    include_count: bool = True,
) -> ConversationListResponse:
    """
    Get a list of chat conversations for the web interface.

    Filtered to conversations the current user owns, using the same identity-
    aware, sole-canonical-owner predicate as ``GET /messages`` and
    ``GET /stream`` (see ``_ensure_user_owns_conversation``). This keeps the
    History list and the per-conversation open consistent: the UI never lists a
    conversation it then 404s on opening.

    Args:
        limit: Maximum number of conversations to return
        offset: Number of conversations to skip for pagination
        interface_type: Filter by interface type (web, telegram, api, email)
        conversation_id: Filter by specific conversation ID
        date_from: Filter conversations with messages after this date (YYYY-MM-DD)
        date_to: Filter conversations with messages before this date (YYYY-MM-DD)
        kind: ``ordinary`` leaves out Homes and threads, which a client lists
            separately
        include_count: ``false`` skips computing ``count`` (returned as null).
            A client that pages until it gets fewer than ``limit`` rows does
            not need it, and for a common search term it costs more than the
            page.

    Returns:
        List of conversation summaries the caller owns, with metadata
    """
    raw_user_id = current_user.get("user_identifier")
    if not isinstance(raw_user_id, str) or not raw_user_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)
    resolver = get_user_identity_resolver(request)

    # Parse date strings to datetime objects
    date_from_dt = None
    date_to_dt = None

    if date_from:
        try:
            date_from_dt = datetime.strptime(date_from, "%Y-%m-%d").replace(tzinfo=UTC)
        except ValueError as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid date_from format: '{date_from}'. Expected YYYY-MM-DD format.",
            ) from e

    if date_to:
        try:
            # Set to end of day to include all messages from the target date
            date_to_dt = datetime.strptime(date_to, "%Y-%m-%d").replace(tzinfo=UTC)
            date_to_dt = date_to_dt.replace(
                hour=23, minute=59, second=59, microsecond=999999
            )
        except ValueError as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid date_to format: '{date_to}'. Expected YYYY-MM-DD format.",
            ) from e

    # Restrict to conversations the caller solely (canonically) owns *in the query
    # itself*, so both the returned page AND ``count`` are ownership-filtered. A
    # Python post-filter would leave ``count`` promising conversations the client
    # can never page through, producing short/empty non-final pages that a client
    # stopping on an empty page treats as the end of the list. The caller's
    # equivalence set is every stored owner id that canonicalizes to its identity:
    # the configured aliases (own id plus Telegram/OIDC ids), widened by
    # canonicalizing every distinct stored owner id so historical un-normalized
    # forms (mixed case, padded ``Name <email>``) attribute exactly as the old
    # canonicalize-then-compare post-filter did.
    owner_user_ids = await caller_owner_user_ids(resolver, db_context, raw_user_id)

    summaries, total = await db_context.message_history.get_conversation_summaries(
        interface_type=interface_type,
        limit=limit,
        offset=offset,
        conversation_id=conversation_id,
        date_from=date_from_dt,
        date_to=date_to_dt,
        include_subconversations=False,
        owner_user_ids=owner_user_ids,
        search_query=q,
        ordinary_only=kind == "ordinary",
        include_count=include_count,
    )
    kinds = await db_context.conversation_threads.kinds_for([
        summary["conversation_id"] for summary in summaries
    ])

    conversations = [
        ConversationSummary(
            conversation_id=summary["conversation_id"],
            last_message=summary["last_message"],
            summary=summary["summary"],
            last_timestamp=summary["last_timestamp"],
            message_count=summary["message_count"],
            match_excerpt=summary["match_excerpt"],
            kind=kinds.get(summary["conversation_id"], "conversation"),
        )
        for summary in summaries
    ]

    return ConversationListResponse(
        conversations=conversations,
        count=total,
    )


@chat_api_router.get(
    "/v1/chat/conversations/{conversation_id}/share",
)
async def get_conversation_share_status(
    conversation_id: str,
    request: Request,
    current_user: Annotated[dict, Depends(get_current_user)],
    db_context: Annotated[Database, Depends(get_db)],
) -> ConversationShareStatusResponse:
    """Return share status to the authenticated conversation owner."""
    await _ensure_user_owns_persisted_conversation(
        request, current_user, conversation_id
    )
    share = await db_context.conversation_shares.get_by_conversation(conversation_id)
    return ConversationShareStatusResponse(active=share is not None)


@chat_api_router.post(
    "/v1/chat/conversations/{conversation_id}/share",
)
async def create_conversation_share(
    conversation_id: str,
    request: Request,
    current_user: Annotated[dict, Depends(get_current_user)],
    db_context: Annotated[Database, Depends(get_db)],
) -> ConversationShareResponse:
    """Rotate and return a read-only share link for the conversation owner."""
    owner_user_id = await _ensure_user_owns_persisted_conversation(
        request, current_user, conversation_id
    )
    token = secrets.token_urlsafe(32)
    await db_context.conversation_shares.rotate(
        conversation_id, owner_user_id, _share_token_hash(token)
    )
    return ConversationShareResponse(share_url=f"/shared/conversations/{token}")


@chat_api_router.delete(
    "/v1/chat/conversations/{conversation_id}/share",
    status_code=status.HTTP_204_NO_CONTENT,
    response_model=None,
)
async def revoke_conversation_share(
    conversation_id: str,
    request: Request,
    current_user: Annotated[dict, Depends(get_current_user)],
    db_context: Annotated[Database, Depends(get_db)],
) -> Response:
    """Revoke the active read-only share as the conversation owner."""
    await _ensure_user_owns_persisted_conversation(
        request, current_user, conversation_id
    )
    await db_context.conversation_shares.revoke(conversation_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@chat_api_router.get(
    "/v1/chat/conversations/{conversation_id}/messages/{message_id}/share",
)
async def get_message_share_status(
    conversation_id: str,
    message_id: int,
    request: Request,
    current_user: Annotated[dict, Depends(get_current_user)],
    db_context: Annotated[Database, Depends(get_db)],
) -> ConversationShareStatusResponse:
    """Return one message's share status to the conversation owner."""
    await _ensure_user_owns_persisted_conversation(
        request, current_user, conversation_id
    )
    await _shareable_message_row(db_context, conversation_id, message_id)
    share = await db_context.conversation_shares.get_by_message(message_id)
    return ConversationShareStatusResponse(active=share is not None)


@chat_api_router.post(
    "/v1/chat/conversations/{conversation_id}/messages/{message_id}/share",
)
async def create_message_share(
    conversation_id: str,
    message_id: int,
    request: Request,
    current_user: Annotated[dict, Depends(get_current_user)],
    db_context: Annotated[Database, Depends(get_db)],
) -> ConversationShareResponse:
    """Rotate and return a read-only link to one message for its owner."""
    owner_user_id = await _ensure_user_owns_persisted_conversation(
        request, current_user, conversation_id
    )
    await _shareable_message_row(db_context, conversation_id, message_id)
    token = secrets.token_urlsafe(32)
    await db_context.conversation_shares.rotate_message(
        message_id, conversation_id, owner_user_id, _share_token_hash(token)
    )
    return ConversationShareResponse(share_url=f"/shared/conversations/{token}")


@chat_api_router.delete(
    "/v1/chat/conversations/{conversation_id}/messages/{message_id}/share",
    status_code=status.HTTP_204_NO_CONTENT,
    response_model=None,
)
async def revoke_message_share(
    conversation_id: str,
    message_id: int,
    request: Request,
    current_user: Annotated[dict, Depends(get_current_user)],
    db_context: Annotated[Database, Depends(get_db)],
) -> Response:
    """Revoke one message's read-only link as the conversation owner.

    Not subject to the shareable check: a link is always the owner's to stop,
    and the row it names may be gone.
    """
    await _ensure_user_owns_persisted_conversation(
        request, current_user, conversation_id
    )
    share = await db_context.conversation_shares.get_by_message(message_id)
    if share is not None and share.conversation_id == conversation_id:
        await db_context.conversation_shares.revoke_message(message_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def serialize_conversation_messages(
    messages: list[MessageHistoryRow],
    feedback_by_turn: Mapping[str, TurnFeedback] | None = None,
    questions_by_id: Mapping[str, UserQuestionRow] | None = None,
) -> list[ConversationMessage]:
    """Convert visible history rows to the public conversation message shape."""
    response_messages: list[ConversationMessage] = []
    for msg in messages:
        turn_id = msg.get("turn_id")
        feedback = (
            feedback_by_turn.get(turn_id)
            if feedback_by_turn is not None and turn_id is not None
            else None
        )
        if not all(key in msg for key in ["internal_id", "role", "timestamp"]):
            continue

        msg_tool_calls = msg.get("tool_calls")
        tool_calls_dicts = (
            [serialize_tool_call(tool_call) for tool_call in msg_tool_calls]
            if msg_tool_calls
            else None
        )

        response_messages.append(
            ConversationMessage(
                internal_id=msg["internal_id"],
                turn_id=msg.get("turn_id"),
                role=msg["role"],
                content=msg.get("content"),
                timestamp=_as_utc(msg["timestamp"]),
                tool_calls=tool_calls_dicts,
                tool_call_id=msg.get("tool_call_id"),
                error_traceback=msg.get("error_traceback"),
                tool_outcome=(
                    classify_tool_outcome(
                        msg.get("content"), msg.get("error_traceback")
                    )
                    if msg["role"] == "tool"
                    else None
                ),
                attachments=msg.get("attachments"),
                processing_profile_id=msg.get("processing_profile_id"),
                reasoning_info=msg.get("reasoning_info"),
                echoed_from_thread=msg.get("echoed_from_conversation_id"),
                moved_to_thread=msg.get("moved_to_conversation_id"),
                started_thread=msg.get("started_thread_conversation_id"),
                review_rejection=(
                    ReviewRejectionNotice.from_stored(rejection)
                    if (rejection := msg.get("review_rejection")) is not None
                    else None
                ),
                feedback=feedback.rating if feedback is not None else None,
                suggested_responses=msg.get("suggested_responses"),
                user_question_id=(question_id := msg.get("user_question_id")),
                user_question=(
                    user_question_response(question_row)
                    if question_id
                    and questions_by_id is not None
                    and (question_row := questions_by_id.get(question_id)) is not None
                    else None
                ),
                metadata=None,
            )
        )
    return response_messages


@chat_api_router.get("/v1/chat/conversations/{conversation_id}/messages")
async def get_conversation_messages(
    conversation_id: str,
    request: Request,
    current_user: Annotated[dict, Depends(get_current_user)],
    db_context: Annotated[Database, Depends(get_db)],
    attachment_registry: Annotated[
        "AttachmentRegistry", Depends(get_attachment_registry)
    ],
    before_id: int | None = None,
    after_id: int | None = None,
    before: str | None = None,  # ISO timestamp string
    after: str | None = None,  # ISO timestamp string
    limit: int = 50,
    include_conversation_profile: bool = False,
) -> ConversationMessagesResponse:
    """
    Get messages for a specific conversation with cursor/timestamp-based pagination.

    Args:
        conversation_id: The conversation identifier
        before_id: Get messages older than this message id, the cursor a
            client paging back through history it holds should use
        after_id: Get messages written after this message id (takes precedence
            over ``after`` when both are supplied)
        before: Get messages before this timestamp (ISO format)
        after: Get messages after this timestamp (ISO format)
        limit: Maximum number of messages to return (default: 50, use 0 for all)
        include_conversation_profile: When true, also resolve
            ``latest_user_profile_id`` (the most recent user message's profile
            across the whole conversation, independent of the page limit) so the
            client can adopt it on open. Skipped by default to keep the frequent
            limit=1 active-turn poll cheap.

    Returns:
        Paginated list of messages in the conversation, plus ``active_turns``
        describing any in-flight turns the client can resume.
    """
    # /messages is a point-in-time read: an empty conversation just returns an
    # empty list, so a brand-new conversation id is allowed.
    user_id = await _ensure_user_owns_conversation(
        request, current_user, conversation_id, allow_new=True
    )
    if after_id is not None and (before_id is not None or before is not None):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="after_id cannot be combined with before_id or before",
        )
    if after_id is not None and limit == 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="after_id cannot be combined with limit=0",
        )
    # Parse timestamp parameters
    before_dt = None
    after_dt = None

    try:
        if before:
            before_dt = datetime.fromisoformat(before.replace("Z", "+00:00"))
        if after:
            after_dt = datetime.fromisoformat(after.replace("Z", "+00:00"))
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid timestamp format. Use ISO format (e.g., 2024-01-15T10:30:00Z): {e}",
        ) from e

    # Handle backward compatibility: limit=0 means no limit (get all)
    actual_limit = None if limit == 0 else limit

    # Use new paginated method
    if actual_limit is None:
        # Legacy behavior: get all messages
        history_by_chat = await db_context.message_history.get_all_grouped(
            interface_type=None,
            conversation_id=conversation_id,
            include_subconversations=False,
        )

        # Collect messages from all interfaces for this conversation ID
        messages = []
        for (_interface_type, conv_id), conv_messages in history_by_chat.items():
            if conv_id == conversation_id:
                messages.extend(conv_messages)

        # Sort messages by timestamp to maintain chronological order
        messages.sort(
            key=lambda msg: msg.get("timestamp", datetime.min.replace(tzinfo=UTC))
        )

        has_more_before = False
        has_more_after = False
    else:
        # Use paginated method
        (
            messages,
            has_more_before,
            has_more_after,
        ) = await db_context.message_history.get_conversation_messages_paginated(
            conversation_id=conversation_id,
            before=before_dt,
            after=after_dt,
            limit=actual_limit,
            include_subconversations=False,
            before_id=before_id,
            after_id=after_id,
        )

    # Persisted attachment metadata is incomplete by design (see the helper), so
    # resolve it before serializing: clients decide from the mime type whether to
    # render an attachment inline as an image.
    await enrich_persisted_attachments(
        messages,
        db_context=db_context,
        attachment_registry=attachment_registry,
        acting_user_id=user_id,
    )

    feedback_by_turn = await db_context.turn_feedback.for_turns(
        turn_ids={turn_id for msg in messages if (turn_id := msg.get("turn_id"))},
        user_id=user_id,
    )
    question_ids = {qid for msg in messages if (qid := msg.get("user_question_id"))}
    questions_by_id = (
        {
            row["id"]: row
            for row in await db_context.user_questions.list_by_ids(question_ids)
        }
        if question_ids
        else None
    )
    response_messages = serialize_conversation_messages(
        messages, feedback_by_turn, questions_by_id
    )

    # Get total message count for the conversation
    total_message_count = (
        await db_context.message_history.get_conversation_message_count(
            conversation_id,
            include_subconversations=False,
        )
    )

    hub = get_stream_hub(request)
    active_turns = _owned_turns(hub, conversation_id, user_id)

    latest_user_profile_id = None
    conversation_kind: Literal["home", "thread", "conversation"] | None = None
    thread_response: ThreadSummaryResponse | None = None
    if include_conversation_profile:
        thread = await db_context.conversation_threads.get_thread(conversation_id)
        if thread is not None:
            [summary] = await summarize_threads(
                db_context,
                [thread],
                turn_running=turn_running_in(hub),
                viewer=viewer_for(request.app.state.config, user_id),
            )
            thread_response = thread_summary_response(
                summary, thread.home_conversation_id
            )
            conversation_kind = "thread"
        elif await db_context.conversation_threads.is_home(conversation_id):
            conversation_kind = "home"
        else:
            conversation_kind = "conversation"
        latest_user_profile_id = (
            thread.profile_id
            if thread is not None
            else await db_context.message_history.get_latest_user_profile_id(
                conversation_id, include_subconversations=False
            )
        )
        if latest_user_profile_id is None:
            runs = await db_context.delegation_runs.list_for_conversation(
                conversation_id=conversation_id,
                interface_type="web",
                limit=1,
            )
            if runs and runs[0]["origin_interface_type"] == "voice":
                latest_user_profile_id = runs[0]["source_profile_id"]

    conversation_model_tier = None
    if latest_user_profile_id is not None:
        processing_services_registry = getattr(
            request.app.state, "processing_services", {}
        )
        adopted_service = processing_services_registry.get(latest_user_profile_id)
        if isinstance(adopted_service, ProcessingService):
            sticky = await adopted_service.conversation_model_selection(
                db_context,
                conversation_id=conversation_id,
                subconversation_id=None,
            )
            conversation_model_tier = sticky.tier if sticky is not None else None

    return ConversationMessagesResponse(
        conversation_id=conversation_id,
        messages=response_messages,
        count=len(response_messages),
        total_messages=total_message_count,
        has_more_before=has_more_before,
        has_more_after=has_more_after,
        latest_user_profile_id=latest_user_profile_id,
        conversation_model_tier=conversation_model_tier,
        conversation_kind=conversation_kind,
        thread=thread_response,
        active_turns=active_turns,
        browser_view=_browser_view_frame_info(hub, conversation_id),
    )


_REQUEST_PREVIEW_CHARS = 200


def _as_utc(value: datetime) -> datetime:
    # SQLite hands timezone columns back naive; clients read a naive ISO
    # string in their own local zone.
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def pending_delegation_response(entry: PendingDelegationSummary) -> PendingDelegation:
    """The API shape of a delegation the conversation is waiting on."""
    run = entry["run"]
    return PendingDelegation(
        delegation_id=run["delegation_id"],
        target_profile_id=run["target_service_id"],
        status=run["status"],
        request_preview=run["request_text"][:_REQUEST_PREVIEW_CHARS],
        created_at=_as_utc(run["created_at"]),
        started_at=(
            _as_utc(run["started_at"]) if run["started_at"] is not None else None
        ),
        completed_at=(
            _as_utc(run["completed_at"]) if run["completed_at"] is not None else None
        ),
        cancel_requested=run["cancel_requested_at"] is not None,
        children_total=entry["children_total"],
        children_finished=entry["children_finished"],
        subconversation_id=run["subconversation_id"],
    )


@chat_api_router.get("/v1/chat/conversations/{conversation_id}/pending-delegations")
async def get_pending_delegations(
    conversation_id: str,
    request: Request,
    current_user: Annotated[dict, Depends(get_current_user)],
    db_context: Annotated[Database, Depends(get_db)],
) -> PendingDelegationsResponse:
    """Delegations this conversation is still waiting to hear back from.

    A delegation is listed from when it is handed off to the background until
    its result has been delivered into the conversation. Clients refetch this
    whenever the conversation stream reports a change.
    """
    await _ensure_user_owns_conversation(
        request, current_user, conversation_id, allow_new=True
    )
    pending = await db_context.delegation_runs.list_pending_for_conversation(
        conversation_id=conversation_id
    )
    return PendingDelegationsResponse(
        conversation_id=conversation_id,
        delegations=[pending_delegation_response(entry) for entry in pending],
    )


@chat_api_router.get(
    "/v1/chat/conversations/{conversation_id}/subconversations/{subconversation_id}/messages"
)
async def get_subconversation_messages(
    conversation_id: str,
    subconversation_id: str,
    request: Request,
    current_user: Annotated[dict, Depends(get_current_user)],
    db_context: Annotated[Database, Depends(get_db)],
    attachment_registry: Annotated[
        "AttachmentRegistry", Depends(get_attachment_registry)
    ],
    before_id: int | None = None,
    before: str | None = None,
    after: str | None = None,
    limit: int = 50,
) -> SubconversationMessagesResponse:
    """Get read-only messages and live turn state for a delegated subconversation."""
    user_id = await _ensure_user_owns_conversation(
        request, current_user, conversation_id, allow_new=False
    )
    run = await _ensure_subconversation_in_conversation(
        db_context, conversation_id, subconversation_id
    )

    before_dt = None
    after_dt = None
    try:
        if before:
            before_dt = datetime.fromisoformat(before.replace("Z", "+00:00"))
        if after:
            after_dt = datetime.fromisoformat(after.replace("Z", "+00:00"))
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid timestamp format. Use ISO format (e.g., 2024-01-15T10:30:00Z): {e}",
        ) from e

    effective_limit = 500 if limit <= 0 else limit
    (
        messages,
        has_more_before,
        has_more_after,
    ) = await db_context.message_history.get_subconversation_messages_paginated(
        conversation_id=conversation_id,
        subconversation_id=subconversation_id,
        before=before_dt,
        after=after_dt,
        limit=effective_limit,
        before_id=before_id,
    )

    await enrich_persisted_attachments(
        messages,
        db_context=db_context,
        attachment_registry=attachment_registry,
        acting_user_id=user_id,
    )
    response_messages = serialize_conversation_messages(messages, {})
    total_message_count = (
        await db_context.message_history.get_subconversation_message_count(
            conversation_id,
            subconversation_id,
        )
    )

    hub = get_stream_hub(request)
    sub_hub = hub.subconversations
    active_turns = _subconversation_turns(request, sub_hub, subconversation_id, user_id)

    delegation_model: PendingDelegation | None = None
    if run is not None:
        (
            children_total,
            children_finished,
        ) = await db_context.delegation_runs.count_children_for_subconversation(
            conversation_id=conversation_id,
            source_subconversation_id=subconversation_id,
        )
        delegation_model = pending_delegation_response(
            PendingDelegationSummary(
                run=run,
                children_total=children_total,
                children_finished=children_finished,
            )
        )

    pending_children = await db_context.delegation_runs.list_pending_children(
        conversation_id=conversation_id,
        source_subconversation_id=subconversation_id,
    )

    return SubconversationMessagesResponse(
        conversation_id=conversation_id,
        subconversation_id=subconversation_id,
        delegation=delegation_model,
        delegation_error=run["error"] if run is not None else None,
        request_text=run["request_text"] if run is not None else None,
        child_delegations=[
            pending_delegation_response(entry) for entry in pending_children
        ],
        messages=response_messages,
        count=len(response_messages),
        total_messages=total_message_count,
        has_more_before=has_more_before,
        has_more_after=has_more_after,
        active_turns=active_turns,
        browser_view=_browser_view_frame_info(hub, conversation_id, subconversation_id),
    )


def _browser_view_image_response(
    hub: ConversationStreamHub,
    conversation_id: str,
    subconversation_id: str | None = None,
) -> Response:
    frame = hub.browser_live_view.get_frame(conversation_id, subconversation_id)
    if frame is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No live browser screenshot is available",
        )
    return Response(
        content=frame.image_bytes,
        media_type=frame.mime_type,
        headers={
            "Cache-Control": "private, no-store",
            "X-Browser-Frame-Id": frame.frame_id,
        },
    )


@chat_api_router.get("/v1/chat/conversations/{conversation_id}/browser-view")
async def get_conversation_browser_view(
    conversation_id: str,
    request: Request,
    current_user: Annotated[dict, Depends(get_current_user)],
) -> BrowserViewResponse:
    """Return metadata for the latest live browser screenshot in a conversation."""
    await _ensure_user_owns_conversation(
        request, current_user, conversation_id, allow_new=False
    )
    frame_info = _browser_view_frame_info(get_stream_hub(request), conversation_id)
    return BrowserViewResponse(available=frame_info is not None, frame=frame_info)


@chat_api_router.get("/v1/chat/conversations/{conversation_id}/browser-view/frame")
async def get_conversation_browser_view_frame(
    conversation_id: str,
    request: Request,
    current_user: Annotated[dict, Depends(get_current_user)],
) -> Response:
    """Return the latest live browser screenshot image for a conversation."""
    await _ensure_user_owns_conversation(
        request, current_user, conversation_id, allow_new=False
    )
    return _browser_view_image_response(get_stream_hub(request), conversation_id)


@chat_api_router.get(
    "/v1/chat/conversations/{conversation_id}/subconversations/{subconversation_id}/browser-view"
)
async def get_subconversation_browser_view(
    conversation_id: str,
    subconversation_id: str,
    request: Request,
    current_user: Annotated[dict, Depends(get_current_user)],
    db_context: Annotated[Database, Depends(get_db)],
) -> BrowserViewResponse:
    """Return metadata for the latest live browser screenshot in a subconversation."""
    await _ensure_user_owns_conversation(
        request, current_user, conversation_id, allow_new=False
    )
    await _ensure_subconversation_in_conversation(
        db_context, conversation_id, subconversation_id
    )
    frame_info = _browser_view_frame_info(
        get_stream_hub(request), conversation_id, subconversation_id
    )
    return BrowserViewResponse(available=frame_info is not None, frame=frame_info)


@chat_api_router.get(
    "/v1/chat/conversations/{conversation_id}/subconversations/{subconversation_id}/browser-view/frame"
)
async def get_subconversation_browser_view_frame(
    conversation_id: str,
    subconversation_id: str,
    request: Request,
    current_user: Annotated[dict, Depends(get_current_user)],
    db_context: Annotated[Database, Depends(get_db)],
) -> Response:
    """Return the latest live browser screenshot image for a subconversation."""
    await _ensure_user_owns_conversation(
        request, current_user, conversation_id, allow_new=False
    )
    await _ensure_subconversation_in_conversation(
        db_context, conversation_id, subconversation_id
    )
    return _browser_view_image_response(
        get_stream_hub(request), conversation_id, subconversation_id
    )


@chat_api_router.get(
    "/v1/shared-conversations/{token}/messages",
)
async def get_shared_conversation_messages(
    token: str,
    request: Request,
    _reader: Annotated[dict, Depends(get_diagnostics_reader)],
    db_context: Annotated[Database, Depends(get_db)],
    attachment_registry: Annotated[
        "AttachmentRegistry", Depends(get_attachment_registry)
    ],
) -> SharedConversationMessagesResponse:
    """Return a read-only transcript to an authenticated share-link holder.

    The diagnostics readonly token also authenticates here, so a coding agent
    given the link can read the conversation; see route_auth.DIAGNOSTICS_TOKEN_ROUTES.
    """
    share = await _get_active_conversation_share(request, db_context, token)
    if share.message_id is not None:
        messages = [
            _message_only(
                await _shareable_message_row(
                    db_context, share.conversation_id, share.message_id
                )
            )
        ]
    else:
        history_by_chat = await db_context.message_history.get_all_grouped(
            interface_type=None,
            conversation_id=share.conversation_id,
            include_subconversations=False,
        )
        messages = [
            message
            for (
                _interface_type,
                conversation_id,
            ), conversation_messages in history_by_chat.items()
            if conversation_id == share.conversation_id
            for message in conversation_messages
            # A review-rejection card is addressed to the owner: its reason can
            # quote what the refused script read, and its links are theirs.
            if message.get("review_rejection_key") is None
        ]
        messages.sort(
            key=lambda message: message.get(
                "timestamp", datetime.min.replace(tzinfo=UTC)
            )
        )
    await enrich_persisted_attachments(
        messages,
        db_context=db_context,
        attachment_registry=attachment_registry,
        acting_user_id=share.owner_user_id,
    )
    for message in messages:
        for attachment in message.get("attachments") or []:
            attachment_id = attachment.get("attachment_id")
            if attachment_id:
                shared_url = (
                    f"/api/v1/shared-conversations/{token}/attachments/{attachment_id}"
                )
                attachment["content_url"] = shared_url
                attachment["url"] = shared_url

    response_messages = serialize_conversation_messages(messages)
    return SharedConversationMessagesResponse(
        conversation_id=share.conversation_id,
        messages=response_messages,
        count=len(response_messages),
        total_messages=len(response_messages),
        has_more_before=False,
        has_more_after=False,
        latest_user_profile_id=None,
        active_turns=[],
        share_scope="conversation" if share.message_id is None else "message",
    )


async def _resolve_shared_attachment(
    token: str,
    attachment_id: str,
    request: Request,
    db_context: Database,
    attachment_registry: "AttachmentRegistry",
) -> tuple[ConversationShare, "AttachmentMetadata", "Path"]:
    """Validate a shared-conversation attachment request and return (share, attachment, file_path)."""
    try:
        uuid.UUID(attachment_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND) from exc

    share = await _get_active_conversation_share(request, db_context, token)
    if share.message_id is not None:
        row = await _shareable_message_row(
            db_context, share.conversation_id, share.message_id
        )
        if attachment_id not in {
            attachment.get("attachment_id") for attachment in row["attachments"] or []
        }:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    attachment = await attachment_registry.get_attachment(
        db_context,
        attachment_id,
        acting_user_id=share.owner_user_id,
    )
    if attachment is None or attachment.conversation_id != share.conversation_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    file_path = attachment_registry.get_attachment_path(
        attachment_id,
        stored_path=attachment.storage_path,
        source_type=attachment.source_type,
    )
    if file_path is None or not file_path.exists():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    return share, attachment, file_path


@chat_api_router.get(
    "/v1/shared-conversations/{token}/attachments/{attachment_id}",
    response_class=FileResponse,
)
async def serve_shared_conversation_attachment(
    token: str,
    attachment_id: str,
    request: Request,
    background_tasks: BackgroundTasks,
    _reader: Annotated[dict, Depends(get_diagnostics_reader)],
    db_context: Annotated[Database, Depends(get_db)],
    attachment_registry: Annotated[
        "AttachmentRegistry", Depends(get_attachment_registry)
    ],
) -> FileResponse:
    """Serve one attachment scoped to an active authenticated share link."""
    share, attachment, file_path = await _resolve_shared_attachment(
        token, attachment_id, request, db_context, attachment_registry
    )

    background_tasks.add_task(
        attachment_registry.update_access_time_background,
        attachment_id,
        acting_user_id=share.owner_user_id,
    )
    original_filename = attachment.metadata.get("original_filename")
    filename = (
        original_filename
        if isinstance(original_filename, str) and original_filename
        else file_path.name
    )
    return FileResponse(
        path=str(file_path),
        media_type=attachment_registry.get_content_type(file_path),
        filename=filename,
        headers={
            "Cache-Control": "private, no-store",
            "ETag": f'"{attachment_id}"',
            # See `_NOSNIFF` in attachments_api: an attachment is stored
            # whatever its type, and the browser must not decide that type
            # for itself on this origin.
            "X-Content-Type-Options": "nosniff",
        },
    )


@chat_api_router.get(
    "/v1/shared-conversations/{token}/attachments/{attachment_id}/thumbnail",
    response_class=FileResponse,
)
async def serve_shared_conversation_attachment_thumbnail(
    token: str,
    attachment_id: str,
    request: Request,
    _reader: Annotated[dict, Depends(get_diagnostics_reader)],
    db_context: Annotated[Database, Depends(get_db)],
    attachment_registry: Annotated[
        "AttachmentRegistry", Depends(get_attachment_registry)
    ],
) -> FileResponse:
    """Serve a video attachment poster thumbnail scoped to an active share link."""
    _, attachment, file_path = await _resolve_shared_attachment(
        token, attachment_id, request, db_context, attachment_registry
    )
    content_type = attachment.mime_type or attachment_registry.get_content_type(
        file_path
    )
    if not content_type.lower().startswith("video/"):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    thumb_path = await ensure_video_thumbnail(
        source_path=file_path,
        storage_path=attachment_registry.storage_path,
        attachment_id=attachment_id,
    )
    if thumb_path is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    return FileResponse(
        path=str(thumb_path),
        media_type="image/jpeg",
        headers={
            "Cache-Control": "private, no-store",
            "ETag": f'"{attachment_id}-thumb"',
            "X-Content-Type-Options": "nosniff",
        },
    )


@chat_api_router.get("/v1/debug/test_stream")
async def debug_test_stream() -> StreamingResponse:
    """Simple test endpoint to verify SSE streaming works."""

    async def simple_event_generator() -> AsyncGenerator[str]:
        logger.info("Starting simple stream test")
        for i in range(5):
            logger.info(f"Yielding test event {i}")
            yield f"event: test\ndata: {json.dumps({'message': f'Test event {i}'})}\n\n"
            await asyncio.sleep(0.1)
        logger.info("Yielding end event")
        yield f"event: end\ndata: {json.dumps({'done': True})}\n\n"
        logger.info("Simple stream test completed")

    return StreamingResponse(
        simple_event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
            "Access-Control-Allow-Origin": "*",
        },
    )


def _resolve_voice_session_profile_id(
    request: Request,
    requested_profile_id: str | None,
    default_processing_service: ProcessingService,
) -> str:
    """Return the profile a finished voice session is recorded against.

    The client echoes back the ``profile_id`` the ephemeral-token endpoint
    resolved for the session, so an omitted value means the same thing it means
    there: the default profile. An id no profile answers to is rejected rather
    than stored, because a stamp that matches no profile reads back as history
    nothing can load.
    """
    if requested_profile_id is None:
        return default_processing_service.service_config.id

    registry = getattr(request.app.state, "processing_services", {})
    candidate = registry.get(requested_profile_id)
    if candidate is None or candidate.kind == "remote":
        # A remote profile is refused live audio in the first place, so a session
        # cannot have run under one.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Profile '{requested_profile_id}' cannot hold a voice session.",
        )
    return requested_profile_id


@chat_api_router.post("/v1/chat/voice-sessions")
async def api_chat_save_voice_session(
    payload: VoiceSessionRequest,
    request: Request,
    current_user: Annotated[dict, Depends(get_current_user)],
    db_context: Annotated[Database, Depends(get_db)],
    default_processing_service: Annotated[
        ProcessingService, Depends(get_processing_service)
    ],
) -> VoiceSessionResponse:
    """Persist a completed native-voice conversation as its own chat conversation.

    The native voice screen talks directly to Gemini Live; nothing is written to
    chat history during the call. On a clean end, the client posts the accumulated
    input/output transcripts here. We write them as ``web`` messages under a fresh
    conversation id (with the caller's ``user_id`` so the ownership predicate that
    gates the conversation list and reads recognizes them), so the session shows up
    in the conversation list and can be continued in text.

    Every row is stamped with the profile the session ran under. History is read
    back filtered by ``processing_profile_id``, so an unstamped transcript is not
    merely mislabeled: a text follow-up loads none of it, and the client — having
    no profile to adopt from the thread — falls back to whichever profile the user
    last picked elsewhere.
    """
    raw_user_id = current_user.get("user_identifier")
    if not isinstance(raw_user_id, str) or not raw_user_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)

    if not payload.turns:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A voice session must contain at least one turn.",
        )

    supplied_timestamps = [
        turn.timestamp for turn in payload.turns if turn.timestamp is not None
    ]
    if payload.client_saved_at is not None:
        supplied_timestamps.append(payload.client_saved_at)
    if any(timestamp.utcoffset() is None for timestamp in supplied_timestamps):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Voice transcript timestamps must include a timezone.",
        )
    if any(
        turn.role in {"tool_call", "tool"}
        and (not turn.tool_call_id or not turn.tool_name)
        for turn in payload.turns
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Voice tool events require an ID and name.",
        )
    base_time = datetime.now(UTC)
    clock_offset = (
        base_time - payload.client_saved_at
        if payload.client_saved_at is not None
        else timedelta()
    )
    timestamps = [
        turn.timestamp + clock_offset
        if turn.timestamp is not None
        else base_time + timedelta(milliseconds=index)
        for index, turn in enumerate(payload.turns)
    ]

    profile_id = _resolve_voice_session_profile_id(
        request, payload.profile_id, default_processing_service
    )

    if payload.conversation_id:
        # A client-supplied id must already belong to the caller (or be unused).
        # Otherwise appending the caller's user messages would make a foreign
        # conversation multi-owner and break the sole-owner predicate that gates
        # the real owner's list/reads. Raises 404 on mismatch, like other paths.
        await _ensure_user_owns_conversation(
            request, current_user, payload.conversation_id, allow_new=True
        )
        conversation_id = payload.conversation_id
    else:
        conversation_id = f"web_conv_{uuid.uuid4().hex}"

    # One turn id per logical exchange: a user line opens a new turn that the
    # assistant lines following it belong to, mirroring how text chat groups a
    # prompt with its reply. A single id for the whole session would collapse the
    # transcript into one turn in turn-grouped history views.
    turn_id = str(uuid.uuid4())
    saved = 0
    for index, turn in enumerate(payload.turns):
        if turn.role == "user":
            turn_id = str(uuid.uuid4())
            message: UserMessage | AssistantMessage | ToolMessage = UserMessage(
                content=turn.text,
                authorship_taint_metadata=TurnTaintState.empty().to_metadata(),
            )
        elif turn.role == "tool_call":
            assert turn.tool_call_id is not None and turn.tool_name is not None
            message = AssistantMessage(
                tool_calls=[
                    ToolCallItem(
                        id=turn.tool_call_id,
                        type="function",
                        function=ToolCallFunction(
                            name=turn.tool_name,
                            arguments=turn.tool_arguments or {},
                        ),
                    )
                ],
                taint_metadata=TurnTaintState.empty().to_metadata(),
            )
        elif turn.role == "tool":
            assert turn.tool_call_id is not None and turn.tool_name is not None
            message = ToolMessage(
                tool_call_id=turn.tool_call_id,
                name=turn.tool_name,
                content=turn.text,
                taint_metadata=TurnTaintState
                .empty()
                .add_source(
                    TaintSource(
                        source_type=TaintSourceType.TOOL_OUTPUT,
                        source_id=None,
                        tier=SourceTrustTier.UNKNOWN_EXTERNAL,
                        labels=frozenset(),
                        reason="Voice tool result without persisted session provenance.",
                    )
                )
                .to_metadata(),
            )
        else:
            # Voice replies may summarize tool output, but the transcript
            # payload does not carry the session's runtime tracker. Preserve the
            # pre-metadata conservative behavior rather than labeling model- and
            # tool-derived text as trusted.
            message = AssistantMessage(
                content=turn.text,
                taint_metadata=TurnTaintState
                .empty()
                .add_source(
                    TaintSource(
                        source_type=TaintSourceType.TOOL_OUTPUT,
                        source_id=None,
                        tier=SourceTrustTier.UNKNOWN_EXTERNAL,
                        labels=frozenset(),
                        reason=(
                            "Native voice assistant transcript may derive from "
                            "tool output without persisted session provenance."
                        ),
                    )
                )
                .to_metadata(),
            )
        await db_context.message_history.add_message(
            message,
            interface_type="web",
            conversation_id=conversation_id,
            timestamp=timestamps[index],
            turn_id=turn_id,
            user_id=raw_user_id,
            processing_profile_id=profile_id,
        )
        saved += 1

    if payload.voice_session_id is not None:
        await _record_voice_session_end(
            db_context,
            payload,
            user_id=raw_user_id,
            conversation_id=conversation_id,
            ended_at=base_time,
            interrupted_turns=[
                InterruptedVoiceTurn(
                    partial_text=turn.text, timestamp=timestamps[index]
                )
                for index, turn in enumerate(payload.turns)
                if turn.role == "assistant" and turn.interrupted
            ],
        )

    return VoiceSessionResponse(conversation_id=conversation_id, message_count=saved)


async def _record_voice_session_end(
    db_context: Database,
    payload: VoiceSessionRequest,
    *,
    user_id: str,
    conversation_id: str,
    ended_at: datetime,
    interrupted_turns: list[InterruptedVoiceTurn],
) -> None:
    """Link a saved voice transcript to its call's setup record, with its outcome.

    The transcript itself is stored as ordinary ``web`` messages, since that is
    the interface a text follow-up continues it on; this record is what marks
    the conversation as a voice call.
    """
    assert payload.voice_session_id is not None
    outcome = payload.outcome or VoiceSessionOutcomeReport()
    await db_context.voice_sessions.link_conversation(
        session_id=payload.voice_session_id,
        user_id=user_id,
        conversation_id=conversation_id,
    )
    await db_context.voice_sessions.record_outcome(
        session_id=payload.voice_session_id,
        user_id=user_id,
        outcome=VoiceSessionOutcome(
            gemini_session_id=outcome.gemini_session_id,
            reported_model_version=outcome.reported_model_version,
            end_reason=outcome.end_reason,
            go_away_time_left=outcome.go_away_time_left,
            interrupted_turns=interrupted_turns,
            ended_at=ended_at,
        ),
    )
    logger.info(
        "voice_session transcript_saved voice_session_id=%s conversation_id=%s "
        "end_reason=%s interrupted_turns=%d",
        payload.voice_session_id,
        conversation_id,
        outcome.end_reason,
        len(interrupted_turns),
    )


@chat_api_router.post("/v1/chat/confirm_tool")
async def confirm_tool_execution(
    payload: ToolConfirmationRequest,
    request: Request,
    current_user: Annotated[dict, Depends(get_current_user)],
) -> ToolConfirmationResponse:
    """
    Handle confirmation response for a tool execution request.

    This endpoint is called by the frontend when the user approves or rejects
    a tool that requires confirmation.

    Args:
        payload: Confirmation request containing request_id and approval status

    Returns:
        Response indicating whether the confirmation was processed successfully
    """
    confirmation_service = _get_confirmation_service(request)
    confirmation_result_waiters = _get_confirmation_result_waiters(request)

    async def process_confirmation() -> str:
        if payload.approved:
            if confirmation_result_waiters.is_decision_only(payload.request_id):
                await confirmation_service.approve_without_enqueueing_execution(
                    request_id=payload.request_id,
                    approving_user_id=current_user["user_identifier"],
                    approving_interface=payload.approving_interface,
                )
            else:
                await confirmation_service.approve_and_enqueue_execution(
                    request_id=payload.request_id,
                    approving_user_id=current_user["user_identifier"],
                    approving_interface=payload.approving_interface,
                )
            web_confirmation_manager.resolve_approved(payload.request_id)
            message = "Tool execution approved"
        else:
            await confirmation_service.reject(
                request_id=payload.request_id,
                rejecting_user_id=current_user["user_identifier"],
                rejecting_interface=payload.approving_interface,
            )
            web_confirmation_manager.resolve_rejected(payload.request_id)
            confirmation_result_waiters.resolve_rejected(payload.request_id)
            message = "Tool execution rejected"
        return message

    try:
        message = await process_confirmation()
        success = True
        logger.info(f"Confirmation {payload.request_id}: {message}")
    except (
        ConfirmationAuthorizationError,
        ConfirmationExpiredError,
        ConfirmationNotFoundError,
        ConfirmationAlreadyResolvedError,
    ) as exc:
        success = False
        message = "Confirmation request not found or already processed"
        logger.warning("Failed to process confirmation %s: %s", payload.request_id, exc)
    except ConfirmationError as exc:
        success = False
        message = "Failed to process confirmation request"
        logger.error("Failed to process confirmation %s: %s", payload.request_id, exc)

    return ToolConfirmationResponse(
        success=success,
        message=message,
    )


def pending_confirmation_response(
    row: ConfirmationRequestRow, now: datetime
) -> PendingToolConfirmation:
    """The API shape of a durable confirmation awaiting the user."""
    return PendingToolConfirmation(
        request_id=row["id"],
        tool_name=row["tool_name"],
        tool_call_id=row["tool_call_id"],
        confirmation_prompt=row["confirmation_prompt"],
        args=row["tool_args_json"],
        created_at=row["created_at"],
        expires_at=row["expires_at"],
        timeout_seconds=(row["expires_at"] - row["created_at"]).total_seconds(),
        time_remaining_seconds=max(0.0, (row["expires_at"] - now).total_seconds()),
        origin_interface_type=row["origin_interface_type"],
        conversation_id=row["origin_conversation_id"],
    )


@chat_api_router.get("/v1/chat/confirmations/pending")
async def list_pending_tool_confirmations(
    request: Request,
    current_user: Annotated[dict, Depends(get_current_user)],
) -> PendingToolConfirmationsResponse:
    """List pending durable tool confirmations for the current user."""
    confirmation_service = _get_confirmation_service(request)
    now = datetime.now(UTC)
    rows = await confirmation_service.list_pending_for_user(
        user_id=current_user["user_identifier"]
    )
    confirmations = [pending_confirmation_response(row, now) for row in rows]
    return PendingToolConfirmationsResponse(confirmations=confirmations)


@chat_api_router.get("/v1/chat/confirmations/{request_id}")
async def get_tool_confirmation(
    request_id: str,
    request: Request,
    current_user: Annotated[dict, Depends(get_current_user)],
) -> ToolConfirmationDetail:
    """Return a single durable tool confirmation owned by the current user.

    Used by clients that open a confirmation directly (for example the iOS modal launched by
    tapping a confirmation push notification) and need the full prompt, arguments, and current
    status. Requests that do not exist or belong to another user return 404 so existence is not
    leaked across users.
    """
    confirmation_service = _get_confirmation_service(request)
    try:
        row = await confirmation_service.get_for_user(
            request_id=request_id,
            user_id=current_user["user_identifier"],
        )
    except (ConfirmationNotFoundError, ConfirmationAuthorizationError) as exc:
        logger.info(
            "Confirmation %s not available to current user: %s", request_id, exc
        )
        raise HTTPException(
            status_code=404, detail="Confirmation request not found"
        ) from exc

    now = datetime.now(UTC)
    # A pending row whose deadline has passed but that the background sweep (mark_expired) has not
    # processed yet must still be reported as expired, so a client does not offer Approve/Reject for
    # a request that confirm_tool would reject. The GET stays read-only; the sweep persists the
    # transition.
    status = row["status"]
    if status == "pending" and row["expires_at"] <= now:
        status = "expired"
    return ToolConfirmationDetail(
        request_id=row["id"],
        tool_name=row["tool_name"],
        tool_call_id=row["tool_call_id"],
        confirmation_prompt=row["confirmation_prompt"],
        args=row["tool_args_json"],
        status=status,
        created_at=row["created_at"],
        expires_at=row["expires_at"],
        time_remaining_seconds=max(0.0, (row["expires_at"] - now).total_seconds()),
    )


def _get_user_question_service(request: Request) -> UserQuestionService:
    """Return the app's UserQuestionService bound to the current database engine."""
    service = getattr(request.app.state, "user_question_service", None)
    if isinstance(service, UserQuestionService):
        return service
    return UserQuestionService(db=Database(request.app.state.database_engine))


@chat_api_router.get("/v1/chat/questions/pending")
async def list_pending_user_questions(
    request: Request,
    current_user: Annotated[dict, Depends(get_current_user)],
    db_context: Annotated[Database, Depends(get_db)],
    conversation_id: str | None = None,
) -> PendingUserQuestionsResponse:
    """List pending durable AskUserQuestion prompts owned by the current user."""
    owner_ids = await caller_owner_user_ids(
        get_user_identity_resolver(request),
        db_context,
        current_user["user_identifier"],
    )
    question_service = _get_user_question_service(request)
    rows = await question_service.list_pending_for_users(
        user_ids=owner_ids,
        conversation_id=conversation_id,
    )
    return PendingUserQuestionsResponse(
        questions=[user_question_response(row) for row in rows]
    )


@chat_api_router.get("/v1/chat/questions/{request_id}")
async def get_user_question(
    request_id: str,
    request: Request,
    current_user: Annotated[dict, Depends(get_current_user)],
    db_context: Annotated[Database, Depends(get_db)],
) -> UserQuestionResponse:
    """Return a single durable AskUserQuestion owned by the current user (404 otherwise)."""
    owner_ids = await caller_owner_user_ids(
        get_user_identity_resolver(request),
        db_context,
        current_user["user_identifier"],
    )
    question_service = _get_user_question_service(request)
    row = await question_service.get_for_user(request_id, user_ids=owner_ids)
    if row is None:
        raise HTTPException(status_code=404, detail="Question not found")
    return user_question_response(row)


@chat_api_router.post("/v1/chat/questions/{request_id}/answer")
async def answer_user_question(
    request_id: str,
    payload: AnswerUserQuestionRequest,
    request: Request,
    current_user: Annotated[dict, Depends(get_current_user)],
    db_context: Annotated[Database, Depends(get_db)],
    default_processing_service: Annotated[
        ProcessingService, Depends(get_processing_service)
    ],
    web_chat_interface: Annotated[WebChatInterface, Depends(get_web_chat_interface)],
) -> AnswerUserQuestionResponse:
    """Record a human answer to a pending AskUserQuestion and start the continuation turn."""
    raw_user_id = current_user["user_identifier"]
    owner_ids = await caller_owner_user_ids(
        get_user_identity_resolver(request),
        db_context,
        raw_user_id,
    )
    question_service = _get_user_question_service(request)
    try:
        updated, newly_answered = await question_service.answer_question(
            request_id=request_id,
            answering_user_ids=owner_ids,
            answering_user_id=raw_user_id,
            answered_via_interface=payload.interface or "web",
            answers=payload.answers,
            free_text=payload.free_text,
            option_index=payload.option_index,
        )
    except UserQuestionNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Question not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except UserQuestionAlreadyResolvedError as exc:
        raise HTTPException(
            status_code=409,
            detail=f"Question is already {exc.question['status']}",
        ) from exc

    hub = get_stream_hub(request)
    conversation_id = updated["conversation_id"]
    turn_id = updated["answer_turn_id"]

    if newly_answered:
        await hub.publish(
            conversation_id,
            "user_question_answered",
            turn_id=updated["turn_id"],
            payload=serialize_user_question(updated),
        )
        answer_prompt = updated["answer_text"] or ""
        if answer_prompt:
            new_turn_id = str(uuid.uuid4())
            try:
                turn_resp = await start_chat_turn(
                    ChatTurnRequest(
                        prompt=answer_prompt,
                        conversation_id=conversation_id,
                        profile_id=updated["processing_profile_id"],
                        interface_type=updated["interface_type"] or "web",
                        turn_id=new_turn_id,
                    ),
                    request,
                    current_user,
                    default_processing_service=default_processing_service,
                    web_chat_interface=web_chat_interface,
                )
                turn_id = turn_resp.turn_id
                attached = await question_service.attach_answer_turn(
                    request_id=request_id,
                    answer_turn_id=turn_id,
                )
                if attached is not None:
                    updated = attached
            except HTTPException as exc:
                if exc.status_code == status.HTTP_409_CONFLICT:
                    # A turn is already running in this conversation; steer it so
                    # the recorded answer reaches the active turn instead of failing.
                    running = next(
                        (
                            t
                            for t in hub.active_turns(conversation_id)
                            if t.status == "running"
                        ),
                        None,
                    )
                    if running is not None and isinstance(
                        running.mid_turn_controller, WebMidTurnController
                    ):
                        answer_steer = MidTurnUserInput(
                            content=answer_prompt,
                            user_name=user_display_name(current_user),
                        )
                        if await running.mid_turn_controller.add_input(answer_steer):
                            await _publish_steer_queued_if_pending(
                                hub,
                                conversation_id,
                                running,
                                running.mid_turn_controller,
                                answer_steer,
                            )
                        turn_id = running.turn_id
                else:
                    raise

    return AnswerUserQuestionResponse(
        status=updated["status"],
        question=user_question_response(updated),
        turn_id=turn_id,
        conversation_id=conversation_id,
    )


@chat_api_router.get("/v1/profiles")
async def get_available_profiles(
    request: Request,
    default_processing_service: Annotated[
        ProcessingService, Depends(get_processing_service)
    ],
    include_tools: bool = True,
) -> ProfilesResponse:
    """
    Get a list of available service profiles for the chat interface.

    Returns information about each profile including ID, description,
    LLM model, and available tools/capabilities. Pass ``include_tools=false``
    to omit ``available_tools`` and ``enabled_mcp_servers`` while keeping
    ``has_browser_view`` accurate.
    """
    # Get processing services registry from app state
    processing_services_registry: dict[str, DelegatableService] = (
        request.app.state.processing_services
        if hasattr(request.app.state, "processing_services")
        else {}
    )

    profiles: list[ServiceProfile] = []

    # Add all profiles from the registry
    for profile_id, service in processing_services_registry.items():
        # Skip remote A2A profiles — they are delegation-only targets
        if service.kind == "remote":
            service_config = service.service_config
            profiles.append(
                ServiceProfile(
                    id=profile_id,
                    description=service_config.description
                    or f"Remote agent: {profile_id}",
                    llm_model=None,
                    available_tools=[],
                    enabled_mcp_servers=[],
                    delegation_only=True,
                )
            )
            continue

        assert isinstance(service, ProcessingService)  # remote profiles handled above
        service_config = service.service_config

        # Extract available tools from tools provider
        available_tools: list[str] = []
        enabled_mcp_servers: list[str] = []

        # Get all available tools for this profile (local + MCP). Always
        # consulted even when include_tools=False so has_browser_view stays
        # accurate for MCP browser_* tools.
        try:
            # This correctly returns only tools allowed by the profile policy.
            defs = await service.tools_provider.get_tool_definitions()
            available_tools = [
                d.get("function", {}).get("name", "unknown") for d in defs
            ]
        except Exception:
            # Log error but continue with other profiles. Catching Exception is necessary
            # here because tool discovery (especially for MCP) involves external processes/network
            # and should not crash the entire profile listing if one provider is flaky.
            logger.exception(
                f"Error fetching tool definitions for profile {profile_id}"
            )

        has_browser_view = any(
            tool_name.startswith("browser_") or tool_name in COMPUTER_USE_FUNCTION_NAMES
            for tool_name in available_tools
        )

        if include_tools:
            # Derive enabled MCP servers from the profile's visible tool descriptors.
            descriptor_provider = service.tools_provider
            mcp_servers_derived = False
            if isinstance(descriptor_provider, ToolDescriptorProvider):
                try:
                    descriptors = await descriptor_provider.get_tool_descriptors()
                    enabled_mcp_servers = sorted({
                        descriptor.mcp_server_id
                        for descriptor in descriptors
                        if descriptor.origin == "mcp"
                        and descriptor.mcp_server_id is not None
                    })
                    mcp_servers_derived = True
                except Exception:
                    logger.exception(
                        "Error fetching tool descriptors for profile %s", profile_id
                    )

            if not mcp_servers_derived:
                mcp_provider = find_provider_by_type(
                    service.tools_provider, MCPToolsProvider
                )
                if mcp_provider:
                    enabled_mcp_servers = list(mcp_provider.server_configs.keys())
        else:
            available_tools = []

        # Get description from service config or generate a fallback
        description = service_config.description
        if not description:
            # Generate a user-friendly description based on profile ID
            if profile_id == "default_assistant":
                description = "General-purpose AI assistant with access to your notes, calendar, and tools"
            elif profile_id == "browser":
                description = "Web browsing assistant with internet search and page interaction capabilities"
            elif profile_id == "research":
                description = "Research specialist using advanced models for deep information gathering"
            elif profile_id == "research_max":
                description = "Research specialist using the Deep Research Max tier for the most comprehensive multi-source investigations"
            elif profile_id == "coder":
                description = "Coding agent that writes and runs code in a sandbox to finish self-contained programming and computation tasks"
            elif profile_id == "event_handler":
                description = (
                    "Automated event handler for script and system integration"
                )
            else:
                description = f"AI assistant profile: {profile_id}"

        eligibility = service_config.tier_eligibility
        profiles.append(
            ServiceProfile(
                id=profile_id,
                description=description,
                user_selectable=(
                    service_config.user_selectable
                    or profile_id == default_processing_service.service_config.id
                ),
                receives_household_context=service_config.receives_household_context,
                has_browser_view=has_browser_view,
                llm_model=getattr(service_config, "llm_model", None),
                available_tools=sorted(available_tools),
                enabled_mcp_servers=sorted(enabled_mcp_servers),
                # A user's explicit selection is bounded by what the profile may
                # be run on, not by the narrower automatic list, so this is the
                # whole selectable set.
                model_tiers=[
                    ModelTierSummary(
                        id=option.id,
                        label=option.label,
                        description=option.description,
                    )
                    for option in eligibility.selectable
                ],
                # A person may name any preset a delegating model may: the
                # admission gate already accepts them from a user.
                model_presets=[
                    ModelTierSummary(
                        id=option.id,
                        label=option.label,
                        description=option.description,
                    )
                    for option in eligibility.delegation
                    if option.id not in eligibility.selectable_ids
                ],
                default_model_tier=eligibility.default_tier,
                # What this deployment will actually do, not what the profile
                # asked for: a profile configured `auto` while routing is in
                # shadow mode still runs every request on its configured tier,
                # so advertising Auto would offer a control that changes
                # nothing.
                model_selection=service.effective_model_selection,
            )
        )

    # Sort profiles by ID for consistent ordering
    profiles.sort(key=lambda p: p.id)

    return ProfilesResponse(
        profiles=profiles,
        default_profile_id=default_processing_service.service_config.id,
    )
