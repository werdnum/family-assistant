"""Shared setup for the Home Assistant tool tests."""

from __future__ import annotations

from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from family_assistant.config_models import AppConfig, ToolsConfig
from family_assistant.delegation_security import DelegationSecurityLevel
from family_assistant.processing import ProcessingService, ProcessingServiceConfig
from family_assistant.tools.catalog import (
    AVAILABLE_FUNCTIONS as local_tool_implementations,
)
from family_assistant.tools.catalog import TOOLS_DEFINITION as local_tools_definition
from family_assistant.tools.infrastructure import (
    CompositeToolsProvider,
    LocalToolsProvider,
)
from family_assistant.tools.mcp import MCPToolsProvider

if TYPE_CHECKING:
    from family_assistant.llm import LLMInterface


async def create_home_assistant_processing_service(
    llm_client: LLMInterface, profile_id: str, tool_name: str
) -> ProcessingService:
    """A UTC processing service offering only ``tool_name``, with no plugins set."""
    filtered_definitions = [
        tool
        for tool in local_tools_definition
        if tool.get("function", {}).get("name") == tool_name
    ]
    filtered_implementations = {
        name: impl
        for name, impl in local_tool_implementations.items()
        if name == tool_name
    }

    local_provider = LocalToolsProvider(
        definitions=filtered_definitions,
        implementations=filtered_implementations,
    )
    mcp_provider = MCPToolsProvider(mcp_server_configs={})
    composite_provider = CompositeToolsProvider(
        providers=[local_provider, mcp_provider]
    )
    await composite_provider.get_tool_definitions()

    service_config = ProcessingServiceConfig(
        id=profile_id,
        prompts={"system_prompt": "You are a helpful assistant."},
        timezone=ZoneInfo("UTC"),
        history_compact_at_tokens=100_000,
        history_max_age_hours=24,
        tools_config=ToolsConfig(),
        delegation_security_level=DelegationSecurityLevel.UNRESTRICTED,
    )

    return ProcessingService(
        llm_client=llm_client,
        tools_provider=composite_provider,
        context_providers=[],
        service_config=service_config,
        server_url=None,
        app_config=AppConfig(),
    )
