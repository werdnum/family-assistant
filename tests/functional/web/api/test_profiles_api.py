"""Functional contract tests for the profile listing API."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any, cast

from family_assistant.processing import ProcessingService
from family_assistant.tools.infrastructure import (
    PolicyEnforcingToolsProvider,
    ToolsProvider,
)
from family_assistant.tools.mcp import MCPToolsProvider
from family_assistant.tools.metadata import ToolDescriptor
from family_assistant.tools.policy import (
    PolicyEngine,
    ToolPolicyConfig,
    ToolPolicyDecision,
)

if TYPE_CHECKING:
    from fastapi import FastAPI
    from httpx import AsyncClient

    from family_assistant.tools.types import (
        MCPServerConfig,
        ToolDefinition,
        ToolExecutionContext,
        ToolResult,
    )


def _clone_profile_service(
    base: ProcessingService,
    profile_id: str,
    *,
    user_selectable: bool | None = None,
    tools_provider: ToolsProvider | None = None,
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


class _TrackingToolsProvider:
    """Minimal ToolsProvider + ToolDescriptorProvider for profile API tests."""

    def __init__(self, descriptors: list[ToolDescriptor]) -> None:
        self._descriptors = descriptors
        self.descriptor_calls = 0

    async def get_tool_definitions(self) -> list[ToolDefinition]:
        return [descriptor.definition for descriptor in self._descriptors]

    async def get_tool_descriptors(self) -> list[ToolDescriptor]:
        self.descriptor_calls += 1
        return list(self._descriptors)

    async def get_tool_descriptor(self, name: str) -> ToolDescriptor | None:
        for descriptor in self._descriptors:
            if descriptor.name == name:
                return descriptor
        return None

    async def execute_tool(
        self,
        name: str,
        # ast-grep-ignore: no-dict-any - Matches ToolsProvider protocol signature
        arguments: dict[str, Any],
        context: ToolExecutionContext,
        call_id: str | None = None,
    ) -> str | ToolResult:
        raise NotImplementedError

    async def close(self) -> None:
        return None


def _tool_descriptor(
    name: str, *, origin: str = "local", mcp_server_id: str | None = None
) -> ToolDescriptor:
    definition: ToolDefinition = {
        "type": "function",
        "function": {
            "name": name,
            "description": f"Tool {name}",
            "parameters": {"type": "object", "properties": {}},
        },
    }
    return ToolDescriptor(
        name=name,
        definition=definition,
        tags=frozenset(),
        origin="mcp" if origin == "mcp" else "local",
        mcp_server_id=mcp_server_id,
    )


async def test_profiles_api_include_tools_false_omits_tools_and_preserves_has_browser_view(
    api_test_client: AsyncClient,
    app_fixture: FastAPI,
    api_test_processing_service: ProcessingService,
) -> None:
    browser_provider = _TrackingToolsProvider([
        _tool_descriptor("browser_navigate", origin="mcp", mcp_server_id="playwright"),
        _tool_descriptor("list_notes", origin="local"),
    ])
    plain_provider = _TrackingToolsProvider([
        _tool_descriptor("list_notes", origin="local"),
    ])
    browser_service = _clone_profile_service(
        api_test_processing_service, "browser", tools_provider=browser_provider
    )
    plain_service = _clone_profile_service(
        api_test_processing_service, "plain", tools_provider=plain_provider
    )
    app_fixture.state.processing_service = plain_service
    app_fixture.state.processing_services = {
        "browser": browser_service,
        "plain": plain_service,
    }
    app_fixture.state.config = app_fixture.state.config.model_copy(
        update={"default_service_profile_id": "plain"}
    )

    # Default (include_tools=true): populates tools, MCP servers, and has_browser_view.
    full_response = await api_test_client.get("/api/v1/profiles")
    assert full_response.status_code == 200
    full_by_id = {p["id"]: p for p in full_response.json()["profiles"]}
    assert full_by_id["browser"]["has_browser_view"] is True
    assert full_by_id["browser"]["available_tools"] == [
        "browser_navigate",
        "list_notes",
    ]
    assert full_by_id["browser"]["enabled_mcp_servers"] == ["playwright"]
    assert full_by_id["plain"]["has_browser_view"] is False
    assert full_by_id["plain"]["available_tools"] == ["list_notes"]
    assert full_by_id["plain"]["enabled_mcp_servers"] == []
    assert browser_provider.descriptor_calls == 1
    assert plain_provider.descriptor_calls == 1

    # include_tools=false: skips get_tool_descriptors(), returns empty tool/MCP lists,
    # and still computes has_browser_view accurately.
    browser_provider.descriptor_calls = 0
    plain_provider.descriptor_calls = 0
    compact_response = await api_test_client.get(
        "/api/v1/profiles", params={"include_tools": "false"}
    )
    assert compact_response.status_code == 200
    compact_by_id = {p["id"]: p for p in compact_response.json()["profiles"]}
    assert compact_by_id["browser"]["has_browser_view"] is True
    assert compact_by_id["browser"]["available_tools"] == []
    assert compact_by_id["browser"]["enabled_mcp_servers"] == []
    assert compact_by_id["plain"]["has_browser_view"] is False
    assert compact_by_id["plain"]["available_tools"] == []
    assert compact_by_id["plain"]["enabled_mcp_servers"] == []
    assert browser_provider.descriptor_calls == 0
    assert plain_provider.descriptor_calls == 0
