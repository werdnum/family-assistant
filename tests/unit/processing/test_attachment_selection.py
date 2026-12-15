"""
Unit tests for attachment selection logic in ProcessingService.

Tests the _select_attachments_for_response method and related threshold logic.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

import pytest

from family_assistant.config_models import AppConfig, ToolsConfig
from family_assistant.delegation_security import DelegationSecurityLevel
from family_assistant.llm import (
    LLMOutput,
    ToolCallFunction,
    ToolCallItem,
)
from family_assistant.llm.messages import (
    AssistantMessage,
    ImageUrlContentPart,
    TextContentPart,
    UserMessage,
)
from family_assistant.processing import ProcessingService, ProcessingServiceConfig
from family_assistant.processing.attachments import AttachmentSelectionError
from family_assistant.security.taint import TurnTaintState
from family_assistant.services.attachment_registry import (
    AttachmentMetadata,
    AttachmentRegistry,
)
from family_assistant.storage.database import Database
from family_assistant.tools.infrastructure import LocalToolsProvider, ToolsProvider
from family_assistant.tools.types import (
    ToolAttachment,
    ToolResult,
)
from tests.mocks.mock_llm import (  # pylint: disable=no-name-in-module
    MatcherArgs,
    RuleBasedMockLLMClient,
)
from tests.mocks.mock_tools_provider import (  # pylint: disable=no-name-in-module
    MockToolsProvider,
)

if TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncEngine

    from family_assistant.llm import LLMMessage
    from family_assistant.tools.types import ToolDefinition


class _FailingLLMClient(RuleBasedMockLLMClient):
    """LLM client whose every response fails."""

    def __init__(self, error: Exception) -> None:
        super().__init__(rules=[])
        self.error = error

    async def generate_response(
        self,
        messages: list[LLMMessage],
        tools: list[ToolDefinition] | None = None,
        tool_choice: str | None = "auto",
    ) -> LLMOutput:
        self._record_call(
            "generate_response",
            {"messages": messages, "tools": tools, "tool_choice": tool_choice},
        )
        raise self.error


class _FailingMetadataRegistry(AttachmentRegistry):
    """Registry whose metadata reads fail."""

    async def get_attachment_with_context(
        self,
        attachment_id: str,
        *,
        acting_user_id: str | None,
    ) -> AttachmentMetadata | None:
        raise RuntimeError("Registry error")


def _respond_with(output: LLMOutput) -> RuleBasedMockLLMClient:
    def _always(_kwargs: MatcherArgs) -> bool:
        return True

    return RuleBasedMockLLMClient(rules=[(_always, output)])


def _attach_call(arguments: dict[str, object] | str) -> LLMOutput:
    return LLMOutput(
        content="",
        tool_calls=[
            ToolCallItem(
                id="call_123",
                type="function",
                function=ToolCallFunction(
                    name="attach_to_response", arguments=arguments
                ),
            )
        ],
    )


class TestSelectAttachmentsForResponse:
    """Test the _select_attachments_for_response method."""

    @pytest.fixture
    def app_config(self) -> AppConfig:
        """Create an app config with custom thresholds."""
        config = AppConfig()
        config.attachment_selection_threshold = 3
        config.max_response_attachments = 6
        return config

    @pytest.fixture
    def attachment_registry(
        self, db_engine: AsyncEngine, tmp_path: Path
    ) -> AttachmentRegistry:
        return AttachmentRegistry(
            storage_path=str(tmp_path), db_engine=db_engine, config=None
        )

    def _make_service(
        self,
        llm_client: RuleBasedMockLLMClient,
        app_config: AppConfig,
        attachment_registry: AttachmentRegistry | None,
        tools_provider: ToolsProvider | None = None,
    ) -> ProcessingService:
        service_config = ProcessingServiceConfig(
            id="test_profile",
            prompts={"system": "Test system prompt"},
            timezone=ZoneInfo("UTC"),
            history_compact_at_tokens=100_000,
            history_max_age_hours=24,
            tools_config=ToolsConfig(),
            delegation_security_level=DelegationSecurityLevel.UNRESTRICTED,
        )

        service = ProcessingService(
            llm_client=llm_client,
            tools_provider=tools_provider or MockToolsProvider(),
            service_config=service_config,
            context_providers=[],
            server_url=None,
            app_config=app_config,
            attachment_registry=attachment_registry,
        )
        service.attachment_processor.attachment_registry = attachment_registry
        return service

    async def _store_attachments(
        self, registry: AttachmentRegistry, db_engine: AsyncEngine, count: int
    ) -> list[str]:
        db = Database(engine=db_engine)
        ids: list[str] = []
        for i in range(1, count + 1):
            metadata = await registry.store_and_register_tool_attachment(
                file_content=f"image {i}".encode(),
                filename=f"att{i}.jpg",
                content_type="image/jpeg",
                tool_name="test_tool",
                description=f"Test attachment {i}",
                db_context=db,
                taint_state=TurnTaintState.empty(),
            )
            ids.append(metadata.attachment_id)
        return ids

    @pytest.mark.asyncio
    async def test_select_attachments_returns_llm_selection(
        self,
        app_config: AppConfig,
        attachment_registry: AttachmentRegistry,
        db_engine: AsyncEngine,
    ) -> None:
        """Test that _select_attachments_for_response extracts attachment IDs from LLM tool call."""
        pending_ids = await self._store_attachments(attachment_registry, db_engine, 5)
        selected = [pending_ids[1], pending_ids[3], pending_ids[4]]
        llm_client = _respond_with(_attach_call({"attachment_ids": selected}))
        service = self._make_service(llm_client, app_config, attachment_registry)

        result = await service.attachment_processor.select_for_response(
            pending_attachment_ids=pending_ids,
            original_query="Show me the most relevant images",
            acting_user_id=None,
            llm_client=service.llm_client,
        )

        assert result == selected
        calls = llm_client.get_calls()
        assert len(calls) == 1
        prompt = calls[0]["kwargs"]["messages"][0].content
        for i, att_id in enumerate(pending_ids, start=1):
            assert f"- {att_id}: Test attachment {i} (image/jpeg)" in prompt

    @pytest.mark.asyncio
    async def test_select_attachments_with_json_string_arguments(
        self,
        app_config: AppConfig,
        attachment_registry: AttachmentRegistry,
        db_engine: AsyncEngine,
    ) -> None:
        """Test that _select_attachments_for_response handles JSON string arguments from LLM."""
        pending_ids = await self._store_attachments(attachment_registry, db_engine, 3)
        selected = [pending_ids[0], pending_ids[2]]
        # LLM returns arguments as JSON string (common with some LLM providers)
        llm_client = _respond_with(
            _attach_call(json.dumps({"attachment_ids": selected}))
        )
        service = self._make_service(llm_client, app_config, attachment_registry)

        result = await service.attachment_processor.select_for_response(
            pending_attachment_ids=pending_ids,
            original_query="Select images",
            acting_user_id=None,
            llm_client=service.llm_client,
        )

        assert result == selected

    @pytest.mark.asyncio
    async def test_select_attachments_errors_on_no_tool_call(
        self,
        app_config: AppConfig,
        attachment_registry: AttachmentRegistry,
        db_engine: AsyncEngine,
    ) -> None:
        """Selection fails explicitly when LLM returns no tool call."""
        pending_ids = await self._store_attachments(attachment_registry, db_engine, 4)
        llm_client = _respond_with(
            LLMOutput(
                content="I would select the most relevant attachments",
                tool_calls=None,
            )
        )
        service = self._make_service(llm_client, app_config, attachment_registry)

        with pytest.raises(AttachmentSelectionError):
            await service.attachment_processor.select_for_response(
                pending_attachment_ids=pending_ids,
                original_query="Select images",
                acting_user_id=None,
                llm_client=service.llm_client,
            )

    @pytest.mark.asyncio
    async def test_select_attachments_errors_on_wrong_tool_name(
        self,
        app_config: AppConfig,
        attachment_registry: AttachmentRegistry,
        db_engine: AsyncEngine,
    ) -> None:
        """Selection fails explicitly when LLM calls a wrong tool."""
        pending_ids = await self._store_attachments(attachment_registry, db_engine, 4)
        llm_client = _respond_with(
            LLMOutput(
                content="",
                tool_calls=[
                    ToolCallItem(
                        id="call_123",
                        type="function",
                        function=ToolCallFunction(
                            name="wrong_tool_name",
                            arguments={"attachment_ids": [pending_ids[0]]},
                        ),
                    )
                ],
            )
        )
        service = self._make_service(llm_client, app_config, attachment_registry)

        with pytest.raises(AttachmentSelectionError):
            await service.attachment_processor.select_for_response(
                pending_attachment_ids=pending_ids,
                original_query="Select images",
                acting_user_id=None,
                llm_client=service.llm_client,
            )

    @pytest.mark.asyncio
    async def test_select_attachments_respects_max_limit(
        self,
        app_config: AppConfig,
        attachment_registry: AttachmentRegistry,
        db_engine: AsyncEngine,
    ) -> None:
        """Test that selected attachments are truncated to max_response_attachments."""
        # max_response_attachments is 6, so we provide more than that
        pending_ids = await self._store_attachments(attachment_registry, db_engine, 10)
        # LLM selects all 10, but should be truncated to max (6)
        llm_client = _respond_with(_attach_call({"attachment_ids": pending_ids}))
        service = self._make_service(llm_client, app_config, attachment_registry)

        result = await service.attachment_processor.select_for_response(
            pending_attachment_ids=pending_ids,
            original_query="Select images",
            acting_user_id=None,
            llm_client=service.llm_client,
        )

        assert len(result) == 6
        assert result == pending_ids[:6]

    @pytest.mark.asyncio
    async def test_select_attachments_raises_on_metadata_error(
        self,
        app_config: AppConfig,
        db_engine: AsyncEngine,
        tmp_path: Path,
    ) -> None:
        """Unexpected metadata read errors are not silently swallowed."""
        registry = _FailingMetadataRegistry(
            storage_path=str(tmp_path), db_engine=db_engine, config=None
        )
        llm_client = _respond_with(_attach_call({"attachment_ids": ["att1"]}))
        service = self._make_service(llm_client, app_config, registry)

        with pytest.raises(RuntimeError, match="Registry error"):
            await service.attachment_processor.select_for_response(
                pending_attachment_ids=["att1", "att2", "att3"],
                original_query="Select images",
                acting_user_id=None,
                llm_client=service.llm_client,
            )
        assert llm_client.get_calls() == []

    @pytest.mark.asyncio
    async def test_select_attachments_raises_on_llm_error(
        self,
        app_config: AppConfig,
        attachment_registry: AttachmentRegistry,
        db_engine: AsyncEngine,
    ) -> None:
        """LLM failures surface as explicit selection errors."""
        pending_ids = await self._store_attachments(attachment_registry, db_engine, 5)
        llm_client = _FailingLLMClient(RuntimeError("LLM error"))
        service = self._make_service(llm_client, app_config, attachment_registry)

        with pytest.raises(
            AttachmentSelectionError,
            match="Failed to run LLM-based attachment selection",
        ):
            await service.attachment_processor.select_for_response(
                pending_attachment_ids=pending_ids,
                original_query="Select images",
                acting_user_id=None,
                llm_client=service.llm_client,
            )

    @pytest.mark.asyncio
    async def test_select_attachments_empty_input(
        self,
        app_config: AppConfig,
        attachment_registry: AttachmentRegistry,
    ) -> None:
        """Test that empty input list is handled gracefully."""
        llm_client = RuleBasedMockLLMClient(rules=[])
        service = self._make_service(llm_client, app_config, attachment_registry)

        result = await service.attachment_processor.select_for_response(
            pending_attachment_ids=[],
            original_query="Select images",
            acting_user_id=None,
            llm_client=service.llm_client,
        )

        assert result == []
        assert llm_client.get_calls() == []

    @pytest.mark.asyncio
    @pytest.mark.no_db
    async def test_select_attachments_no_registry(
        self,
        app_config: AppConfig,
    ) -> None:
        """Test that method handles missing attachment registry gracefully."""
        llm_client = RuleBasedMockLLMClient(rules=[])
        service = self._make_service(llm_client, app_config, None)

        pending_ids = ["att1", "att2", "att3"]

        result = await service.attachment_processor.select_for_response(
            pending_attachment_ids=pending_ids,
            original_query="Select images",
            acting_user_id=None,
            llm_client=service.llm_client,
        )

        # Should return original list when no registry
        assert result == pending_ids
        assert llm_client.get_calls() == []

    @pytest.mark.asyncio
    async def test_select_attachments_errors_on_malformed_arguments(
        self,
        app_config: AppConfig,
        attachment_registry: AttachmentRegistry,
        db_engine: AsyncEngine,
    ) -> None:
        """Test handling of malformed tool arguments from LLM."""
        pending_ids = await self._store_attachments(attachment_registry, db_engine, 4)
        # LLM returns malformed arguments (not a dict, not a list)
        llm_client = _respond_with(_attach_call("invalid_arguments"))
        service = self._make_service(llm_client, app_config, attachment_registry)

        with pytest.raises(AttachmentSelectionError):
            await service.attachment_processor.select_for_response(
                pending_attachment_ids=pending_ids,
                original_query="Select images",
                acting_user_id=None,
                llm_client=service.llm_client,
            )

    @pytest.mark.asyncio
    async def test_multimodal_user_message_triggers_attachment_selection(
        self,
        app_config: AppConfig,
        attachment_registry: AttachmentRegistry,
        db_engine: AsyncEngine,
    ) -> None:
        """Multimodal UserMessage content (ImageUrlContentPart + TextContentPart)
        must extract original_query and run select_for_response when pending
        attachments exceed attachment_selection_threshold."""
        app_config.attachment_selection_threshold = 2
        pending_ids = await self._store_attachments(attachment_registry, db_engine, 4)
        selected_id = pending_ids[1]

        async def _fetch_receipts() -> ToolResult:
            return ToolResult(
                text="Found 4 candidate receipts",
                attachments=[
                    ToolAttachment(
                        mime_type="image/jpeg",
                        attachment_id=aid,
                        description=f"Receipt {idx}",
                    )
                    for idx, aid in enumerate(pending_ids, start=1)
                ],
            )

        receipt_tools = LocalToolsProvider(
            definitions=[
                {
                    "type": "function",
                    "function": {
                        "name": "fetch_receipts",
                        "description": "Fetch candidate receipt images.",
                        "parameters": {"type": "object", "properties": {}},
                    },
                }
            ],
            implementations={"fetch_receipts": _fetch_receipts},
        )

        def _is_selection_call(kwargs: MatcherArgs) -> bool:
            tools = kwargs.get("tools") or []
            return any(
                t.get("function", {}).get("name") == "attach_to_response" for t in tools
            )

        def _has_tool_result(kwargs: MatcherArgs) -> bool:
            return any(m.role == "tool" for m in kwargs.get("messages", []))

        llm_client = RuleBasedMockLLMClient(
            rules=[
                (_is_selection_call, _attach_call({"attachment_ids": [selected_id]})),
                (
                    _has_tool_result,
                    LLMOutput(content="Here is the matching receipt."),
                ),
                (
                    lambda _kwargs: True,
                    LLMOutput(
                        content="Let me look up your receipts.",
                        tool_calls=[
                            ToolCallItem(
                                id="call_fetch_1",
                                type="function",
                                function=ToolCallFunction(
                                    name="fetch_receipts", arguments={}
                                ),
                            )
                        ],
                    ),
                ),
            ]
        )
        service = self._make_service(
            llm_client,
            app_config,
            attachment_registry,
            tools_provider=receipt_tools,
        )

        db_context = Database(engine=db_engine)
        result = await service.handle_chat_interaction(
            db_context=db_context,
            interface_type="web",
            conversation_id="multimodal-attachment-selection",
            trigger_content_parts=[
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="},
                },
                {
                    "type": "text",
                    "text": "Find the receipt matching this photo",
                },
            ],
            trigger_interface_message_id=None,
            user_name="Test User",
        )

        assert result.attachment_ids == [selected_id]
        selection_calls = [
            call
            for call in llm_client.get_calls()
            if _is_selection_call(call["kwargs"])
        ]
        assert len(selection_calls) == 1
        selection_messages = selection_calls[0]["kwargs"]["messages"]
        selection_prompt = "\n".join(
            msg.content for msg in selection_messages if isinstance(msg.content, str)
        )
        assert "Find the receipt matching this photo" in selection_prompt

    @pytest.mark.asyncio
    async def test_build_done_metadata_multimodal_multiple_parts_and_image_only_fallback(
        self,
        app_config: AppConfig,
        attachment_registry: AttachmentRegistry,
        db_engine: AsyncEngine,
    ) -> None:
        """Joining multiple TextContentParts skips blank parts and falls back to an
        earlier UserMessage when the newest UserMessage contains only images."""
        app_config.attachment_selection_threshold = 2
        pending_ids = await self._store_attachments(attachment_registry, db_engine, 4)
        selected = [pending_ids[0]]
        llm_client = _respond_with(_attach_call({"attachment_ids": selected}))
        service = self._make_service(llm_client, app_config, attachment_registry)
        db_context = Database(engine=db_engine)

        # Multiple TextContentParts interleaved with an image and whitespace-only part
        _, returned_ids = await service.llm_loop.build_done_metadata(
            AssistantMessage(content="Done."),
            None,
            pending_attachment_ids=list(pending_ids),
            messages=[
                UserMessage(
                    content=[
                        ImageUrlContentPart(
                            type="image_url",
                            image_url={"url": "data:image/png;base64,iVBORw0KGgo="},
                        ),
                        TextContentPart(type="text", text="   "),
                        TextContentPart(type="text", text="First part"),
                        TextContentPart(type="text", text="Second part"),
                    ]
                )
            ],
            db_context=db_context,
            user_id=None,
            llm_client=llm_client,
        )
        assert returned_ids == selected
        first_prompt = "\n".join(
            msg.content
            for msg in llm_client.get_calls()[-1]["kwargs"]["messages"]
            if isinstance(msg.content, str)
        )
        assert "First part Second part" in first_prompt

        # Image-only newest UserMessage falls back to the earlier text UserMessage
        _, fallback_ids = await service.llm_loop.build_done_metadata(
            AssistantMessage(content="Done."),
            None,
            pending_attachment_ids=list(pending_ids),
            messages=[
                UserMessage(content="Earlier text request"),
                UserMessage(
                    content=[
                        ImageUrlContentPart(
                            type="image_url",
                            image_url={"url": "data:image/png;base64,iVBORw0KGgo="},
                        )
                    ]
                ),
            ],
            db_context=db_context,
            user_id=None,
            llm_client=llm_client,
        )
        assert fallback_ids == selected
        second_prompt = "\n".join(
            msg.content
            for msg in llm_client.get_calls()[-1]["kwargs"]["messages"]
            if isinstance(msg.content, str)
        )
        assert "Earlier text request" in second_prompt
