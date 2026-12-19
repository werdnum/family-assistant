"""Resolves per-task decision model clients and manages their lifecycle.

Each decision task (routing, history relevance, search filters, continue
selection, camera frames, scripting) can target its own provider and model, or
inherit the deployment's default under ``decision_model``. Tasks resolving to
the same ``(provider, model, base_url, api_key)`` share a single underlying
client instance whose HTTP timeout covers the longest task using it.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from family_assistant.config_models import (
    ALL_DECISION_TASKS,
    CameraFrameJudgeConfig,
    DecisionFilterConfig,
    DecisionProvider,
    DecisionTask,
    DecisionTaskConfig,
    ResolvedDecisionTarget,
)
from family_assistant.llm.gemini_decisions import GeminiDecisionClient
from family_assistant.llm.typesafe import TYPESAFE_BASE_URL, JevClient

if TYPE_CHECKING:
    from collections.abc import Mapping

    from family_assistant.config_models import AppConfig
    from family_assistant.llm.decisions import DecisionModelClient

logger = logging.getLogger(__name__)

__all__ = ["DecisionModels", "create_decision_models"]

_TargetKey = tuple[DecisionProvider, str, str | None, str]


class DecisionModels:
    """Resolved decision model clients by task, sharing one client per unique target."""

    def __init__(
        self, clients_by_task: Mapping[DecisionTask, DecisionModelClient]
    ) -> None:
        self._by_task: dict[DecisionTask, DecisionModelClient] = dict(clients_by_task)

    def for_task(self, task: DecisionTask) -> DecisionModelClient | None:
        return self._by_task.get(task)

    @classmethod
    def single(cls, client: DecisionModelClient | None) -> DecisionModels:
        """Bind *client* to every decision task (handy for tests and overrides)."""
        if client is None:
            return cls({})
        return cls(dict.fromkeys(ALL_DECISION_TASKS, client))

    async def close(self) -> None:
        """Close each distinct underlying client once."""
        seen: set[int] = set()
        first_error: Exception | None = None
        for client in self._by_task.values():
            if id(client) in seen:
                continue
            seen.add(id(client))
            try:
                await client.close()
            except Exception as error:
                logger.exception("Error closing decision model client")
                if first_error is None:
                    first_error = error
        if first_error is not None:
            raise first_error


def _target_key(target: ResolvedDecisionTarget) -> _TargetKey:
    base_url = (
        target.base_url or TYPESAFE_BASE_URL
        if target.provider == "typesafe"
        else target.base_url
    )
    return (
        target.provider,
        target.model,
        base_url,
        target.api_key.get_secret_value(),
    )


def _build_client(
    target: ResolvedDecisionTarget, *, timeout_seconds: float
) -> DecisionModelClient:
    api_key = target.api_key.get_secret_value()
    if target.provider == "typesafe":
        return JevClient(
            api_key=api_key,
            model=target.model,
            timeout_seconds=timeout_seconds,
            base_url=target.base_url or TYPESAFE_BASE_URL,
        )
    return GeminiDecisionClient(
        api_key=api_key,
        model=target.model,
        timeout_seconds=timeout_seconds,
        base_url=target.base_url,
    )


def _warn_if_explicitly_configured_without_key(
    config: AppConfig, task: DecisionTask
) -> None:
    dm = config.decision_model
    task_cfg = dm.task_config(task)
    if isinstance(task_cfg, DecisionTaskConfig) and not task_cfg.enabled:
        return
    if (
        isinstance(task_cfg, (DecisionFilterConfig, CameraFrameJudgeConfig))
        and task_cfg.mode == "off"
    ):
        return
    explicit_provider = task_cfg.provider or dm.provider
    if explicit_provider is not None:
        env_var = (
            "TYPESAFE_API_KEY" if explicit_provider == "typesafe" else "GEMINI_API_KEY"
        )
        logger.warning(
            "Decision model provider '%s' configured for task '%s' but no API "
            "key (%s or decision_model.api_key) is set; task disabled.",
            explicit_provider,
            task,
            env_var,
        )


def create_decision_models(config: AppConfig) -> DecisionModels:
    """Build and deduplicate decision model clients for every configured task."""
    resolved_by_task: dict[DecisionTask, ResolvedDecisionTarget] = {}
    timeouts_by_key: dict[_TargetKey, float] = {}
    targets_by_key: dict[_TargetKey, ResolvedDecisionTarget] = {}

    for task in ALL_DECISION_TASKS:
        target = config.resolve_decision_target(task)
        if target is None:
            _warn_if_explicitly_configured_without_key(config, task)
            continue
        resolved_by_task[task] = target
        key = _target_key(target)
        targets_by_key[key] = target
        task_timeout = config.decision_model.task_timeout_seconds(task)
        # Callers enforce their own budgets; the shared transport must not cut
        # the longest task sharing this client short.
        previous = timeouts_by_key.get(key, 0.0)
        timeouts_by_key[key] = max(previous, task_timeout)

    clients_by_key: dict[_TargetKey, DecisionModelClient] = {}
    for key, target in targets_by_key.items():
        logger.info(
            "Decision model enabled: provider=%s model=%s.",
            target.provider,
            target.model,
        )
        clients_by_key[key] = _build_client(
            target, timeout_seconds=timeouts_by_key[key]
        )

    return DecisionModels({
        task: clients_by_key[_target_key(target)]
        for task, target in resolved_by_task.items()
    })
