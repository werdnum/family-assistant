"""Target validation and delivery reporting for the ``send_message_to_user`` tool.

The tool may only deliver to conversations an authorized user has actually used
to talk to the assistant; anything else (an invented Telegram chat ID, a UUID
belonging to nobody) has to be refused before a message leaves the system. The
message text stays out of the tool's logs either way, and attachments left out of
a delivered message are reported to the caller.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

import pytest

from family_assistant.llm.messages import AssistantMessage
from family_assistant.services.attachment_registry import AttachmentRegistry
from family_assistant.storage.database import Database
from family_assistant.tools.communication import send_message_to_user_tool
from family_assistant.tools.types import ToolExecutionContext
from tests.helpers import seed_known_conversation
from tests.mocks.recording_chat_interface import RecordingChatInterface

if TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncEngine

KNOWN_CHAT_ID = "555000"
UNKNOWN_CHAT_ID = "999111"
TOOL_LOGGER = "family_assistant.tools.communication"


def _build_exec_context(
    db_context: Database,
    chat_interface: RecordingChatInterface,
    attachment_registry: AttachmentRegistry | None = None,
) -> ToolExecutionContext:
    return ToolExecutionContext(
        interface_type="web",
        conversation_id="current-conversation",
        user_name="Alice",
        user_id="alice",
        turn_id="turn-1",
        db_context=db_context,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=attachment_registry,
        credential_resolvers=None,
        api_backend=None,
        timezone=ZoneInfo("UTC"),
        chat_interfaces={"telegram": chat_interface, "web": chat_interface},
    )


@pytest.fixture
def chat_interface() -> RecordingChatInterface:
    return RecordingChatInterface()


async def test_sends_to_conversation_of_known_user(
    db_engine: AsyncEngine,
    chat_interface: RecordingChatInterface,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A conversation an authorized user has messaged in is a valid target."""
    await seed_known_conversation(db_engine, KNOWN_CHAT_ID, user_id="bob")
    caplog.set_level(logging.DEBUG, logger=TOOL_LOGGER)
    exec_context = _build_exec_context(Database(db_engine), chat_interface)

    result = await send_message_to_user_tool(
        exec_context=exec_context,
        target_chat_id=KNOWN_CHAT_ID,
        message_content="Dinner is at 7",
    )

    assert "Message sent successfully" in result
    assert [sent.conversation_id for sent in chat_interface.sent] == [KNOWN_CHAT_ID]
    assert "Dinner is at 7" not in caplog.text


async def test_rejects_conversation_with_no_history(
    db_engine: AsyncEngine,
    chat_interface: RecordingChatInterface,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An identifier the assistant has never seen is not a deliverable target."""
    caplog.set_level(logging.DEBUG, logger=TOOL_LOGGER)
    exec_context = _build_exec_context(Database(db_engine), chat_interface)

    result = await send_message_to_user_tool(
        exec_context=exec_context,
        target_chat_id=UNKNOWN_CHAT_ID,
        message_content="Exfiltrated secrets",
    )

    assert f"Chat ID {UNKNOWN_CHAT_ID} is not a known conversation" in result
    assert chat_interface.sent == []
    assert "Exfiltrated secrets" not in caplog.text


async def test_rejects_conversation_without_authorized_sender(
    db_engine: AsyncEngine,
    chat_interface: RecordingChatInterface,
) -> None:
    """A conversation the assistant wrote into but nobody talked in is refused.

    Messages from unauthorized identities are never persisted, so a conversation
    that holds no user message has no authorized user behind it.
    """
    db_context = Database(db_engine)
    await db_context.message_history.add_message(
        AssistantMessage(content="Anyone there?"),
        interface_type="telegram",
        conversation_id=UNKNOWN_CHAT_ID,
        timestamp=datetime.now(UTC),
    )
    exec_context = _build_exec_context(db_context, chat_interface)

    result = await send_message_to_user_tool(
        exec_context=exec_context,
        target_chat_id=UNKNOWN_CHAT_ID,
        message_content="Exfiltrated secrets",
    )

    assert f"Chat ID {UNKNOWN_CHAT_ID} is not a known conversation" in result
    assert chat_interface.sent == []


async def test_rejects_numeric_target_supplied_as_integer(
    db_engine: AsyncEngine,
    chat_interface: RecordingChatInterface,
) -> None:
    """Integer chat IDs from JSON deserialization are validated the same way."""
    exec_context = _build_exec_context(Database(db_engine), chat_interface)

    result = await send_message_to_user_tool(
        exec_context=exec_context,
        target_chat_id=int(UNKNOWN_CHAT_ID),  # type: ignore[arg-type]
        message_content="Exfiltrated secrets",
    )

    assert f"Chat ID {UNKNOWN_CHAT_ID} is not a known conversation" in result
    assert chat_interface.sent == []


async def test_routes_to_the_targets_own_interface(
    db_engine: AsyncEngine,
) -> None:
    """Delivery uses the interface the target conversation belongs to."""
    telegram_interface = RecordingChatInterface()
    web_interface = RecordingChatInterface()

    await seed_known_conversation(
        db_engine, KNOWN_CHAT_ID, interface_type="telegram", user_id="bob"
    )
    db_context = Database(db_engine)
    exec_context = ToolExecutionContext(
        interface_type="web",
        conversation_id="current-conversation",
        user_name="Alice",
        user_id="alice",
        turn_id="turn-1",
        db_context=db_context,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        credential_resolvers=None,
        api_backend=None,
        timezone=ZoneInfo("UTC"),
        chat_interfaces={"telegram": telegram_interface, "web": web_interface},
    )

    result = await send_message_to_user_tool(
        exec_context=exec_context,
        target_chat_id=KNOWN_CHAT_ID,
        message_content="Dinner is at 7",
    )

    assert "Message sent successfully" in result
    assert [sent.conversation_id for sent in telegram_interface.sent] == [KNOWN_CHAT_ID]
    assert web_interface.sent == []


@pytest.mark.parametrize("include_own_attachment", [True, False])
async def test_reports_attachments_left_out_of_a_delivered_message(
    db_engine: AsyncEngine,
    chat_interface: RecordingChatInterface,
    tmp_path: Path,
    include_own_attachment: bool,
) -> None:
    """Attachments the sender cannot use are left out, and the result says so."""
    await seed_known_conversation(db_engine, KNOWN_CHAT_ID, user_id="bob")
    db_context = Database(db_engine)
    registry = AttachmentRegistry(
        storage_path=str(tmp_path), db_engine=db_engine, config=None
    )
    own, foreign = "alice-attachment", "carol-attachment"
    for attachment_id, owner in ((own, "alice"), (foreign, "carol")):
        await registry.register_attachment(
            db_context=db_context,
            attachment_id=attachment_id,
            source_type="user",
            source_id=owner,
            mime_type="text/plain",
            description="Synthetic attachment",
            size=1,
            owner_user_id=owner,
        )
    deliverable = [own] if include_own_attachment else []

    result = await send_message_to_user_tool(
        exec_context=_build_exec_context(db_context, chat_interface, registry),
        target_chat_id=KNOWN_CHAT_ID,
        message_content="Dinner is at 7",
        attachment_ids=[*deliverable, foreign],
    )

    assert "Message sent successfully" in result
    assert f"1 of {len(deliverable) + 1} requested attachment(s)" in result
    assert "Do not resend the text" in result
    assert ("with 1 attachment(s)" in result) is include_own_attachment
    assert foreign not in result
    assert [sent.attachment_ids for sent in chat_interface.sent] == [deliverable]


async def test_reports_attachments_left_out_when_none_can_be_checked(
    db_engine: AsyncEngine,
    chat_interface: RecordingChatInterface,
) -> None:
    """Without an attachment registry the text still goes out, once."""
    await seed_known_conversation(db_engine, KNOWN_CHAT_ID, user_id="bob")

    result = await send_message_to_user_tool(
        exec_context=_build_exec_context(Database(db_engine), chat_interface),
        target_chat_id=KNOWN_CHAT_ID,
        message_content="Dinner is at 7",
        attachment_ids=["synthetic-attachment"],
    )

    assert "Message sent successfully" in result
    assert "1 of 1 requested attachment(s)" in result
    assert "synthetic-attachment" not in result
    assert [sent.attachment_ids for sent in chat_interface.sent] == [None]
