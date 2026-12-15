"""Tests for conversation attachment context extraction."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncEngine

from family_assistant.config_models import AppConfig, ToolsConfig
from family_assistant.delegation_security import DelegationSecurityLevel
from family_assistant.processing import ProcessingService, ProcessingServiceConfig
from family_assistant.security.taint import TurnTaintState
from family_assistant.services.attachment_registry import AttachmentRegistry
from family_assistant.storage.base import attachment_metadata_table
from family_assistant.storage.database import Database
from family_assistant.tools.infrastructure import (
    CompositeToolsProvider,
    LocalToolsProvider,
)
from family_assistant.tools.mcp import MCPToolsProvider
from tests.mocks.mock_llm import RuleBasedMockLLMClient


@pytest.mark.asyncio
async def test_attachment_context_extraction(db_engine: AsyncEngine) -> None:
    """
    Test that extract_conversation_context queries recent, in-conversation
    attachments and formats each one using its stored description.

    Confirms the conversation-id filter, the max-age cutoff, and that the
    rendered name comes from ``description`` rather than the original
    filename, by giving one attachment a description distinct from its
    filename and arranging attachments that must be excluded on each axis.
    """
    db = Database(engine=db_engine)
    attachment_registry = AttachmentRegistry(
        storage_path="/tmp/test_attachments", db_engine=db_engine
    )

    in_scope_1 = await attachment_registry.store_and_register_tool_attachment(
        file_content=b"\x89PNG\r\n\x1a\n",
        filename="IMG_0001.png",
        content_type="image/png",
        tool_name="get_camera_snapshot",
        description="bird_statue.png",
        conversation_id="test_chat_789",
        taint_state=TurnTaintState.empty(),
    )

    in_scope_2 = await attachment_registry.store_and_register_tool_attachment(
        file_content=b"PDF content here",
        filename="document.pdf",
        content_type="application/pdf",
        tool_name="attach_to_response",
        description="document.pdf",
        conversation_id="test_chat_789",
        taint_state=TurnTaintState.empty(),
    )

    other_conversation = await attachment_registry.store_and_register_tool_attachment(
        file_content=b"other convo",
        filename="other.png",
        content_type="image/png",
        tool_name="get_camera_snapshot",
        description="other_conversation_attachment.png",
        conversation_id="a_different_chat",
        taint_state=TurnTaintState.empty(),
    )

    too_old = await attachment_registry.store_and_register_tool_attachment(
        file_content=b"stale",
        filename="stale.png",
        content_type="image/png",
        tool_name="get_camera_snapshot",
        description="stale_attachment.png",
        conversation_id="test_chat_789",
        taint_state=TurnTaintState.empty(),
    )
    await db.execute(
        update(attachment_metadata_table)
        .where(attachment_metadata_table.c.attachment_id == too_old.attachment_id)
        .values(created_at=datetime.now(UTC) - timedelta(hours=5))
    )

    service_config = ProcessingServiceConfig(
        prompts={
            "thread_attachments_context_header": "Recent Attachments in Conversation:\n{attachments_list}"
        },
        timezone=ZoneInfo("UTC"),
        history_compact_at_tokens=100_000,
        history_max_age_hours=2,
        tools_config=ToolsConfig(),
        delegation_security_level=DelegationSecurityLevel.BLOCKED,
        id="test_profile",
    )

    llm_client = RuleBasedMockLLMClient(rules=[], default_response=None)
    local_provider = LocalToolsProvider(definitions=[], implementations={})
    mcp_provider = MCPToolsProvider(mcp_server_configs={})
    tools_provider = CompositeToolsProvider(providers=[local_provider, mcp_provider])

    processing_service = ProcessingService(
        llm_client=llm_client,
        tools_provider=tools_provider,
        service_config=service_config,
        context_providers=[],
        server_url="http://localhost:8000",
        app_config=AppConfig(),
        attachment_registry=attachment_registry,
    )

    context = (
        await processing_service.attachment_processor.extract_conversation_context(
            db,
            conversation_id="test_chat_789",
            max_age_hours=2,
            prompts={},
            acting_user_id=None,
        )
    )

    assert context, "Expected non-empty attachment context"
    assert "Recent Attachments in Conversation:" in context
    assert in_scope_1.attachment_id in context
    assert in_scope_2.attachment_id in context
    assert "bird_statue.png" in context
    assert "document.pdf" in context
    assert "image/png" in context
    assert "application/pdf" in context
    assert "ago" in context.lower()

    assert other_conversation.attachment_id not in context
    assert "other_conversation_attachment.png" not in context
    assert too_old.attachment_id not in context
    assert "stale_attachment.png" not in context
