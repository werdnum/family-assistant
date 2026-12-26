"""Functional tests for attachment tools."""

from __future__ import annotations

import io
import json
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast
from zoneinfo import ZoneInfo

import pytest
from PIL import Image

from family_assistant.scripting.apis.attachments import ScriptAttachment
from family_assistant.security.taint import TurnTaintState
from family_assistant.services.attachment_registry import (
    AttachmentMetadata,
    AttachmentRegistry,
)
from family_assistant.storage.database import Database
from family_assistant.tools.attachments import attach_to_response_tool
from family_assistant.tools.catalog import LOCAL_TOOL_REGISTRATIONS
from family_assistant.tools.communication import send_message_to_user_tool
from family_assistant.tools.image_tools import highlight_image_tool
from family_assistant.tools.infrastructure import LocalToolsProvider
from family_assistant.tools.types import ToolExecutionContext
from tests.helpers import seed_known_conversation
from tests.mocks.recording_chat_interface import (
    RecordingChatInterface,
    SentChatMessage,
)

if TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncEngine


@dataclass
class MockAttachmentMetadata:
    """Mock attachment metadata for testing."""

    id: str
    conversation_id: str
    original_filename: str
    mime_type: str
    file_size_bytes: int
    description: str
    storage_path: str


@pytest.fixture
def mock_attachment_metadata() -> MockAttachmentMetadata:
    """Create mock attachment metadata."""
    return MockAttachmentMetadata(
        id=str(uuid.uuid4()),
        conversation_id="test_conversation",
        original_filename="test.pdf",
        mime_type="application/pdf",
        file_size_bytes=1024,
        description="Test PDF attachment",
        storage_path="/tmp/test.pdf",
    )


def _exec_context(
    db_context: Database,
    *,
    attachment_registry: AttachmentRegistry | None,
    interface_type: str = "telegram",
    user_id: str | None = None,
    chat_interface: RecordingChatInterface | None = None,
) -> ToolExecutionContext:
    return ToolExecutionContext(
        conversation_id="test_conversation",
        interface_type=interface_type,
        turn_id="turn_123",
        user_name="test_user",
        user_id=user_id,
        db_context=db_context,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        chat_interface=chat_interface,
        attachment_registry=attachment_registry,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )


class TestAttachToResponseTool:
    """Test the attach_to_response tool functionality."""

    async def test_attach_to_response_success(
        self,
        db_engine: AsyncEngine,
        mock_attachment_metadata: MockAttachmentMetadata,
    ) -> None:
        """A registered attachment ID is resolved and queued for the response."""
        db_context = Database(db_engine)
        attachment_registry = AttachmentRegistry(
            storage_path="/tmp/test_attachments", db_engine=db_engine, config=None
        )
        await attachment_registry.register_attachment(
            db_context=db_context,
            attachment_id=mock_attachment_metadata.id,
            source_type="user",
            source_id="test_user",
            mime_type=mock_attachment_metadata.mime_type,
            description=mock_attachment_metadata.description,
            size=mock_attachment_metadata.file_size_bytes,
            storage_path=mock_attachment_metadata.storage_path,
            conversation_id=mock_attachment_metadata.conversation_id,
        )

        exec_context = _exec_context(
            db_context, attachment_registry=attachment_registry
        )

        result = await LocalToolsProvider(
            registrations=LOCAL_TOOL_REGISTRATIONS
        ).execute_tool(
            "attach_to_response",
            {"attachment_ids": [mock_attachment_metadata.id]},
            context=exec_context,
        )

        assert isinstance(result, str)
        result_data = json.loads(result)
        assert result_data["status"] == "attachments_queued"
        assert result_data["attachment_ids"] == [mock_attachment_metadata.id]
        assert result_data["count"] == 1
        assert "Successfully attached 1 attachment" in result_data["message"]
        assert "No further action needed" in result_data["message"]

    async def test_attach_to_response_rejects_unknown_attachment_id(
        self,
        db_engine: AsyncEngine,
    ) -> None:
        """An ID the registry does not know is rejected rather than queued."""
        db_context = Database(db_engine)
        attachment_registry = AttachmentRegistry(
            storage_path="/tmp/test_attachments", db_engine=db_engine, config=None
        )

        exec_context = _exec_context(
            db_context, attachment_registry=attachment_registry
        )
        unknown_id = str(uuid.uuid4())

        result = await LocalToolsProvider(
            registrations=LOCAL_TOOL_REGISTRATIONS
        ).execute_tool(
            "attach_to_response",
            {"attachment_ids": [unknown_id]},
            context=exec_context,
        )

        assert isinstance(result, str)
        assert result.startswith("Error:")
        assert f"Attachment '{unknown_id}' not found or access denied" in result

    async def test_attach_to_response_no_attachment_registry(
        self,
        db_engine: AsyncEngine,
    ) -> None:
        """Without a registry the tool reports an error instead of queueing IDs."""
        db_context = Database(db_engine)
        exec_context = _exec_context(db_context, attachment_registry=None)

        result = await attach_to_response_tool(
            exec_context=exec_context,
            attachment_ids=[str(uuid.uuid4())],
        )

        result_data = json.loads(result)
        assert result_data["status"] == "error"
        assert "AttachmentRegistry not available" in result_data["message"]


class TestSendMessageToUserWithAttachments:
    """Test send_message_to_user tool with attachment support."""

    async def test_send_message_with_valid_attachments(
        self,
        db_engine: AsyncEngine,
        mock_attachment_metadata: MockAttachmentMetadata,
    ) -> None:
        """Test send_message_to_user with valid attachments."""
        chat_interface = RecordingChatInterface()

        db_context = Database(db_engine)
        attachment_registry = AttachmentRegistry(
            storage_path="/tmp/test_attachments", db_engine=db_engine, config=None
        )
        await attachment_registry.register_attachment(
            db_context=db_context,
            attachment_id=mock_attachment_metadata.id,
            source_type="user",
            source_id="test_user",
            mime_type=mock_attachment_metadata.mime_type,
            description=mock_attachment_metadata.description,
            size=mock_attachment_metadata.file_size_bytes,
            storage_path=mock_attachment_metadata.storage_path,
            conversation_id=mock_attachment_metadata.conversation_id,
        )
        await seed_known_conversation(db_engine, "456789")

        exec_context = _exec_context(
            db_context,
            attachment_registry=attachment_registry,
            user_id="test_user",
            chat_interface=chat_interface,
        )

        result = await send_message_to_user_tool(
            exec_context=exec_context,
            target_chat_id="456789",
            message_content="Here's your document",
            attachment_ids=[mock_attachment_metadata.id],
        )

        # Verify message was sent with attachments, delivered on behalf of
        # the acting user so owner-scoped attachments survive delivery.
        assert chat_interface.sent == [
            SentChatMessage(
                conversation_id="456789",
                text="Here's your document",
                attachment_ids=[mock_attachment_metadata.id],
                on_behalf_of_user_id="test_user",
                taint_metadata=TurnTaintState.empty().to_metadata(),
            )
        ]

        assert "Message sent successfully" in result
        assert "with 1 attachment(s)" in result

    async def test_send_message_without_attachments(
        self,
        db_engine: AsyncEngine,
    ) -> None:
        """Test send_message_to_user without attachments."""

        chat_interface = RecordingChatInterface()

        db_context = Database(db_engine)
        await seed_known_conversation(db_engine, "456789")
        exec_context = _exec_context(
            db_context, attachment_registry=None, chat_interface=chat_interface
        )

        result = await send_message_to_user_tool(
            exec_context=exec_context,
            target_chat_id="456789",
            message_content="Just a message",
        )

        assert chat_interface.sent == [
            SentChatMessage(
                conversation_id="456789",
                text="Just a message",
                attachment_ids=None,
                on_behalf_of_user_id=None,
                taint_metadata=TurnTaintState.empty().to_metadata(),
            )
        ]

        assert "Message sent successfully" in result
        assert "attachment" not in result


def create_test_image(
    width: int = 800, height: int = 600, color: str = "white"
) -> bytes:
    """Create a simple test image with specified dimensions and color.

    Args:
        width: Image width in pixels
        height: Image height in pixels
        color: Background color (PIL color name or hex)

    Returns:
        PNG image bytes
    """
    img = Image.new("RGB", (width, height), color)
    buffer = io.BytesIO()
    img.save(buffer, format="PNG")
    return buffer.getvalue()


async def _registered_attachment(
    db_engine: AsyncEngine,
    tmp_path: Path,
    content: bytes,
    *,
    mime_type: str,
    suffix: str,
) -> tuple[ToolExecutionContext, ScriptAttachment]:
    """Store and register ``content``, returning it with a web tool context."""
    db_context = Database(db_engine)
    attachment_registry = AttachmentRegistry(
        storage_path=str(tmp_path), db_engine=db_engine, config=None
    )
    attachment_id = str(uuid.uuid4())
    # AttachmentRegistry uses hash-prefixed directories
    storage_path = tmp_path / attachment_id[:2] / f"{attachment_id}{suffix}"
    storage_path.parent.mkdir()
    storage_path.write_bytes(content)

    await attachment_registry.register_attachment(
        db_context=db_context,
        attachment_id=attachment_id,
        source_type="user",
        source_id="test_user",
        mime_type=mime_type,
        description="Test attachment",
        size=len(content),
        storage_path=str(storage_path),
        conversation_id="test_conversation",
    )
    metadata = await attachment_registry.get_attachment(
        db_context, attachment_id, acting_user_id=None
    )
    assert metadata is not None

    return (
        _exec_context(
            db_context, attachment_registry=attachment_registry, interface_type="web"
        ),
        ScriptAttachment(
            metadata=metadata,
            registry=attachment_registry,
            db_context_getter=lambda: db_context,
        ),
    )


class TestHighlightImageTool:
    """Test the highlight_image tool functionality."""

    async def test_highlight_image_success(
        self,
        db_engine: AsyncEngine,
        tmp_path: Path,
    ) -> None:
        """Test successful image highlighting with bounding boxes."""
        test_image_bytes = create_test_image(800, 600, "white")

        exec_context, script_attachment = await _registered_attachment(
            db_engine, tmp_path, test_image_bytes, mime_type="image/png", suffix=".png"
        )

        # Define regions with bounding box format (normalized [0, 1000] coordinates)
        # For an 800x600 image, these will be scaled to pixel coordinates
        # Bounding box format is: y_min, x_min, y_max, x_max
        regions = [
            {
                "box": [200, 100, 600, 400],
                "label": "test_region_1",
                "color": "red",
            },
            {
                "box": [300, 500, 700, 800],
                "label": "test_region_2",
                "color": "blue",
            },
        ]

        result = await highlight_image_tool(
            exec_context=exec_context,
            image_attachment_id=script_attachment,
            regions=regions,
        )

        assert result.text is not None
        assert "Successfully highlighted" in result.text
        assert "2 regions" in result.text
        assert "test_region_1" in result.text
        assert "test_region_2" in result.text

        assert result.attachments
        assert result.attachments[0].mime_type == "image/png"
        assert result.attachments[0].content is not None

        assert result.attachments[0].content != test_image_bytes

        highlighted_img = Image.open(io.BytesIO(result.attachments[0].content))
        assert highlighted_img.size == (800, 600)

    async def test_highlight_image_invalid_attachment(
        self,
        db_engine: AsyncEngine,
        tmp_path: Path,
    ) -> None:
        """Test highlight_image with non-image attachment."""
        test_text = b"This is not an image"

        exec_context, script_attachment = await _registered_attachment(
            db_engine, tmp_path, test_text, mime_type="text/plain", suffix=".txt"
        )

        regions = [
            {
                "box": [100, 100, 200, 200],
                "label": "test",
            },
        ]

        result = await highlight_image_tool(
            exec_context=exec_context,
            image_attachment_id=script_attachment,
            regions=regions,
        )

        assert result.text is not None
        assert "Error" in result.text
        assert "not an image" in result.text
        assert not result.attachments

    async def test_highlight_image_invalid_regions(
        self,
        db_engine: AsyncEngine,
        tmp_path: Path,
    ) -> None:
        """Test highlight_image with invalid region data."""
        test_image_bytes = create_test_image(800, 600, "white")

        exec_context, script_attachment = await _registered_attachment(
            db_engine, tmp_path, test_image_bytes, mime_type="image/png", suffix=".png"
        )

        # Region with missing required field (box)
        regions = [
            {
                "box": [100, 100, 200, 200],
                "label": "valid_region",
            },
            {
                # Missing box entirely - should trigger validation error
                "label": "invalid_region",
            },
        ]

        result = await highlight_image_tool(
            exec_context=exec_context,
            image_attachment_id=script_attachment,
            regions=regions,
        )

        assert result.text is not None
        assert result.text.startswith("Error:")
        assert "Invalid region 1" in result.text
        assert "missing required field" in result.text
        assert not result.attachments

    async def test_highlight_image_invalid_shape(
        self,
        db_engine: AsyncEngine,
        tmp_path: Path,
    ) -> None:
        """Test highlight_image with invalid shape."""
        test_image_bytes = create_test_image(800, 600, "white")

        exec_context, script_attachment = await _registered_attachment(
            db_engine, tmp_path, test_image_bytes, mime_type="image/png", suffix=".png"
        )

        regions = [
            {
                "box": [100, 100, 200, 200],
                "label": "test",
                "shape": "triangle",
            },
        ]

        result = await highlight_image_tool(
            exec_context=exec_context,
            image_attachment_id=script_attachment,
            regions=regions,
        )

        assert result.text is not None
        assert result.text.startswith("Error:")
        assert "Invalid shape 'triangle'" in result.text
        assert "Must be 'rectangle' or 'circle'" in result.text
        assert not result.attachments


class TestScriptAttachmentSyncContent:
    """The synchronous content API that scripts call."""

    def test_get_content_uses_the_handle_without_entering_it(
        self,
        db_engine: AsyncEngine,
    ) -> None:
        """The getter's return value is used directly, not entered.

        Database is deliberately not an async context manager, so entering it
        here fails every script that reads an attachment through the
        synchronous API -- whatever the registry would have returned.

        The registry is a stub because that is the whole point: the failure
        this pins happens before any content lookup, and the real registry
        would need a database reachable from the fresh event loop that
        ``get_content`` spins up.
        """
        seen: list[object] = []

        class _StubRegistry:
            async def get_attachment_content(
                self,
                db_context: object,
                attachment_id: str,
                *,
                acting_user_id: str | None,
            ) -> bytes:
                _ = attachment_id, acting_user_id
                seen.append(db_context)
                return b"attachment bytes"

        metadata = AttachmentMetadata(
            attachment_id=str(uuid.uuid4()),
            source_type="user",
            source_id="test_user",
            mime_type="application/octet-stream",
            description="Script attachment",
            size=len(b"attachment bytes"),
        )

        script_attachment = ScriptAttachment(
            metadata=metadata,
            registry=cast("AttachmentRegistry", _StubRegistry()),
            db_context_getter=lambda: Database(db_engine),
        )

        assert script_attachment.get_content() == b"attachment bytes"
        assert isinstance(seen[0], Database)
