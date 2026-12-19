"""
Unit tests for attachment selection logic in AttachmentProcessor / LLMStreamingLoop.

Tests the decision-model-backed select_for_response method, fallback behavior,
and threshold extraction logic.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, cast
from zoneinfo import ZoneInfo

import pytest

from family_assistant.config_models import (
    AppConfig,
    DecisionFilterConfig,
    DecisionModelConfig,
    ToolsConfig,
)
from family_assistant.delegation_security import DelegationSecurityLevel
from family_assistant.llm import (
    LLMOutput,
    ToolCallFunction,
    ToolCallItem,
)
from family_assistant.llm.decision_factory import DecisionModels
from family_assistant.llm.decisions import (
    ChoiceQuestion,
    DecisionAnswers,
    NoulQuestion,
)
from family_assistant.llm.messages import (
    AssistantMessage,
    ImageUrlContentPart,
    TextContentPart,
    UserMessage,
)
from family_assistant.processing import ProcessingService, ProcessingServiceConfig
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
from tests.mocks.fake_decision_model import FakeDecisionModelClient
from tests.mocks.mock_llm import (  # pylint: disable=no-name-in-module
    MatcherArgs,
    RuleBasedMockLLMClient,
)
from tests.mocks.mock_tools_provider import (  # pylint: disable=no-name-in-module
    MockToolsProvider,
)

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncEngine


class _FailingMetadataRegistry(AttachmentRegistry):
    """Registry whose metadata reads fail."""

    async def get_attachment_with_context(
        self,
        attachment_id: str,
        *,
        acting_user_id: str | None,
    ) -> AttachmentMetadata | None:
        raise RuntimeError("Registry error")


def _score_by_description(
    scores_by_substring: Mapping[str, float],
    default: float = 0.1,
) -> FakeDecisionModelClient:
    """Decision model fake that scores each candidate by matching its description."""

    def _respond(
        state: str | Mapping[str, object],
        questions: Mapping[str, NoulQuestion | ChoiceQuestion],
    ) -> DecisionAnswers:
        assert isinstance(state, dict)
        candidates = cast("dict[str, dict[str, object]]", state["candidates"])
        nouls: dict[str, float] = {}
        for label in questions:
            description = str(candidates[label].get("description", ""))
            score = default
            for needle, value in scores_by_substring.items():
                if needle in description:
                    score = value
                    break
            nouls[label] = score
        return DecisionAnswers(
            model="gemini-decision-2",
            nouls=nouls,
            choices={},
            input_tokens=100,
            output_tokens=0,
        )

    return FakeDecisionModelClient(
        provider="google",
        model="gemini-decision-2",
        respond=_respond,
    )


class TestSelectAttachmentsForResponse:
    """Test AttachmentProcessor.select_for_response and build_done_metadata integration."""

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
        decision_client: FakeDecisionModelClient | None = None,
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
            decision_models=(
                DecisionModels.single(decision_client)
                if decision_client is not None
                else None
            ),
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
    async def test_select_attachments_returns_decision_model_selection_ranked_by_probability(
        self,
        app_config: AppConfig,
        attachment_registry: AttachmentRegistry,
        db_engine: AsyncEngine,
    ) -> None:
        """Decision model scores each candidate; those at or above threshold are returned highest-first."""
        pending_ids = await self._store_attachments(attachment_registry, db_engine, 5)
        decision_client = _score_by_description({
            "Test attachment 2": 0.72,
            "Test attachment 4": 0.95,
            "Test attachment 5": 0.60,
        })
        llm_client = RuleBasedMockLLMClient(rules=[])
        service = self._make_service(
            llm_client,
            app_config,
            attachment_registry,
            decision_client=decision_client,
        )

        result = await service.attachment_processor.select_for_response(
            pending_attachment_ids=pending_ids,
            original_query="Show me the most relevant images",
            acting_user_id=None,
        )

        assert result == [pending_ids[3], pending_ids[1], pending_ids[4]]
        assert llm_client.get_calls() == []
        assert len(decision_client.calls) == 1
        state, questions = decision_client.calls[0]
        assert isinstance(state, dict)
        assert state["query"] == "Show me the most relevant images"
        candidates = cast("dict[str, dict[str, object]]", state["candidates"])
        assert len(candidates) == 5
        assert len(questions) == 5
        descriptions = [entry["description"] for entry in candidates.values()]
        assert descriptions == [f"Test attachment {i}" for i in range(1, 6)]
        assert all(entry["mime_type"] == "image/jpeg" for entry in candidates.values())
        assert [entry["filename"] for entry in candidates.values()] == [
            f"att{i}.jpg" for i in range(1, 6)
        ]

    @pytest.mark.asyncio
    async def test_select_attachments_respects_max_limit(
        self,
        app_config: AppConfig,
        attachment_registry: AttachmentRegistry,
        db_engine: AsyncEngine,
    ) -> None:
        """Selected attachments are capped at max_response_attachments, keeping highest probabilities."""
        pending_ids = await self._store_attachments(attachment_registry, db_engine, 10)
        # Higher-numbered attachments receive higher probabilities so top 6 are att10..att5.
        decision_client = _score_by_description({
            f"Test attachment {i}": 0.5 + i * 0.04 for i in range(10, 0, -1)
        })
        llm_client = RuleBasedMockLLMClient(rules=[])
        service = self._make_service(
            llm_client,
            app_config,
            attachment_registry,
            decision_client=decision_client,
        )

        result = await service.attachment_processor.select_for_response(
            pending_attachment_ids=pending_ids,
            original_query="Select images",
            acting_user_id=None,
        )

        assert len(result) == 6
        assert result == list(reversed(pending_ids[4:]))

    @pytest.mark.asyncio
    async def test_select_attachments_falls_back_on_decision_model_error(
        self,
        app_config: AppConfig,
        attachment_registry: AttachmentRegistry,
        db_engine: AsyncEngine,
    ) -> None:
        """Decision model failures fall back to deterministic ID-sorted cap."""
        app_config.max_response_attachments = 3
        pending_ids = await self._store_attachments(attachment_registry, db_engine, 5)
        decision_client = FakeDecisionModelClient(fail=True)
        llm_client = RuleBasedMockLLMClient(rules=[])
        service = self._make_service(
            llm_client,
            app_config,
            attachment_registry,
            decision_client=decision_client,
        )

        result = await service.attachment_processor.select_for_response(
            pending_attachment_ids=pending_ids,
            original_query="Select images",
            acting_user_id=None,
        )

        assert result == sorted(pending_ids)[:3]
        assert len(decision_client.calls) == 1
        assert llm_client.get_calls() == []

    @pytest.mark.asyncio
    async def test_select_attachments_falls_back_on_decision_model_timeout(
        self,
        attachment_registry: AttachmentRegistry,
        db_engine: AsyncEngine,
    ) -> None:
        """Decision model timeouts fall back to deterministic ID-sorted cap."""
        app_config = AppConfig(
            attachment_selection_threshold=3,
            max_response_attachments=2,
            decision_model=DecisionModelConfig(
                attachment_selection=DecisionFilterConfig(
                    mode="active", timeout_seconds=0.05
                )
            ),
        )
        pending_ids = await self._store_attachments(attachment_registry, db_engine, 4)
        decision_client = FakeDecisionModelClient(stall=True)
        llm_client = RuleBasedMockLLMClient(rules=[])
        service = self._make_service(
            llm_client,
            app_config,
            attachment_registry,
            decision_client=decision_client,
        )

        result = await service.attachment_processor.select_for_response(
            pending_attachment_ids=pending_ids,
            original_query="Select images",
            acting_user_id=None,
        )

        assert result == sorted(pending_ids)[:2]
        assert len(decision_client.calls) == 1

    @pytest.mark.asyncio
    async def test_select_attachments_shadow_mode_calls_model_but_keeps_fallback(
        self,
        attachment_registry: AttachmentRegistry,
        db_engine: AsyncEngine,
    ) -> None:
        """In shadow mode the decision model runs for observation while the fallback applies."""
        app_config = AppConfig(
            attachment_selection_threshold=2,
            max_response_attachments=3,
            decision_model=DecisionModelConfig(
                attachment_selection=DecisionFilterConfig(mode="shadow")
            ),
        )
        pending_ids = await self._store_attachments(attachment_registry, db_engine, 5)
        decision_client = _score_by_description({"Test attachment 5": 0.99})
        llm_client = RuleBasedMockLLMClient(rules=[])
        service = self._make_service(
            llm_client,
            app_config,
            attachment_registry,
            decision_client=decision_client,
        )

        result = await service.attachment_processor.select_for_response(
            pending_attachment_ids=pending_ids,
            original_query="Show me attachment 5",
            acting_user_id=None,
        )

        assert len(decision_client.calls) == 1
        assert result == sorted(pending_ids)[:3]

    @pytest.mark.asyncio
    async def test_select_attachments_off_mode_skips_decision_model(
        self,
        attachment_registry: AttachmentRegistry,
        db_engine: AsyncEngine,
    ) -> None:
        """When mode is off, no decision model call is made and deterministic cap applies."""
        app_config = AppConfig(
            attachment_selection_threshold=2,
            max_response_attachments=3,
            decision_model=DecisionModelConfig(
                attachment_selection=DecisionFilterConfig(mode="off")
            ),
        )
        pending_ids = await self._store_attachments(attachment_registry, db_engine, 5)
        decision_client = _score_by_description({"Test attachment 5": 0.99})
        llm_client = RuleBasedMockLLMClient(rules=[])
        service = self._make_service(
            llm_client,
            app_config,
            attachment_registry,
            decision_client=decision_client,
        )

        result = await service.attachment_processor.select_for_response(
            pending_attachment_ids=pending_ids,
            original_query="Show me attachment 5",
            acting_user_id=None,
        )

        assert decision_client.calls == []
        assert result == sorted(pending_ids)[:3]

    @pytest.mark.asyncio
    async def test_select_attachments_without_decision_model_uses_deterministic_cap(
        self,
        app_config: AppConfig,
        attachment_registry: AttachmentRegistry,
        db_engine: AsyncEngine,
    ) -> None:
        """Without a configured decision model, deterministic ID-sorted cap applies without LLM calls."""
        app_config.max_response_attachments = 3
        pending_ids = await self._store_attachments(attachment_registry, db_engine, 5)
        llm_client = RuleBasedMockLLMClient(rules=[])
        service = self._make_service(llm_client, app_config, attachment_registry)

        result = await service.attachment_processor.select_for_response(
            pending_attachment_ids=pending_ids,
            original_query="Select images",
            acting_user_id=None,
        )

        assert result == sorted(pending_ids)[:3]
        assert llm_client.get_calls() == []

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
        decision_client = _score_by_description({"Test": 0.9})
        llm_client = RuleBasedMockLLMClient(rules=[])
        service = self._make_service(
            llm_client,
            app_config,
            registry,
            decision_client=decision_client,
        )

        with pytest.raises(RuntimeError, match="Registry error"):
            await service.attachment_processor.select_for_response(
                pending_attachment_ids=["att1", "att2", "att3"],
                original_query="Select images",
                acting_user_id=None,
            )
        assert decision_client.calls == []
        assert llm_client.get_calls() == []

    @pytest.mark.asyncio
    async def test_select_attachments_empty_input(
        self,
        app_config: AppConfig,
        attachment_registry: AttachmentRegistry,
    ) -> None:
        """Empty input list is handled without invoking any model."""
        decision_client = _score_by_description({"Test": 0.9})
        llm_client = RuleBasedMockLLMClient(rules=[])
        service = self._make_service(
            llm_client,
            app_config,
            attachment_registry,
            decision_client=decision_client,
        )

        result = await service.attachment_processor.select_for_response(
            pending_attachment_ids=[],
            original_query="Select images",
            acting_user_id=None,
        )

        assert result == []
        assert decision_client.calls == []
        assert llm_client.get_calls() == []

    @pytest.mark.asyncio
    @pytest.mark.no_db
    async def test_select_attachments_no_registry(
        self,
        app_config: AppConfig,
    ) -> None:
        """Missing attachment registry returns the original list unchanged."""
        decision_client = _score_by_description({"Test": 0.9})
        llm_client = RuleBasedMockLLMClient(rules=[])
        service = self._make_service(
            llm_client,
            app_config,
            None,
            decision_client=decision_client,
        )

        pending_ids = ["att1", "att2", "att3"]

        result = await service.attachment_processor.select_for_response(
            pending_attachment_ids=pending_ids,
            original_query="Select images",
            acting_user_id=None,
        )

        assert result == pending_ids
        assert decision_client.calls == []
        assert llm_client.get_calls() == []

    @pytest.mark.asyncio
    async def test_multimodal_user_message_triggers_attachment_selection(
        self,
        app_config: AppConfig,
        attachment_registry: AttachmentRegistry,
        db_engine: AsyncEngine,
    ) -> None:
        """Multimodal UserMessage content extracts original_query and runs decision-model selection
        without making an additional chat LLM turn."""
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

        def _has_tool_result(kwargs: MatcherArgs) -> bool:
            return any(m.role == "tool" for m in kwargs.get("messages", []))

        llm_client = RuleBasedMockLLMClient(
            rules=[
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
        decision_client = _score_by_description({"Test attachment 2": 0.92})
        service = self._make_service(
            llm_client,
            app_config,
            attachment_registry,
            tools_provider=receipt_tools,
            decision_client=decision_client,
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
        # Only the two normal turn calls (tool call + final answer), no extra selection turn.
        assert len(llm_client.get_calls()) == 2
        assert len(decision_client.calls) == 1
        state, _ = decision_client.calls[0]
        assert isinstance(state, dict)
        assert "Find the receipt matching this photo" in str(state["query"])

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
        decision_client = _score_by_description({"Test attachment 1": 0.95})
        llm_client = RuleBasedMockLLMClient(rules=[])
        service = self._make_service(
            llm_client,
            app_config,
            attachment_registry,
            decision_client=decision_client,
        )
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
        )
        assert returned_ids == selected
        first_state = decision_client.calls[-1][0]
        assert isinstance(first_state, dict)
        assert first_state["query"] == "First part Second part"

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
        )
        assert fallback_ids == selected
        second_state = decision_client.calls[-1][0]
        assert isinstance(second_state, dict)
        assert second_state["query"] == "Earlier text request"
        assert llm_client.get_calls() == []

    @pytest.mark.asyncio
    async def test_service_decision_models_setter_updates_attachment_processor(
        self,
        app_config: AppConfig,
        attachment_registry: AttachmentRegistry,
        db_engine: AsyncEngine,
    ) -> None:
        """Assigning service.decision_models after construction wires select_for_response."""
        pending_ids = await self._store_attachments(attachment_registry, db_engine, 4)
        llm_client = RuleBasedMockLLMClient(rules=[])
        service = self._make_service(llm_client, app_config, attachment_registry)
        decision_client = _score_by_description({"Test attachment 3": 0.9})
        service.decision_models = DecisionModels.single(decision_client)

        result = await service.attachment_processor.select_for_response(
            pending_attachment_ids=pending_ids,
            original_query="Show attachment 3",
            acting_user_id=None,
        )

        assert result == [pending_ids[2]]
        assert len(decision_client.calls) == 1
