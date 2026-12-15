"""
Handles storage and retrieval of received emails.
"""

import logging
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import JSON
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.sql import functions

from family_assistant.storage.base import metadata


# --- Pydantic Models for Parsed Email Data ---
class AttachmentData(BaseModel):
    """Represents metadata for a single email attachment."""

    filename: str
    content_type: str
    size: int | None = None
    storage_path: str  # Path where the attachment is saved
    attachment_id: str | None = (
        None  # Registry UUID once registered with AttachmentRegistry
    )


def parse_attachment_infos(
    raw_entries: list[Any] | None,
    *,
    context: str,
) -> list[AttachmentData]:
    """Validate ``received_emails.attachment_info`` entries one-by-one.

    ``attachment_info`` is free-form JSON and legacy/corrupt emails have
    been observed with missing fields (no ``storage_path``,
    ``content_type`` as None, etc.). Validating the full list in a single
    comprehension would let a single bad entry abort the caller — the
    indexer would fail the whole task, and
    ``get_full_document_content_tool`` would refuse to return the email
    body. Parse per-entry instead, log+skip malformed ones, and return
    only the records that round-tripped cleanly.

    ``context`` is a short human-readable identifier (e.g. Message-Id or
    email_db_id) included in the warning log so operators can find the
    offending row.
    """
    return [
        parsed
        for _raw, parsed in parse_attachment_infos_with_raw(
            raw_entries, context=context
        )
        if parsed is not None
    ]


def parse_attachment_infos_with_raw(
    raw_entries: list[Any] | None,
    *,
    context: str,
) -> list[tuple[Any, AttachmentData | None]]:
    """Per-entry validate, keeping the original raw payload alongside.

    Callers that need to write the list back to the database (e.g. the
    indexer persisting new ``attachment_id`` values, or
    ``_clear_email_attachment_id`` nulling a single id) must preserve
    entries that failed validation — otherwise a malformed legacy entry
    gets silently dropped by the rewrite and we destroy data we can't
    regenerate. Returning ``(raw, parsed)`` pairs lets the caller emit
    ``parsed.model_dump()`` where it mutates the model and fall back to
    the untouched ``raw`` entry everywhere else.
    """
    if not raw_entries:
        return []
    pairs: list[tuple[Any, AttachmentData | None]] = []
    for index, entry in enumerate(raw_entries):
        try:
            pairs.append((entry, AttachmentData.model_validate(entry)))
        except (ValidationError, TypeError) as exc:
            logger.warning(
                "Skipping malformed attachment_info entry %d for %s: %s. Raw entry: %r",
                index,
                context,
                exc,
                entry,
            )
            pairs.append((entry, None))
    return pairs


class ParsedEmailData(BaseModel):
    """Represents parsed data from an incoming email webhook."""

    message_id_header: str = Field(..., alias="Message-Id")
    sender_address: str | None = Field(default=None, alias="sender")
    from_header: str | None = Field(default=None, alias="From")
    recipient_address: str | None = Field(default=None, alias="recipient")
    to_header: str | None = Field(default=None, alias="To")
    cc_header: str | None = Field(default=None, alias="Cc")
    subject: str | None = Field(default=None, alias="subject")
    body_plain: str | None = Field(default=None, alias="body-plain")
    body_html: str | None = Field(default=None, alias="body-html")
    stripped_text: str | None = Field(default=None, alias="stripped-text")
    stripped_html: str | None = Field(default=None, alias="stripped-html")
    email_date: datetime | None = None  # Parsed by webhook handler
    headers_json: list[list[str]] | None = None  # Parsed by webhook handler
    attachment_info: list[AttachmentData] | None = None  # Processed by webhook handler
    mailgun_timestamp: str | None = Field(default=None, alias="timestamp")
    mailgun_token: str | None = Field(default=None, alias="token")
    target_user_id: str | None = None
    dkim_result: str | None = None
    spf_result: str | None = None
    dmarc_result: str | None = None
    dmarc_policy: str | None = None
    dkim_domain: str | None = None

    model_config = ConfigDict(populate_by_name=True)


logger = logging.getLogger(__name__)
# Remove engine = get_engine()
# Define the received emails table
received_emails_table = sa.Table(
    "received_emails",
    metadata,
    sa.Column(
        "id", sa.BigInteger, primary_key=True, autoincrement=True
    ),  # Internal primary key
    sa.Column(
        "message_id_header", sa.Text, nullable=False, unique=True, index=True
    ),  # Message-ID header, unique identifier
    sa.Column(
        "sender_address", sa.Text, nullable=True, index=True
    ),  # Mailgun 'sender' field (envelope from)
    sa.Column("from_header", sa.Text, nullable=True),  # 'From' header content
    sa.Column(
        "recipient_address", sa.Text, nullable=True, index=True
    ),  # Mailgun 'recipient' field (envelope to)
    sa.Column("to_header", sa.Text, nullable=True),  # 'To' header content
    sa.Column("cc_header", sa.Text, nullable=True),  # 'Cc' header content
    sa.Column("subject", sa.Text, nullable=True),  # Email subject
    sa.Column("body_plain", sa.Text, nullable=True),  # Raw plain text body
    sa.Column("body_html", sa.Text, nullable=True),  # Raw HTML body
    sa.Column(
        "stripped_text", sa.Text, nullable=True
    ),  # Mailgun stripped plain text body
    sa.Column(
        "stripped_html", sa.Text, nullable=True
    ),  # Mailgun stripped HTML body (without signature)
    sa.Column(
        "received_at",
        sa.DateTime(timezone=True),
        server_default=functions.now(),  # Use explicit import
        nullable=False,
        index=True,
    ),  # Timestamp when the webhook was received
    sa.Column(
        "email_date", sa.DateTime(timezone=True), nullable=True, index=True
    ),  # Timestamp from the email's 'Date' header
    sa.Column(
        "headers_json", JSON().with_variant(JSONB, "postgresql"), nullable=True
    ),  # Use JSONB for Postgres, JSON otherwise
    sa.Column(
        "attachment_info", JSON().with_variant(JSONB, "postgresql"), nullable=True
    ),  # Use JSONB for Postgres, JSON otherwise
    # Add other potentially useful Mailgun fields if needed
    sa.Column("mailgun_timestamp", sa.Text, nullable=True),  # Mailgun 'timestamp' field
    sa.Column("mailgun_token", sa.Text, nullable=True),  # Mailgun 'token' field
    sa.Column(
        "target_user_id", sa.Text, nullable=True, index=True
    ),  # Resolved application user for action-capable intake
    # --- Local DKIM/SPF/DMARC verification results ---
    sa.Column("dkim_result", sa.Text, nullable=True),
    sa.Column("spf_result", sa.Text, nullable=True),
    sa.Column("dmarc_result", sa.Text, nullable=True, index=True),
    sa.Column("dmarc_policy", sa.Text, nullable=True),
    sa.Column("dkim_domain", sa.Text, nullable=True),
    # --- Indexing Task Tracking ---
    sa.Column(
        "indexing_task_id", sa.String, nullable=True, index=True, unique=True
    ),  # Stores the unique ID of the task responsible for indexing this email
)


# Export symbols for use elsewhere
__all__ = [
    "AttachmentData",
    "ParsedEmailData",
    "received_emails_table",
]
