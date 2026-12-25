import hashlib
import hmac
import json
import logging
import mimetypes
import os
import re
import uuid
from collections.abc import Iterator, MutableMapping
from datetime import UTC, datetime
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from typing import TYPE_CHECKING, Annotated, Any

import aiofiles
from dateutil.parser import parse as parse_datetime
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from markdownify import markdownify
from pydantic import BaseModel, ValidationError
from starlette.datastructures import FormData
from starlette.datastructures import UploadFile as StarletteUploadFile

from family_assistant.email_intake.actions import EMAIL_INTAKE_ACTION_TASK_TYPE
from family_assistant.email_intake.security import (
    EmailIntakePayloadTooLargeError,
    EmailIntakeSecurityError,
    enforce_attachment_size_limits,
    enforce_raw_request_size,
    extract_raw_mime,
    get_security_fields,
    verify_mailgun_signature,
    verify_sender_authorization,
)
from family_assistant.services.notification_targets import notify_conversation
from family_assistant.services.notifier import MESSAGE_CATEGORY, NotificationMetadata
from family_assistant.services.user_identity import (
    UserIdentityResolutionError,
    UserIdentityResolver,
)
from family_assistant.storage.database import Database
from family_assistant.storage.email import AttachmentData, ParsedEmailData
from family_assistant.storage.events import WORKER_COMPLETION_EVENT_TYPE
from family_assistant.storage.tasks import TaskPriority
from family_assistant.web.dependencies import get_db
from family_assistant.web.models import WebhookEventPayload

if TYPE_CHECKING:
    from family_assistant.config_models import AppConfig, EmailIntakeConfig
    from family_assistant.events.webhook_source import WebhookEventSource
    from family_assistant.services.notifier import Notifier

logger = logging.getLogger(__name__)
webhooks_router = APIRouter()


class MimeBodyContent(BaseModel):
    """Text bodies extracted from an RFC 822 MIME message."""

    plain: str | None = None
    html: str | None = None


def _extract_mime_body_content(raw_mime: bytes) -> MimeBodyContent:
    message = BytesParser(policy=policy.default).parsebytes(raw_mime)
    plain_parts: list[str] = []
    html_parts: list[str] = []

    candidates = message.walk() if message.is_multipart() else [message]
    for part in candidates:
        if not isinstance(part, EmailMessage):
            continue
        if part.is_multipart():
            continue
        if part.get_content_disposition() == "attachment":
            continue

        content_type = part.get_content_type()
        if content_type not in {"text/plain", "text/html"}:
            continue

        try:
            content = part.get_content()
        except LookupError, UnicodeError:
            logger.warning(
                "Skipping undecodable %s MIME part while extracting email body",
                content_type,
                exc_info=True,
            )
            continue
        if not isinstance(content, str):
            continue
        if content_type == "text/plain":
            plain_parts.append(content)
        else:
            html_parts.append(content)

    return MimeBodyContent(
        plain="\n".join(plain_parts) if plain_parts else None,
        html="\n".join(html_parts) if html_parts else None,
    )


def _html_body_to_markdown(html: str) -> str | None:
    markdown = markdownify(html, heading_style="ATX")
    markdown = re.sub(r"\n{3,}", "\n\n", markdown).strip()
    return markdown or None


def _populate_missing_body_fields_from_mime(
    form_data_dict: MutableMapping[str, object],
    raw_mime: bytes | None,
) -> None:
    if raw_mime is None:
        return

    needs_plain = not form_data_dict.get("body-plain")
    needs_html = not form_data_dict.get("body-html")
    needs_stripped_text = not form_data_dict.get("stripped-text")
    needs_stripped_html = not form_data_dict.get("stripped-html")
    if not any([needs_plain, needs_html, needs_stripped_text, needs_stripped_html]):
        return

    mime_body = _extract_mime_body_content(raw_mime)
    plain_body = mime_body.plain
    if plain_body is None and needs_plain and mime_body.html is not None:
        plain_body = _html_body_to_markdown(mime_body.html)

    if needs_plain and plain_body is not None:
        form_data_dict["body-plain"] = plain_body
    if needs_html and mime_body.html is not None:
        form_data_dict["body-html"] = mime_body.html
    if needs_stripped_text:
        stripped_text_body = mime_body.plain
        existing_body_plain = form_data_dict.get("body-plain")
        if (
            stripped_text_body is None
            and isinstance(existing_body_plain, str)
            and existing_body_plain
        ):
            stripped_text_body = existing_body_plain
        if stripped_text_body is None and mime_body.html is not None:
            stripped_text_body = _html_body_to_markdown(mime_body.html)
        if stripped_text_body is not None:
            form_data_dict["stripped-text"] = stripped_text_body
    if needs_stripped_html and mime_body.html is not None:
        form_data_dict["stripped-html"] = mime_body.html


class InboundAttachment(BaseModel):
    """An attachment received with an inbound email, before it is saved."""

    filename: str
    content_type: str
    content: bytes


def _safe_attachment_filename(filename: str | None, content_type: str) -> str:
    safe_filename = os.path.basename(filename or "").strip()
    if safe_filename:
        return safe_filename
    extension = mimetypes.guess_extension(content_type) or ".bin"
    return f"attachment{extension}"


def _iter_mime_leaf_parts(part: EmailMessage) -> Iterator[EmailMessage]:
    # An attached ``message/rfc822`` is one attachment, so the walk does not
    # descend into it the way ``EmailMessage.walk`` would.
    if part.get_content_maintype() != "multipart":
        yield part
        return
    for subpart in part.iter_parts():
        if isinstance(subpart, EmailMessage):
            yield from _iter_mime_leaf_parts(subpart)


def _mime_part_bytes(part: EmailMessage) -> bytes | None:
    if part.get_content_maintype() == "message":
        payload = part.get_payload()
        if isinstance(payload, list) and payload:
            inner = payload[0]
            if isinstance(inner, EmailMessage):
                return inner.as_bytes()
        return None
    content = part.get_payload(decode=True)
    return content if isinstance(content, bytes) else None


def _extract_mime_attachments(raw_mime: bytes) -> list[InboundAttachment]:
    """Return the attachments of a raw RFC 822 message.

    A part is an attachment when its disposition says so or when it carries a
    filename (an inline image, say); text bodies without one are left to
    ``_extract_mime_body_content``.
    """
    message = BytesParser(policy=policy.default).parsebytes(raw_mime)
    attachments: list[InboundAttachment] = []
    for part in _iter_mime_leaf_parts(message):
        filename = part.get_filename()
        if part.get_content_disposition() != "attachment" and filename is None:
            continue
        content_type = part.get_content_type()
        content = _mime_part_bytes(part)
        if content is None:
            logger.warning(
                "Skipping undecodable %s MIME attachment part '%s'",
                content_type,
                filename,
            )
            continue
        attachments.append(
            InboundAttachment(
                filename=_safe_attachment_filename(filename, content_type),
                content_type=content_type,
                content=content,
            )
        )
    return attachments


async def _read_form_attachments(
    form_data: FormData, attachment_count: int
) -> list[InboundAttachment]:
    """Read Mailgun's ``attachment-N`` upload fields."""
    attachments: list[InboundAttachment] = []
    for i in range(1, attachment_count + 1):
        attachment_field_name = f"attachment-{i}"
        form_item = form_data.get(attachment_field_name)
        if isinstance(form_item, StarletteUploadFile) and form_item.filename:
            try:
                await form_item.seek(0)
                content = await form_item.read()
            finally:
                await form_item.close()
            content_type = form_item.content_type or "application/octet-stream"
            attachments.append(
                InboundAttachment(
                    filename=_safe_attachment_filename(
                        form_item.filename, content_type
                    ),
                    content_type=content_type,
                    content=content,
                )
            )
        elif form_item:
            detailed_reason = f"Type: {type(form_item)}"
            if isinstance(form_item, StarletteUploadFile):
                detailed_reason += f", Filename: '{form_item.filename}'"
            else:
                detailed_reason += f", Value: {str(form_item)[:100]}"
            logger.warning(
                "Skipping attachment field %s: not a valid UploadFile with "
                "filename. Details: %s",
                attachment_field_name,
                detailed_reason,
            )
    return attachments


async def _save_inbound_attachments(
    attachments: list[InboundAttachment],
    *,
    attachment_storage_path: str,
    email_intake_config: EmailIntakeConfig,
) -> list[AttachmentData]:
    """Write an email's attachments under one batch directory.

    The returned ``storage_path`` is relative to ``attachment_storage_path``
    so environment moves (mounts, restores) stay portable:
    ``AttachmentRegistry.get_attachment_path`` rejoins it against
    ``email_attachment_base_path`` at read time.
    """
    total_attachment_size = 0
    for attachment in attachments:
        total_attachment_size += len(attachment.content)
        enforce_attachment_size_limits(
            attachment_name=attachment.filename,
            attachment_size=len(attachment.content),
            total_attachment_size=total_attachment_size,
            config=email_intake_config,
        )

    email_attachment_batch_id = str(uuid.uuid4())
    base_attachment_dir = os.path.join(
        attachment_storage_path, email_attachment_batch_id
    )
    os.makedirs(base_attachment_dir, exist_ok=True)
    processed: list[AttachmentData] = []
    for index, attachment in enumerate(attachments, start=1):
        # The index prefix keeps two parts that share a filename from
        # overwriting each other on disk and from collapsing to the same
        # email-attachment dedup key (message_id, storage_path).
        persisted_filename = f"{index}-{attachment.filename}"
        disk_path = os.path.join(base_attachment_dir, persisted_filename)
        persisted_storage_path = os.path.join(
            email_attachment_batch_id, persisted_filename
        )
        async with aiofiles.open(disk_path, "wb") as f_out:
            await f_out.write(attachment.content)
        processed.append(
            AttachmentData(
                filename=attachment.filename,
                content_type=attachment.content_type,
                size=len(attachment.content),
                storage_path=persisted_storage_path,
            )
        )
        logger.info(
            "Saved attachment '%s' to %s (stored path: %s)",
            attachment.filename,
            disk_path,
            persisted_storage_path,
        )
    return processed


async def _save_raw_mail_webhook(
    *,
    raw_body_content: bytes,
    mailbox_raw_dir: str,
    content_type_header: str,
) -> None:
    """Save an accepted raw Mailgun webhook request for debugging/replay."""

    async def save_raw_request() -> None:
        os.makedirs(mailbox_raw_dir, exist_ok=True)
        now_dt = datetime.now(UTC)
        timestamp_str = now_dt.strftime("%Y%m%d_%H%M%S_%f")
        safe_content_type = (
            re.sub(r'[<>:"/\\|?*]', "_", content_type_header).split(";")[0].strip()
        )
        raw_filename = f"{timestamp_str}_{safe_content_type}.raw"
        raw_filepath = os.path.join(mailbox_raw_dir, raw_filename)

        async with aiofiles.open(raw_filepath, "wb") as f:
            await f.write(raw_body_content)
        logger.info(
            f"Saved raw webhook request body ({len(raw_body_content)} bytes) to: {raw_filepath}"
        )

    try:
        await save_raw_request()
    except Exception as e:
        logger.exception(f"Failed to save raw webhook request body: {e}")


@webhooks_router.post("/webhook/mail")
@webhooks_router.post("/webhook/mail/mime")
async def handle_mail_webhook(
    request: Request,
    db_context: Annotated[Database, Depends(get_db)],
) -> Response:
    """
    Receives incoming email via webhook (expects multipart/form-data from Mailgun),
    parses it, saves attachments, and passes structured data to the storage layer.

    Mailgun only includes the raw RFC 822 message in the ``body-mime`` form field when
    the route's Destination URL path ends in ``mime`` or ``raw-mime``. The alias route
    ``/webhook/mail/mime`` exists so operators can point Mailgun at a URL that satisfies
    that suffix requirement without renaming the legacy ``/webhook/mail`` path.
    """
    logger.info("Received POST request on /webhook/mail")

    # ``Assistant.setup_dependencies()`` attaches ``config`` to
    # ``app.state`` before the HTTP server starts accepting traffic. A
    # request arriving without it is a boot-order / misconfiguration bug:
    # reject it outright rather than silently accepting it under
    # defaults, which would bypass Mailgun signature verification
    # (no signing key configured) and persist attachments under a
    # directory the runtime registry doesn't know about.
    config: AppConfig | None = getattr(request.app.state, "config", None)
    if config is None:
        logger.error(
            "/webhook/mail received a request before app.state.config "
            "was attached; rejecting with 503."
        )
        raise HTTPException(
            status_code=503,
            detail="Email webhook not ready: application config unavailable",
        )
    email_intake_config = config.email_intake
    # ``mailbox_raw_dir`` is optional — it only drives raw-request
    # archiving for debugging/replay. When unset we skip the archive
    # step but still accept the email; the core intake path doesn't
    # depend on it.
    mailbox_raw_dir_to_use: str | None = config.mailbox_raw_dir
    # ``attachment_storage_path`` is only needed when the email has
    # attachments — the check is deferred into the attachment loop
    # below so attachment-free mail still gets accepted even in the
    # unusual case where this field is unset.
    attachment_storage_path: str | None = config.attachment_storage_path

    content_length = request.headers.get("content-length")
    if content_length:
        try:
            content_length_bytes = int(content_length)
        except ValueError:
            logger.warning("Ignoring invalid Content-Length header: %s", content_length)
        else:
            if content_length_bytes > email_intake_config.max_raw_request_bytes:
                msg = (
                    "Inbound email webhook payload exceeds configured limit "
                    f"({content_length_bytes} > "
                    f"{email_intake_config.max_raw_request_bytes} bytes)"
                )
                logger.warning("Rejecting oversized inbound email webhook: %s", msg)
                raise HTTPException(status_code=413, detail=msg)

    raw_body_content = await request.body()

    try:
        enforce_raw_request_size(raw_body_content, email_intake_config)
    except EmailIntakePayloadTooLargeError as exc:
        logger.warning("Rejecting oversized inbound email webhook: %s", exc)
        raise HTTPException(status_code=413, detail=str(exc)) from exc

    async def process_mail() -> Response:
        # Mailgun's MIME forwarding posts the whole message as one urlencoded
        # field (body-mime), and Starlette caps each form field at 1 MiB by
        # default. The body was already bounded by max_raw_request_bytes above.
        form_data = await request.form(
            max_part_size=email_intake_config.max_raw_request_bytes
        )

        timestamp, token, signature = get_security_fields(form_data)
        verify_mailgun_signature(
            timestamp=timestamp,
            token=token,
            signature=signature,
            config=email_intake_config,
        )
        raw_mime = await extract_raw_mime(form_data)
        if raw_mime is None and not email_intake_config.require_authenticated_sender:
            logger.warning(
                "Inbound email webhook did not include body-mime; DKIM/DMARC "
                "verification skipped. Configure the Mailgun route to use MIME "
                "forwarding before enabling require_authenticated_sender."
            )
        dns_resolver = getattr(request.app.state, "email_intake_dns_resolver", None)
        authentication = verify_sender_authorization(
            form_data,
            email_intake_config,
            raw_mime=raw_mime,
            dns_resolver=dns_resolver,
        )
        if authentication is not None:
            logger.info(
                "Inbound email authentication: dkim=%s spf=%s dmarc=%s "
                "from_domain=%s dkim_domain=%s",
                authentication.dkim,
                authentication.spf,
                authentication.dmarc,
                authentication.from_domain,
                authentication.dkim_domain,
            )
        user_identity_resolver = getattr(
            request.app.state, "user_identity_resolver", None
        )
        if user_identity_resolver is None:
            user_identity_resolver = UserIdentityResolver(config)
            request.app.state.user_identity_resolver = user_identity_resolver
        try:
            target_user_id = user_identity_resolver.resolve_email_intake_user(form_data)
        except UserIdentityResolutionError as exc:
            raise EmailIntakeSecurityError(str(exc)) from exc
        if mailbox_raw_dir_to_use is not None:
            await _save_raw_mail_webhook(
                raw_body_content=raw_body_content,
                mailbox_raw_dir=mailbox_raw_dir_to_use,
                content_type_header=request.headers.get(
                    "content-type", "unknown_content_type"
                ),
            )

        # --- Parse Email Date ---
        email_date_parsed: datetime | None = None
        email_date_str = form_data.get("Date")
        if isinstance(email_date_str, str):
            try:
                email_date_parsed = parse_datetime(email_date_str)
                if email_date_parsed.tzinfo is None:
                    email_date_parsed = email_date_parsed.replace(tzinfo=UTC)
            except Exception as e:
                logger.warning(
                    f"Could not parse email Date header '{email_date_str}': {e}"
                )

        # --- Parse Headers ---
        headers_list: list[list[str]] | None = None
        headers_raw = form_data.get("message-headers")
        if isinstance(headers_raw, str):
            try:
                headers_list = json.loads(headers_raw)
            except json.JSONDecodeError as e:
                logger.warning(f"Could not decode message-headers JSON: {e}")

        # --- Process Attachments ---
        # The webhook saves attachments to disk and records their metadata on
        # the email row. Registration with ``AttachmentRegistry`` happens later
        # in ``EmailIndexer.handle_index_email`` — a single-writer write path
        # that avoids race conditions.
        #
        # Mailgun's parsed forwarding sends attachments as ``attachment-N``
        # upload fields; MIME forwarding sends only ``body-mime`` and no
        # ``attachment-count``, so the attachments are parsed out of the raw
        # message instead.
        inbound_attachments: list[InboundAttachment] = []
        attachment_count_str = form_data.get("attachment-count")
        if isinstance(attachment_count_str, str) and attachment_count_str.isdigit():
            inbound_attachments = await _read_form_attachments(
                form_data, int(attachment_count_str)
            )
        elif raw_mime is not None:
            inbound_attachments = _extract_mime_attachments(raw_mime)

        processed_attachments: list[AttachmentData] = []
        if inbound_attachments:
            if not attachment_storage_path:
                # Only required when the email has attachments; attachment-
                # free mail goes through without needing a mailbox dir.
                logger.error(
                    "/webhook/mail: email has %d attachment(s) but "
                    "config.attachment_storage_path is not set; refusing "
                    "to accept inbound email with attachments without a "
                    "configured attachment directory.",
                    len(inbound_attachments),
                )
                raise HTTPException(
                    status_code=503,
                    detail=(
                        "Email webhook not ready: attachment_storage_path "
                        "unconfigured but email has attachments"
                    ),
                )
            processed_attachments = await _save_inbound_attachments(
                inbound_attachments,
                attachment_storage_path=attachment_storage_path,
                email_intake_config=email_intake_config,
            )

        # --- Create Pydantic Model ---
        # Convert form_data (FormData) to a plain dict for Pydantic parsing
        # FormData can have multiple values for a key, Pydantic expects single values or lists
        # For Mailgun, most fields are single value. message-headers is special (already handled).
        # We need to be careful if any other fields could be multi-valued.
        # For simplicity, assuming other relevant fields are single string values.
        # ast-grep-ignore: no-dict-any - Mailgun form data has dynamic fields that vary by email
        form_data_dict: dict[str, Any] = {
            key: form_data.get(key)
            for key in form_data  # type: ignore
        }
        _populate_missing_body_fields_from_mime(form_data_dict, raw_mime)

        parsed_email_payload = ParsedEmailData(
            **form_data_dict,  # Pass all form fields, Pydantic will pick what it needs by alias
            email_date=email_date_parsed,  # Override with parsed version
            headers_json=headers_list,  # Override with parsed version
            attachment_info=(
                processed_attachments if processed_attachments else None
            ),  # Override
            target_user_id=target_user_id,
            dkim_result=authentication.dkim if authentication else None,
            spf_result=authentication.spf if authentication else None,
            dmarc_result=authentication.dmarc if authentication else None,
            dmarc_policy=authentication.dmarc_policy if authentication else None,
            dkim_domain=authentication.dkim_domain if authentication else None,
        )

        async def _store_and_enqueue() -> int | None:
            # Store the email and enqueue an action task atomically: if only the
            # store commits and the enqueue fails, the delivery retry hits the
            # duplicate Message-ID, gets None back, and the action is skipped forever.
            email_db_id = await txn.email.store_incoming(parsed_email_payload)
            if (
                email_db_id is not None
                and email_intake_config.enable_actions
                and target_user_id is not None
            ):
                await txn.tasks.enqueue(
                    task_id=f"email_intake_action_{email_db_id}",
                    task_type=EMAIL_INTAKE_ACTION_TASK_TYPE,
                    payload={
                        "email_db_id": email_db_id,
                        "interface_type": "email",
                        "conversation_id": f"email:{email_db_id}",
                        "user_name": target_user_id,
                    },
                    original_task_id=f"email_intake_action_{email_db_id}",
                    max_retries_override=0,
                    priority=TaskPriority.INTERACTIVE,
                )
            return email_db_id

        async with db_context.transaction() as txn:
            await _store_and_enqueue()

        return Response(status_code=200, content="Email received and processed.")

    try:
        return await process_mail()
    except EmailIntakePayloadTooLargeError as exc:
        logger.warning("Rejecting oversized inbound email webhook: %s", exc)
        raise HTTPException(status_code=413, detail=str(exc)) from exc
    except EmailIntakeSecurityError as exc:
        logger.warning("Rejecting unauthorized inbound email webhook: %s", exc)
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except ValidationError as ve:
        logger.exception(
            f"Pydantic validation error processing mail webhook: {ve.errors()}"
        )
        # Log ve.json() for more details if needed
        raise HTTPException(
            status_code=422, detail=f"Invalid email data: {ve.errors()}"
        ) from ve
    except Exception as e:
        logger.exception(f"Error processing mail webhook: {e}")
        raise HTTPException(
            status_code=500, detail="Failed to process incoming email"
        ) from e


class WebhookEventResponse(BaseModel):
    """Response for webhook event endpoint."""

    status: str
    event_id: str


@webhooks_router.post("/webhook/event")
async def handle_generic_webhook(
    request: Request,
    body: WebhookEventPayload,
    db_context: Annotated[Database, Depends(get_db)],
    event_type: str | None = None,
    source: str | None = None,
) -> WebhookEventResponse:
    """
    Receives generic webhook events and routes them to the event processor.

    Events are matched against configured event listeners based on event_type,
    source, severity, and custom match conditions.

    Query parameters (optional, override body values):
        - event_type: Type/category of the event (useful for alertmanager webhooks)
        - source: Identifier for the event source

    Headers (optional):
        - X-Webhook-Signature: HMAC-SHA256 signature for verification
        - X-Webhook-Source: Alternative source identifier (overrides body and query source)
        - X-Worker-Callback-Token: Per-task proof for worker_started events

    Returns:
        JSON response with status and event_id
    """
    # Query params override body values
    effective_event_type = event_type or body.event_type
    if not effective_event_type:
        raise HTTPException(
            status_code=422,
            detail="event_type is required (provide in body or query parameter)",
        )

    # Determine source (header > query param > body)
    effective_source = request.headers.get("X-Webhook-Source") or source or body.source

    logger.info(
        f"Received webhook event: type={effective_event_type}, source={effective_source}"
    )

    # Get config for signature verification
    config: AppConfig | None = getattr(request.app.state, "config", None)

    # Verify signature if source has a configured secret
    if config and config.event_system.sources.webhook.secrets:
        source_secret = config.event_system.sources.webhook.secrets.get(
            effective_source or ""
        )
        if source_secret:
            signature = request.headers.get("X-Webhook-Signature")
            if not signature:
                raise HTTPException(
                    status_code=401,
                    detail=f"Signature required for source: {effective_source}",
                )

            # Compute expected signature
            raw_body = await request.body()
            expected = hmac.new(
                source_secret.get_secret_value().encode(),
                raw_body,
                hashlib.sha256,
            ).hexdigest()
            expected_signature = f"sha256={expected}"

            if not hmac.compare_digest(expected_signature, signature):
                raise HTTPException(status_code=403, detail="Invalid signature")

    # Generate event ID
    event_id = str(uuid.uuid4())

    # Build event data for the processor
    # Extra fields first so system-generated values take precedence
    persisted_data = body.data
    if (
        effective_event_type in {"worker_started", WORKER_COMPLETION_EVENT_TYPE}
        and persisted_data
    ):
        persisted_data = {
            key: value
            for key, value in persisted_data.items()
            if key != "callback_token"
        }

    # ast-grep-ignore: no-dict-any - Event data intentionally combines webhook payload with generated fields
    event_data: dict[str, Any] = {
        **(body.model_extra or {}),  # Extra fields from payload (lowest priority)
        "event_id": event_id,
        "event_type": effective_event_type,
        "source": effective_source,
        "title": body.title,
        "message": body.message,
        "severity": body.severity,
        "data": persisted_data,
    }

    # Handle worker lifecycle events - update task status in database
    if effective_event_type == "worker_started":
        await _handle_worker_started(
            db_context,
            body.data,
            request.headers.get("X-Worker-Callback-Token"),
        )
    elif effective_event_type == WORKER_COMPLETION_EVENT_TYPE:
        accepted = await _handle_worker_completion(
            db_context,
            body.data,
            notification_dispatcher=getattr(
                request.app.state, "notification_dispatcher", None
            ),
        )
        if not accepted:
            return WebhookEventResponse(status="ignored", event_id=event_id)

    # Get webhook source and emit event
    webhook_source: WebhookEventSource | None = getattr(
        request.app.state, "webhook_source", None
    )
    if not webhook_source:
        logger.warning("WebhookEventSource not configured, event will not be processed")
    else:
        await webhook_source.emit_event(event_data)

    return WebhookEventResponse(status="accepted", event_id=event_id)


async def _handle_worker_started(
    db_context: Database,
    # ast-grep-ignore: no-dict-any - Webhook data is dynamic from external worker
    data: dict[str, Any] | None,
    callback_token: str | None,
) -> None:
    """Handle worker start webhook by marking the task running."""
    if not data:
        logger.warning("Worker started event missing data payload")
        return

    task_id = data.get("task_id")
    if not task_id:
        logger.warning("Worker started event missing task_id")
        return

    task = await db_context.worker_tasks.get_task(task_id)
    if not task:
        logger.warning("Worker task %s not found for start update", task_id)
        return

    stored_token = task.get("callback_token")
    if stored_token:
        if not callback_token:
            logger.warning(
                "Worker start for task %s missing required callback_token", task_id
            )
            return
        if not hmac.compare_digest(stored_token, callback_token):
            logger.warning(
                "Worker start for task %s has invalid callback_token", task_id
            )
            return

    updated = await db_context.worker_tasks.mark_task_running(
        task_id=task_id,
        started_at=datetime.now(UTC),
    )
    if updated:
        logger.info("Updated worker task %s status to running", task_id)
    else:
        logger.info("Worker task %s was not awaiting a start update", task_id)


async def _handle_worker_completion(
    db_context: Database,
    # ast-grep-ignore: no-dict-any - Webhook data is dynamic from external worker
    data: dict[str, Any] | None,
    notification_dispatcher: "Notifier | None" = None,
) -> bool:
    """Record a worker's completion and notify the conversation owner.

    A failed write propagates, so the sender sees an error and nothing is published.

    Args:
        db_context: Database context for data access
        data: The webhook data containing task_id, outcome, output, exit_code, callback_token
        notification_dispatcher: Optional dispatcher used to push-notify the conversation owner.

    Returns:
        True if this callback completed the task, False if it was rejected or a
        duplicate, in which case the event must not be published.
    """
    if not data:
        logger.warning("Worker completion event missing data payload")
        return False

    task_id = data.get("task_id")
    if not task_id:
        logger.warning("Worker completion event missing task_id")
        return False

    # Verify callback token if the task has one stored
    task = await db_context.worker_tasks.get_task(task_id)
    if not task:
        logger.warning(f"Worker task {task_id} not found for completion update")
        return False

    stored_token = task.get("callback_token")
    provided_token = data.get("callback_token")

    if stored_token:
        # Task has a stored token, must verify it
        if not provided_token:
            logger.warning(
                f"Worker completion for task {task_id} missing required callback_token"
            )
            return False
        if not hmac.compare_digest(stored_token, provided_token):
            logger.warning(
                f"Worker completion for task {task_id} has invalid callback_token"
            )
            return False
        logger.debug(f"Callback token verified for task {task_id}")

    outcome = data.get("outcome", "unknown")
    output = data.get("output")
    exit_code = data.get("exit_code")
    output_files = data.get("files") or []

    # Map outcome to status
    status_map = {
        "success": "success",
        "failure": "failed",
        "error": "failed",
        "timeout": "timeout",
        "cancelled": "cancelled",
    }
    status = status_map.get(outcome, "failed")

    completed = await db_context.worker_tasks.record_completion(
        task_id=task_id,
        status=status,
        completed_at=datetime.now(UTC),
        exit_code=exit_code,
        output_files=output_files,
        summary=output,
        error_message=output if status == "failed" else None,
    )
    if not completed:
        logger.warning(
            f"Ignoring completion for worker task {task_id}: "
            "already completed or cancelled"
        )
        return False

    logger.info(f"Updated worker task {task_id} status to {status}")
    if notification_dispatcher is not None:
        conversation_id = task.get("conversation_id")
        try:
            await notify_conversation(
                notification_dispatcher,
                db_context,
                interface_type=task.get("interface_type"),
                conversation_id=conversation_id,
                title="Worker task complete",
                body=f"A spawned worker task finished ({status}).",
                metadata=NotificationMetadata(
                    category=MESSAGE_CATEGORY,
                    conversation_id=conversation_id,
                ),
            )
        except Exception:
            logger.warning(
                "Failed to send worker completion notification", exc_info=True
            )
    return True
