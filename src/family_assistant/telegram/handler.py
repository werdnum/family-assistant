from __future__ import annotations

import asyncio
import base64
import contextlib
import html
import io
import logging
import os
import traceback
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from opentelemetry import trace
from sqlalchemy import update as sqlalchemy_update
from telegram import (
    Bot,
    ForceReply,
    InlineKeyboardMarkup,
    Message,
    MessageOriginChannel,
    MessageOriginChat,
    MessageOriginHiddenUser,
    MessageOriginUser,
    ReactionTypeEmoji,
    Update,
)
from telegram.constants import ChatAction, ParseMode, ReactionEmoji
from telegram.error import BadRequest, Conflict, TelegramError
from telegram.ext import (
    CallbackContext,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from family_assistant.llm.messages import (
    ContentPartDict,
    image_url_content,
    text_content,
)
from family_assistant.llm.model_selection import (
    ModelSelectionRequest,
    ModelTierNotPermitted,
)
from family_assistant.processing import ProcessingService
from family_assistant.processing.types import (
    MidTurnUserInput,
    RequestConfirmationCallback,
)
from family_assistant.services.turn_resumption import (
    TurnLease,
    TurnLeaseRegistry,
    TurnResumePayload,
    resumed_model_selection,
)
from family_assistant.services.user_identity import (
    ResolvedUserIdentity,
    UserIdentityResolutionError,
    UserIdentityResolver,
)
from family_assistant.services.user_question_service import (
    UserQuestionAlreadyResolvedError,
    UserQuestionNotFoundError,
    UserQuestionService,
)
from family_assistant.storage.message_history import (
    message_history_table,  # For error handling db update
)
from family_assistant.telegram.chunking import (
    CHUNK_SEND_DELAY_SECONDS,
    TELEGRAM_MAX_MESSAGE_LENGTH,
    split_message_text,
)
from family_assistant.telegram.commands import (
    BUILT_IN_COMMANDS,
    normalize_slash_command,
)
from family_assistant.telegram.markdown_utils import convert_to_telegram_markdown
from family_assistant.telegram.rich_messages import (
    is_rich_message_compatibility_error,
    send_rich_message,
    should_attempt_rich_message,
)
from family_assistant.telegram.turn_resumption import TELEGRAM_RESUMER
from family_assistant.telegram.types import AttachmentData, TriggerAttachment
from family_assistant.telegram.user_questions import (
    QuestionAnswerCallback,
    QuestionSubmitCallback,
    QuestionToggleCallback,
    TelegramQuestionDraftStore,
    build_question_keyboard,
    build_reply_markup_for_assistant_message,
    parse_suggested_response_callback,
    parse_user_question_callback,
)
from family_assistant.tools.confirmation import render_tool_confirmation

if TYPE_CHECKING:
    from telegram import CallbackQuery

    from family_assistant.interfaces import ChatInterface
    from family_assistant.llm.model_selection import ResolvedModelSelection
    from family_assistant.processing import DelegatableService
    from family_assistant.storage.database import Database
    from family_assistant.storage.types import MessageHistoryRow
    from family_assistant.storage.user_questions import UserQuestionRow
    from family_assistant.telegram.protocols import (
        ConfirmationUIManager,
        MessageBatcher,
    )
    from family_assistant.telegram.service import TelegramService
    from family_assistant.telegram.ui import TelegramConfirmationUIManager
    from family_assistant.tools.types import ConfirmationOutcome, ToolExecutionContext

logger = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)


@dataclass(frozen=True)
class _SlashCommandInvocation:
    """One authorized ``/command <request>`` message, before it is dispatched."""

    chat_id: int
    command: str
    """The leading word, with its slash, as the command maps are keyed."""
    request_text: str
    resolved_user: ResolvedUserIdentity


_QUEUED_STEER_REACTION = ReactionEmoji.WRITING_HAND
_SEEN_STEER_REACTION = ReactionEmoji.EYES


@dataclass
class _QueuedMidTurnUpdate:
    """A live update held for the running turn.

    ``user_input`` is the steering text injected into the turn. An update with
    no ``user_input`` (one carrying attachments, which steering cannot hand to
    the model) is held only to run as a follow-up turn once this one ends.
    """

    update: Update
    attachments: list[AttachmentData] | None
    user_input: MidTurnUserInput | None
    user_input_consumed: bool = False
    discarded: bool = False


def _forward_context(message: Message) -> str:
    """The ``(forwarded from <name>) `` prefix for a forwarded message, or ``""``."""
    origin = message.forward_origin
    if origin is None:
        return ""
    original_sender_name = "Unknown Sender"
    if isinstance(origin, MessageOriginUser):
        original_sender_name = origin.sender_user.first_name or "User"
    elif isinstance(origin, MessageOriginHiddenUser):
        original_sender_name = origin.sender_user_name or "Hidden User"
    elif isinstance(origin, MessageOriginChat):
        original_sender_name = origin.sender_chat.title or "Chat"
    elif isinstance(origin, MessageOriginChannel):
        original_sender_name = origin.chat.title or "Channel"
    return f"(forwarded from {original_sender_name}) "


def _telegram_message_id(interface_message_id: str | None) -> int | None:
    """A stored interface message id as a Telegram message id, if it is one.

    A turn whose trigger had no message id stores a ``temp_`` placeholder.
    """
    if interface_message_id is None or not interface_message_id.isdigit():
        return None
    return int(interface_message_id)


def _resumed_trigger_content_parts(
    user_row: MessageHistoryRow,
) -> list[ContentPartDict]:
    """Rebuild a resumed turn's trigger content as ``process_batch`` built it."""
    parts: list[ContentPartDict] = [text_content(user_row["content"] or "")]
    for attachment in user_row["attachments"] or []:
        content_url = attachment.get("content_url")
        mime_type = str(
            attachment.get("content_type") or attachment.get("mime_type") or ""
        )
        if content_url and (
            mime_type.startswith(("image/", "video/", "audio/"))
            or mime_type == "application/pdf"
        ):
            parts.append(image_url_content(content_url))
    return parts


class TelegramMidTurnController:
    """Tracks live user updates for one active Telegram turn."""

    def __init__(
        self,
        *,
        on_queued: Callable[[int], Awaitable[None]] | None = None,
        on_seen: Callable[[list[int]], Awaitable[None]] | None = None,
        on_discarded: Callable[[list[int]], Awaitable[None]] | None = None,
    ) -> None:
        self._lock = asyncio.Lock()
        # Serializes reaction transitions (queued -> seen/discarded) so an
        # in-flight "queued" reaction cannot race ahead of or overwrite a
        # subsequent "seen" or clear call.
        self._reaction_lock = asyncio.Lock()
        self._queued_updates: list[_QueuedMidTurnUpdate] = []
        self._interrupted = False
        self._suspend_requested = False
        self._on_queued = on_queued
        self._on_seen = on_seen
        self._on_discarded = on_discarded

    def request_interrupt(self) -> None:
        self._interrupted = True

    def request_suspend(self) -> None:
        """Halt at the next loop boundary so another process can resume the turn."""
        self._suspend_requested = True

    @property
    def suspend_requested(self) -> bool:
        return self._suspend_requested

    def should_interrupt(self) -> bool:
        return self._interrupted or self._suspend_requested

    async def add_update(
        self,
        update: Update,
        attachments: list[AttachmentData] | None,
        user_input: MidTurnUserInput | None,
    ) -> None:
        entry = _QueuedMidTurnUpdate(
            update=update,
            attachments=attachments,
            user_input=user_input,
        )
        async with self._lock:
            self._queued_updates.append(entry)
        if self._on_queued is not None and update.message is not None:
            message_id = update.message.message_id
            async with self._reaction_lock:
                if not entry.user_input_consumed and not entry.discarded:
                    await self._on_queued(message_id)

    async def drain_pending_mid_turn_inputs(self) -> list[MidTurnUserInput]:
        seen_message_ids: list[int] = []
        async with self._lock:
            pending: list[MidTurnUserInput] = []
            for item in self._queued_updates:
                if item.user_input is not None and not item.user_input_consumed:
                    pending.append(item.user_input)
                    item.user_input_consumed = True
                    if item.update.message is not None:
                        seen_message_ids.append(item.update.message.message_id)
        if seen_message_ids and self._on_seen is not None:
            async with self._reaction_lock:
                await self._on_seen(seen_message_ids)
        return pending

    async def pop_unconsumed_batch(
        self,
    ) -> list[tuple[Update, list[AttachmentData] | None]]:
        async with self._lock:
            pending = [
                item for item in self._queued_updates if not item.user_input_consumed
            ]
            for item in pending:
                item.user_input_consumed = True
            self._queued_updates = []
        seen_message_ids = [
            item.update.message.message_id
            for item in pending
            if item.update.message is not None
        ]
        if seen_message_ids and self._on_seen is not None:
            async with self._reaction_lock:
                await self._on_seen(seen_message_ids)
        return [(item.update, item.attachments) for item in pending]

    async def discard_unconsumed(self) -> None:
        """Drop unconsumed queued updates (e.g. when a turn is interrupted)."""
        async with self._lock:
            pending = [
                item for item in self._queued_updates if not item.user_input_consumed
            ]
            for item in pending:
                item.discarded = True
            self._queued_updates = []
        discarded_message_ids = [
            item.update.message.message_id
            for item in pending
            if item.update.message is not None
        ]
        if discarded_message_ids and self._on_discarded is not None:
            async with self._reaction_lock:
                await self._on_discarded(discarded_message_ids)


class TelegramUpdateHandler:  # Renamed from TelegramBotHandler
    """Handles specific Telegram updates (messages, commands) and delegates processing."""

    def __init__(
        self,
        telegram_service: TelegramService,  # Accept the service instance
        user_identity_resolver: UserIdentityResolver,
        processing_service: ProcessingService,  # Use string quote for forward reference
        database: Database,
        message_batcher: MessageBatcher
        | None,  # Inject the batcher, can be None initially
        confirmation_manager: TelegramConfirmationUIManager,  # Inject confirmation manager
    ) -> None:
        """Initializes the TelegramUpdateHandler.

        Args:
            telegram_service: The parent TelegramService instance.
            user_identity_resolver: Resolver for Telegram user authorization.
            processing_service: The processing service for handling interactions.
            database: Handle for this deployment's database.
            message_batcher: Message batcher for grouping messages.
            confirmation_manager: Manager for tool confirmation UI.
        """
        # Check for debug mode environment variable
        # Task event notification is now handled automatically in storage layer
        self.debug_mode = (
            os.environ.get("ASSISTANT_DEBUG_MODE", "false").lower() == "true"
        )
        logger.info(f"Debug mode enabled: {self.debug_mode}")

        self.telegram_service = telegram_service  # Store the service instance

        # application is accessed via telegram_service.application if needed
        self.user_identity_resolver = user_identity_resolver
        self.processing_service = processing_service  # Store the service instance
        self.database = database
        self.message_batcher = message_batcher  # Store the injected batcher
        self.confirmation_manager: TelegramConfirmationUIManager = (
            confirmation_manager  # Store the injected manager
        )
        self._active_mid_turns: dict[int, TelegramMidTurnController] = {}
        self._active_processing_tasks: dict[int, asyncio.Task[None]] = {}
        # Strong references to resumed turns, which no update handler owns.
        self._resumed_turn_tasks: set[asyncio.Task[None]] = set()
        self._question_drafts = TelegramQuestionDraftStore()

    def _resolve_telegram_user(
        self, telegram_user_id: int
    ) -> ResolvedUserIdentity | None:
        try:
            return self.user_identity_resolver.resolve_telegram_user(telegram_user_id)
        except UserIdentityResolutionError as exc:
            logger.warning("Unauthorized Telegram user %s: %s", telegram_user_id, exc)
            return None

    async def _cancel_pending_media_group_if_any(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Roll back the matching ``notify_pending_media_group`` call.

        Used by the message handler's exception paths to keep the batcher's
        outstanding-download counter accurate when attachment processing
        aborts before reaching ``add_to_batch``.
        """
        if (
            self.message_batcher is None
            or update.effective_chat is None
            or update.message is None
            or update.message.media_group_id is None
        ):
            return
        await self.message_batcher.cancel_pending_media_group(
            update.effective_chat.id, update.message.media_group_id, context
        )

    def _get_chat_interfaces(self) -> dict[str, ChatInterface] | None:
        """Get chat_interfaces registry from FastAPI app state for cross-interface messaging.

        Returns:
            Dictionary mapping interface types to ChatInterface instances, or None if unavailable
        """
        if self.telegram_service.fastapi_app:
            return getattr(
                self.telegram_service.fastapi_app.state, "chat_interfaces", None
            )
        return None

    def _get_confirmation_ui_managers(
        self,
    ) -> dict[str, ConfirmationUIManager] | None:
        """Get confirmation UI manager registry from FastAPI app state."""
        if self.telegram_service.fastapi_app:
            return getattr(
                self.telegram_service.fastapi_app.state,
                "confirmation_ui_managers",
                None,
            )
        return None

    def _build_mid_turn_user_input(
        self,
        update: Update,
        attachments: list[AttachmentData] | None,
        user_name: str,
    ) -> MidTurnUserInput | None:
        """Convert a live Telegram update into steering text for the active turn.

        Returns ``None`` for an update steering cannot carry: one with
        attachments (steering text has no way to hand the model a file), or one
        with no text.
        """
        if update.message is None or attachments:
            return None

        text = (update.message.caption or update.message.text or "").strip()
        if not text:
            return None
        text = f"{_forward_context(update.message)}{text}"

        return MidTurnUserInput(
            content=text,
            interface_message_id=str(update.message.message_id),
            user_name=user_name,
        )

    async def _set_message_reaction(
        self,
        chat_id: int,
        message_id: int,
        emoji: ReactionEmoji | None,
    ) -> None:
        """Best-effort emoji reaction update on a Telegram message."""
        application = self.telegram_service.application
        if application is None:
            return
        reaction = [ReactionTypeEmoji(emoji=emoji)] if emoji is not None else []
        try:
            await application.bot.set_message_reaction(
                chat_id=chat_id,
                message_id=message_id,
                reaction=reaction,
            )
        except TelegramError as exc:
            logger.debug(
                "Could not set reaction %r on message %s in chat %s: %s",
                emoji,
                message_id,
                chat_id,
                exc,
            )

    def _reserve_turn_slot(self, chat_id: int) -> TelegramMidTurnController:
        """Claim this chat's turn slot synchronously, ahead of running the turn.

        For a turn that must await before it can run: claiming the slot first
        means a message arriving in between steers this turn instead of
        starting a rival one. Hand the controller to ``_active_turn``.
        """

        async def _mark_queued(message_id: int) -> None:
            await self._set_message_reaction(
                chat_id, message_id, _QUEUED_STEER_REACTION
            )

        async def _mark_seen(message_ids: list[int]) -> None:
            for message_id in message_ids:
                await self._set_message_reaction(
                    chat_id, message_id, _SEEN_STEER_REACTION
                )

        async def _clear_discarded(message_ids: list[int]) -> None:
            for message_id in message_ids:
                await self._set_message_reaction(chat_id, message_id, None)

        controller = TelegramMidTurnController(
            on_queued=_mark_queued,
            on_seen=_mark_seen,
            on_discarded=_clear_discarded,
        )
        self._active_mid_turns[chat_id] = controller
        return controller

    def _release_turn_slot(
        self, chat_id: int, controller: TelegramMidTurnController
    ) -> None:
        if self._active_mid_turns.get(chat_id) is controller:
            self._active_mid_turns.pop(chat_id, None)

    @contextlib.asynccontextmanager
    async def _active_turn(
        self,
        chat_id: int,
        controller: TelegramMidTurnController | None = None,
    ) -> AsyncGenerator[TelegramMidTurnController]:
        """Hold this chat's turn slot for the length of one LLM loop.

        Telegram dispatches updates concurrently, so this registration is the
        only thing standing between a conversation and two loops reading and
        writing its history at once. Holding the slot is what makes a message
        arriving mid-turn steer the running turn rather than start a second one,
        and what lets ``/interrupt`` find the task to cancel.

        Every path that calls ``handle_chat_interaction`` for a Telegram chat
        goes through here -- a plain message and a slash command alike.
        """
        if controller is None:
            controller = self._reserve_turn_slot(chat_id)
        current_task = asyncio.current_task()
        if current_task is not None:
            self._active_processing_tasks[chat_id] = current_task
        try:
            yield controller
        finally:
            self._release_turn_slot(chat_id, controller)
            if (
                current_task is not None
                and self._active_processing_tasks.get(chat_id) is current_task
            ):
                self._active_processing_tasks.pop(chat_id, None)
            if controller.should_interrupt():
                with contextlib.suppress(asyncio.CancelledError):
                    await controller.discard_unconsumed()

    async def _route_mid_turn_update_if_active(
        self,
        update: Update,
        chat_id: int,
        user_name: str,
        attachments: list[AttachmentData] | None,
    ) -> bool:
        """Hold an update for the running Telegram turn, if there is one.

        Text steers the running turn. An update with attachments is held to
        run as its own turn once the running one ends, so the files are
        registered and shown to the model the way any other message's are.
        """
        controller = self._active_mid_turns.get(chat_id)
        if controller is None:
            return False

        user_input = self._build_mid_turn_user_input(update, attachments, user_name)
        if user_input is None and not attachments:
            return False

        await controller.add_update(update, attachments, user_input)
        return True

    async def _send_message_chunks(
        self,
        bot: Bot,
        chat_id: int,
        text: str,
        parse_mode: ParseMode | None,
        reply_to_message_id: int | None,
        reply_markup: ForceReply | InlineKeyboardMarkup | None = None,
    ) -> Message | None:
        """Sends a message, splitting it into chunks if it's too long."""
        chunks = split_message_text(text)
        if not chunks:  # Do not send empty messages
            logger.warning(
                f"Attempted to send empty message to chat {chat_id}. Aborting."
            )
            return None
        if len(chunks) > 1:
            logger.info(
                f"Message to chat {chat_id} exceeds {TELEGRAM_MAX_MESSAGE_LENGTH} chars. "
                f"Sending as {len(chunks)} messages."
            )

        markup_chunk_index = (
            len(chunks) - 1 if isinstance(reply_markup, InlineKeyboardMarkup) else 0
        )
        first_sent_message: Message | None = None
        for i, chunk_text in enumerate(chunks):
            sent_msg = await bot.send_message(
                chat_id=chat_id,
                text=chunk_text,
                parse_mode=parse_mode,
                reply_to_message_id=reply_to_message_id if i == 0 else None,
                reply_markup=reply_markup if i == markup_chunk_index else None,
            )
            if i == 0:
                first_sent_message = sent_msg
            if i < len(chunks) - 1:
                await asyncio.sleep(CHUNK_SEND_DELAY_SECONDS)
        return first_sent_message

    @contextlib.asynccontextmanager
    async def _typing_notifications(
        self,
        bot: Bot,
        chat_id: int,
        action: str = ChatAction.TYPING,
    ) -> AsyncGenerator[None]:
        """Context manager to send typing notifications periodically."""
        stop_event = asyncio.Event()

        async def typing_loop() -> None:
            while not stop_event.is_set():
                try:
                    await bot.send_chat_action(chat_id=chat_id, action=action)
                except Exception as e:
                    # Typing indicators are non-critical UX niceties - don't fail the message flow
                    # This also handles telegram-test-api which doesn't support sendChatAction
                    logger.debug(f"Could not send chat action (non-critical): {e}")
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop_event.wait(), timeout=4.5)

        typing_task = asyncio.create_task(typing_loop())
        try:
            yield
        finally:
            stop_event.set()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(typing_task, timeout=1.0)

    def _confirmation_callback_for(
        self, target_user_id: str
    ) -> RequestConfirmationCallback:
        """The tool-confirmation callback for a turn acting for ``target_user_id``."""

        async def confirmation_callback_wrapper(
            interface_type: str,
            conversation_id: str,
            turn_id: str | None,
            tool_name: str,
            call_id: str,
            # ast-grep-ignore: no-dict-any - tool args have varying keys per tool
            tool_args: dict[str, Any],
            timeout_seconds: float,
            context: ToolExecutionContext,
        ) -> ConfirmationOutcome:
            logger.debug("confirmation_callback_wrapper called!")
            prompt_text = await render_tool_confirmation(tool_name, tool_args, context)

            source_message_internal_id = None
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
            result = await self.confirmation_manager.request_confirmation(
                conversation_id=conversation_id,
                interface_type=interface_type,
                turn_id=turn_id,
                prompt_text=prompt_text,
                tool_name=tool_name,
                tool_args=tool_args,
                timeout=timeout_seconds,
                target_user_id=target_user_id,
                tool_call_id=call_id,
                source_message_internal_id=source_message_internal_id,
                taint_state_json=taint_state_json,
                processing_profile_id=context.processing_profile_id,
                tool_call_review_authorization=(context.tool_call_review_authorization),
            )
            return result

        return confirmation_callback_wrapper

    async def _deliver_turn_reply(
        self,
        bot: Bot,
        chat_id: int,
        *,
        text_reply: str | None,
        assistant_internal_id: int | None,
        error_traceback: str | None,
        attachment_ids: list[str] | None,
        reply_to_message_id: int | None,
        on_behalf_of_user_id: str,
    ) -> None:
        """Send a finished turn's reply (or its error) and record the delivery.

        Stamping the sent message id on the reply's row is what marks it
        delivered, which is how a resumed turn tells a reply that still needs
        sending from one that went out before the process stopped.
        """
        force_reply_markup = ForceReply(selective=False)

        if text_reply:
            interactive_markup = await build_reply_markup_for_assistant_message(
                self.database, assistant_internal_id
            )
            reply_markup: ForceReply | InlineKeyboardMarkup = (
                interactive_markup or force_reply_markup
            )
            sent_assistant_message = None
            if should_attempt_rich_message(text_reply):
                try:
                    sent_assistant_message = await send_rich_message(
                        bot=bot,
                        chat_id=chat_id,
                        text=text_reply,
                        reply_to_message_id=reply_to_message_id,
                        reply_markup=reply_markup,
                    )
                    logger.info(
                        "Sent assistant response as Telegram rich message to chat %s.",
                        chat_id,
                    )
                except Exception as rich_err:
                    if not is_rich_message_compatibility_error(rich_err):
                        raise
                    logger.info(
                        "Telegram rejected rich message (%s); falling back to standard sendMessage.",
                        rich_err,
                    )

            if sent_assistant_message is None:
                # Convert to Telegram MarkdownV2 with bug fixes
                text_to_send, parse_mode = convert_to_telegram_markdown(text_reply)

                try:
                    sent_assistant_message = await self._send_message_chunks(
                        bot=bot,
                        chat_id=chat_id,
                        text=text_to_send,
                        parse_mode=ParseMode.MARKDOWN_V2 if parse_mode else None,
                        reply_to_message_id=reply_to_message_id,
                        reply_markup=reply_markup,
                    )
                except BadRequest as parse_err:
                    # Defense-in-depth: If Telegram still rejects due to parse errors, fall back to plain text
                    if "Can't parse entities" in str(parse_err) and parse_mode:
                        logger.warning(
                            f"Telegram rejected MarkdownV2 message (parse error): {parse_err}. Falling back to plain text.",
                            exc_info=False,
                        )
                        sent_assistant_message = await self._send_message_chunks(
                            bot=bot,
                            chat_id=chat_id,
                            text=text_reply,
                            parse_mode=None,
                            reply_to_message_id=reply_to_message_id,
                            reply_markup=reply_markup,
                        )
                    else:
                        raise

            if attachment_ids:
                try:
                    await self.telegram_service.chat_interface._send_attachments(
                        chat_id=chat_id,
                        attachment_ids=attachment_ids,
                        reply_to_msg_id=reply_to_message_id,
                        on_behalf_of_user_id=on_behalf_of_user_id,
                    )
                except Exception as attachment_err:
                    logger.exception(
                        f"Failed to send attachments {attachment_ids}: {attachment_err}"
                    )

            # Stamped last: the stamp is what marks the reply delivered, so a
            # process that stops before its attachments go out leaves the reply
            # to be sent again in full rather than losing the attachments.
            if sent_assistant_message and assistant_internal_id is not None:
                try:
                    await self.database.message_history.update_interface_id(
                        internal_id=assistant_internal_id,
                        interface_message_id=str(sent_assistant_message.message_id),
                    )
                    logger.info(
                        f"Updated interface_message_id for internal_id {assistant_internal_id} to {sent_assistant_message.message_id}"
                    )
                except Exception as update_err:
                    logger.exception(
                        f"Failed to update interface_message_id for internal_id {assistant_internal_id}: {update_err}"
                    )
            elif sent_assistant_message:
                logger.warning(
                    f"Sent assistant message {sent_assistant_message.message_id} but couldn't find its internal_id ({assistant_internal_id}) to update."
                )
        elif error_traceback and reply_to_message_id:
            error_message_to_send = (
                "Sorry, something went wrong while processing your request."
            )
            if self.debug_mode:
                logger.info(f"Sending DEBUG error traceback to chat {chat_id}")
                error_message_to_send = (
                    "Encountered error during processing \\(debug mode\\):\n"
                    f"<pre>{html.escape(error_traceback)}</pre>"
                )
            else:
                logger.info(f"Sending generic error message to chat {chat_id}")

            await self._send_message_chunks(
                bot=bot,
                chat_id=chat_id,
                text=error_message_to_send,
                parse_mode=(ParseMode.HTML if self.debug_mode else None),
                reply_to_message_id=reply_to_message_id,
                reply_markup=force_reply_markup,
            )
        else:
            logger.warning(
                "Received empty response from LLM (and no processing error detected)."
            )
            if reply_to_message_id:
                await self._send_message_chunks(
                    bot=bot,
                    chat_id=chat_id,
                    text="Sorry, I couldn't process that request.",
                    parse_mode=None,
                    reply_to_message_id=reply_to_message_id,
                    reply_markup=force_reply_markup,
                )

    # ------------------------------------------------------------------ #
    # Resuming turns across restarts; see the turn-resumption design doc.
    # ------------------------------------------------------------------ #

    def _turn_lease_registry(self) -> TurnLeaseRegistry | None:
        app = self.telegram_service.fastapi_app
        return getattr(app.state, "turn_lease_registry", None) if app else None

    async def _arm_turn_lease(
        self,
        *,
        service: ProcessingService,
        chat_id: int,
        turn_id: str,
        user_id: str,
        user_name: str,
    ) -> TurnLease | None:
        """Arm the lease that lets another process resume this turn.

        Armed before the turn writes its prompt. A lease whose prompt never
        landed comes due as an unknown turn and is dropped.
        """
        registry = self._turn_lease_registry()
        if registry is None:
            return None
        return await registry.arm(
            self.database.tasks,
            TurnResumePayload(
                resumer=TELEGRAM_RESUMER,
                interface_type="telegram",
                conversation_id=str(chat_id),
                turn_id=turn_id,
                user_id=user_id,
                user_name=user_name,
                processing_profile_id=service.service_config.id,
            ),
        )

    def _track_turn_lease(
        self, lease: TurnLease | None, controller: TelegramMidTurnController
    ) -> None:
        registry = self._turn_lease_registry()
        task = asyncio.current_task()
        if registry is None or lease is None or task is None:
            return
        registry.track(
            lease,
            task,
            database=self.database,
            request_suspend=controller.request_suspend,
        )

    async def _release_turn_lease(self, lease: TurnLease | None) -> None:
        """Drop the lease once the turn's reply is out.

        The processing task outlives the turn -- it may go on to a follow-up
        batch -- so the lease is released here rather than when it ends.
        """
        registry = self._turn_lease_registry()
        if registry is not None and lease is not None:
            await registry.release(lease)

    def _service_for_resumed_turn(self, profile_id: str) -> ProcessingService:
        service = self._local_service_for_profile(profile_id)
        if service is None and self.processing_service.service_config.id == profile_id:
            service = self.processing_service
        if service is None:
            raise RuntimeError(
                f"Cannot resume turn: processing profile '{profile_id}' is not "
                "configured"
            )
        return service

    async def resume_interrupted_turn(
        self, payload: TurnResumePayload, registry: TurnLeaseRegistry
    ) -> bool:
        """Relaunch a Telegram turn an earlier process was running.

        Returns False without launching when the chat already has a turn
        running, which supersedes this one.
        """
        chat_id = int(payload.conversation_id)
        if chat_id in self._active_mid_turns:
            return False
        service = self._service_for_resumed_turn(payload.processing_profile_id)
        # Claimed before the awaits below, so a message arriving meanwhile
        # steers this turn rather than starting a second loop on the chat.
        controller = self._reserve_turn_slot(chat_id)
        try:
            user_row = await self.database.message_history.get_user_row_by_turn_id(
                payload.turn_id
            )
            if user_row is None:
                raise RuntimeError(
                    f"Turn {payload.turn_id} has no user message to resume"
                )
            lease = await registry.arm(self.database.tasks, payload.next_attempt())
        except BaseException:
            self._release_turn_slot(chat_id, controller)
            raise
        task = asyncio.create_task(
            self._run_resumed_turn(payload, service, user_row, lease, controller),
            name=f"telegram-resumed-turn:{chat_id}:{payload.turn_id}",
        )
        self._resumed_turn_tasks.add(task)
        task.add_done_callback(self._resumed_turn_tasks.discard)
        logger.info(
            "Resumed Telegram turn %s in chat %s (attempt %d)",
            payload.turn_id,
            chat_id,
            payload.attempt + 1,
        )
        return True

    async def _run_resumed_turn(
        self,
        payload: TurnResumePayload,
        service: ProcessingService,
        user_row: MessageHistoryRow,
        lease: TurnLease,
        controller: TelegramMidTurnController,
    ) -> None:
        chat_id = int(payload.conversation_id)
        try:
            pending_mid_turn_batch = await self._run_and_deliver_resumed_turn(
                payload, service, user_row, lease, controller
            )
        except Exception:
            logger.exception(
                "Resumed Telegram turn %s for chat %s failed", payload.turn_id, chat_id
            )
            with contextlib.suppress(Exception):
                await self._send_message_chunks(
                    bot=self.telegram_service.application.bot,
                    chat_id=chat_id,
                    text="Sorry, an unexpected error occurred.",
                    parse_mode=None,
                    reply_to_message_id=_telegram_message_id(
                        user_row["interface_message_id"]
                    ),
                )
            return
        finally:
            # Covers failures before the turn reaches _active_turn, whose own
            # cleanup would otherwise never run for the slot reserved for it.
            self._release_turn_slot(chat_id, controller)
        if pending_mid_turn_batch:
            await self.process_batch(
                chat_id=chat_id,
                batch=pending_mid_turn_batch,
                context=CallbackContext(
                    self.telegram_service.application, chat_id=chat_id
                ),
            )

    async def _run_and_deliver_resumed_turn(
        self,
        payload: TurnResumePayload,
        service: ProcessingService,
        user_row: MessageHistoryRow,
        lease: TurnLease,
        controller: TelegramMidTurnController,
    ) -> list[tuple[Update, list[AttachmentData] | None]]:
        """Run the resumed turn and send its reply.

        Returns the steering updates the turn never drained, for a follow-up
        batch -- empty if the turn was interrupted or suspended again.
        """
        chat_id = int(payload.conversation_id)
        bot = self.telegram_service.application.bot
        model_selection = await resumed_model_selection(self.database, payload)
        async with self._typing_notifications(bot, chat_id):
            async with self._active_turn(chat_id, controller) as mid_turn_controller:
                self._track_turn_lease(lease, mid_turn_controller)
                try:
                    result = await service.handle_chat_interaction(
                        db_context=self.database,
                        interface_type="telegram",
                        conversation_id=payload.conversation_id,
                        trigger_content_parts=_resumed_trigger_content_parts(user_row),
                        trigger_interface_message_id=user_row["interface_message_id"],
                        user_name=payload.user_name,
                        user_id=payload.user_id,
                        chat_interface=self.telegram_service.chat_interface,
                        chat_interfaces=self._get_chat_interfaces(),
                        confirmation_ui_managers=self._get_confirmation_ui_managers(),
                        request_confirmation_callback=self._confirmation_callback_for(
                            payload.user_id
                        ),
                        trigger_attachments=user_row["attachments"],
                        mid_turn_input_provider=mid_turn_controller,
                        turn_id=payload.turn_id,
                        thread_root_id=user_row["thread_root_id"],
                        model_selection=model_selection,
                        resume=True,
                    )
                except asyncio.CancelledError:
                    logger.info(
                        "Resumed Telegram turn %s for chat %s was interrupted.",
                        payload.turn_id,
                        chat_id,
                    )
                    return []
            pending_mid_turn_batch = (
                []
                if mid_turn_controller.should_interrupt()
                else await mid_turn_controller.pop_unconsumed_batch()
            )
        await self._deliver_turn_reply(
            bot,
            chat_id,
            text_reply=result.text_reply,
            assistant_internal_id=result.assistant_message_internal_id,
            error_traceback=result.error_traceback,
            attachment_ids=result.attachment_ids,
            reply_to_message_id=_telegram_message_id(user_row["interface_message_id"]),
            on_behalf_of_user_id=payload.user_id,
        )
        await self._release_turn_lease(lease)
        return pending_mid_turn_batch

    async def _turn_reply_attachment_ids(
        self, turn_id: str, reply: MessageHistoryRow
    ) -> list[str]:
        """The attachments a turn's reply would have been sent with.

        The closing row records only what its tool rows did not, so the tool
        rows are read too. An ``attach_to_response`` selection that dropped a
        tool's own attachment cannot be told apart from here; sending it as
        well is the side to err on.
        """
        attachment_ids: list[str] = []
        rows = [
            *(
                row["attachments"] or []
                for row in await self.database.message_history.get_rows_by_turn_id(
                    turn_id
                )
                if row["role"] == "tool"
            ),
            reply["attachments"] or [],
        ]
        for attachments in rows:
            for attachment in attachments:
                attachment_id = attachment.get("attachment_id")
                if attachment_id and attachment_id not in attachment_ids:
                    attachment_ids.append(attachment_id)
        return attachment_ids

    async def deliver_pending_reply(self, payload: TurnResumePayload) -> None:
        """Send a finished turn's reply if the process stopped before it went out."""
        reply = await self.database.message_history.get_undelivered_terminal_reply(
            payload.turn_id
        )
        if reply is None or reply["is_internal"]:
            return
        user_row = await self.database.message_history.get_user_row_by_turn_id(
            payload.turn_id
        )
        await self._deliver_turn_reply(
            self.telegram_service.application.bot,
            int(payload.conversation_id),
            text_reply=reply["content"],
            assistant_internal_id=reply["internal_id"],
            error_traceback=None,
            attachment_ids=await self._turn_reply_attachment_ids(
                payload.turn_id, reply
            ),
            reply_to_message_id=(
                _telegram_message_id(user_row["interface_message_id"])
                if user_row is not None
                else None
            ),
            on_behalf_of_user_id=payload.user_id,
        )

    async def start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Sends a welcome message when the /start command is issued."""
        if not update.effective_user:
            logger.warning("Update has no effective_user, cannot process /start.")
            return
        user_id = update.effective_user.id

        if not update.message:  # Ensure message object exists to reply to
            logger.warning("Update has no message, cannot reply to /start.")
            return

        if self._resolve_telegram_user(user_id) is None:
            logger.warning(f"Unauthorized /start command from chat_id {user_id}")
            await update.message.reply_text(
                f"You're not authorized to use this bot. Give your user ID `{user_id}` to the person who runs this bot."
            )
            return

        # Use MarkdownV2 for formatting the list
        welcome_message = (
            "Hello\\! I'm your family assistant\\. Here's a quick look at what I can do:\n\n"
            "• Answer questions about upcoming calendar events\n"
            "• Add, modify, or delete calendar events\n"
            "• Remember information you give me \\(add notes\\)\n"
            "• Answer questions based on saved notes\n"
            "• Search notes, emails, or documents \\(if configured\\)\n"
            "• Summarize web pages \\(provide the full URL\\)\n"
            "• Perform web searches\n"
            "• Understand photos you send with questions\n"
            "• Schedule follow\\-up reminders in this chat\n"
            "• Control Home Assistant devices \\(if configured\\)\n\n"
            "How can I help you today?"
        )
        await update.message.reply_text(
            welcome_message, parse_mode=ParseMode.MARKDOWN_V2
        )

    async def process_batch(
        self,
        chat_id: int,
        batch: list[tuple[Update, list[AttachmentData] | None]],
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """Processes the message buffer for a given chat."""
        logger.debug(f"Starting process_batch for chat_id {chat_id}")

        if not batch:
            logger.info(
                f"process_batch for chat {chat_id} called with empty batch. Exiting."
            )
            return

        last_update, _ = batch[-1]
        user = last_update.effective_user
        user_name = user.first_name if user else "Unknown User"
        resolved_user = (
            self._resolve_telegram_user(user.id) if user is not None else None
        )
        if resolved_user is None:
            logger.warning("Ignoring batch from unauthorized Telegram user")
            return

        if chat_id in self._active_mid_turns:
            # A turn started while this batch waited out its delay (a slash
            # command, say), so the batch joins it as any live update would
            # rather than running a second loop over the chat.
            for update_item, attachments in batch:
                await self._route_mid_turn_update_if_active(
                    update=update_item,
                    chat_id=chat_id,
                    user_name=user_name,
                    attachments=attachments,
                )
            return

        with tracer.start_as_current_span(
            "telegram.process_batch",
            attributes={
                "telegram.chat_id": str(chat_id),
                "telegram.batch_size": len(batch),
                "conversation.interface": "telegram",
                "conversation.user": user_name,
            },
        ):
            reply_target_message_id = (
                last_update.message.message_id if last_update.message else None
            )
            user_message_id: int | None = None
            logger.debug(
                f"Extracted user='{user_name}', reply_target_id={reply_target_message_id} from last update."
            )

            # A batch can coalesce a reply with messages sent just after it
            # (a file, a forward), so the newest reply in it sets the thread.
            replied_to_interface_id: str | None = next(
                (
                    str(item.message.reply_to_message.message_id)
                    for item, _ in reversed(batch)
                    if item.message and item.message.reply_to_message
                ),
                None,
            )

            all_texts = []
            all_attachments: list[AttachmentData] = []
            forward_context = ""

            for update_item, attachments in batch:
                if update_item.message:
                    text = update_item.message.caption or update_item.message.text or ""
                    if text:
                        all_texts.append(text)

                    if attachments:
                        all_attachments.extend(attachments)
                        logger.debug(
                            f"Found {len(attachments)} attachment(s) in batch from message {update_item.message.message_id}"
                        )

                    if update_item.message.forward_origin:
                        forward_context = _forward_context(update_item.message)

            combined_text = "\n\n".join(all_texts).strip()
            logger.debug(f"Combined text: '{combined_text[:100]}...'")

            formatted_user_text_content = f"{forward_context}{combined_text}".strip()
            trigger_content_parts: list[ContentPartDict] = [
                text_content(formatted_user_text_content)
            ]

            # Initialize trigger_attachments as None, will convert to list if successful attachments exist
            trigger_attachments: list[TriggerAttachment] | None = None

            if all_attachments:
                valid_attachments: list[TriggerAttachment] = []

                # Register user attachments with database record for cross-turn access
                db_context = self.database
                user_id_str = resolved_user.user_id

                for attachment in all_attachments:

                    async def register_attachment(
                        current_attachment: AttachmentData,
                    ) -> None:
                        attachment_metadata = await self.telegram_service.attachment_registry.register_user_attachment(
                            db_context=db_context,
                            content=current_attachment.content,
                            filename=current_attachment.filename,
                            mime_type=current_attachment.mime_type,
                            conversation_id=str(chat_id),
                            # Don't pass message_id here - the message_history entry
                            # doesn't exist yet and we use the internal DB ID, not
                            # the Telegram message ID
                            user_id=user_id_str,
                            description=current_attachment.description
                            or f"Telegram attachment from {user_name}",
                        )

                        # Pass images, videos, audio, and PDFs to LLM for processing
                        # Gemini supports all of these; other providers may gracefully
                        # handle or ignore unsupported types
                        mime_type = attachment_metadata.mime_type
                        if attachment_metadata.content_url and (
                            mime_type.startswith("image/")
                            or mime_type.startswith("video/")
                            or mime_type.startswith("audio/")
                            or mime_type == "application/pdf"
                        ):
                            trigger_content_parts.append(
                                image_url_content(attachment_metadata.content_url)
                            )

                        # Classify attachment type for metadata
                        if mime_type.startswith("image/"):
                            attachment_type = "image"
                        elif mime_type.startswith("video/"):
                            attachment_type = "video"
                        elif mime_type.startswith("audio/"):
                            attachment_type = "audio"
                        else:
                            attachment_type = "file"

                        attachment_dict = {
                            "type": attachment_type,
                            "content_url": attachment_metadata.content_url,
                            "name": current_attachment.filename
                            or attachment_metadata.description,
                            "size": attachment_metadata.size,
                            "content_type": attachment_metadata.mime_type,
                            "attachment_id": attachment_metadata.attachment_id,
                        }

                        # Explicitly cast to satisfy basedpyright strict type checking
                        # because TypedDict assignment from dict literal with optional/union types
                        # can sometimes be inferred too broadly.
                        valid_attachments.append(
                            cast("TriggerAttachment", attachment_dict)
                        )

                        # Use metadata dictionary to access original_filename safely if needed
                        # Or access the attribute we know AttachmentMetadata has
                        filename_log = attachment_metadata.metadata.get(
                            "original_filename", "unknown_filename"
                        )
                        logger.info(
                            f"Stored Telegram attachment: {attachment_metadata.attachment_id} ({filename_log})"
                        )

                    try:
                        await register_attachment(attachment)
                    except Exception as attach_err:
                        logger.exception(
                            f"Error storing individual attachment '{attachment.filename}' from batch: {attach_err}"
                        )
                        # Continue to process other attachments
                        continue

                if valid_attachments:
                    trigger_attachments = valid_attachments
                elif all_attachments:
                    # All failed
                    await context.bot.send_message(
                        chat_id,
                        "Error: Could not process any of the attached files.",
                    )

            processing_error_traceback: str | None = None
            logger.debug(f"Proceeding with trigger content and user '{user_name}'.")

            interface_type = "telegram"
            conversation_id = str(chat_id)

            async def process_turn() -> None:
                nonlocal processing_error_traceback, user_message_id
                pending_mid_turn_batch: list[
                    tuple[Update, list[AttachmentData] | None]
                ] = []
                selected_processing_service: ProcessingService = self.processing_service

                if not selected_processing_service:
                    logger.error(
                        "Default ProcessingService not available in handler. Cannot generate response."
                    )
                    await context.bot.send_message(
                        chat_id,
                        "Internal error: Default processing service unavailable.",
                    )
                    return

                db_context = self.database
                (
                    selected_processing_service,
                    thread_root_id_for_turn,
                ) = await self._reply_context(
                    interface_type=interface_type,
                    replied_to_interface_id=replied_to_interface_id,
                )

                trigger_interface_message_id: str | None = None

                user_message_id = (
                    last_update.message.message_id if last_update.message else None
                )

                if user_message_id:
                    trigger_interface_message_id = str(user_message_id)
                else:
                    logger.warning(
                        f"Could not get user message ID for chat {chat_id} to save to history."
                    )

                async with self._typing_notifications(context.bot, chat_id):
                    confirmation_callback_wrapper = self._confirmation_callback_for(
                        resolved_user.user_id
                    )

                    chat_interfaces = self._get_chat_interfaces()
                    confirmation_ui_managers = self._get_confirmation_ui_managers()
                    turn_id = str(uuid.uuid4())
                    if formatted_user_text_content:
                        await self._supersede_pending_telegram_questions(
                            bot=context.bot,
                            chat_id=chat_id,
                            answered_by_user_id=resolved_user.user_id,
                            answer_text=formatted_user_text_content,
                            answer_turn_id=turn_id,
                        )
                    turn_lease = await self._arm_turn_lease(
                        service=selected_processing_service,
                        chat_id=chat_id,
                        turn_id=turn_id,
                        user_id=resolved_user.user_id,
                        user_name=user_name,
                    )

                    async with self._active_turn(chat_id) as mid_turn_controller:
                        self._track_turn_lease(turn_lease, mid_turn_controller)
                        try:
                            result = await selected_processing_service.handle_chat_interaction(
                                db_context=db_context,
                                interface_type=interface_type,
                                conversation_id=conversation_id,
                                trigger_content_parts=trigger_content_parts,
                                trigger_interface_message_id=trigger_interface_message_id,
                                user_name=user_name,
                                user_id=resolved_user.user_id,
                                replied_to_interface_id=replied_to_interface_id,
                                chat_interface=self.telegram_service.chat_interface,
                                chat_interfaces=chat_interfaces,
                                confirmation_ui_managers=confirmation_ui_managers,
                                request_confirmation_callback=confirmation_callback_wrapper,
                                trigger_attachments=trigger_attachments,  # type: ignore
                                mid_turn_input_provider=mid_turn_controller,
                                turn_id=turn_id,
                            )
                        except asyncio.CancelledError:
                            logger.info(
                                "Telegram processing turn for chat %s was interrupted.",
                                chat_id,
                            )
                            return

                    # Drained only after the slot is released, so an update that
                    # arrives in between is batched normally instead of being
                    # queued onto a controller nobody will read again.
                    if not mid_turn_controller.should_interrupt():
                        pending_mid_turn_batch = (
                            await mid_turn_controller.pop_unconsumed_batch()
                        )

                    final_llm_content_to_send = result.text_reply
                    last_assistant_internal_id = result.assistant_message_internal_id
                    _final_reasoning_info = result.reasoning_info
                    processing_error_traceback = result.error_traceback
                    response_attachment_ids = result.attachment_ids

                await self._deliver_turn_reply(
                    context.bot,
                    chat_id,
                    text_reply=final_llm_content_to_send,
                    assistant_internal_id=last_assistant_internal_id,
                    error_traceback=processing_error_traceback,
                    attachment_ids=response_attachment_ids,
                    reply_to_message_id=reply_target_message_id,
                    on_behalf_of_user_id=resolved_user.user_id,
                )
                await self._release_turn_lease(turn_lease)

                if pending_mid_turn_batch:
                    logger.info(
                        "Processing %d undrained mid-turn Telegram update(s) as a follow-up batch for chat %s.",
                        len(pending_mid_turn_batch),
                        chat_id,
                    )
                    await self.process_batch(
                        chat_id=chat_id,
                        batch=pending_mid_turn_batch,
                        context=context,
                    )

            try:
                await process_turn()
            except Exception as e:
                logger.exception(
                    f"Unhandled error in process_chat_queue for chat {chat_id}: {e}"
                )
                if not processing_error_traceback:
                    processing_error_traceback = traceback.format_exc()
                if reply_target_message_id:
                    with contextlib.suppress(Exception):
                        error_text_to_send_unhandled = (
                            f"An unexpected error occurred \\(debug mode\\):\n<pre>{html.escape(processing_error_traceback)}</pre>"
                            if self.debug_mode and processing_error_traceback
                            else "Sorry, an unexpected error occurred."
                        )
                        await self._send_message_chunks(
                            bot=context.bot,
                            chat_id=chat_id,
                            text=error_text_to_send_unhandled,
                            parse_mode=(
                                ParseMode.HTML
                                if self.debug_mode and processing_error_traceback
                                else None
                            ),
                            reply_to_message_id=reply_target_message_id,
                        )
                        logger.info(
                            f"Sent {'debug' if self.debug_mode else 'generic'} unexpected error message to chat {chat_id} via _send_message_chunks"
                        )

                if processing_error_traceback and user_message_id:

                    async def save_error_traceback() -> None:
                        db_ctx_err = self.database
                        user_msg_record = (
                            await db_ctx_err.message_history.get_row_by_interface_id(
                                interface_type=interface_type,
                                interface_message_id=str(user_message_id),
                            )
                        )
                        if user_msg_record and user_msg_record.get("internal_id"):
                            stmt = (
                                sqlalchemy_update(message_history_table)
                                .where(
                                    message_history_table.c.internal_id
                                    == user_msg_record["internal_id"]
                                )
                                .values(error_traceback=processing_error_traceback)
                            )
                            await db_ctx_err.execute(stmt)
                            logger.info(
                                f"Saved error traceback to user message internal_id {user_msg_record['internal_id']}"
                            )
                        else:
                            logger.error(
                                "Could not find user message record to attach error traceback."
                            )

                    try:
                        await save_error_traceback()
                    except Exception as db_err_save:
                        logger.exception(
                            f"Failed to save error traceback to DB for chat {chat_id}: {db_err_save}"
                        )

                raise e

    def _serialize_update_for_error_log(
        self,
        update_obj: object,
        # ast-grep-ignore: no-dict-any - Telegram Update serialized to dict with dynamic fields
    ) -> str | dict[str, Any]:
        """
        Serializes the update object for error logging.
        Returns a dict if it's an Update instance, otherwise a string.
        """
        if isinstance(update_obj, Update):
            return update_obj.to_dict()
        return str(update_obj)

    async def error_handler(self, update: object, context: CallbackContext) -> None:
        """Log the error, store it in the service, and notify the developer."""
        error = context.error
        logger.error(f"Exception while handling an update: {error}", exc_info=error)

        if self.telegram_service:
            self.telegram_service._last_error = error
            if isinstance(error, Conflict):
                logger.critical(
                    f"Telegram Conflict error detected: {error}. Polling will likely stop."
                )

        if error:
            tb_list = traceback.format_exception(None, error, error.__traceback__)
            tb_string = "".join(tb_list)
        else:
            tb_string = "No exception context available."

        update_repr = self._serialize_update_for_error_log(update)
        logger.debug(f"Error details for update {update_repr}: {tb_string}")
        logger.warning("Error notification to developer has been removed.")

    async def interrupt_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Interrupt the currently running Telegram turn for this chat."""
        if not update.effective_user:
            logger.warning("Interrupt command: Update has no effective_user.")
            return
        if not update.effective_chat:
            logger.warning("Interrupt command: Update has no effective_chat.")
            return

        user_id = update.effective_user.id
        chat_id = update.effective_chat.id
        if self._resolve_telegram_user(user_id) is None:
            logger.warning("Unauthorized /interrupt from user %s", user_id)
            return

        controller = self._active_mid_turns.get(chat_id)
        task = self._active_processing_tasks.get(chat_id)
        if controller is not None:
            controller.request_interrupt()
        if task is not None and not task.done():
            task.cancel()
            logger.info("Interrupted active Telegram turn for chat %s", chat_id)
            await context.bot.send_message(
                chat_id=chat_id,
                text="Interrupted the current request.",
                reply_to_message_id=update.message.message_id
                if update.message is not None
                else None,
            )
            return

        await context.bot.send_message(
            chat_id=chat_id,
            text="There isn't an active request to interrupt.",
            reply_to_message_id=update.message.message_id
            if update.message is not None
            else None,
        )

    async def handle_unknown_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handles unrecognized commands."""
        if not update.effective_user:
            logger.warning("Unknown command: Update has no effective_user.")
            return
        user_id = update.effective_user.id

        if not update.message:
            logger.warning("Unknown command: Update has no message.")
            return

        if self._resolve_telegram_user(user_id) is None:
            logger.warning(
                f"Unauthorized unknown command from chat_id {user_id}: {update.message.text}"
            )
            return

        logger.info(
            f"Received unknown command from user {user_id}: {update.message.text}"
        )
        await update.message.reply_text(
            "Sorry, I didn't recognize that command. Type /start to see what I can do."
        )

    def register_handlers(self) -> None:
        """Registers the necessary Telegram handlers with the application."""
        application = self.telegram_service.application

        built_in_callbacks = {
            "start": self.start,
            "interrupt": self.interrupt_command,
        }
        for command_name in BUILT_IN_COMMANDS:
            application.add_handler(
                CommandHandler(command_name, built_in_callbacks[command_name])
            )

        if self.telegram_service.slash_command_to_profile_id_map:
            for command_str in self.telegram_service.slash_command_to_profile_id_map:
                command_name = command_str.lstrip("/")
                application.add_handler(
                    CommandHandler(command_name, self.handle_generic_slash_command)
                )
                logger.info(f"Registered CommandHandler for /{command_name}")

        for (
            command_str,
            tier_name,
        ) in self.telegram_service.slash_command_to_model_tier_map.items():
            command_name = command_str.lstrip("/")
            application.add_handler(
                CommandHandler(command_name, self.handle_tier_slash_command)
            )
            logger.info(
                f"Registered CommandHandler for /{command_name} (model tier '{tier_name}')"
            )

        application.add_handler(
            MessageHandler(filters.COMMAND, self.handle_unknown_command)
        )
        logger.info("Registered MessageHandler for unknown commands.")

        application.add_handler(
            MessageHandler(
                (
                    filters.TEXT
                    | filters.PHOTO
                    | filters.Document.ALL
                    | filters.VIDEO
                    | filters.AUDIO
                    | filters.VOICE
                )
                & ~filters.COMMAND,
                self.message_handler,
            )
        )

        application.add_handler(
            CallbackQueryHandler(
                self.user_question_callback_handler,
                pattern=r"^uq:",
            )
        )
        application.add_handler(
            CallbackQueryHandler(
                self.suggested_response_callback_handler,
                pattern=r"^sr:",
            )
        )

        application.add_error_handler(self.error_handler)
        logger.info(
            "Telegram handlers registered (start, generic commands, unknown commands, message, interactive callbacks, error)."
        )

    async def _authorize_slash_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> _SlashCommandInvocation | None:
        """The parts every command handler needs, or ``None`` if it must stop.

        Shared by the profile commands and the model tier commands: both are a
        leading ``/word`` from an authorized user followed by a request, and
        they differ only in what the word selects.
        """
        if not update.effective_user:
            logger.warning("Slash command: Update has no effective_user.")
            return None
        user_id = update.effective_user.id

        if not update.effective_chat:
            logger.warning("Slash command: Update has no effective_chat.")
            return None

        if not update.message or not update.message.text:
            logger.warning("Slash command: Update has no message or message text.")
            return None

        resolved_user = self._resolve_telegram_user(user_id)
        if resolved_user is None:
            logger.warning(f"Unauthorized slash command from user {user_id}")
            await update.message.reply_text(
                f"You're not authorized to use this command. User ID: `{user_id}`"
            )
            return None

        return _SlashCommandInvocation(
            chat_id=update.effective_chat.id,
            command=normalize_slash_command(update.message.text),
            request_text=" ".join(context.args or []),
            resolved_user=resolved_user,
        )

    async def handle_generic_slash_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handles generic slash commands mapped to processing profiles."""
        invocation = await self._authorize_slash_command(update, context)
        if invocation is None:
            return
        assert update.message is not None
        chat_id = invocation.chat_id
        command_with_slash = invocation.command
        user_input_for_profile = invocation.request_text

        profile_id = self.telegram_service.slash_command_to_profile_id_map.get(
            command_with_slash
        )
        if not profile_id:
            logger.error(
                f"No profile_id found for command '{command_with_slash}'. This shouldn't happen if CommandHandler is correctly set up."
            )
            await update.message.reply_text(
                f"Error: Command '{command_with_slash}' is not configured correctly."
            )
            return

        targeted_processing_service = (
            self.telegram_service.processing_services_registry.get(profile_id)
        )
        if (
            targeted_processing_service is not None
            and targeted_processing_service.kind == "remote"
        ):
            logger.error(
                f"Profile '{profile_id}' is a remote profile, cannot use for slash commands."
            )
            await update.message.reply_text(
                f"Error: Profile '{profile_id}' is a remote delegation-only profile."
            )
            return
        if not targeted_processing_service:
            logger.error(
                f"ProcessingService for profile_id '{profile_id}' (command '{command_with_slash}') not found in registry."
            )
            await update.message.reply_text(
                f"Error: Service for command '{command_with_slash}' is unavailable."
            )
            return

        logger.info(
            f"Handling slash command '{command_with_slash}' for profile '{profile_id}'. User input: '{user_input_for_profile[:50]}...'"
        )

        await self._run_slash_command_turn(
            update,
            context,
            chat_id=chat_id,
            service=targeted_processing_service,
            resolved_user=invocation.resolved_user,
            request_text=user_input_for_profile,
        )

    async def handle_tier_slash_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Runs a message at a chosen model tier, and the conversation after it.

        A tier command says how hard to think, not which assistant answers, so
        the run goes to the profile the conversation is already on -- the same
        one a plain message would reach, including the profile a reply adopts.
        The choice is sticky: later plain messages to that profile keep the
        tier until another tier command changes it, and the default tier's
        command is the way back.
        """
        invocation = await self._authorize_slash_command(update, context)
        if invocation is None:
            return
        assert update.message is not None

        tier = self.telegram_service.slash_command_to_model_tier_map.get(
            invocation.command
        )
        if tier is None:
            logger.error(
                f"No model tier found for command '{invocation.command}'. This "
                "shouldn't happen if CommandHandler is correctly set up."
            )
            await update.message.reply_text(
                f"Error: Command '{invocation.command}' is not configured correctly."
            )
            return

        if not invocation.request_text.strip():
            await update.message.reply_text(
                f"Send {invocation.command} followed by your request, for example: "
                f"{invocation.command} compare these two quotes and tell me which is cheaper."
            )
            return

        replied_to = update.message.reply_to_message
        service, thread_root_id = await self._reply_context(
            interface_type="telegram",
            replied_to_interface_id=(
                str(replied_to.message_id) if replied_to is not None else None
            ),
        )
        try:
            selection = service.resolve_model_selection(
                ModelSelectionRequest(tier=tier, source="user")
            )
        except ModelTierNotPermitted as refusal:
            logger.info(
                f"Refused model tier '{tier}' on profile "
                f"'{service.service_config.id}': {refusal}"
            )
            await update.message.reply_text(str(refusal))
            return

        logger.info(
            f"Handling tier command '{invocation.command}' at tier '{tier}' on "
            f"profile '{service.service_config.id}'. User input: "
            f"'{invocation.request_text[:50]}...'"
        )

        await self._run_slash_command_turn(
            update,
            context,
            chat_id=invocation.chat_id,
            service=service,
            resolved_user=invocation.resolved_user,
            request_text=invocation.request_text,
            model_selection=selection,
            thread_root_id=thread_root_id,
        )

    async def _reply_context(
        self,
        *,
        interface_type: str,
        replied_to_interface_id: str | None,
    ) -> tuple[ProcessingService, int | None]:
        """The profile a message continues, and the thread it belongs to.

        Replying to a message continues that message's profile *and* its
        thread. Both come off the same replied-to row, so they are read
        together: a caller that wanted only one of them would still pay for the
        lookup, and could drift from the other on what "a reply" means.

        A reply whose context cannot be resolved is logged and falls back to a
        fresh turn on the default profile: losing the thread is better than
        losing the message.
        """
        if replied_to_interface_id is None:
            logger.info(
                "Not a reply. Using default processing service "
                f"('{self.processing_service.service_config.id}')."
            )
            return self.processing_service, None
        try:
            replied_to_row = (
                await self.database.message_history.get_row_by_interface_id(
                    interface_type=interface_type,
                    interface_message_id=replied_to_interface_id,
                )
            )
        except Exception:
            logger.exception(
                "Error determining thread root ID or profile from reply "
                f"{replied_to_interface_id}."
            )
            return self.processing_service, None
        if replied_to_row is None:
            logger.warning(
                f"Could not find replied-to message {replied_to_interface_id} in DB. "
                "Using default processing service "
                f"('{self.processing_service.service_config.id}')."
            )
            return self.processing_service, None

        thread_root_id = replied_to_row.get("thread_root_id") or replied_to_row.get(
            "internal_id"
        )
        logger.info(
            f"Determined thread_root_id {thread_root_id} from replied-to message "
            f"{replied_to_interface_id}"
        )
        original_profile_id = replied_to_row.get("processing_profile_id")
        adopted = self._local_service_for_profile(original_profile_id)
        if adopted is not None:
            logger.info(
                f"Switched to ProcessingService for profile '{original_profile_id}' "
                "for this reply."
            )
            return adopted, thread_root_id
        if original_profile_id:
            logger.warning(
                f"Profile ID '{original_profile_id}' from replied-to message not "
                "found in registry. Falling back to default processing service "
                f"('{self.processing_service.service_config.id}')."
            )
        return self.processing_service, thread_root_id

    def _local_service_for_profile(
        self, profile_id: str | None
    ) -> ProcessingService | None:
        """The locally-run service for *profile_id*, if there is one."""
        if not profile_id:
            return None
        service = self.telegram_service.processing_services_registry.get(profile_id)
        return service if isinstance(service, ProcessingService) else None

    async def _run_slash_command_turn(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        *,
        chat_id: int,
        service: DelegatableService,
        resolved_user: ResolvedUserIdentity,
        request_text: str,
        model_selection: ResolvedModelSelection | None = None,
        thread_root_id: int | None = None,
    ) -> None:
        """Run one command's text, and any photo it carries, on *service*.

        The half a profile command and a tier command have in common: they
        differ in which service, which model tier and which thread they pick,
        and in nothing that happens afterwards.

        A command is an ordinary turn with a selection attached, so it takes the
        chat's turn slot like any other message: while it holds the slot, a
        message arriving mid-turn steers it instead of starting a second loop
        over the same conversation, and ``/interrupt`` can cancel it.

        A command that arrives while another turn holds the slot is refused
        rather than folded into that turn: what a command chooses -- a profile
        or a model tier -- was already settled when the running turn began, so
        accepting it as steering text would silently drop the choice that was
        the reason for typing the command.
        """
        assert update.message is not None

        if chat_id in self._active_mid_turns:
            logger.info(
                "Refusing slash command in chat %s: a turn is already running.",
                chat_id,
            )
            await context.bot.send_message(
                chat_id=chat_id,
                text=(
                    "I'm still working on your previous request. Wait for it to "
                    "finish, or send /interrupt to stop it."
                ),
                reply_to_message_id=update.message.message_id,
            )
            return

        async with self._active_turn(chat_id) as mid_turn_controller:
            try:
                await self._execute_slash_command_turn(
                    update,
                    context,
                    chat_id=chat_id,
                    service=service,
                    resolved_user=resolved_user,
                    request_text=request_text,
                    model_selection=model_selection,
                    thread_root_id=thread_root_id,
                    mid_turn_controller=mid_turn_controller,
                )
            except asyncio.CancelledError:
                logger.info(
                    "Telegram slash command turn for chat %s was interrupted.",
                    chat_id,
                )
                return

        if mid_turn_controller.should_interrupt():
            return
        follow_up_batch = await mid_turn_controller.pop_unconsumed_batch()
        if follow_up_batch:
            logger.info(
                "Processing %d undrained mid-turn Telegram update(s) as a follow-up "
                "batch after the slash command turn for chat %s.",
                len(follow_up_batch),
                chat_id,
            )
            await self.process_batch(
                chat_id=chat_id, batch=follow_up_batch, context=context
            )

    async def _execute_slash_command_turn(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        *,
        chat_id: int,
        service: DelegatableService,
        resolved_user: ResolvedUserIdentity,
        request_text: str,
        model_selection: ResolvedModelSelection | None,
        thread_root_id: int | None,
        mid_turn_controller: TelegramMidTurnController,
    ) -> None:
        """The command turn itself, run while its chat's turn slot is held."""
        assert update.message is not None

        photo_bytes = None
        if update.message.photo:
            logger.info(
                f"Slash command message {update.message.message_id} from chat {chat_id} contains photo."
            )

            async def load_photo() -> bytes:
                assert update.message is not None
                photo_size = update.message.photo[-1]
                photo_file = await photo_size.get_file()
                with io.BytesIO() as buf:
                    await photo_file.download_to_memory(out=buf)
                    buf.seek(0)
                    loaded_photo = buf.read()
                logger.debug(
                    f"Photo from slash command message {update.message.message_id} loaded."
                )
                return loaded_photo

            try:
                photo_bytes = await load_photo()
            except Exception as img_err:
                logger.exception(
                    f"Failed to process photo for slash command {update.message.message_id}: {img_err}"
                )
                await update.message.reply_text(
                    "Sorry, error processing attached image with command."
                )
                return

        trigger_content_parts: list[ContentPartDict] = [text_content(request_text)]
        if photo_bytes:
            try:
                base64_image = base64.b64encode(photo_bytes).decode("utf-8")
                mime_type = "image/jpeg"
                data_url = f"data:{mime_type};base64,{base64_image}"
                trigger_content_parts.append(image_url_content(data_url))
            except Exception as img_err_direct:
                logger.error(
                    f"Error encoding photo for slash command direct profile call: {img_err_direct}"
                )
                trigger_content_parts = [text_content(request_text)]

        reply_to_interface_id_str = (
            str(update.message.reply_to_message.message_id)
            if update.message.reply_to_message
            else None
        )

        db_ctx = self.database
        processing_error_traceback: str | None = None

        async def process_command() -> None:
            nonlocal processing_error_traceback
            assert update.message is not None

            async def confirmation_callback_wrapper(
                interface_type: str,
                conversation_id: str,
                turn_id: str | None,
                tool_name: str,
                call_id: str,
                # ast-grep-ignore: no-dict-any - tool args have varying keys per tool
                tool_args: dict[str, Any],
                timeout_seconds: float,
                context: ToolExecutionContext,
            ) -> ConfirmationOutcome:
                prompt_text = await render_tool_confirmation(
                    tool_name, tool_args, context
                )

                source_message_internal_id = None
                if turn_id is not None:
                    source_row = await context.db_context.message_history.get_user_row_by_turn_id(
                        turn_id
                    )
                    if source_row is not None:
                        source_message_internal_id = source_row["internal_id"]

                taint_state_json = (
                    context.taint_tracker.snapshot().to_metadata()
                    if context.taint_tracker is not None
                    else None
                )

                return await self.confirmation_manager.request_confirmation(
                    conversation_id=conversation_id,
                    interface_type=interface_type,
                    turn_id=turn_id,
                    prompt_text=prompt_text,
                    tool_name=tool_name,
                    tool_args=tool_args,
                    timeout=timeout_seconds,
                    target_user_id=resolved_user.user_id,
                    tool_call_id=call_id,
                    source_message_internal_id=source_message_internal_id,
                    taint_state_json=taint_state_json,
                    processing_profile_id=context.processing_profile_id,
                    tool_call_review_authorization=(
                        context.tool_call_review_authorization
                    ),
                )

            chat_interfaces = self._get_chat_interfaces()
            confirmation_ui_managers = self._get_confirmation_ui_managers()
            turn_id = str(uuid.uuid4())
            if request_text.strip():
                await self._supersede_pending_telegram_questions(
                    bot=context.bot,
                    chat_id=chat_id,
                    answered_by_user_id=resolved_user.user_id,
                    answer_text=request_text.strip(),
                    answer_turn_id=turn_id,
                )

            async with self._typing_notifications(context.bot, chat_id):
                result = await service.handle_chat_interaction(
                    db_context=db_ctx,
                    interface_type="telegram",
                    conversation_id=str(chat_id),
                    trigger_content_parts=trigger_content_parts,
                    trigger_interface_message_id=str(update.message.message_id),
                    user_name=update.effective_user.full_name
                    if update.effective_user
                    else "Unknown User",
                    user_id=resolved_user.user_id,
                    replied_to_interface_id=reply_to_interface_id_str,
                    chat_interface=self.telegram_service.chat_interface,
                    chat_interfaces=chat_interfaces,
                    confirmation_ui_managers=confirmation_ui_managers,
                    request_confirmation_callback=confirmation_callback_wrapper,
                    trigger_attachments=None,
                    model_selection=model_selection,
                    thread_root_id=thread_root_id,
                    mid_turn_input_provider=mid_turn_controller,
                    turn_id=turn_id,
                )

                final_llm_content_to_send = result.text_reply
                last_assistant_internal_id = result.assistant_message_internal_id
                _final_reasoning_info = result.reasoning_info
                processing_error_traceback = result.error_traceback
                response_attachment_ids = result.attachment_ids

            force_reply_markup = ForceReply(selective=False)
            reply_target_message_id_for_bot = update.message.message_id

            if final_llm_content_to_send:
                interactive_markup = await build_reply_markup_for_assistant_message(
                    db_ctx, last_assistant_internal_id
                )
                reply_markup: ForceReply | InlineKeyboardMarkup = (
                    interactive_markup or force_reply_markup
                )
                sent_assistant_message = None
                if should_attempt_rich_message(final_llm_content_to_send):
                    try:
                        sent_assistant_message = await send_rich_message(
                            bot=context.bot,
                            chat_id=chat_id,
                            text=final_llm_content_to_send,
                            reply_to_message_id=reply_target_message_id_for_bot,
                            reply_markup=reply_markup,
                        )
                        logger.info(
                            "Sent slash command response as Telegram rich message to chat %s.",
                            chat_id,
                        )
                    except Exception as rich_err:
                        if not is_rich_message_compatibility_error(rich_err):
                            raise
                        logger.info(
                            "Telegram rejected slash command rich message (%s); falling back to standard sendMessage.",
                            rich_err,
                        )

                if sent_assistant_message is None:
                    # Convert to Telegram MarkdownV2 with bug fixes
                    text_to_send, parse_mode = convert_to_telegram_markdown(
                        final_llm_content_to_send
                    )

                    try:
                        sent_assistant_message = await self._send_message_chunks(
                            bot=context.bot,
                            chat_id=chat_id,
                            text=text_to_send,
                            parse_mode=ParseMode.MARKDOWN_V2 if parse_mode else None,
                            reply_to_message_id=reply_target_message_id_for_bot,
                            reply_markup=reply_markup,
                        )
                    except BadRequest as parse_err:
                        # Defense-in-depth: If Telegram still rejects due to parse errors, fall back to plain text
                        if "Can't parse entities" in str(parse_err) and parse_mode:
                            logger.warning(
                                f"Telegram rejected MarkdownV2 message (parse error): {parse_err}. Falling back to plain text.",
                                exc_info=False,
                            )
                            sent_assistant_message = await self._send_message_chunks(
                                bot=context.bot,
                                chat_id=chat_id,
                                text=final_llm_content_to_send,
                                parse_mode=None,
                                reply_to_message_id=reply_target_message_id_for_bot,
                                reply_markup=reply_markup,
                            )
                        else:
                            raise

                if sent_assistant_message and last_assistant_internal_id is not None:
                    await db_ctx.message_history.update_interface_id(
                        internal_id=last_assistant_internal_id,
                        interface_message_id=str(sent_assistant_message.message_id),
                    )
                    logger.info(
                        f"Updated interface_message_id for internal_id {last_assistant_internal_id} to {sent_assistant_message.message_id} (slash command)"
                    )
                elif sent_assistant_message:
                    logger.warning(
                        f"Sent assistant message {sent_assistant_message.message_id} (slash command) but couldn't find its internal_id ({last_assistant_internal_id}) to update."
                    )

                if response_attachment_ids:
                    try:
                        await self.telegram_service.chat_interface._send_attachments(
                            chat_id=chat_id,
                            attachment_ids=response_attachment_ids,
                            reply_to_msg_id=reply_target_message_id_for_bot,
                            on_behalf_of_user_id=resolved_user.user_id,
                        )
                    except Exception as attachment_err:
                        logger.exception(
                            f"Failed to send attachments {response_attachment_ids}: {attachment_err}"
                        )
            elif processing_error_traceback:
                error_message_to_send = (
                    "Sorry, something went wrong while processing your command."
                )
                if self.debug_mode:
                    error_message_to_send = (
                        "Encountered error during slash command processing (debug mode):\n"
                        f"<pre>{html.escape(processing_error_traceback)}</pre>"
                    )
                await self._send_message_chunks(
                    bot=context.bot,
                    chat_id=chat_id,
                    text=error_message_to_send,
                    parse_mode=(ParseMode.HTML if self.debug_mode else None),
                    reply_to_message_id=reply_target_message_id_for_bot,
                    reply_markup=force_reply_markup,
                )
            else:
                logger.warning(
                    "Slash command resulted in empty response and no processing error."
                )
                await self._send_message_chunks(
                    bot=context.bot,
                    chat_id=chat_id,
                    text="Sorry, I couldn't process that command.",
                    parse_mode=None,
                    reply_to_message_id=reply_target_message_id_for_bot,
                    reply_markup=force_reply_markup,
                )

        try:
            await process_command()
        except Exception as e:
            logger.exception(
                f"Unhandled error in handle_generic_slash_command for chat {chat_id}: {e}"
            )
            if not processing_error_traceback:
                processing_error_traceback = traceback.format_exc()

            with contextlib.suppress(Exception):
                error_text_to_send_unhandled_cmd = (
                    f"An unexpected error occurred with your command (debug mode):\n<pre>{html.escape(processing_error_traceback)}</pre>"
                    if self.debug_mode and processing_error_traceback
                    else "Sorry, an unexpected error occurred with your command."
                )
                await self._send_message_chunks(
                    bot=context.bot,
                    chat_id=chat_id,
                    text=error_text_to_send_unhandled_cmd,
                    parse_mode=(
                        ParseMode.HTML
                        if self.debug_mode and processing_error_traceback
                        else None
                    ),
                    reply_to_message_id=update.message.message_id,
                )
            if (
                processing_error_traceback
                and update.message
                and update.message.message_id
            ):
                try:
                    user_msg_record = (
                        await db_ctx.message_history.get_row_by_interface_id(
                            interface_type="telegram",
                            interface_message_id=str(update.message.message_id),
                        )
                    )
                    if user_msg_record and user_msg_record.get("internal_id"):
                        stmt = (
                            sqlalchemy_update(message_history_table)
                            .where(
                                message_history_table.c.internal_id
                                == user_msg_record["internal_id"]
                            )
                            .values(error_traceback=processing_error_traceback)
                        )
                        await db_ctx.execute(stmt)
                        logger.info(
                            f"Saved error traceback to user message (slash command) internal_id {user_msg_record['internal_id']}"
                        )
                except Exception as db_err_save:
                    logger.exception(
                        f"Failed to save error traceback to DB for slash command in chat {chat_id}: {db_err_save}"
                    )
            raise

    async def message_handler(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not update.effective_user:
            logger.warning("Message handler: Update has no effective_user.")
            return
        user_id = update.effective_user.id

        if not update.effective_chat:
            logger.warning("Message handler: Update has no effective_chat.")
            return
        chat_id = update.effective_chat.id

        if not update.message:
            logger.warning("Message handler: Update has no message.")
            return

        attachments: list[AttachmentData] = []
        registry = self.telegram_service.attachment_registry
        # Photos, audio, voice notes and video only ever reach a model as media,
        # so they are held to the tighter multimodal bound. Checking it here means
        # an oversized recording is refused with its size instead of being
        # downloaded and then rejected at registration. Documents take their limit
        # from their own MIME type further down, since media can arrive as a file.
        max_media_size = registry.media_size_limit

        if self._resolve_telegram_user(user_id) is None:
            logger.warning(f"Ignoring message from unauthorized user {user_id}")
            return

        if (
            update.message.media_group_id is not None
            and self.message_batcher is not None
        ):
            await self.message_batcher.notify_pending_media_group(
                chat_id, update.message.media_group_id, context
            )

        async def load_attachments() -> None:
            assert update.message is not None
            # Handle Photos
            if update.message.photo:
                logger.info(
                    f"Message {update.message.message_id} from chat {chat_id} contains photo."
                )
                photo_size = update.message.photo[-1]
                # Photos in Telegram usually don't have file_size in the Update object immediately available
                # or it's reliable. However, get_file() will return an object with file_size.
                # But to avoid network call if possible, we check photo_size.file_size
                if photo_size.file_size and photo_size.file_size > max_media_size:
                    logger.warning(
                        f"Photo size {photo_size.file_size} exceeds limit {max_media_size}. Skipping."
                    )
                    await update.message.reply_text(
                        f"Skipping photo: File size exceeds the {max_media_size // 1024 // 1024}MB limit."
                    )
                else:
                    photo_file = await photo_size.get_file()
                    # Double check size from get_file() result
                    if photo_file.file_size and photo_file.file_size > max_media_size:
                        logger.warning(
                            f"Photo size {photo_file.file_size} exceeds limit {max_media_size}. Skipping."
                        )
                        await update.message.reply_text(
                            f"Skipping photo: File size exceeds the {max_media_size // 1024 // 1024}MB limit."
                        )
                    else:
                        with io.BytesIO() as buf:
                            await photo_file.download_to_memory(out=buf)
                            buf.seek(0)
                            photo_bytes = buf.read()
                            attachments.append(
                                AttachmentData(
                                    content=photo_bytes,
                                    filename=f"photo_{photo_size.file_id}.jpg",
                                    mime_type="image/jpeg",
                                    description=update.message.caption
                                    or "Telegram Photo",
                                )
                            )
                        logger.debug(
                            f"Photo from message {update.message.message_id} loaded into bytes."
                        )

            # Handle Documents (Files)
            if update.message.document:
                doc = update.message.document
                logger.info(
                    f"Message {update.message.message_id} from chat {chat_id} contains document: {doc.file_name} ({doc.file_size} bytes)."
                )

                # A video or recording sent as a file lands here rather than in the
                # media branches, so the limit follows the document's MIME type
                # instead of the branch it arrived in.
                doc_size_limit = registry.size_limit_for_mime(doc.mime_type)
                if doc.file_size and doc.file_size > doc_size_limit:
                    logger.warning(
                        f"Document size {doc.file_size} exceeds limit {doc_size_limit}. Skipping."
                    )
                    await update.message.reply_text(
                        f"Skipping document '{doc.file_name}': File size exceeds the {doc_size_limit // 1024 // 1024}MB limit."
                    )
                else:
                    doc_file = await doc.get_file()
                    if doc_file.file_size and doc_file.file_size > doc_size_limit:
                        logger.warning(
                            f"Document size {doc_file.file_size} exceeds limit {doc_size_limit}. Skipping."
                        )
                        await update.message.reply_text(
                            f"Skipping document '{doc.file_name}': File size exceeds the {doc_size_limit // 1024 // 1024}MB limit."
                        )
                    else:
                        with io.BytesIO() as buf:
                            await doc_file.download_to_memory(out=buf)
                            buf.seek(0)
                            doc_bytes = buf.read()
                            attachments.append(
                                AttachmentData(
                                    content=doc_bytes,
                                    filename=doc.file_name or f"document_{doc.file_id}",
                                    mime_type=doc.mime_type
                                    or "application/octet-stream",
                                    description=update.message.caption
                                    or f"Telegram Document: {doc.file_name}",
                                )
                            )
                        logger.debug(
                            f"Document from message {update.message.message_id} loaded."
                        )

            # Handle Audio
            if update.message.audio:
                audio = update.message.audio
                logger.info(
                    f"Message {update.message.message_id} from chat {chat_id} contains audio ({audio.file_size} bytes)."
                )

                if audio.file_size and audio.file_size > max_media_size:
                    logger.warning(
                        f"Audio size {audio.file_size} exceeds limit {max_media_size}. Skipping."
                    )
                    await update.message.reply_text(
                        f"Skipping audio: File size exceeds the {max_media_size // 1024 // 1024}MB limit."
                    )
                else:
                    audio_file = await audio.get_file()
                    if audio_file.file_size and audio_file.file_size > max_media_size:
                        logger.warning(
                            f"Audio size {audio_file.file_size} exceeds limit {max_media_size}. Skipping."
                        )
                        await update.message.reply_text(
                            f"Skipping audio: File size exceeds the {max_media_size // 1024 // 1024}MB limit."
                        )
                    else:
                        with io.BytesIO() as buf:
                            await audio_file.download_to_memory(out=buf)
                            buf.seek(0)
                            audio_bytes = buf.read()
                            attachments.append(
                                AttachmentData(
                                    content=audio_bytes,
                                    filename=audio.file_name
                                    or f"audio_{audio.file_id}.mp3",
                                    mime_type=audio.mime_type or "audio/mpeg",
                                    description=update.message.caption
                                    or f"Telegram Audio: {audio.title or 'Unknown Track'}",
                                )
                            )
                        logger.debug(
                            f"Audio from message {update.message.message_id} loaded."
                        )

            # Handle Voice notes. A separate Telegram type from AUDIO: a voice
            # note arrives as `message.voice` and is not matched by filters.AUDIO,
            # so without this the update never reaches this handler at all. It is
            # the everyday way a person sends speech, and the transcription
            # handoff exists for it.
            if update.message.voice:
                voice = update.message.voice
                logger.info(
                    f"Message {update.message.message_id} from chat {chat_id} contains a voice note ({voice.file_size} bytes)."
                )

                if voice.file_size and voice.file_size > max_media_size:
                    logger.warning(
                        f"Voice size {voice.file_size} exceeds limit {max_media_size}. Skipping."
                    )
                    await update.message.reply_text(
                        f"Skipping voice note: File size exceeds the {max_media_size // 1024 // 1024}MB limit."
                    )
                else:
                    voice_file = await voice.get_file()
                    # `Voice.file_size` is optional on the message, so the size
                    # returned by get_file() is the first reliable one. Checking it
                    # before downloading keeps an oversized note out of memory and
                    # gives the same explicit reply as the audio and video paths,
                    # rather than a generic error later at registration.
                    if voice_file.file_size and voice_file.file_size > max_media_size:
                        logger.warning(
                            f"Voice size {voice_file.file_size} exceeds limit {max_media_size}. Skipping."
                        )
                        await update.message.reply_text(
                            f"Skipping voice note: File size exceeds the {max_media_size // 1024 // 1024}MB limit."
                        )
                    else:
                        with io.BytesIO() as buf:
                            await voice_file.download_to_memory(out=buf)
                            buf.seek(0)
                            voice_bytes = buf.read()
                            attachments.append(
                                AttachmentData(
                                    content=voice_bytes,
                                    filename=f"voice_{voice.file_id}.ogg",
                                    # Telegram encodes voice notes as OGG/Opus.
                                    mime_type=voice.mime_type or "audio/ogg",
                                    description=update.message.caption
                                    or "Telegram voice note",
                                )
                            )
                        logger.debug(
                            f"Voice note from message {update.message.message_id} loaded."
                        )

            # Handle Video
            if update.message.video:
                video = update.message.video
                logger.info(
                    f"Message {update.message.message_id} from chat {chat_id} contains video ({video.file_size} bytes)."
                )

                if video.file_size and video.file_size > max_media_size:
                    logger.warning(
                        f"Video size {video.file_size} exceeds limit {max_media_size}. Skipping."
                    )
                    await update.message.reply_text(
                        f"Skipping video: File size exceeds the {max_media_size // 1024 // 1024}MB limit."
                    )
                else:
                    video_file = await video.get_file()
                    if video_file.file_size and video_file.file_size > max_media_size:
                        logger.warning(
                            f"Video size {video_file.file_size} exceeds limit {max_media_size}. Skipping."
                        )
                        await update.message.reply_text(
                            f"Skipping video: File size exceeds the {max_media_size // 1024 // 1024}MB limit."
                        )
                    else:
                        with io.BytesIO() as buf:
                            await video_file.download_to_memory(out=buf)
                            buf.seek(0)
                            video_bytes = buf.read()
                            attachments.append(
                                AttachmentData(
                                    content=video_bytes,
                                    filename=video.file_name
                                    or f"video_{video.file_id}.mp4",
                                    mime_type=video.mime_type or "video/mp4",
                                    description=update.message.caption
                                    or "Telegram Video",
                                )
                            )
                        logger.debug(
                            f"Video from message {update.message.message_id} loaded."
                        )

        try:
            await load_attachments()
        except BadRequest as br_err:
            await self._cancel_pending_media_group_if_any(update, context)
            error_msg = str(br_err)
            if "file is too big" in error_msg.lower():
                logger.warning(
                    f"File too large in message {update.message.message_id}: {br_err}"
                )
                await update.message.reply_text(
                    "Sorry, that file is too large. Telegram limits file downloads to 20MB."
                )
            else:
                logger.exception(
                    f"BadRequest processing attachments for message {update.message.message_id}: {br_err}"
                )
                await update.message.reply_text(
                    "Sorry, error processing attached media."
                )
            return
        except Exception as img_err:
            await self._cancel_pending_media_group_if_any(update, context)
            logger.exception(
                f"Failed to process attachments for message {update.message.message_id}: {img_err}"
            )
            await update.message.reply_text("Sorry, error processing attached media.")
            return

        if self.message_batcher is None:
            logger.critical(
                "CRITICAL: MessageBatcher not set in TelegramUpdateHandler. "
                "This indicates an initialization error in TelegramService."
            )
            if update.message:
                try:
                    await update.message.reply_text(
                        "Sorry, there's an internal issue with message processing. "
                        "Please try again in a moment. If the problem persists, contact the administrator."
                    )
                except Exception as e_reply:
                    logger.error(f"Failed to send error reply to user: {e_reply}")
            return

        user_name = update.effective_user.first_name or "Unknown User"
        if await self._route_mid_turn_update_if_active(
            update=update,
            chat_id=chat_id,
            user_name=user_name,
            attachments=attachments,
        ):
            return

        await self.message_batcher.add_to_batch(update, context, attachments or None)

    async def _supersede_pending_telegram_questions(
        self,
        *,
        bot: Bot,
        chat_id: int,
        answered_by_user_id: str,
        answer_text: str,
        answer_turn_id: str,
    ) -> None:
        """Supersede pending AskUserQuestion rows in this chat and strip stale keyboards."""
        question_service = UserQuestionService(db=self.database)
        try:
            superseded = await question_service.supersede_pending_for_conversation(
                conversation_id=str(chat_id),
                answered_by_user_id=answered_by_user_id,
                answer_text=answer_text,
                answered_via_interface="telegram",
                answer_turn_id=answer_turn_id,
            )
        except Exception:
            logger.exception(
                "Failed to supersede pending Telegram questions for chat %s", chat_id
            )
            return

        for question_row in superseded:
            self._question_drafts.pop(chat_id, question_row["id"])
            with contextlib.suppress(Exception):
                origin_row = await self._origin_assistant_row_for_question(question_row)
                if origin_row is not None:
                    msg_id = _telegram_message_id(
                        origin_row.get("interface_message_id")
                    )
                    if msg_id is not None:
                        await bot.edit_message_reply_markup(
                            chat_id=chat_id,
                            message_id=msg_id,
                            reply_markup=None,
                        )

    async def _origin_assistant_row_for_question(
        self, question_row: UserQuestionRow
    ) -> MessageHistoryRow | None:
        """Look up the persisted Telegram assistant row that delivered *question_row*."""
        turn_id = question_row.get("turn_id")
        if not turn_id:
            return None
        rows = await self.database.message_history.get_rows_by_turn_id(turn_id)
        for row in rows:
            if (
                row.get("user_question_id") == question_row["id"]
                and row["interface_type"] == "telegram"
            ):
                return row
        return None

    async def _mark_telegram_question_message_resolved(
        self,
        query: CallbackQuery,
        *,
        status_line: str,
    ) -> None:
        """Append a status line to a Telegram question message and clear its inline keyboard."""
        message = query.message
        if isinstance(message, Message) and message.text:
            updated_text = f"{message.text.rstrip()}\n\n{status_line}"
            if len(updated_text) <= TELEGRAM_MAX_MESSAGE_LENGTH:
                try:
                    await query.edit_message_text(
                        text=updated_text,
                        parse_mode=None,
                        reply_markup=None,
                    )
                    return
                except TelegramError as edit_err:
                    logger.debug(
                        "Could not edit Telegram question message text (%s); stripping keyboard instead.",
                        edit_err,
                    )
        with contextlib.suppress(TelegramError):
            await query.edit_message_reply_markup(reply_markup=None)

    async def _execute_callback_turn(
        self,
        *,
        context: ContextTypes.DEFAULT_TYPE,
        chat_id: int,
        resolved_user: ResolvedUserIdentity,
        user_name: str,
        prompt_text: str,
        service: ProcessingService,
        origin_message_id: int,
        replied_to_interface_id: str,
        thread_root_id: int | None,
        controller: TelegramMidTurnController,
        turn_id: str,
        supersede_pending: bool,
    ) -> tuple[list[tuple[Update, list[AttachmentData] | None]], TurnLease | None]:
        """Execute a button-triggered turn and deliver its reply."""
        if supersede_pending and prompt_text.strip():
            await self._supersede_pending_telegram_questions(
                bot=context.bot,
                chat_id=chat_id,
                answered_by_user_id=resolved_user.user_id,
                answer_text=prompt_text.strip(),
                answer_turn_id=turn_id,
            )

        turn_lease: TurnLease | None = None
        pending_mid_turn_batch: list[tuple[Update, list[AttachmentData] | None]] = []
        async with self._typing_notifications(context.bot, chat_id):
            turn_lease = await self._arm_turn_lease(
                service=service,
                chat_id=chat_id,
                turn_id=turn_id,
                user_id=resolved_user.user_id,
                user_name=user_name,
            )
            async with self._active_turn(chat_id, controller=controller):
                self._track_turn_lease(turn_lease, controller)
                try:
                    result = await service.handle_chat_interaction(
                        db_context=self.database,
                        interface_type="telegram",
                        conversation_id=str(chat_id),
                        trigger_content_parts=[text_content(prompt_text)],
                        trigger_interface_message_id=None,
                        user_name=user_name,
                        user_id=resolved_user.user_id,
                        replied_to_interface_id=replied_to_interface_id,
                        chat_interface=self.telegram_service.chat_interface,
                        chat_interfaces=self._get_chat_interfaces(),
                        confirmation_ui_managers=self._get_confirmation_ui_managers(),
                        request_confirmation_callback=self._confirmation_callback_for(
                            resolved_user.user_id
                        ),
                        mid_turn_input_provider=controller,
                        turn_id=turn_id,
                        thread_root_id=thread_root_id,
                    )
                except asyncio.CancelledError:
                    logger.info(
                        "Telegram callback turn for chat %s was interrupted.",
                        chat_id,
                    )
                    return [], turn_lease

            if not controller.should_interrupt():
                pending_mid_turn_batch = await controller.pop_unconsumed_batch()

        await self._deliver_turn_reply(
            context.bot,
            chat_id,
            text_reply=result.text_reply,
            assistant_internal_id=result.assistant_message_internal_id,
            error_traceback=result.error_traceback,
            attachment_ids=result.attachment_ids,
            reply_to_message_id=origin_message_id,
            on_behalf_of_user_id=resolved_user.user_id,
        )
        return pending_mid_turn_batch, turn_lease

    async def _run_callback_turn(
        self,
        *,
        context: ContextTypes.DEFAULT_TYPE,
        chat_id: int,
        resolved_user: ResolvedUserIdentity,
        user_name: str,
        prompt_text: str,
        processing_profile_id: str | None,
        origin_message_id: int,
        replied_to_interface_id: str | None = None,
        thread_root_id: int | None,
        controller: TelegramMidTurnController,
        question_request_id: str | None = None,
    ) -> None:
        """Run a continuation turn from an inline button click, releasing *controller* on exit."""
        service = (
            self._local_service_for_profile(processing_profile_id)
            or self.processing_service
        )
        turn_id = str(uuid.uuid4())
        if question_request_id is not None:
            with contextlib.suppress(Exception):
                await UserQuestionService(db=self.database).attach_answer_turn(
                    request_id=question_request_id,
                    answer_turn_id=turn_id,
                )

        turn_lease: TurnLease | None = None
        pending_mid_turn_batch: list[tuple[Update, list[AttachmentData] | None]] = []
        try:
            pending_mid_turn_batch, turn_lease = await self._execute_callback_turn(
                context=context,
                chat_id=chat_id,
                resolved_user=resolved_user,
                user_name=user_name,
                prompt_text=prompt_text,
                service=service,
                origin_message_id=origin_message_id,
                replied_to_interface_id=(
                    replied_to_interface_id
                    if replied_to_interface_id is not None
                    else str(origin_message_id)
                ),
                thread_root_id=thread_root_id,
                controller=controller,
                turn_id=turn_id,
                supersede_pending=question_request_id is None,
            )
            await self._release_turn_lease(turn_lease)
        except Exception:
            logger.exception(
                "Unhandled error running Telegram callback turn for chat %s", chat_id
            )
            if turn_lease is not None:
                with contextlib.suppress(Exception):
                    await self._release_turn_lease(turn_lease)
            with contextlib.suppress(Exception):
                await self._send_message_chunks(
                    bot=context.bot,
                    chat_id=chat_id,
                    text="Sorry, an unexpected error occurred.",
                    parse_mode=None,
                    reply_to_message_id=origin_message_id,
                )
            return
        finally:
            self._release_turn_slot(chat_id, controller)

        if pending_mid_turn_batch:
            await self.process_batch(
                chat_id=chat_id,
                batch=pending_mid_turn_batch,
                context=context,
            )

    async def _thread_root_for_telegram_message(self, message_id: int) -> int | None:
        row = await self.database.message_history.get_row_by_interface_id(
            interface_type="telegram",
            interface_message_id=str(message_id),
        )
        if row is None:
            return None
        return row.get("thread_root_id") or row.get("internal_id")

    async def _submit_telegram_user_question(
        self,
        *,
        query: CallbackQuery,
        context: ContextTypes.DEFAULT_TYPE,
        parsed: QuestionAnswerCallback | QuestionSubmitCallback,
        chat_id: int,
        message_id: int,
        resolved_user: ResolvedUserIdentity,
        owner_ids: set[str],
        user_name: str,
        controller: TelegramMidTurnController,
    ) -> bool:
        """Record a submitted AskUserQuestion answer and start the continuation turn.

        Returns True when *controller* has been handed off to ``_run_callback_turn``.
        """
        question_service = UserQuestionService(db=self.database)
        question_row = await question_service.get_for_user(
            parsed.request_id, user_ids=owner_ids
        )
        if (
            question_row is None
            or question_row["interface_type"] != "telegram"
            or question_row["conversation_id"] != str(chat_id)
        ):
            await query.answer("Question not found.")
            return False

        if question_row["status"] != "pending":
            self._question_drafts.pop(chat_id, parsed.request_id)
            recorded_text = question_row.get("answer_text")
            status_line = (
                f"Answered: {recorded_text} ✅"
                if recorded_text
                else f"Question {question_row['status']}."
            )
            await self._mark_telegram_question_message_resolved(
                query, status_line=status_line
            )
            await query.answer(f"Already {question_row['status']}.")
            return False

        answers_payload: dict[str, list[str]] | None = None
        option_index: int | None = None
        if isinstance(parsed, QuestionSubmitCallback):
            selections = self._question_drafts.get(chat_id, parsed.request_id)
            answers_payload = self._question_drafts.build_answers_payload(
                question_row, selections
            )
            if len(answers_payload) < len(question_row["questions_json"]):
                await query.answer("Please select an option for every question first.")
                return False
        else:
            option_index = parsed.option_index

        try:
            updated_row, newly_answered = await question_service.answer_question(
                request_id=parsed.request_id,
                answering_user_ids=owner_ids,
                answering_user_id=resolved_user.user_id,
                answered_via_interface="telegram",
                answers=answers_payload,
                option_index=option_index,
            )
        except UserQuestionNotFoundError:
            await query.answer("Question not found.")
            return False
        except ValueError as val_err:
            await query.answer(str(val_err)[:180])
            return False
        except UserQuestionAlreadyResolvedError as resolved_err:
            self._question_drafts.pop(chat_id, parsed.request_id)
            recorded_text = resolved_err.question.get("answer_text")
            status_line = (
                f"Answered: {recorded_text} ✅"
                if recorded_text
                else f"Question {resolved_err.question['status']}."
            )
            await self._mark_telegram_question_message_resolved(
                query, status_line=status_line
            )
            await query.answer(f"Already {resolved_err.question['status']}.")
            return False

        self._question_drafts.pop(chat_id, parsed.request_id)
        answer_text = updated_row["answer_text"] or ""
        await self._mark_telegram_question_message_resolved(
            query,
            status_line=f"Answered: {answer_text} ✅" if answer_text else "Answered ✅",
        )
        if not newly_answered:
            await query.answer("Already recorded.")
            return False

        await query.answer("Answer recorded")
        if not answer_text:
            return False

        origin_row = await self._origin_assistant_row_for_question(updated_row)
        if origin_row is not None:
            thread_root_id = origin_row.get("thread_root_id") or origin_row.get(
                "internal_id"
            )
            replied_to_interface_id = origin_row.get("interface_message_id") or str(
                message_id
            )
        else:
            thread_root_id = await self._thread_root_for_telegram_message(message_id)
            replied_to_interface_id = str(message_id)

        await self._run_callback_turn(
            context=context,
            chat_id=chat_id,
            resolved_user=resolved_user,
            user_name=user_name,
            prompt_text=answer_text,
            processing_profile_id=updated_row["processing_profile_id"],
            origin_message_id=message_id,
            replied_to_interface_id=replied_to_interface_id,
            thread_root_id=thread_root_id,
            controller=controller,
            question_request_id=parsed.request_id,
        )
        return True

    async def user_question_callback_handler(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle inline button taps for AskUserQuestion messages."""
        query = update.callback_query
        if query is None or query.data is None or query.from_user is None:
            return

        parsed = parse_user_question_callback(query.data)
        if parsed is None:
            await query.answer("Invalid selection.")
            return

        resolved_user = self._resolve_telegram_user(query.from_user.id)
        if resolved_user is None:
            await query.answer("Unauthorized.")
            return

        if not isinstance(query.message, Message):
            await query.answer("Message is no longer available.")
            return

        chat_id = query.message.chat_id
        message_id = query.message.message_id
        owner_ids = self.user_identity_resolver.owner_ids_canonicalizing_to(
            resolved_user.user_id
        ) | {resolved_user.user_id}

        if isinstance(parsed, QuestionToggleCallback):
            question_service = UserQuestionService(db=self.database)
            question_row = await question_service.get_for_user(
                parsed.request_id, user_ids=owner_ids
            )
            if (
                question_row is None
                or question_row["interface_type"] != "telegram"
                or question_row["conversation_id"] != str(chat_id)
            ):
                await query.answer("Question not found.")
                return
            if question_row["status"] != "pending":
                self._question_drafts.pop(chat_id, parsed.request_id)
                recorded_text = question_row.get("answer_text")
                status_line = (
                    f"Answered: {recorded_text} ✅"
                    if recorded_text
                    else f"Question {question_row['status']}."
                )
                await self._mark_telegram_question_message_resolved(
                    query, status_line=status_line
                )
                await query.answer(f"Already {question_row['status']}.")
                return

            updated_selections = self._question_drafts.toggle(
                chat_id,
                question_row,
                parsed.question_index,
                parsed.option_index,
            )
            if updated_selections is None:
                await query.answer("Invalid option.")
                return

            new_markup = build_question_keyboard(question_row, updated_selections)
            with contextlib.suppress(TelegramError):
                await query.edit_message_reply_markup(reply_markup=new_markup)
            await query.answer("Selection updated")
            return

        if chat_id in self._active_mid_turns:
            await query.answer(
                "I'm still working on your previous request. Wait for it to finish or /interrupt."
            )
            return

        controller = self._reserve_turn_slot(chat_id)
        handed_off = False
        user_name = query.from_user.first_name or resolved_user.label or "User"
        try:
            handed_off = await self._submit_telegram_user_question(
                query=query,
                context=context,
                parsed=parsed,
                chat_id=chat_id,
                message_id=message_id,
                resolved_user=resolved_user,
                owner_ids=owner_ids,
                user_name=user_name,
                controller=controller,
            )
        finally:
            if not handed_off:
                self._release_turn_slot(chat_id, controller)

    async def _dispatch_suggested_response(
        self,
        *,
        query: CallbackQuery,
        context: ContextTypes.DEFAULT_TYPE,
        assistant_internal_id: int,
        suggestion_index: int,
        chat_id: int,
        message_id: int,
        resolved_user: ResolvedUserIdentity,
        user_name: str,
        controller: TelegramMidTurnController,
    ) -> bool:
        """Resolve a tapped suggested response chip and run a follow-up turn."""
        row = await self.database.message_history.get_row_by_internal_id(
            assistant_internal_id
        )
        if (
            row is None
            or row["interface_type"] != "telegram"
            or row["conversation_id"] != str(chat_id)
            or row["role"] != "assistant"
        ):
            await query.answer("Suggestion is no longer available.")
            return False

        raw_suggestions = row.get("suggested_responses")
        cleaned = (
            [s.strip() for s in raw_suggestions if isinstance(s, str) and s.strip()]
            if isinstance(raw_suggestions, list)
            else []
        )
        if suggestion_index >= len(cleaned):
            await query.answer("Suggestion is no longer available.")
            return False

        chosen_reply = cleaned[suggestion_index]
        with contextlib.suppress(TelegramError):
            await query.edit_message_reply_markup(reply_markup=None)
        await query.answer("Sending reply...")

        thread_root_id = row.get("thread_root_id") or row.get("internal_id")
        replied_to_interface_id = row.get("interface_message_id") or str(message_id)
        await self._run_callback_turn(
            context=context,
            chat_id=chat_id,
            resolved_user=resolved_user,
            user_name=user_name,
            prompt_text=chosen_reply,
            processing_profile_id=row.get("processing_profile_id"),
            origin_message_id=message_id,
            replied_to_interface_id=replied_to_interface_id,
            thread_root_id=thread_root_id,
            controller=controller,
        )
        return True

    async def suggested_response_callback_handler(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handle inline button taps for suggested response chips."""
        query = update.callback_query
        if query is None or query.data is None or query.from_user is None:
            return

        parsed = parse_suggested_response_callback(query.data)
        if parsed is None:
            await query.answer("Invalid selection.")
            return

        resolved_user = self._resolve_telegram_user(query.from_user.id)
        if resolved_user is None:
            await query.answer("Unauthorized.")
            return

        if not isinstance(query.message, Message):
            await query.answer("Message is no longer available.")
            return

        chat_id = query.message.chat_id
        if chat_id in self._active_mid_turns:
            await query.answer(
                "I'm still working on your previous request. Wait for it to finish or /interrupt."
            )
            return

        controller = self._reserve_turn_slot(chat_id)
        handed_off = False
        user_name = query.from_user.first_name or resolved_user.label or "User"
        try:
            handed_off = await self._dispatch_suggested_response(
                query=query,
                context=context,
                assistant_internal_id=parsed.assistant_internal_id,
                suggestion_index=parsed.suggestion_index,
                chat_id=chat_id,
                message_id=query.message.message_id,
                resolved_user=resolved_user,
                user_name=user_name,
                controller=controller,
            )
        finally:
            if not handed_off:
                self._release_turn_slot(chat_id, controller)
