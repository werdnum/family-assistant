"""Functional contract tests for the profile listing API."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, cast

from family_assistant.processing import ProcessingService
from family_assistant.tools.infrastructure import PolicyEnforcingToolsProvider
from family_assistant.tools.mcp import MCPToolsProvider
from family_assistant.tools.policy import (
    PolicyEngine,
    ToolPolicyConfig,
    ToolPolicyDecision,
)

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx import AsyncClient

    from family_assistant.tools.types import MCPServerConfig


def _clone_profile_service(
    base: ProcessingService,
    profile_id: str,
    *,
    user_selectable: bool | None = None,
    tools_provider: PolicyEnforcingToolsProvider | None = None,
) -> ProcessingService:
    config = replace(
        base.service_config,
        id=profile_id,
        description=f"Profile {profile_id}",
        user_selectable=(
            base.service_config.user_selectable
            if user_selectable is None
            else user_selectable
        ),
    )
    return ProcessingService(
        llm_client=base.llm_client,
        tools_provider=tools_provider or base.tools_provider,
        service_config=config,
        context_providers=base.context_providers,
        server_url=base.server_url,
        app_config=base.app_config,
    )


async def test_get_profiles_returns_selectable_default(
    api_test_client: AsyncClient,
    app_fixture: FastAPI,
    api_test_processing_service: ProcessingService,
) -> None:
    profile_id = api_test_processing_service.service_config.id
    app_fixture.state.processing_services = {profile_id: api_test_processing_service}

    response = await api_test_client.get("/api/v1/profiles")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    body = response.json()
    assert body["default_profile_id"] == profile_id
    assert [profile["id"] for profile in body["profiles"]] == [profile_id]


async def test_profiles_api_does_not_fallback_to_all_mcp_servers_when_none_visible(
    api_test_client: AsyncClient,
    app_fixture: FastAPI,
    api_test_processing_service: ProcessingService,
) -> None:
    mcp_provider = MCPToolsProvider(
        mcp_server_configs={
            "time": cast("MCPServerConfig", {"command": "echo", "args": []}),
            "brave": cast("MCPServerConfig", {"command": "echo", "args": []}),
        },
        initialization_timeout_seconds=1,
    )
    deny_all_provider = PolicyEnforcingToolsProvider(
        wrapped_provider=mcp_provider,
        policy_engine=PolicyEngine.from_policy_config(
            ToolPolicyConfig(default_decision=ToolPolicyDecision.DENY)
        ),
    )
    service = _clone_profile_service(
        api_test_processing_service,
        "profile-no-mcp",
        tools_provider=deny_all_provider,
    )
    app_fixture.state.processing_service = service
    app_fixture.state.processing_services = {"profile-no-mcp": service}
    app_fixture.state.config = app_fixture.state.config.model_copy(
        update={"default_service_profile_id": "profile-no-mcp"}
    )

    response = await api_test_client.get("/api/v1/profiles")

    assert response.status_code == 200
    body = response.json()
    assert body["default_profile_id"] == "profile-no-mcp"
    assert body["profiles"][0]["enabled_mcp_servers"] == []


async def test_profiles_api_reports_user_selectable(
    api_test_client: AsyncClient,
    app_fixture: FastAPI,
    api_test_processing_service: ProcessingService,
) -> None:
    default_service = _clone_profile_service(
        api_test_processing_service, "main", user_selectable=False
    )
    app_fixture.state.processing_service = default_service
    app_fixture.state.processing_services = {
        "main": default_service,
        "research": _clone_profile_service(
            api_test_processing_service, "research", user_selectable=True
        ),
        "internal": _clone_profile_service(
            api_test_processing_service, "internal", user_selectable=False
        ),
    }
    app_fixture.state.config = app_fixture.state.config.model_copy(
        update={"default_service_profile_id": "main"}
    )

    response = await api_test_client.get("/api/v1/profiles")

    assert response.status_code == 200
    selectable = {p["id"]: p["user_selectable"] for p in response.json()["profiles"]}
    # Internal profiles stay listed so clients can label past messages; the
    # default is offered even without the flag.
    assert selectable == {"internal": False, "main": True, "research": True}
