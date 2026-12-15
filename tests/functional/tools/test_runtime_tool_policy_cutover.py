from __future__ import annotations

# pylint: disable=no-name-in-module
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

import pytest

from family_assistant.assistant import Assistant
from family_assistant.config_models import AppConfig, ToolCallReviewConfig
from family_assistant.llm.factory import LLMClientFactory
from family_assistant.services.tool_call_review import ToolCallReviewer
from family_assistant.storage.database import Database
from family_assistant.tools.infrastructure import (
    ToolPolicyDeniedError,
    get_tool_definitions_for_advertisement,
)
from family_assistant.tools.types import ToolExecutionContext
from tests.mocks.mock_llm import RuleBasedMockLLMClient

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncEngine

    from family_assistant.llm.connections import ProviderConnections


def _build_policy_config(
    *,
    allowed_names: list[str],
    confirm_names: list[str] | None = None,
) -> dict[str, object]:
    rules: list[dict[str, object]] = [
        {
            "match": {"names": allowed_names},
            "decision": "allow",
            "priority": 10,
        }
    ]
    if confirm_names:
        rules.append({
            "match": {"names": confirm_names},
            "decision": "confirm",
            "priority": 20,
        })
    return {
        "default_decision": "deny",
        "rules": rules,
    }


def _build_test_config(
    db_engine: AsyncEngine,
    *,
    include_tools_policy: bool,
) -> AppConfig:
    profile_config: dict[str, object] = {
        "id": "default_assistant",
        "description": "Runtime cutover test profile",
        "processing_config": {
            "prompts": {"system_prompt": "You are a test assistant."},
            "timezone": "UTC",
            "history_compact_at_tokens": 100_000,
            "history_max_age_hours": 1,
            "llm_model": "mock-model",
            "delegation_security_level": "none",
        },
        "tools_config": {
            "confirmation_timeout_seconds": 10.0,
            "mcp_initialization_timeout_seconds": 5,
        },
        "tools_policy": _build_policy_config(
            allowed_names=["get_note", "delete_note"],
            confirm_names=["delete_note"],
        ),
    }
    if not include_tools_policy:
        del profile_config["tools_policy"]

    return AppConfig.model_validate({
        "telegram_enabled": False,
        "model": "mock-model",
        "embedding_model": "mock-deterministic-embedder",
        "embedding_dimensions": 10,
        "database_url": str(db_engine.url),
        "server_url": "http://testserver",
        "document_storage_path": "/tmp/runtime-cutover-docs",
        "chat_attachment_storage_path": "/tmp/runtime-cutover-attachments",
        "default_service_profile_id": "default_assistant",
        "default_profile_settings": {
            "processing_config": {
                "prompts": {"system_prompt": "You are a default assistant."},
                "timezone": "UTC",
                "history_compact_at_tokens": 100_000,
                "history_max_age_hours": 1,
                "delegation_security_level": "none",
            },
            "tools_config": {
                "confirmation_timeout_seconds": 10.0,
            },
            "tools_policy": _build_policy_config(allowed_names=[]),
        },
        "service_profiles": [profile_config],
        "mcp_config": {"mcpServers": {}},
        "indexing_pipeline_config": {"processors": []},
        "event_system": {"enabled": False},
    })


@pytest.mark.asyncio
async def test_assistant_profile_tools_are_policy_enforced(
    db_engine: AsyncEngine,
) -> None:
    assistant = Assistant(
        config=_build_test_config(
            db_engine,
            include_tools_policy=True,
        ),
        llm_client_overrides={
            "default_assistant": RuleBasedMockLLMClient(rules=[]),
        },
        database_engine=db_engine,
    )

    try:
        await assistant.setup_dependencies()

        service = assistant.default_processing_service
        assert service is not None

        without_confirm = await get_tool_definitions_for_advertisement(
            service.tools_provider,
            can_confirm=False,
        )
        with_confirm = await get_tool_definitions_for_advertisement(
            service.tools_provider,
            can_confirm=True,
        )

        names_without_confirm = {
            definition["function"]["name"] for definition in without_confirm
        }
        names_with_confirm = {
            definition["function"]["name"] for definition in with_confirm
        }

        assert names_without_confirm == {"get_note"}
        assert names_with_confirm == {"get_note", "delete_note"}

        context = ToolExecutionContext(
            interface_type="test",
            conversation_id="policy-cutover",
            user_name="test_user",
            turn_id=None,
            db_context=Database(db_engine),
            processing_service=service,
            clock=None,
            plugins=None,
            event_sources=None,
            attachment_registry=None,
            credential_resolvers=None,
            api_backend=None,
            timezone=ZoneInfo("UTC"),
        )
        with pytest.raises(ToolPolicyDeniedError) as denied:
            await service.tools_provider.execute_tool("list_notes", {}, context)
        assert denied.value.tool_name == "list_notes"
    finally:
        await assistant.stop_services()


@pytest.mark.asyncio
async def test_enabled_reviewer_does_not_construct_provider_during_startup(
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _build_test_config(db_engine, include_tools_policy=True)
    config.tool_call_review = ToolCallReviewConfig(
        enabled=True,
        provider="google",
        model="gemini-3.8-flash",
    )
    profile_client = RuleBasedMockLLMClient(rules=[])
    created_configs: list[dict[str, object]] = []
    reviewer_close_calls = 0

    original_reviewer_close = ToolCallReviewer.close

    async def close_reviewer(reviewer: ToolCallReviewer) -> None:
        nonlocal reviewer_close_calls
        reviewer_close_calls += 1
        await original_reviewer_close(reviewer)

    def create_client(
        config: dict[str, object], connections: ProviderConnections | None = None
    ) -> RuleBasedMockLLMClient:
        created_configs.append(config)
        if config.get("provider") == "google":
            raise AssertionError("reviewer provider was constructed during startup")
        return profile_client

    monkeypatch.setattr(LLMClientFactory, "create_client", create_client)
    monkeypatch.setattr(ToolCallReviewer, "close", close_reviewer)
    assistant = Assistant(config=config, database_engine=db_engine)

    try:
        await assistant.setup_dependencies()
        assert created_configs
        assert all(item.get("provider") != "google" for item in created_configs)
    finally:
        await assistant.stop_services()
        await assistant.stop_services()

    assert reviewer_close_calls == 1


@pytest.mark.asyncio
async def test_reviewer_model_override_becomes_the_retry_primary(
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deployment's own provider and model lead the shipped fallback chain."""
    config = _build_test_config(db_engine, include_tools_policy=True)
    config.tool_call_review = ToolCallReviewConfig.model_validate({
        "provider": "openai",
        "model": "gpt-5.6-terra",
        "retry_config": {
            "fallback": {"provider": "google", "model": "gemini-3.8-flash"}
        },
    })
    created_configs: list[dict[str, object]] = []

    def create_client(
        config: dict[str, object], connections: ProviderConnections | None = None
    ) -> RuleBasedMockLLMClient:
        created_configs.append(config)
        return RuleBasedMockLLMClient(rules=[])

    monkeypatch.setattr(LLMClientFactory, "create_client", create_client)
    reviewer = Assistant(
        config=config, database_engine=db_engine
    )._create_tool_call_reviewer()
    assert reviewer is not None

    try:
        await reviewer._get_llm_client()
    finally:
        await reviewer.close()

    assert len(created_configs) == 1
    retry = created_configs[0]["retry_config"]
    assert isinstance(retry, dict)
    assert retry["primary"]["provider"] == "openai"
    assert retry["primary"]["model"] == "gpt-5.6-terra"
    assert retry["fallback"]["model"] == "gemini-3.8-flash"


@pytest.mark.asyncio
async def test_assistant_requires_explicit_tools_policy(
    db_engine: AsyncEngine,
) -> None:
    assistant = Assistant(
        config=_build_test_config(
            db_engine,
            include_tools_policy=False,
        ),
        llm_client_overrides={
            "default_assistant": RuleBasedMockLLMClient(rules=[]),
        },
        database_engine=db_engine,
    )

    with pytest.raises(
        ValueError,
        match="Profile 'default_assistant' is missing tools_policy",
    ):
        await assistant.setup_dependencies()
