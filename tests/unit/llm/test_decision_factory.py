"""Per-task decision model configuration, resolution, deduplication, and lifecycle."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from pydantic import SecretStr

from family_assistant.config_models import (
    ALL_DECISION_TASKS,
    AppConfig,
    CameraFrameJudgeConfig,
    DecisionFilterConfig,
    DecisionModelConfig,
    DecisionTaskConfig,
)
from family_assistant.llm.decision_factory import (
    DecisionModels,
    create_decision_models,
)
from family_assistant.llm.gemini_decisions import GeminiDecisionClient
from family_assistant.llm.typesafe import JevClient
from tests.mocks.fake_decision_model import FakeDecisionModelClient

if TYPE_CHECKING:
    import pytest


async def test_typesafe_api_key_alone_enables_jev_for_all_tasks_and_shares_one_client() -> (
    None
):
    config = AppConfig(typesafe_api_key=SecretStr("ts-key"))
    models = create_decision_models(config)
    try:
        clients = [models.for_task(task) for task in ALL_DECISION_TASKS]
        assert all(isinstance(client, JevClient) for client in clients)
        assert len({id(client) for client in clients}) == 1
        first = clients[0]
        assert first is not None
        assert first.provider == "typesafe"
        assert first.model == "jev-1.13.0"
    finally:
        await models.close()


async def test_gemini_api_key_alone_does_not_auto_enable_decision_models() -> None:
    config = AppConfig(gemini_api_key=SecretStr("gemini-key"))
    models = create_decision_models(config)
    try:
        assert all(models.for_task(task) is None for task in ALL_DECISION_TASKS)
    finally:
        await models.close()


async def test_google_provider_opt_in_reuses_gemini_api_key_and_defaults_to_decision_2() -> (
    None
):
    config = AppConfig(
        gemini_api_key=SecretStr("gemini-key"),
        decision_model=DecisionModelConfig(provider="google"),
    )
    models = create_decision_models(config)
    try:
        clients = [models.for_task(task) for task in ALL_DECISION_TASKS]
        assert all(isinstance(client, GeminiDecisionClient) for client in clients)
        assert len({id(client) for client in clients}) == 1
        first = clients[0]
        assert first is not None
        assert first.provider == "google"
        assert first.model == "gemini-decision-2"
    finally:
        await models.close()


async def test_per_task_provider_override_does_not_leak_default_model_or_url() -> None:
    config = AppConfig(
        typesafe_api_key=SecretStr("ts-key"),
        gemini_api_key=SecretStr("gemini-key"),
        decision_model=DecisionModelConfig(
            provider="typesafe",
            model="jev-1.13.0",
            base_url="https://custom.typesafe.example",
            camera_frames=CameraFrameJudgeConfig(provider="google"),
        ),
    )
    models = create_decision_models(config)
    try:
        camera_client = models.for_task("camera_frames")
        routing_client = models.for_task("model_routing")
        assert isinstance(camera_client, GeminiDecisionClient)
        assert camera_client.provider == "google"
        assert camera_client.model == "gemini-decision-2"
        assert isinstance(routing_client, JevClient)
        assert routing_client.provider == "typesafe"
        assert routing_client.model == "jev-1.13.0"
    finally:
        await models.close()


async def test_per_task_model_override_on_same_provider_creates_distinct_clients() -> (
    None
):
    config = AppConfig(
        gemini_api_key=SecretStr("gemini-key"),
        decision_model=DecisionModelConfig(
            provider="google",
            model="gemini-decision-2",
            model_routing=DecisionTaskConfig(model="gemini-decision-1"),
        ),
    )
    models = create_decision_models(config)
    try:
        routing = models.for_task("model_routing")
        search = models.for_task("calendar_search")
        docs = models.for_task("document_search")
        assert isinstance(routing, GeminiDecisionClient)
        assert routing.model == "gemini-decision-1"
        assert isinstance(search, GeminiDecisionClient)
        assert search.model == "gemini-decision-2"
        assert search is docs
        assert routing is not search
    finally:
        await models.close()


async def test_single_task_provider_without_default_enables_only_that_task() -> None:
    config = AppConfig(
        gemini_api_key=SecretStr("gemini-key"),
        decision_model=DecisionModelConfig(
            camera_frames=CameraFrameJudgeConfig(provider="google")
        ),
    )
    models = create_decision_models(config)
    try:
        assert isinstance(models.for_task("camera_frames"), GeminiDecisionClient)
        for task in ALL_DECISION_TASKS:
            if task != "camera_frames":
                assert models.for_task(task) is None
    finally:
        await models.close()


async def test_per_task_off_or_disabled_skips_client_creation() -> None:
    config = AppConfig(
        gemini_api_key=SecretStr("gemini-key"),
        decision_model=DecisionModelConfig(
            provider="google",
            model_routing=DecisionTaskConfig(enabled=False),
            camera_frames=CameraFrameJudgeConfig(mode="off"),
            calendar_search=DecisionFilterConfig(mode="off"),
            scripting=DecisionTaskConfig(enabled=False),
        ),
    )
    models = create_decision_models(config)
    try:
        assert models.for_task("model_routing") is None
        assert models.for_task("camera_frames") is None
        assert models.for_task("calendar_search") is None
        assert models.for_task("scripting") is None
        assert isinstance(models.for_task("document_search"), GeminiDecisionClient)
    finally:
        await models.close()


async def test_explicit_provider_without_api_key_warns_and_disables(
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = AppConfig(decision_model=DecisionModelConfig(provider="google"))
    with caplog.at_level(logging.WARNING):
        models = create_decision_models(config)
    try:
        assert all(models.for_task(task) is None for task in ALL_DECISION_TASKS)
    finally:
        await models.close()
    assert "GEMINI_API_KEY" in caplog.text


async def test_decision_models_close_closes_shared_client_once() -> None:
    shared = FakeDecisionModelClient()
    other = FakeDecisionModelClient(provider="google", model="gemini-decision-2")
    models = DecisionModels({
        "model_routing": shared,
        "calendar_search": shared,
        "camera_frames": other,
    })

    await models.close()

    assert shared.close_count == 1
    assert other.close_count == 1


def test_shipped_decision_filter_modes_and_thresholds() -> None:
    dm = DecisionModelConfig()
    assert dm.history_relevance.mode == "active"
    assert dm.history_relevance.threshold == 0.5
    assert dm.history_relevance.timeout_seconds == 1.0
    assert dm.document_search.mode == "active"
    assert dm.document_search.threshold == 0.5
    assert dm.document_search.timeout_seconds == 2.5
    assert dm.calendar_search.mode == "active"
    assert dm.continue_selection.mode == "active"
    assert dm.attachment_selection.mode == "active"
    assert dm.attachment_selection.threshold == 0.5
    assert dm.attachment_selection.timeout_seconds == 2.0
    assert dm.camera_frames.mode == "active"
    assert dm.calendar_duplicates.mode == "shadow"
    assert dm.calendar_duplicates.threshold == 0.6
