"""Drive a single LLM turn and publish its events to the ConversationStreamHub.

Extracted from chat_api.py so the SSE endpoint can stay focused on routing
and authentication. The producer:

1. Persists the user message (via handle_chat_interaction_stream, which is
   responsible for that side effect).
2. Streams LLMStreamEvent objects from the processing service, translates
   each one into a typed hub StreamEvent, and publishes it to the hub.
3. Runs LaTeX normalization producer-side so every subscriber (original
   sender, resume reconnect, second tab) sees the same byte stream.
4. Bridges tool-confirmation requests through the hub instead of through a
   per-connection queue, so confirmation events survive client disconnects
   the same way as any other event.
5. After ``end_turn``, waits briefly for any subscriber to ack the
   ``turn_ended`` seq. If no ack arrives, fires the disconnect push
   notification (preserves the PR #879 contract).
"""

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from starlette.datastructures import State

from family_assistant.llm import LLMStreamEvent
from family_assistant.llm.messages import (
    AssistantMessage,
    ContentPartDict,
    MessageAttachmentMetadata,
    attachment_content,
    image_url_content,
    text_content,
)
from family_assistant.security.taint import (
    InMemoryTurnTaintTracker,
    TaintMetadata,
    TurnTaintState,
    merge_history_taint,
    merge_taint_state_into_tracker,
    merge_taint_state_origins,
    prompt_window_taint,
)
from family_assistant.services.confirmation_service import (
    ConfirmationService,
)
from family_assistant.services.confirmation_waiters import (
    ConfirmationResultWaiterRegistry,
)
from family_assistant.services.notification_targets import notify_conversation
from family_assistant.services.notifier import MESSAGE_CATEGORY, NotificationMetadata
from family_assistant.services.user_question_service import (
    MAX_NOTIFICATION_OPTIONS,
    format_question_notification,
)
from family_assistant.storage.database import Database
from family_assistant.tools.confirmation import render_tool_confirmation
from family_assistant.tools.outcomes import classify_tool_outcome
from family_assistant.tools.types import (
    ConfirmationOutcome,
    ToolArguments,
    ToolExecutionContext,
)
from family_assistant.utils.text_normalization import StreamingLatexNormalizer
from family_assistant.web.chat_telemetry import log_turn_event
from family_assistant.web.conversation_stream_hub import (
    ConversationStreamHub,
    StreamEvent,
    TurnStatus,
)
from family_assistant.web.tool_call_serialization import serialize_tool_call
from family_assistant.web.web_confirmation_ui_manager import WebConfirmationUIManager
from family_assistant.web.web_mid_turn_controller import WebMidTurnController

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from sqlalchemy.ext.asyncio import AsyncEngine

    from family_assistant.llm.model_selection import ResolvedModelSelection
    from family_assistant.processing import ProcessingService
    from family_assistant.processing.types import MidTurnInputProvider
    from family_assistant.services.attachment_registry import AttachmentRegistry
    from family_assistant.services.tool_call_review import TriggerReviewInput
    from family_assistant.services.turn_resumption import (
        TurnLease,
        TurnLeaseRegistry,
    )
    from family_assistant.web.web_chat_interface import WebChatInterface


logger = logging.getLogger(__name__)


# How long the producer waits after turn_ended for any subscriber to ack
# before falling back to the disconnect push. In-process consumers normally
# ack within milliseconds; this generous window absorbs network jitter for
# real clients without delaying push for genuinely disconnected ones too
# long.
DEFAULT_ACK_GRACE_SECONDS = 2.0

# Generic message published to subscribers when a turn fails and the server is
# not in debug mode. The real exception is always logged server-side; only the
# detail surfaced (and retained in the replay buffer) is gated.
GENERIC_TURN_ERROR_MESSAGE = "An internal error occurred."


@dataclass(frozen=True, slots=True)
class InitialTurnTaint:
    """The taint a turn starts from, as the producer and the stop path need it."""

    history: TaintMetadata
    context: TaintMetadata
    live: TaintMetadata


async def initial_turn_taint(
    db: Database,
    processing_service: "ProcessingService",
    *,
    interface_type: str,
    conversation_id: str,
    resumed_turn_id: str | None = None,
    request_text: str | None = None,
) -> InitialTurnTaint:
    """Read the history and context taint a turn on this conversation starts with.

    For a new turn this runs before its prompt is written, so the caller passes
    the prompt as ``request_text``: a compaction the turn will run then decides
    the same window here. A resumed turn
    starts where the interrupted run left off: the window the run started from,
    plus the rows it already produced with their recorded origin -- they are
    this turn's own, not carry-in.
    """
    window = await processing_service.load_history_window(
        db,
        interface_type=interface_type,
        conversation_id=conversation_id,
        subconversation_id=None,
        active_turn_id=resumed_turn_id,
        # The turn records any compaction this window needs when it starts; the
        # taint read only has to see the window that will result.
        record=False,
        request_text=request_text,
    )
    history_state = prompt_window_taint(window.messages)
    if resumed_turn_id is not None:
        history_state = merge_taint_state_origins(
            history_state,
            merge_history_taint(
                await db.message_history.get_by_turn_id(resumed_turn_id),
                preserve_origin=True,
            ),
            from_history=True,
            reason="Taint accumulated by the interrupted run of this turn.",
        )
    history_taint = history_state.to_metadata()
    context_taint_state = TurnTaintState.empty()
    # Gated exactly as the turn itself gates the context (see
    # ProcessingService._prepare_turn_messages_for_llm): a profile that never
    # receives the aggregated context was never exposed to its taint, and
    # stamping it here anyway would make a web turn dirtier than the same
    # profile's Telegram turn.
    if processing_service.service_config.include_aggregated_context:
        for source in (
            await processing_service.context_preparer.aggregate_context_taint_sources()
        ):
            context_taint_state = context_taint_state.add_source(source)
    live_taint_state = TurnTaintState.from_metadata(history_taint, preserve_origin=True)
    for source in context_taint_state.sources:
        live_taint_state = live_taint_state.add_source(source)
    return InitialTurnTaint(
        history=history_taint,
        context=context_taint_state.to_metadata(),
        live=live_taint_state.to_metadata(),
    )


def confirmation_service_for_state(app_state: State) -> ConfirmationService:
    """The app's shared ConfirmationService, created on first use."""
    service = getattr(app_state, "confirmation_service", None)
    if isinstance(service, ConfirmationService):
        return service
    service = ConfirmationService(db=Database(app_state.database_engine))
    app_state.confirmation_service = service
    return service


def confirmation_result_waiters_for_state(
    app_state: State,
) -> ConfirmationResultWaiterRegistry:
    """The app's shared confirmation waiter registry, created on first use."""
    waiters = getattr(app_state, "confirmation_result_waiters", None)
    if isinstance(waiters, ConfirmationResultWaiterRegistry):
        return waiters
    waiters = ConfirmationResultWaiterRegistry()
    app_state.confirmation_result_waiters = waiters
    return waiters


def content_part_for_attachment(
    attachment_id: str, content_url: str, mime_type: str
) -> ContentPartDict:
    """How a turn's trigger carries one of the user's attachments to the model."""
    if mime_type.startswith("image/"):
        return image_url_content(content_url)
    return attachment_content(attachment_id)


def trigger_content_parts_for(
    prompt: str, attachments: list[MessageAttachmentMetadata] | None
) -> list[ContentPartDict]:
    """Rebuild a turn's trigger content from its persisted prompt and attachments.

    The same parts the endpoint built when the turn arrived, so a resumed turn
    gets its documents injected again rather than only named in history.
    """
    parts: list[ContentPartDict] = [text_content(prompt)]
    for attachment in attachments or []:
        attachment_id = attachment.get("attachment_id")
        content_url = attachment.get("content_url")
        mime_type = attachment.get("mime_type")
        if attachment_id and content_url and mime_type:
            parts.append(
                content_part_for_attachment(attachment_id, content_url, mime_type)
            )
    return parts


def format_sse_event(event: StreamEvent) -> str:
    """Serialize a hub StreamEvent into the SSE wire format.

    The seq and turn_id are mirrored into the data payload (in addition to
    the SSE event-name line) so clients that only see the parsed JSON still
    have everything they need to track and resume.
    """
    payload = dict(event.payload)
    payload.setdefault("seq", event.seq)
    if event.turn_id is not None:
        payload.setdefault("turn_id", event.turn_id)
    return f"event: {event.type}\ndata: {json.dumps(payload)}\n\n"


async def run_turn_producer(
    *,
    app_state: State,
    hub: ConversationStreamHub,
    processing_service: "ProcessingService",
    web_chat_interface: "WebChatInterface",
    confirmation_service: ConfirmationService,
    confirmation_result_waiters: ConfirmationResultWaiterRegistry,
    attachment_registry: "AttachmentRegistry | None",
    conversation_id: str,
    turn_id: str,
    user_id: str,
    user_name: str,
    interface_type: str,
    trigger_content_parts: list[ContentPartDict],
    trigger_attachments: list[MessageAttachmentMetadata] | None,
    initial_history_taint_metadata: TaintMetadata,
    initial_context_taint_metadata: TaintMetadata,
    mid_turn_input_provider: "MidTurnInputProvider | None" = None,
    model_selection: "ResolvedModelSelection | None" = None,
    ack_grace_seconds: float = DEFAULT_ACK_GRACE_SECONDS,
    resume: bool = False,
    tool_call_review_trigger: "TriggerReviewInput | None" = None,
) -> None:
    """Run a single LLM turn end-to-end, publishing events to the hub.

    This is the background task POST /v1/chat/turns kicks off. The hub holds
    a strong reference to it via ``attach_producer_task`` so it survives any
    client disconnect.

    ``resume`` continues a turn an earlier process was running when it went
    away, from the rows that run persisted.
    """
    final_reply_parts: list[str] = []
    latex_normalizer = StreamingLatexNormalizer()
    live_taint_tracker = InMemoryTurnTaintTracker(
        TurnTaintState.from_metadata(
            initial_history_taint_metadata, preserve_origin=True
        )
    )
    merge_taint_state_into_tracker(
        live_taint_tracker,
        TurnTaintState.from_metadata(initial_context_taint_metadata),
    )

    chat_interfaces = getattr(app_state, "chat_interfaces", None)
    confirmation_ui_managers = getattr(app_state, "confirmation_ui_managers", None)

    # The durable web confirmation flow lives in WebConfirmationUIManager so the
    # live streaming turn and background runs (async profile delegation) share a
    # single implementation. This thin callback only resolves the per-turn
    # prompt and source message before delegating.
    web_confirmation_ui_manager = WebConfirmationUIManager(
        confirmation_service=confirmation_service,
        confirmation_result_waiters=confirmation_result_waiters,
        stream_hub=hub,
    )

    async def web_confirmation_callback(
        interface_type: str,
        conversation_id: str,
        turn_id: str | None,
        tool_name: str,
        call_id: str,
        tool_args: ToolArguments,
        timeout_seconds: float,
        context: ToolExecutionContext,
    ) -> ConfirmationOutcome:
        """Resolve the prompt/source message and delegate to the web manager."""
        confirmation_prompt = await render_tool_confirmation(
            tool_name, tool_args, context
        )
        source_message_internal_id: int | None = None
        if turn_id is not None:
            source_row = (
                await context.db_context.message_history.get_user_row_by_turn_id(
                    turn_id
                )
            )
            if source_row is not None:
                source_message_internal_id = source_row["internal_id"]

        taint_state_json = (
            context.taint_tracker.snapshot().to_metadata()
            if context.taint_tracker is not None
            else None
        )
        return await web_confirmation_ui_manager.request_confirmation(
            conversation_id=conversation_id,
            interface_type=interface_type,
            turn_id=turn_id,
            prompt_text=confirmation_prompt,
            tool_name=tool_name,
            tool_args=tool_args,
            timeout=timeout_seconds,
            target_user_id=user_id,
            tool_call_id=call_id,
            source_message_internal_id=source_message_internal_id,
            taint_state_json=taint_state_json,
            processing_profile_id=context.processing_profile_id,
            tool_call_review_authorization=context.tool_call_review_authorization,
        )

    async def produce_turn() -> None:
        stream_db_context = Database(app_state.database_engine)
        # A resumed turn's trigger attachments were announced by the original
        # run and are in history.
        if trigger_attachments and not resume:
            for attachment in trigger_attachments:
                await hub.publish(
                    conversation_id,
                    "attachment",
                    turn_id=turn_id,
                    payload={
                        "type": "attachment",
                        "source": "trigger",
                        "attachment_id": attachment.get("attachment_id"),
                        "content_url": attachment.get("content_url"),
                        "mime_type": attachment.get("mime_type"),
                        "description": attachment.get("description"),
                        "size": attachment.get("size"),
                    },
                )

        # Track the most recent reasoning_info (token/model usage) emitted
        # on a per-turn `done` event so it can be attached to turn_ended,
        # matching what the old streaming endpoint put on its final event.
        # ast-grep-ignore: no-dict-any - holds the provider's reasoning_info blob (token counts, model id, optional vendor fields) passed through verbatim to turn_ended
        last_reasoning_info: dict[str, Any] | None = None
        asked_user_question_id: str | None = None
        turn_suggested_responses: list[str] | None = None

        async for event in processing_service.handle_chat_interaction_stream(
            db_context=stream_db_context,
            interface_type=interface_type,
            conversation_id=conversation_id,
            trigger_content_parts=trigger_content_parts,
            trigger_interface_message_id=None,
            user_name=user_name,
            user_id=user_id,
            replied_to_interface_id=None,
            chat_interface=web_chat_interface,
            chat_interfaces=chat_interfaces,
            confirmation_ui_managers=confirmation_ui_managers,
            request_confirmation_callback=web_confirmation_callback,
            trigger_attachments=trigger_attachments,
            mid_turn_input_provider=mid_turn_input_provider,
            turn_id=turn_id,
            # The chat endpoint persisted the user message before launching
            # this producer, so reuse that row instead of inserting again.
            reuse_existing_user_row=True,
            taint_tracker=live_taint_tracker,
            # Already admitted by the endpoint, so a refusal reached the client
            # as a 400 rather than as an error partway through a stream.
            model_selection=model_selection,
            resume=resume,
            tool_call_review_trigger=tool_call_review_trigger,
        ):
            if event.type == "error":
                record = hub.get_turn(conversation_id, turn_id)
                if record is not None:
                    record.error_reported = True
            if event.type == "done" and event.metadata:
                raw_question = event.metadata.get("user_question")
                if isinstance(raw_question, dict):
                    raw_req_id = raw_question.get("request_id")
                    if isinstance(raw_req_id, str) and raw_req_id:
                        asked_user_question_id = raw_req_id
                raw_suggestions = event.metadata.get("suggested_responses")
                if isinstance(raw_suggestions, list) and raw_suggestions:
                    turn_suggested_responses = [
                        s for s in raw_suggestions if isinstance(s, str)
                    ]
            reasoning_info = await _publish_llm_event(
                hub=hub,
                conversation_id=conversation_id,
                turn_id=turn_id,
                event=event,
                latex_normalizer=latex_normalizer,
                final_reply_parts=final_reply_parts,
                db_context=stream_db_context,
                attachment_registry=attachment_registry,
                acting_user_id=user_id,
            )
            if reasoning_info is not None:
                last_reasoning_info = reasoning_info

        trailing = latex_normalizer.flush()
        if trailing:
            await hub.publish(
                conversation_id,
                "text",
                turn_id=turn_id,
                payload={"content": trailing},
            )

        # The streaming transaction has committed here (the `async with` block
        # exited): every message handle_chat_interaction_stream persisted is now
        # visible on other database connections. Publish turn_ended only now, so
        # a subscriber that reloads conversation history on the signal (the live
        # follow stream, another tab/device) can never read the conversation
        # before this turn's reply was committed. end_turn is idempotent, so if
        # the post-completion steps below raise into the except handler, the
        # resulting end_turn(failed) is safely ignored.
        await hub.end_turn(
            conversation_id,
            turn_id=turn_id,
            status="complete",
            reasoning_info=last_reasoning_info,
        )

        delivered = await hub.wait_for_delivery(
            conversation_id, turn_id, timeout=ack_grace_seconds
        )
        log_turn_event(
            "delivery_wait_finished",
            conversation_id=conversation_id,
            turn_id=turn_id,
            acked=delivered,
        )
        if not delivered:
            # The streaming transaction is already closed; the disconnect-push
            # notification is independent follow-up work, so give it its own
            # short-lived context rather than holding the turn's transaction
            # open across the ack grace window.
            notify_db_context = Database(app_state.database_engine)
            await _notify_disconnected_reply(
                notify_db_context,
                web_chat_interface,
                interface_type=interface_type,
                conversation_id=conversation_id,
                turn_id=turn_id,
                reply_text="".join(final_reply_parts).strip(),
                asked_user_question_id=asked_user_question_id,
                suggested_responses=turn_suggested_responses,
            )

    try:
        await produce_turn()
    except asyncio.CancelledError:
        turn_record = hub.get_turn(conversation_id, turn_id)
        if turn_record is not None and turn_record.suspended:
            # A graceful shutdown suspended the turn so another process can
            # resume it. It is not stopped: write no marker and publish no
            # turn_ended, and leave its lease for the hand-off.
            raise
        # The producer task was cancelled. This is the stop-generation path: the
        # cancel endpoint calls request_interrupt() (so should_interrupt() is
        # True here) and then task.cancel(). A bare loop teardown (no user stop)
        # leaves should_interrupt() False. Either way we must end the turn — a
        # TurnRecord left status='running' wedges the conversation because
        # pruning/eviction skip running turns. A user-requested stop ends as
        # 'cancelled' (not an error); a teardown ends as 'failed'. Re-raise so
        # cancellation still propagates.
        user_requested_stop = (
            mid_turn_input_provider is not None
            and mid_turn_input_provider.should_interrupt()
        )
        if user_requested_stop:
            # The hub turn_ended(cancelled) is in-memory only; persist a durable
            # assistant row so a refresh/reconnect (or hub eviction/restart) shows
            # the stopped turn instead of the user prompt with no reply. Commit it
            # BEFORE end_turn publishes turn_ended — follow streams reload history
            # on that signal, so the row must already be visible (matching the
            # success path's commit-before-turn_ended contract).
            await persist_stopped_reply(
                app_state.database_engine,
                interface_type=interface_type,
                conversation_id=conversation_id,
                turn_id=turn_id,
                user_id=user_id,
                reply_text="".join(final_reply_parts),
                processing_profile_id=processing_service.service_config.id,
                initial_history_taint_metadata=initial_history_taint_metadata,
                initial_context_taint_metadata=initial_context_taint_metadata,
                live_taint_metadata=live_taint_tracker.snapshot().to_metadata(),
            )
        await _fail_turn_best_effort(
            hub,
            conversation_id=conversation_id,
            turn_id=turn_id,
            latex_normalizer=latex_normalizer,
            status="cancelled" if user_requested_stop else "failed",
            error="cancelled",
        )
        raise
    except Exception as exc:
        logger.exception(
            "Turn producer failed for conv=%s turn=%s: %s",
            conversation_id,
            turn_id,
            exc,
        )
        debug_mode = getattr(app_state, "debug_mode", False)
        error_detail = str(exc) if debug_mode else GENERIC_TURN_ERROR_MESSAGE
        await _fail_turn_best_effort(
            hub,
            conversation_id=conversation_id,
            turn_id=turn_id,
            latex_normalizer=latex_normalizer,
            error=error_detail,
        )


def launch_turn_producer(
    *,
    app_state: State,
    hub: ConversationStreamHub,
    processing_service: "ProcessingService",
    web_chat_interface: "WebChatInterface",
    confirmation_service: ConfirmationService,
    confirmation_result_waiters: ConfirmationResultWaiterRegistry,
    attachment_registry: "AttachmentRegistry | None",
    conversation_id: str,
    turn_id: str,
    user_id: str,
    user_name: str,
    interface_type: str,
    trigger_content_parts: list[ContentPartDict],
    trigger_attachments: list[MessageAttachmentMetadata] | None,
    initial_history_taint_metadata: TaintMetadata,
    initial_context_taint_metadata: TaintMetadata,
    mid_turn_controller: WebMidTurnController,
    model_selection: "ResolvedModelSelection | None",
    on_orphan_cancel: "Callable[[], Awaitable[None]] | None",
    lease_registry: "TurnLeaseRegistry | None",
    lease: "TurnLease | None",
    resume: bool = False,
    tool_call_review_trigger: "TriggerReviewInput | None" = None,
) -> "asyncio.Task[None]":
    """Start a registered turn's producer and hand it to the hub and lease registry.

    The turn must already be registered with ``hub.start_turn`` and its user
    row persisted. Shared by new turns and resumed ones so both are owned,
    stoppable and suspendable in the same way.
    """
    producer_task = asyncio.create_task(
        run_turn_producer(
            app_state=app_state,
            hub=hub,
            processing_service=processing_service,
            web_chat_interface=web_chat_interface,
            confirmation_service=confirmation_service,
            confirmation_result_waiters=confirmation_result_waiters,
            attachment_registry=attachment_registry,
            conversation_id=conversation_id,
            turn_id=turn_id,
            user_id=user_id,
            user_name=user_name,
            interface_type=interface_type,
            trigger_content_parts=trigger_content_parts,
            trigger_attachments=trigger_attachments,
            initial_history_taint_metadata=initial_history_taint_metadata,
            initial_context_taint_metadata=initial_context_taint_metadata,
            mid_turn_input_provider=mid_turn_controller,
            model_selection=model_selection,
            resume=resume,
            tool_call_review_trigger=tool_call_review_trigger,
        ),
        name=f"chat-turn:{conversation_id}:{turn_id}",
    )
    hub.attach_producer_task(
        conversation_id,
        turn_id,
        producer_task,
        on_orphan_cancel=on_orphan_cancel,
    )
    if lease_registry is not None and lease is not None:

        def request_suspend() -> None:
            # Flag the record before the controller, so a producer that halts
            # on the controller's interrupt already sees itself as suspended.
            record = hub.get_turn(conversation_id, turn_id)
            if record is not None:
                record.suspended = True
            mid_turn_controller.request_suspend()

        lease_registry.track(
            lease,
            producer_task,
            database=Database(app_state.database_engine),
            request_suspend=request_suspend,
        )
    return producer_task


async def _fail_turn_best_effort(
    hub: ConversationStreamHub,
    *,
    conversation_id: str,
    turn_id: str,
    latex_normalizer: StreamingLatexNormalizer,
    error: str,
    status: TurnStatus = "failed",
) -> None:
    """End a turn as failed/cancelled, flushing any buffered trailing text first.

    Used by both the exception and cancellation paths so a wedged turn is
    always closed out. ``status`` is ``"failed"`` for genuine errors and
    ``"cancelled"`` for a user-requested stop. Every step is guarded so a
    secondary failure (e.g. the loop tearing down during cancellation) can't
    mask the original cause or leave the turn ``running``.
    """
    try:
        trailing = latex_normalizer.flush()
        if trailing:
            await hub.publish(
                conversation_id,
                "text",
                turn_id=turn_id,
                payload={"content": trailing},
            )
    except Exception:
        logger.exception(
            "Failed to flush trailing text on failed turn for conv=%s turn=%s",
            conversation_id,
            turn_id,
        )
    try:
        await hub.end_turn(
            conversation_id,
            turn_id=turn_id,
            status=status,
            error=error,
        )
    except Exception:
        logger.exception(
            "Failed to publish turn_ended(%s) for conv=%s turn=%s",
            status,
            conversation_id,
            turn_id,
        )


async def persist_stopped_reply(
    database_engine: "AsyncEngine",
    *,
    interface_type: str,
    conversation_id: str,
    turn_id: str,
    user_id: str,
    reply_text: str,
    processing_profile_id: str,
    initial_history_taint_metadata: TaintMetadata,
    initial_context_taint_metadata: TaintMetadata,
    live_taint_metadata: TaintMetadata,
) -> None:
    """Persist a durable assistant row for a user-stopped turn.

    Mirrors the optimistic 'stopped' bubble: the partial reply if any (what the
    live client already rendered), else a Stopped marker. Tagged with the active
    ``processing_profile_id`` so it's loaded into this profile's future LLM
    context (history is filtered by profile id) rather than leaving the user
    prompt looking unanswered. Uses its own short DB context because the
    streaming transaction is being torn down by the cancellation. Best-effort —
    failing to persist must not mask the stop.

    Deliberately carries no model-tier record. The envelope the endpoint
    admitted is not the one the turn ran on -- Auto settles that inside
    ``handle_chat_interaction_stream``, which a cancelled turn never returns
    from -- so stamping what is reachable here would record a tier the run may
    not have used. Absent is readable; wrong is not.
    """
    content = reply_text.strip() or "_Stopped._"

    async def persist_reply() -> None:
        db_context = Database(database_engine)
        # The partial reply was generated by this turn, so its taint state
        # is the merge of the turn's already-persisted rows (user prompt
        # plus any tool results committed before the stop).
        turn_messages = await db_context.message_history.get_by_turn_id(turn_id)
        stopped_taint_tracker = InMemoryTurnTaintTracker(
            TurnTaintState.from_metadata(
                initial_history_taint_metadata, preserve_origin=True
            )
        )
        merge_taint_state_into_tracker(
            stopped_taint_tracker,
            TurnTaintState.from_metadata(initial_context_taint_metadata),
        )
        merge_taint_state_into_tracker(
            stopped_taint_tracker,
            TurnTaintState.from_metadata(live_taint_metadata, preserve_origin=True),
        )
        merge_taint_state_into_tracker(
            stopped_taint_tracker,
            merge_history_taint(turn_messages, preserve_origin=True),
        )
        stopped_taint_metadata = stopped_taint_tracker.snapshot().to_metadata()
        await db_context.message_history.add_message(
            AssistantMessage(
                content=content,
                taint_metadata=stopped_taint_metadata,
            ),
            interface_type=interface_type,
            conversation_id=conversation_id,
            timestamp=datetime.now(UTC),
            turn_id=turn_id,
            user_id=user_id,
            processing_profile_id=processing_profile_id,
        )

    try:
        await persist_reply()
    except Exception:
        logger.warning(
            "Failed to persist stopped reply for conv=%s turn=%s",
            conversation_id,
            turn_id,
            exc_info=True,
        )


class HubTurnEventPublisher:
    """Publishes a turn's events to the hub as the streaming producer does.

    For a turn that runs outside :func:`run_turn_producer` -- a delegation wake
    turn -- so that viewers see it live and its steering messages are echoed
    back to the client that sent them.
    """

    def __init__(
        self,
        *,
        hub: ConversationStreamHub,
        conversation_id: str,
        turn_id: str,
        db_context: Database,
        attachment_registry: "AttachmentRegistry | None",
        acting_user_id: str | None,
    ) -> None:
        self._hub = hub
        self._conversation_id = conversation_id
        self._turn_id = turn_id
        self._db_context = db_context
        self._attachment_registry = attachment_registry
        self._acting_user_id = acting_user_id
        self._latex_normalizer = StreamingLatexNormalizer()
        self._final_reply_parts: list[str] = []

    async def publish(self, event: LLMStreamEvent) -> None:
        await _publish_llm_event(
            hub=self._hub,
            conversation_id=self._conversation_id,
            turn_id=self._turn_id,
            event=event,
            latex_normalizer=self._latex_normalizer,
            final_reply_parts=self._final_reply_parts,
            db_context=self._db_context,
            attachment_registry=self._attachment_registry,
            acting_user_id=self._acting_user_id,
        )

    async def flush(self) -> None:
        """Publish any text the LaTeX normalizer is still holding back."""
        trailing = self._latex_normalizer.flush()
        if trailing:
            await self._hub.publish(
                self._conversation_id,
                "text",
                turn_id=self._turn_id,
                payload={"content": trailing},
            )


async def _publish_llm_event(
    *,
    hub: ConversationStreamHub,
    conversation_id: str,
    turn_id: str,
    event: LLMStreamEvent,
    latex_normalizer: StreamingLatexNormalizer,
    final_reply_parts: list[str],
    db_context: Database,
    attachment_registry: "AttachmentRegistry | None",
    acting_user_id: str | None,
    # ast-grep-ignore: no-dict-any - returns the provider's reasoning_info blob (token counts, model id, optional vendor fields) verbatim for the turn_ended payload
) -> dict[str, Any] | None:
    """Translate a single LLMStreamEvent into hub publishes.

    LaTeX normalization runs producer-side so every subscriber sees identical
    bytes regardless of when they joined.

    Returns the ``reasoning_info`` carried on a ``done`` event (token/model
    usage), if any, so the caller can attach it to ``turn_ended``; ``None`` for
    every other event type.
    """
    if event.type == "content":
        if event.content:
            final_reply_parts.append(event.content)
            normalized = latex_normalizer.feed(event.content)
            if normalized:
                await hub.publish(
                    conversation_id,
                    "text",
                    turn_id=turn_id,
                    payload={"content": normalized},
                )
    elif event.type == "tool_call":
        # A new tool round means more turns follow; drop any preamble so the
        # disconnect push only carries the final answer.
        final_reply_parts.clear()
        if event.tool_call:
            await hub.publish(
                conversation_id,
                "tool_call",
                turn_id=turn_id,
                payload={"tool_call": serialize_tool_call(event.tool_call)},
            )
    elif event.type == "tool_result":
        # ast-grep-ignore: no-dict-any - tool_result payload aggregates the tool's heterogeneous result string with optional attachment metadata; serialized verbatim to clients
        payload: dict[str, Any] = {
            "tool_call_id": event.tool_call_id,
            "result": event.tool_result,
            "outcome": classify_tool_outcome(event.tool_result, event.error),
        }
        if event.metadata and "attachments" in event.metadata:
            payload["attachments"] = event.metadata["attachments"]
        await hub.publish(
            conversation_id, "tool_result", turn_id=turn_id, payload=payload
        )
    elif event.type == "done":
        # Per-agentic-turn done: flush LaTeX so trailing ambiguous bytes don't
        # bleed into the next round's opening tokens.
        trailing = latex_normalizer.flush()
        if trailing:
            await hub.publish(
                conversation_id,
                "text",
                turn_id=turn_id,
                payload={"content": trailing},
            )
        if (
            attachment_registry is not None
            and event.metadata
            and "attachment_ids" in event.metadata
        ):
            for attachment_id in event.metadata["attachment_ids"]:
                try:
                    attachment_info = await attachment_registry.get_attachment(
                        db_context, attachment_id, acting_user_id=acting_user_id
                    )
                except Exception:
                    logger.exception(
                        "Failed to fetch attachment %s for emit", attachment_id
                    )
                    continue
                if attachment_info is None:
                    logger.warning("Attachment %s not found in registry", attachment_id)
                    continue
                await hub.publish(
                    conversation_id,
                    "attachment",
                    turn_id=turn_id,
                    payload={
                        "type": "attachment",
                        "source": "response",
                        "attachment_id": attachment_id,
                        "content_url": attachment_info.content_url,
                        "mime_type": attachment_info.mime_type,
                        "description": attachment_info.description,
                        "size": attachment_info.size,
                    },
                )
        if event.metadata:
            raw_suggestions = event.metadata.get("suggested_responses")
            if isinstance(raw_suggestions, list) and raw_suggestions:
                await hub.publish(
                    conversation_id,
                    "suggested_responses",
                    turn_id=turn_id,
                    payload={"suggestions": list(raw_suggestions)},
                )
            raw_question = event.metadata.get("user_question")
            if isinstance(raw_question, dict):
                await hub.publish(
                    conversation_id,
                    "user_question_request",
                    turn_id=turn_id,
                    payload=dict(raw_question),
                )
            reasoning_info = event.metadata.get("reasoning_info")
            # MessageReasoningInfo is a TypedDict; widen to a plain dict so the
            # hub stays decoupled from the LLM message types and the payload
            # serializes cleanly on the wire.
            return dict(reasoning_info) if reasoning_info is not None else None
    elif event.type == "user_input":
        # A mid-turn steering message the user sent while this turn was running.
        # The loop already injected it into the LLM context and yielded it here;
        # surfacing it as a hub event lets live viewers (and resume/replay) render
        # the steering message as a user bubble. Persistence is handled by the
        # service save path, so this branch is display-only.
        if event.content:
            user_input_payload: dict[str, str] = {
                "type": "user_input",
                "content": event.content,
            }
            # Present only for a client that supplied one when it steered. It
            # identifies the submission, so the sender can recognise its own
            # message rather than guessing from identical text.
            if event.input_id:
                user_input_payload["input_id"] = event.input_id
            await hub.publish(
                conversation_id,
                "user_input",
                turn_id=turn_id,
                payload=user_input_payload,
            )
    elif event.type == "error":
        # ast-grep-ignore: no-dict-any - error event payload carries free-form error string plus optional error_id from provider; structured typing belongs to a future error-codes design, not the hub
        error_payload: dict[str, Any] = {"error": event.error or "An error occurred"}
        if event.metadata:
            error_id = event.metadata.get("error_id")
            if error_id:
                error_payload["error_id"] = error_id
        await hub.publish(
            conversation_id, "error", turn_id=turn_id, payload=error_payload
        )


async def _notify_disconnected_reply(
    db_context: Database,
    web_chat_interface: "WebChatInterface",
    *,
    interface_type: str,
    conversation_id: str,
    turn_id: str,
    reply_text: str,
    asked_user_question_id: str | None = None,
    suggested_responses: list[str] | None = None,
) -> None:
    """Deliver a completed assistant reply or pending question via push when no subscriber acked.

    Same contract as the original chat_api implementation: skip if there's
    no reply text (nor pending question) and no notifier configured. The ack
    check happens upstream (``hub.wait_for_delivery``) so by the time this
    fires we know the live stream did NOT deliver the turn end to anyone
    listening.
    """
    notifier = getattr(web_chat_interface, "notifier", None)
    if notifier is None:
        log_turn_event(
            "push_skipped",
            conversation_id=conversation_id,
            turn_id=turn_id,
            reason="no_notifier",
        )
        return

    if asked_user_question_id:
        question_row = await db_context.user_questions.get(asked_user_question_id)
        if question_row is not None and question_row["status"] == "pending":
            title, body, metadata = format_question_notification(question_row)
            try:
                dispatched = await notify_conversation(
                    notifier,
                    db_context,
                    interface_type=interface_type,
                    conversation_id=conversation_id,
                    title=title,
                    body=body,
                    metadata=metadata,
                )
            except Exception:
                log_turn_event(
                    "push_failed", conversation_id=conversation_id, turn_id=turn_id
                )
                logger.warning(
                    "Failed to send question push notification for conv=%s",
                    conversation_id,
                    exc_info=True,
                )
            else:
                log_turn_event(
                    "push_sent" if dispatched else "push_skipped",
                    conversation_id=conversation_id,
                    turn_id=turn_id,
                    reason=None if dispatched else "not_dispatched",
                )
            return

    if not reply_text:
        log_turn_event(
            "push_skipped",
            conversation_id=conversation_id,
            turn_id=turn_id,
            reason="no_reply_text",
        )
        return
    clean_suggestions = (
        suggested_responses[:MAX_NOTIFICATION_OPTIONS] if suggested_responses else None
    )
    try:
        dispatched = await notify_conversation(
            notifier,
            db_context,
            interface_type=interface_type,
            conversation_id=conversation_id,
            title="New message",
            body=reply_text[:200],
            metadata=NotificationMetadata(
                category=MESSAGE_CATEGORY,
                conversation_id=conversation_id,
                turn_id=turn_id,
                suggested_responses=clean_suggestions,
                allow_free_text=True if clean_suggestions else None,
                mutable_content=True if clean_suggestions else None,
            ),
        )
    except Exception:
        log_turn_event("push_failed", conversation_id=conversation_id, turn_id=turn_id)
        logger.warning(
            "Failed to send disconnect push notification for conv=%s",
            conversation_id,
            exc_info=True,
        )
    else:
        log_turn_event(
            "push_sent" if dispatched else "push_skipped",
            conversation_id=conversation_id,
            turn_id=turn_id,
            reason=None if dispatched else "not_dispatched",
        )
