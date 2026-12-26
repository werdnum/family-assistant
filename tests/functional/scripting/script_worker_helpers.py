"""Builders shared by tests that run scripts through a task worker."""

from zoneinfo import ZoneInfo

from family_assistant.config_models import AppConfig, ToolsConfig
from family_assistant.delegation_security import DelegationSecurityLevel
from family_assistant.processing import ProcessingService, ProcessingServiceConfig
from family_assistant.tools.catalog import (
    AVAILABLE_FUNCTIONS as local_tool_implementations,
)
from family_assistant.tools.infrastructure import (
    CompositeToolsProvider,
    LocalToolsProvider,
)
from family_assistant.tools.notes import NOTE_TOOLS_DEFINITION
from tests.mocks.mock_llm import LLMOutput, RuleBasedMockLLMClient


def make_processing_service(
    tools_provider: CompositeToolsProvider,
    *,
    service_id: str = "event_handler",
    allow_wake_llm: bool = True,
    processing_services_registry: dict[str, ProcessingService] | None = None,
) -> ProcessingService:
    """A processing service with no LLM behaviour, for workers that run scripts."""
    return ProcessingService(
        llm_client=RuleBasedMockLLMClient(
            rules=[], default_response=LLMOutput(content="N/A")
        ),
        tools_provider=tools_provider,
        service_config=ProcessingServiceConfig(
            id=service_id,
            prompts={"system_prompt": "Event handler"},
            timezone=ZoneInfo("UTC"),
            history_compact_at_tokens=0,
            history_min_turns=0,
            history_max_age_hours=1,
            tools_config=ToolsConfig(),
            delegation_security_level=DelegationSecurityLevel.BLOCKED,
            allow_wake_llm=allow_wake_llm,
        ),
        app_config=AppConfig(),
        context_providers=[],
        server_url=None,
        processing_services_registry=processing_services_registry,
    )


async def make_note_writer_tools_provider() -> CompositeToolsProvider:
    """A tools provider whose only implemented tool is ``add_or_update_note``."""
    local_provider = LocalToolsProvider(
        definitions=NOTE_TOOLS_DEFINITION,
        implementations={
            "add_or_update_note": local_tool_implementations["add_or_update_note"],
        },
    )
    provider = CompositeToolsProvider(providers=[local_provider])
    await provider.get_tool_definitions()
    return provider
