"""A call may delegate only to the targets gemini_live_config names."""

from __future__ import annotations

from types import SimpleNamespace
from typing import cast

import pytest

from family_assistant.config_models import AppConfig
from family_assistant.tools.services import resolve_delegation_target
from family_assistant.tools.types import ToolExecutionContext


def _context(
    interface_type: str, subconversation_id: str | None = None
) -> ToolExecutionContext:
    """Only what target resolution reads: the registry, config and interface."""

    def profile(profile_id: str) -> SimpleNamespace:
        return SimpleNamespace(
            service_config=SimpleNamespace(
                id=profile_id, allowed_delegation_sources=None
            )
        )

    app_config = AppConfig.model_validate({
        "gemini_live_config": {"tools": {"delegation_targets": ["default_assistant"]}}
    })
    processing_service = SimpleNamespace(
        processing_services_registry={
            "default_assistant": profile("default_assistant"),
            "browser_profile": profile("browser_profile"),
        },
        service_config=SimpleNamespace(id="default_assistant"),
        app_config=app_config,
    )
    return cast(
        "ToolExecutionContext",
        SimpleNamespace(
            interface_type=interface_type,
            subconversation_id=subconversation_id,
            processing_service=processing_service,
        ),
    )


@pytest.mark.parametrize("interface_type", ["voice", "telephone"])
def test_a_call_cannot_delegate_outside_its_targets(interface_type: str) -> None:
    target, _, error = resolve_delegation_target(
        _context(interface_type), "browser_profile"
    )

    assert target is None
    assert error is not None
    assert "only to default_assistant" in error.get_text()


def test_a_call_can_delegate_to_a_named_target() -> None:
    target, source, error = resolve_delegation_target(
        _context("voice"), "default_assistant"
    )

    assert error is None
    assert target is not None
    assert source == "default_assistant"


def test_chat_is_not_limited_by_the_call_targets() -> None:
    target, _, error = resolve_delegation_target(_context("web"), "browser_profile")

    assert error is None
    assert target is not None


def test_a_turn_delegated_from_a_call_can_delegate_onward() -> None:
    target, _, error = resolve_delegation_target(
        _context("telephone", subconversation_id="sub-1"), "browser_profile"
    )

    assert error is None
    assert target is not None
