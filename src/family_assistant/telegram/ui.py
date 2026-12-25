from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message
from telegram.constants import ParseMode
from telegram.error import BadRequest, TelegramError

from family_assistant.services.confirmation_service import (
    DURABLE_CONFIRMATION_EXECUTION_WAIT_SECONDS,
    ConfirmationAlreadyResolvedError,
    ConfirmationAuthorizationError,
    ConfirmationError,
    ConfirmationExpiredError,
    ConfirmationNotFoundError,
)
from family_assistant.services.confirmation_wait import (
    ConfirmationWaitStrategy,
    wait_for_confirmation_resolution,
)
from family_assistant.services.user_identity import (
    UserIdentityResolutionError,
    UserIdentityResolver,
)
from family_assistant.telegram.markdown_utils import (
    convert_to_telegram_markdown_within_limit,
)
from family_assistant.telegram.protocols import ConfirmationUIManager
from family_assistant.tools.types import ConfirmationOutcome

if TYPE_CHECKING:
    from telegram import Update
    from telegram.ext import Application, ContextTypes

    from family_assistant.security.taint import TaintMetadata
    from family_assistant.services.confirmation_service import ConfirmationService
    from family_assistant.services.confirmation_waiters import (
        ConfirmationResultWaiterRegistry,
    )
    from family_assistant.tools.types import ToolCallReviewAuthorization

logger = logging.getLogger(__name__)
# Telegram's single-message ceiling is 4096; the headroom absorbs MarkdownV2
# escaping. This is the ONLY place a confirmation prompt length is enforced:
# how much an approver can read is a property of the interface rendering it.
# See docs/design/confirmation-prompt-capacity.md.
TELEGRAM_CONFIRMATION_MESSAGE_LIMIT = 3800

# How much of an over-budget prompt the hand-off notice previews. It is shown
# WITHOUT approval buttons, so a partial view can never be approved from here.
TELEGRAM_CONFIRMATION_PREVIEW_CHARS = 1500


def _is_durable_confirmation_request_id(request_id: str) -> bool:
    """Return whether a request ID came from durable confirmation storage."""
    return request_id.startswith("confirm_")


@dataclass(frozen=True)
class PendingTelegramConfirmation:
    """Process-local confirmation state for a Telegram confirmation message.

    ``target_user_id`` is the canonical id of the only user whose button press
    may resolve the futures.
    """

    target_user_id: str
    decision_future: asyncio.Future[ConfirmationOutcome]
    execution_future: asyncio.Future[ConfirmationOutcome] | None


@dataclass(frozen=True)
class SentTelegramConfirmationMessage:
    """Telegram message state needed for later status edits."""

    message: Message
    text: str
    parse_mode: str | None


@dataclass(frozen=True)
class TelegramConfirmationSendFailure:
    """Failure reason from a Telegram confirmation send attempt."""

    message: str


type TelegramConfirmationSendResult = (
    SentTelegramConfirmationMessage | TelegramConfirmationSendFailure
)


def confirmation_prompt_fits_telegram(prompt_text: str) -> bool:
    """Return whether Telegram can show this confirmation prompt in full."""
    return len(prompt_text) <= TELEGRAM_CONFIRMATION_MESSAGE_LIMIT


def web_handoff_notice(prompt_text: str) -> str:
    """Build the message shown instead of a prompt Telegram cannot fit.

    Carries a preview so the user knows which action is waiting, and no
    approval control: approving is done in the web app, where the whole
    prompt is rendered.
    """
    preview = prompt_text[:TELEGRAM_CONFIRMATION_PREVIEW_CHARS].rstrip()
    return (
        f"⚠️ A tool call is waiting for your approval, but its details are "
        f"{len(prompt_text)} characters — too long to show in full here.\n\n"
        "Open the web app's pending confirmations to read the whole request and "
        "approve or reject it. It stays pending until you do, or until it "
        "expires.\n\nThe first part of it:\n\n"
        f"{preview}\n\n[…]"
    )


def confirmation_text_and_parse_mode(
    prompt_text: str,
) -> tuple[str, ParseMode | None]:
    """Choose the message body and parse mode that stay within Telegram's limit.

    MarkdownV2 escaping can expand the text past Telegram's single-message limit
    even when the raw prompt fit — which would make ``send_message`` fail with a
    length error and leave the user unable to approve. So only use MarkdownV2 when
    the *converted* text still fits; otherwise fall back to the plain text.

    Callers must only pass prompts that already fit
    (``confirmation_prompt_fits_telegram``); an over-budget prompt is handed off
    to the web rather than trimmed to size.
    """
    text_to_send, parse_mode_str = convert_to_telegram_markdown_within_limit(
        prompt_text, TELEGRAM_CONFIRMATION_MESSAGE_LIMIT
    )
    return text_to_send, ParseMode.MARKDOWN_V2 if parse_mode_str else None


class TelegramConfirmationUIManager(ConfirmationUIManager):
    """Implementation of ConfirmationUIManager using Telegram Inline Keyboards."""

    def __init__(
        self,
        application: Application,
        confirmation_timeout: float = 3600.0,
        confirmation_service: ConfirmationService | None = None,
        confirmation_result_waiters: ConfirmationResultWaiterRegistry | None = None,
        user_identity_resolver: UserIdentityResolver | None = None,
    ) -> None:
        self.application = application
        self.confirmation_timeout = confirmation_timeout
        self.confirmation_service = confirmation_service
        self.confirmation_result_waiters = confirmation_result_waiters
        self.user_identity_resolver = user_identity_resolver
        self.pending_confirmations: dict[str, PendingTelegramConfirmation] = {}

    def _unregister_execution_future(
        self,
        request_id: str,
        execution_future: asyncio.Future[ConfirmationOutcome] | None,
    ) -> None:
        if self.confirmation_result_waiters is not None:
            self.confirmation_result_waiters.unregister(request_id, execution_future)

    def _resolve_callback_user_id(self, telegram_user_id: int | None) -> str:
        if telegram_user_id is None:
            raise ConfirmationAuthorizationError("Telegram callback has no user")
        if self.user_identity_resolver is None:
            return str(telegram_user_id)
        try:
            return self.user_identity_resolver.resolve_telegram_user(
                telegram_user_id
            ).user_id
        except UserIdentityResolutionError as exc:
            raise ConfirmationAuthorizationError(str(exc)) from exc

    def _is_local_request(self, request_id: str) -> bool:
        """Return whether only this process, not durable storage, holds a request."""
        return (
            self.confirmation_service is None
            or not _is_durable_confirmation_request_id(request_id)
        )

    def _local_confirmation_target(
        self, target_user_id: str | None, chat_id: int
    ) -> str:
        """Return the user who must answer a prompt that has no durable record.

        A private chat's id is its user's Telegram id, so a caller that names no
        user still has one there. Group chat ids are negative and identify nobody.
        """
        if target_user_id is not None:
            return target_user_id
        if chat_id <= 0:
            raise ConfirmationAuthorizationError(
                "Confirmation has no target user and was not sent to a private chat"
            )
        return self._resolve_callback_user_id(chat_id)

    async def _send_web_handoff_notice(
        self,
        *,
        chat_id: int,
        prompt_text: str,
    ) -> TelegramConfirmationSendResult:
        """Announce a confirmation that must be approved in the web app."""
        notice = web_handoff_notice(prompt_text)
        try:
            message = await self.application.bot.send_message(
                chat_id=chat_id,
                text=notice,
                parse_mode=None,
                # No approval control: a partial view must never be approvable.
                reply_markup=None,
            )
        except TelegramError as send_err:
            failure = (
                f"Failed to send confirmation hand-off notice to chat "
                f"{chat_id}: {send_err}"
            )
            logger.exception(failure)
            return TelegramConfirmationSendFailure(message=failure)
        logger.info(
            "Confirmation prompt (%d chars) exceeds Telegram's budget; sent a "
            "web hand-off notice to chat %s instead.",
            len(prompt_text),
            chat_id,
        )
        return SentTelegramConfirmationMessage(
            message=message,
            text=notice,
            parse_mode=None,
        )

    async def _send_confirmation_message(
        self,
        *,
        chat_id: int,
        request_id: str,
        prompt_text: str,
        approvable_elsewhere: bool,
    ) -> TelegramConfirmationSendResult:
        """Send the confirmation UI, or hand an over-budget prompt to the web.

        Telegram cannot render a prompt past its single-message budget. Rather
        than trim one to fit and attach approval buttons to the fragment, an
        over-budget prompt is announced without buttons and left to the web app,
        which renders it in full — provided the request is durable enough to be
        approved there (``approvable_elsewhere``). When it is not, there is no
        channel that could take the approval and the send fails.
        """
        if not confirmation_prompt_fits_telegram(prompt_text):
            if not approvable_elsewhere:
                return TelegramConfirmationSendFailure(
                    message=(
                        f"The confirmation prompt is {len(prompt_text)} characters, "
                        "which Telegram cannot display, and this request was not "
                        "recorded durably so it cannot be approved in the web app "
                        "either. Retry from the web interface, or with a smaller "
                        "payload."
                    )
                )
            return await self._send_web_handoff_notice(
                chat_id=chat_id, prompt_text=prompt_text
            )

        keyboard = InlineKeyboardMarkup([
            [
                InlineKeyboardButton(
                    "✅ Confirm", callback_data=f"confirm:{request_id}:yes"
                ),
                InlineKeyboardButton(
                    "❌ Cancel", callback_data=f"confirm:{request_id}:no"
                ),
            ]
        ])

        text_to_send, parse_mode = confirmation_text_and_parse_mode(prompt_text)

        try:
            message = await self.application.bot.send_message(
                chat_id=chat_id,
                text=text_to_send,
                parse_mode=parse_mode,
                reply_markup=keyboard,
            )
            return SentTelegramConfirmationMessage(
                message=message,
                text=text_to_send,
                parse_mode=parse_mode,
            )
        except BadRequest as parse_err:
            if "Can't parse entities" in str(parse_err) and parse_mode is not None:
                logger.warning(
                    "Telegram rejected MarkdownV2 confirmation message "
                    "(parse error): %s. Falling back to plain text.",
                    parse_err,
                    exc_info=False,
                )
                try:
                    message = await self.application.bot.send_message(
                        chat_id=chat_id,
                        text=prompt_text,
                        parse_mode=None,
                        reply_markup=keyboard,
                    )
                    return SentTelegramConfirmationMessage(
                        message=message,
                        text=prompt_text,
                        parse_mode=None,
                    )
                except TelegramError as fallback_err:
                    message = (
                        "Failed to send plain text confirmation message: "
                        f"{fallback_err}"
                    )
                    logger.exception(message)
                    return TelegramConfirmationSendFailure(message=message)
            message = (
                f"Failed to send confirmation message to chat {chat_id}: {parse_err}"
            )
            logger.exception(message)
            return TelegramConfirmationSendFailure(message=message)
        except TelegramError as send_err:
            message = (
                f"Failed to send confirmation message to chat {chat_id}: {send_err}"
            )
            logger.exception(message)
            return TelegramConfirmationSendFailure(message=message)

    async def send_existing_confirmation_request(
        self,
        conversation_id: str,
        request_id: str,
        prompt_text: str,
    ) -> ConfirmationOutcome:
        """Send an existing durable confirmation with the standard Telegram UI."""
        if not self.application or not self.application.bot:
            raise RuntimeError("Telegram application or bot instance not available.")

        try:
            chat_id_int = int(conversation_id)
        except ValueError:
            logger.error(
                "Invalid conversation_id for Telegram confirmation: %r. "
                "Must be integer convertible.",
                conversation_id,
            )
            return ConfirmationOutcome(
                kind="failed",
                result="Invalid Telegram conversation id for confirmation.",
            )

        sent_message = await self._send_confirmation_message(
            chat_id=chat_id_int,
            request_id=request_id,
            prompt_text=prompt_text,
            # The durable record already exists — that is what makes this an
            # "existing" request — so the web app can always take the approval.
            approvable_elsewhere=True,
        )
        if isinstance(sent_message, TelegramConfirmationSendFailure):
            return ConfirmationOutcome(
                kind="failed",
                result=sent_message.message,
            )
        logger.debug(
            "Existing durable confirmation %s sent to Telegram message %s",
            request_id,
            sent_message.message.message_id,
        )
        return ConfirmationOutcome(
            kind="completed",
            result=f"Confirmation request {request_id} was sent to Telegram.",
        )

    async def request_confirmation(
        self,
        conversation_id: str,
        interface_type: str,
        turn_id: str | None,
        prompt_text: str,
        tool_name: str,
        # ast-grep-ignore: no-dict-any - tool args have varying keys per tool
        tool_args: dict[str, Any],
        timeout: float,
        target_user_id: str | None = None,
        tool_call_id: str | None = None,
        source_message_internal_id: int | None = None,
        wait_for_durable_execution: bool = True,
        taint_state_json: TaintMetadata | None = None,
        processing_profile_id: str | None = None,
        tool_call_review_authorization: ToolCallReviewAuthorization | None = None,
    ) -> ConfirmationOutcome:
        """Sends confirmation message and waits for user response or timeout."""
        effective_timeout = min(timeout, self.confirmation_timeout)
        confirmation_result_waiters = self.confirmation_result_waiters
        durable_confirmation = (
            self.confirmation_service is not None
            and confirmation_result_waiters is not None
            and target_user_id is not None
            and tool_call_id is not None
        )
        if not self.application or not self.application.bot:
            raise RuntimeError("Telegram application or bot instance not available.")

        try:
            chat_id_int = int(conversation_id)
        except ValueError:
            logger.error(
                f"Invalid conversation_id for Telegram confirmation: '{conversation_id}'. Must be integer convertible."
            )
            return ConfirmationOutcome(
                kind="failed",
                result="Invalid Telegram conversation id for confirmation.",
            )

        if durable_confirmation:
            if target_user_id is None or tool_call_id is None:
                raise RuntimeError(
                    "Durable confirmation missing target user or call id"
                )
            assert self.confirmation_service is not None
            assert confirmation_result_waiters is not None
            request = await self.confirmation_service.create_request(
                target_user_id=target_user_id,
                tool_name=tool_name,
                tool_args=tool_args,
                tool_call_id=tool_call_id,
                source_message_internal_id=source_message_internal_id,
                confirmation_prompt=prompt_text,
                expires_at=datetime.now(UTC) + timedelta(seconds=effective_timeout),
                decision_only=not wait_for_durable_execution,
                processing_profile_id=processing_profile_id,
                origin_interface_type=interface_type,
                origin_conversation_id=conversation_id,
                taint_state_json=taint_state_json,
                tool_call_review_authorization=tool_call_review_authorization,
            )
            confirm_uuid = request["id"]
            pending_target_user_id = target_user_id
            if wait_for_durable_execution:
                execution_future = confirmation_result_waiters.register(confirm_uuid)
            else:
                execution_future = None
                confirmation_result_waiters.mark_decision_only(confirm_uuid)
        else:
            try:
                pending_target_user_id = self._local_confirmation_target(
                    target_user_id, chat_id_int
                )
            except ConfirmationAuthorizationError as exc:
                logger.warning(
                    "Refusing Telegram confirmation for tool '%s': %s", tool_name, exc
                )
                return ConfirmationOutcome(
                    kind="failed",
                    result="Could not establish which user must confirm this request.",
                )
            confirm_uuid = str(uuid.uuid4())
            execution_future = None
        decision_future: asyncio.Future[ConfirmationOutcome] = (
            asyncio.get_running_loop().create_future()
        )

        async def get_durable_request_status() -> str | None:
            if (
                not durable_confirmation
                or self.confirmation_service is None
                or target_user_id is None
            ):
                return None
            try:
                refreshed_request = await self.confirmation_service.get_for_user(
                    request_id=confirm_uuid,
                    user_id=target_user_id,
                )
            except ConfirmationNotFoundError:
                logger.warning(
                    "Durable confirmation %s disappeared while waiting",
                    confirm_uuid,
                )
                return "missing"
            except ConfirmationAuthorizationError:
                logger.warning(
                    "User lost access to durable confirmation %s while waiting",
                    confirm_uuid,
                )
                return "unauthorized"
            except ConfirmationError as exc:
                logger.warning(
                    "Could not read durable confirmation %s while waiting: %s",
                    confirm_uuid,
                    exc,
                )
                return "error"
            return refreshed_request["status"]

        async def wait_for_execution_result() -> ConfirmationOutcome:
            if execution_future is None:
                return ConfirmationOutcome(kind="approved")
            try:
                return await asyncio.wait_for(
                    asyncio.shield(execution_future),
                    timeout=DURABLE_CONFIRMATION_EXECUTION_WAIT_SECONDS,
                )
            except TimeoutError:
                return ConfirmationOutcome(
                    kind="failed",
                    result=(
                        f"Error executing approved tool '{tool_name}': "
                        "background execution did not complete in time."
                    ),
                )

        async def reject_unsent_confirmation() -> None:
            if (
                durable_confirmation
                and self.confirmation_service is not None
                and target_user_id is not None
            ):
                try:
                    await self.confirmation_service.reject(
                        request_id=confirm_uuid,
                        rejecting_user_id=target_user_id,
                        rejecting_interface="telegram",
                        by_system=True,
                    )
                finally:
                    self._unregister_execution_future(confirm_uuid, execution_future)

        try:
            logger.info(
                f"Requesting confirmation (UUID: {confirm_uuid}) for tool '{tool_name}' in chat {chat_id_int}"
            )

            # Registered before sending: a press can arrive before the send call
            # returns, and an unregistered local request reads as a stale one.
            self.pending_confirmations[confirm_uuid] = PendingTelegramConfirmation(
                target_user_id=pending_target_user_id,
                decision_future=decision_future,
                execution_future=execution_future,
            )
            sent_confirmation = await self._send_confirmation_message(
                chat_id=chat_id_int,
                request_id=confirm_uuid,
                prompt_text=prompt_text,
                # A durable request is listed per user rather than per
                # interface, so the web app can approve it even when Telegram
                # cannot render it. Without one, this send is the only channel.
                approvable_elsewhere=durable_confirmation,
            )
            if isinstance(sent_confirmation, TelegramConfirmationSendFailure):
                await reject_unsent_confirmation()
                return ConfirmationOutcome(
                    kind="failed",
                    result=sent_confirmation.message,
                )
            sent_message = sent_confirmation.message
            text_to_send = sent_confirmation.text
            parse_mode = sent_confirmation.parse_mode
            logger.debug(
                "Confirmation message sent (Message ID: %s)",
                sent_message.message_id,
            )

            async def edit_confirmation_status(status_text: str) -> None:
                try:
                    await self.application.bot.edit_message_text(
                        chat_id=chat_id_int,
                        message_id=sent_message.message_id,
                        text=text_to_send + status_text,
                        parse_mode=parse_mode,
                        reply_markup=None,
                    )
                except TelegramError as edit_err:
                    logger.warning(
                        f"Failed to edit confirmation message {sent_message.message_id}: {edit_err}"
                    )

            def confirmation_status_suffix(
                markdown_suffix: str,
                plain_suffix: str,
            ) -> str:
                return markdown_suffix if parse_mode is not None else plain_suffix

            async def edit_resolved_externally_approved() -> None:
                await edit_confirmation_status(
                    confirmation_status_suffix(
                        "\n\n*Resolved externally* ✅",
                        "\n\nResolved externally ✅",
                    )
                )

            async def edit_resolved_externally_rejected() -> None:
                await edit_confirmation_status(
                    confirmation_status_suffix(
                        "\n\n*Resolved externally* ❌",
                        "\n\nResolved externally ❌",
                    )
                )

            async def on_decision(decision_outcome: ConfirmationOutcome) -> None:
                logger.info(
                    f"Confirmation response received for {confirm_uuid}: {decision_outcome.kind}"
                )

            async def on_decision_approved() -> None:
                self.pending_confirmations.pop(confirm_uuid, None)

            async def on_execution_done(
                execution_outcome: ConfirmationOutcome,
            ) -> None:
                durable_status = await get_durable_request_status()
                if durable_status == "approved":
                    await edit_resolved_externally_approved()
                elif durable_status == "rejected":
                    await edit_resolved_externally_rejected()

            async def on_resolved_approved() -> None:
                await edit_resolved_externally_approved()
                self.pending_confirmations.pop(confirm_uuid, None)

            async def on_resolved_rejected() -> None:
                await edit_resolved_externally_rejected()

            async def on_resolved_failed() -> None:
                await edit_confirmation_status(
                    confirmation_status_suffix(
                        "\n\n*Error: confirmation could not be resolved*",
                        "\n\nError: confirmation could not be resolved",
                    )
                )

            async def on_timed_out() -> None:
                logger.warning(
                    f"Confirmation {confirm_uuid} timed out after {effective_timeout}s."
                )
                if durable_confirmation and self.confirmation_service is not None:
                    await self.confirmation_service.mark_expired(now=datetime.now(UTC))
                try:
                    # Editing the text drops the keyboard on its own. A separate
                    # markup edit would be rejected as "not modified" on a
                    # message that never had one — a web hand-off notice — and
                    # that error would skip the text edit below, leaving the
                    # notice claiming an expired request is still pending.
                    await self.application.bot.edit_message_text(
                        chat_id=chat_id_int,
                        message_id=sent_message.message_id,
                        text=text_to_send
                        + confirmation_status_suffix(
                            "\n\n\\(Confirmation timed out\\)",
                            "\n\n(Confirmation timed out)",
                        ),
                        parse_mode=parse_mode,
                        reply_markup=None,
                    )
                except TelegramError as edit_err:
                    logger.warning(
                        f"Failed to edit confirmation message {sent_message.message_id} on timeout: {edit_err}"
                    )

            logger.debug(
                f"Waiting for confirmation response (UUID: {confirm_uuid}, Timeout: {effective_timeout}s)"
            )
            return await wait_for_confirmation_resolution(
                ConfirmationWaitStrategy(
                    decision=decision_future,
                    execution=execution_future,
                    durable=durable_confirmation,
                    get_durable_status=get_durable_request_status,
                    wait_for_execution_result=wait_for_execution_result,
                    on_decision=on_decision,
                    on_execution_done=on_execution_done,
                    on_decision_approved=on_decision_approved,
                    on_resolved_approved=on_resolved_approved,
                    on_resolved_rejected=on_resolved_rejected,
                    on_resolved_failed=on_resolved_failed,
                    on_timed_out=on_timed_out,
                ),
                timeout_seconds=effective_timeout,
            )
        finally:
            self.pending_confirmations.pop(confirm_uuid, None)
            if durable_confirmation:
                self._unregister_execution_future(confirm_uuid, execution_future)

    async def confirmation_callback_handler(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        """Handles button presses for tool confirmations."""
        query = update.callback_query
        if not query:
            logger.warning("Confirmation callback: Update has no callback_query.")
            return
        await query.answer()

        callback_data = query.data
        if not callback_data:
            logger.error("Confirmation callback: No data in callback_query.")
            if query.message:
                try:
                    await query.edit_message_text(text="Error: Missing callback data.")
                except TelegramError as e:
                    logger.error(f"Error editing message on missing callback data: {e}")
            return

        logger.info(f"Received confirmation callback: {callback_data}")

        try:
            _, confirm_uuid, action = callback_data.split(":")
        except ValueError:
            logger.error(f"Invalid confirmation callback data format: {callback_data}")
            if query.message:
                try:
                    await query.edit_message_text(text="Error: Invalid callback data.")
                except TelegramError as e:
                    logger.error(f"Error editing message on invalid callback data: {e}")
            return

        try:
            actor_user_id = self._resolve_callback_user_id(
                query.from_user.id if query.from_user else None
            )
        except ConfirmationAuthorizationError as exc:
            logger.warning("Ignoring Telegram confirmation callback: %s", exc)
            return

        pending_confirmation = self.pending_confirmations.get(confirm_uuid)
        if (
            pending_confirmation is not None
            and pending_confirmation.target_user_id != actor_user_id
        ):
            logger.warning(
                "Ignoring callback for confirmation %s from a user it was not "
                "addressed to",
                confirm_uuid,
            )
            return

        if not query.message or not isinstance(query.message, Message):
            logger.error(
                "Callback query message is not accessible or not a standard message."
            )
            if pending_confirmation and not pending_confirmation.decision_future.done():
                pending_confirmation.decision_future.set_exception(
                    RuntimeError("Callback message not editable")
                )
            return

        original_text_markdown = (
            query.message.text_markdown_v2_urled or query.message.text or ""
        )
        original_text_plain = query.message.text or original_text_markdown
        status_text = ""
        plain_status_text = ""

        async def resolve_action() -> tuple[str, str]:
            if pending_confirmation is None and self._is_local_request(confirm_uuid):
                logger.info("Ignoring stale confirmation callback %s", confirm_uuid)
                return (
                    "\n\n*Notice: this request is no longer active*",
                    "\n\nNotice: this request is no longer active",
                )
            if action == "yes":
                logger.debug(f"Approving confirmation result for {confirm_uuid}")
                await self._approve_confirmation(
                    confirm_uuid,
                    actor_user_id,
                    pending_confirmation,
                )
                return "\n\n*Confirmed* ✅", "\n\nConfirmed ✅"
            elif action == "no":
                logger.debug(f"Rejecting confirmation result for {confirm_uuid}")
                await self._reject_confirmation(
                    confirm_uuid,
                    actor_user_id,
                    pending_confirmation,
                )
                return "\n\n*Cancelled* ❌", "\n\nCancelled ❌"
            else:
                logger.warning(
                    f"Unknown action '{action}' in confirmation callback {confirm_uuid}"
                )
                if (
                    pending_confirmation
                    and not pending_confirmation.decision_future.done()
                ):
                    pending_confirmation.decision_future.set_result(
                        ConfirmationOutcome(kind="failed", result="Unknown action")
                    )
                return "\n\n*Error: Unknown action*", "\n\nError: Unknown action"

        try:
            status_text, plain_status_text = await resolve_action()
        except ConfirmationAuthorizationError as exc:
            logger.warning("Could not resolve Telegram confirmation: %s", exc)
            return
        except ConfirmationExpiredError as exc:
            logger.warning("Could not resolve Telegram confirmation: %s", exc)
            status_text = "\n\n*Error: confirmation expired*"
            plain_status_text = "\n\nError: confirmation expired"
            if pending_confirmation and not pending_confirmation.decision_future.done():
                pending_confirmation.decision_future.set_result(
                    ConfirmationOutcome(kind="timed_out")
                )
        except ConfirmationAlreadyResolvedError as exc:
            logger.warning("Could not resolve Telegram confirmation: %s", exc)
            status_text = "\n\n*Notice: confirmation already resolved*"
            plain_status_text = "\n\nNotice: confirmation already resolved"
        except ConfirmationNotFoundError as exc:
            logger.warning("Could not resolve Telegram confirmation: %s", exc)
            status_text = "\n\n*Error: confirmation could not be resolved*"
            plain_status_text = "\n\nError: confirmation could not be resolved"
            if pending_confirmation and not pending_confirmation.decision_future.done():
                pending_confirmation.decision_future.set_result(
                    ConfirmationOutcome(kind="failed", result=str(exc))
                )
        except ConfirmationError as exc:
            logger.error("Could not resolve Telegram confirmation: %s", exc)
            status_text = "\n\n*Error: confirmation could not be resolved*"
            plain_status_text = "\n\nError: confirmation could not be resolved"
            if pending_confirmation and not pending_confirmation.decision_future.done():
                pending_confirmation.decision_future.set_result(
                    ConfirmationOutcome(kind="failed", result=str(exc))
                )

        try:
            await query.edit_message_text(
                text=original_text_markdown + status_text,
                parse_mode=ParseMode.MARKDOWN_V2,
                reply_markup=None,
            )
        except BadRequest as edit_err:
            logger.warning(
                "Failed to edit confirmation message %s as MarkdownV2 after "
                "callback: %s. Falling back to plain text.",
                query.message.message_id,
                edit_err,
            )
            try:
                await query.edit_message_text(
                    text=original_text_plain + plain_status_text,
                    parse_mode=None,
                    reply_markup=None,
                )
            except TelegramError as fallback_edit_err:
                logger.error(
                    "Failed to edit confirmation message %s as plain text after "
                    "callback: %s",
                    query.message.message_id,
                    fallback_edit_err,
                )
        except TelegramError as edit_err:
            logger.error(
                f"Failed to edit confirmation message {query.message.message_id} after callback: {edit_err}"
            )

    async def _approve_confirmation(
        self,
        request_id: str,
        actor_user_id: str,
        pending: PendingTelegramConfirmation | None,
    ) -> None:
        decision_future = pending.decision_future if pending else None
        if self.confirmation_service is None or self._is_local_request(request_id):
            if decision_future is None or decision_future.done():
                raise ConfirmationAlreadyResolvedError(
                    f"Confirmation {request_id} is no longer pending"
                )
            decision_future.set_result(ConfirmationOutcome(kind="approved"))
            return
        if (
            self.confirmation_result_waiters is not None
            and self.confirmation_result_waiters.is_decision_only(request_id)
        ):
            await self.confirmation_service.approve_without_enqueueing_execution(
                request_id=request_id,
                approving_user_id=actor_user_id,
                approving_interface="telegram",
            )
        else:
            await self.confirmation_service.approve_and_enqueue_execution(
                request_id=request_id,
                approving_user_id=actor_user_id,
                approving_interface="telegram",
            )
        if decision_future and not decision_future.done():
            decision_future.set_result(ConfirmationOutcome(kind="approved"))

    async def _reject_confirmation(
        self,
        request_id: str,
        actor_user_id: str,
        pending: PendingTelegramConfirmation | None,
    ) -> None:
        decision_future = pending.decision_future if pending else None
        if self.confirmation_service is None or self._is_local_request(request_id):
            if decision_future is None or decision_future.done():
                raise ConfirmationAlreadyResolvedError(
                    f"Confirmation {request_id} is no longer pending"
                )
            decision_future.set_result(ConfirmationOutcome(kind="rejected"))
            return
        await self.confirmation_service.reject(
            request_id=request_id,
            rejecting_user_id=actor_user_id,
            rejecting_interface="telegram",
        )
        if decision_future and not decision_future.done():
            decision_future.set_result(ConfirmationOutcome(kind="rejected"))
        if self.confirmation_result_waiters is not None:
            self.confirmation_result_waiters.resolve_rejected(request_id)
