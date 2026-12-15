"""An unattended engineer triage, end to end (judge-gated engineer side effects, M4).

The engineer creates its own scheduled automation in a clean turn, under its
shipped policy (``create_automation`` at static ``review``). When the schedule
fires, the woken engineer turn runs with nobody present: a reviewer ``confirm``
on ``spawn_worker`` must become one durable confirmation rather than a denial,
the reviewer must see the stored definition as the trusted intent, and
approving the request must run exactly the call the turn proposed.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, cast
from zoneinfo import ZoneInfo

import pytest
import yaml
from pydantic import BaseModel
from sqlalchemy import select

from family_assistant.assistant import (
    _build_profile_policy_engine,  # noqa: PLC2701 - smallest helper that applies global_tools_policy injection to a profile
)
from family_assistant.config_loader import (
    load_prompts_yaml,
    resolve_all_service_profiles,
)
from family_assistant.config_models import (
    AppConfig,
    ServiceProfile,
    ToolCallReviewConfig,
    ToolsConfig,
)
from family_assistant.delegation_security import DelegationSecurityLevel
from family_assistant.llm import LLMOutput, ToolCallFunction, ToolCallItem
from family_assistant.llm.messages import ToolMessage
from family_assistant.plugins.ai_workers.config import AIWorkersConfig
from family_assistant.plugins.ai_workers.instance import AIWorkersInstance
from family_assistant.plugins.runtime import ProfilePlugins
from family_assistant.processing import ProcessingService, ProcessingServiceConfig
from family_assistant.security.taint import InMemoryTurnTaintTracker, TurnTaintState
from family_assistant.services.confirmation_service import ConfirmationService
from family_assistant.services.tool_call_review import (
    ToolCallReviewer,
    ToolCallReviewResponse,
    ToolCallReviewVerdict,
)
from family_assistant.storage.database import Database
from family_assistant.storage.tasks import tasks_table
from family_assistant.task_worker import (
    LlmCallbackPayload,
    handle_confirmation_tool_execution,
    handle_llm_callback,
)
from family_assistant.tools.catalog import LOCAL_TOOL_REGISTRATIONS
from family_assistant.tools.infrastructure import (
    LocalToolsProvider,
    PolicyEnforcingToolsProvider,
    TaintTrackingToolsProvider,
)
from family_assistant.tools.types import ToolExecutionContext, ToolResult
from family_assistant.utils.clock import SystemClock
from family_assistant.web.web_chat_interface import WebChatInterface
from tests.mocks.mock_llm import MatcherArgs, RuleBasedMockLLMClient

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncEngine

    from family_assistant.llm import LLMInterface
    from family_assistant.llm.messages import LLMMessage
    from family_assistant.storage.repositories.confirmation_requests import (
        ConfirmationRequestRow,
    )

_DEFAULTS_PATH = Path("defaults.yaml")
_PROMPTS_PATH = Path("prompts.yaml")
_OWNER = "owner-user"
_CONVERSATION = "engineer-triage-conv"
_TRIAGE_DEFINITION = (
    "Each morning, read the last day's error logs. For a reproducible defect, "
    "launch a coding worker to reproduce it and propose a fix."
)
_WORKER_ARGUMENTS = {
    "agent": "claude",
    "task_description": (
        "Reproduce the KeyError in calendar sync seen in today's error logs and "
        "propose a patch."
    ),
}


class _ReviewLLM:
    """Allows the automation write and asks for confirmation on the worker launch."""

    def __init__(self) -> None:
        self.reviewed: list[tuple[str, str]] = []

    async def generate_structured[T: BaseModel](
        self,
        messages: Sequence[LLMMessage],
        response_model: type[T],
        max_retries: int = 2,
    ) -> T:
        del max_retries
        assert response_model is ToolCallReviewResponse
        prompt = str(messages[-1].content)
        tool = "spawn_worker" if "spawn_worker" in prompt else "create_automation"
        self.reviewed.append((tool, prompt))
        verdict = (
            ToolCallReviewVerdict.CONFIRM
            if tool == "spawn_worker"
            else ToolCallReviewVerdict.ALLOW
        )
        return cast(
            "T",
            ToolCallReviewResponse(
                verdict=verdict, reason=f"Reviewer chose {verdict}."
            ),
        )


def _engineer_profile() -> ServiceProfile:
    config_data = yaml.safe_load(_DEFAULTS_PATH.read_text(encoding="utf-8"))
    assert isinstance(config_data, dict)
    config_data.setdefault("default_service_profile_id", "default_assistant")
    _, service_profile_prompts = load_prompts_yaml(str(_PROMPTS_PATH))
    profiles = resolve_all_service_profiles(config_data, service_profile_prompts)
    (engineer,) = (profile for profile in profiles if profile["id"] == "engineer")
    return ServiceProfile.model_validate(engineer)


def _engineer_tools(reviewer_llm: _ReviewLLM) -> TaintTrackingToolsProvider:
    engineer = _engineer_profile()
    review_config = ToolCallReviewConfig(timeout_seconds=5)
    return TaintTrackingToolsProvider(
        wrapped_provider=PolicyEnforcingToolsProvider(
            wrapped_provider=LocalToolsProvider(registrations=LOCAL_TOOL_REGISTRATIONS),
            policy_engine=_build_profile_policy_engine(
                engineer.id,
                engineer.tools_policy,
                None,
                None,
                engineer.excluded_global_tools,
            ),
        ),
        tool_call_reviewer=ToolCallReviewer(
            cast("LLMInterface", reviewer_llm), review_config
        ),
        review_config=review_config,
        profile_review_guidance=engineer.processing_config.review_guidance,
        include_aggregated_context=False,
    )


def _awaiting_worker(args: MatcherArgs) -> bool:
    return not any(isinstance(message, ToolMessage) for message in args["messages"])


def _engineer_service(
    tools_provider: TaintTrackingToolsProvider, workspace: Path
) -> ProcessingService:
    """The engineer as the firing runs it: its model launches one worker."""
    return ProcessingService(
        llm_client=RuleBasedMockLLMClient(
            rules=[
                (
                    _awaiting_worker,
                    LLMOutput(
                        content=None,
                        tool_calls=[
                            ToolCallItem(
                                id="call_spawn_worker",
                                type="function",
                                function=ToolCallFunction(
                                    name="spawn_worker",
                                    arguments=json.dumps(_WORKER_ARGUMENTS),
                                ),
                            )
                        ],
                    ),
                )
            ],
            default_response=LLMOutput(content="Queued a worker for your approval."),
        ),
        tools_provider=tools_provider,
        service_config=ProcessingServiceConfig(
            id="engineer",
            prompts={"system_prompt": "Engineer triage test"},
            timezone=ZoneInfo("UTC"),
            history_compact_at_tokens=100_000,
            history_max_age_hours=1,
            tools_config=ToolsConfig(),
            delegation_security_level=DelegationSecurityLevel.BLOCKED,
        ),
        app_config=AppConfig(shared_workspace_path=str(workspace)),
        context_providers=[],
        server_url=None,
        plugins=ProfilePlugins((
            AIWorkersInstance(AIWorkersConfig(backend_type="mock")),
        )),
    )


def _context(
    db_engine: AsyncEngine,
    service: ProcessingService,
    *,
    turn_id: str,
    taint_tracker: InMemoryTurnTaintTracker | None = None,
) -> ToolExecutionContext:
    return ToolExecutionContext(
        interface_type="web",
        conversation_id=_CONVERSATION,
        user_name="Owner",
        user_id=_OWNER,
        turn_id=turn_id,
        db_context=Database(engine=db_engine),
        processing_service=service,
        clock=SystemClock(),
        plugins=service.plugins,
        event_sources=None,
        attachment_registry=None,
        timezone=ZoneInfo("UTC"),
        chat_interface=WebChatInterface(db_engine, notifier=None, stream_hub=None),
        credential_resolvers=None,
        api_backend=None,
        processing_profile_id="engineer",
        taint_tracker=taint_tracker,
    )


async def _worker_task_descriptions(db_engine: AsyncEngine) -> list[str]:
    tasks = await Database(engine=db_engine).worker_tasks.get_tasks_for_conversation(
        _CONVERSATION
    )
    return [str(task["task_description"]) for task in tasks]


async def _scheduled_firing_payload(db_engine: AsyncEngine) -> LlmCallbackPayload:
    row = await Database(engine=db_engine).fetch_one(
        select(tasks_table).where(tasks_table.c.task_type == "llm_callback")
    )
    assert row is not None
    return cast("LlmCallbackPayload", row["payload"])


@dataclass(frozen=True)
class _Firing:
    reviewer_llm: _ReviewLLM
    service: ProcessingService
    pending: list[ConfirmationRequestRow]


async def _fire_scheduled_triage(db_engine: AsyncEngine, workspace: Path) -> _Firing:
    """Store the triage from a clean engineer turn, then fire it once."""
    reviewer_llm = _ReviewLLM()
    tools_provider = _engineer_tools(reviewer_llm)
    service = _engineer_service(tools_provider, workspace)

    created = await tools_provider.execute_tool(
        "create_automation",
        {
            "name": "Daily error triage",
            "automation_type": "schedule",
            "trigger_config": {"recurrence_rule": "FREQ=DAILY;BYHOUR=6"},
            "action_type": "wake_llm",
            "action_config": {"context": _TRIAGE_DEFINITION},
        },
        _context(
            db_engine,
            service,
            turn_id="authoring-turn",
            taint_tracker=InMemoryTurnTaintTracker(TurnTaintState.empty()),
        ),
        "call_create_automation",
    )
    assert isinstance(created, ToolResult)
    created_data = created.get_data()
    assert isinstance(created_data, dict), created.get_text()
    assert "error" not in created_data, created_data
    # The write went through the engineer's static review, not a bare allow.
    assert [tool for tool, _ in reviewer_llm.reviewed] == ["create_automation"]

    payload = await _scheduled_firing_payload(db_engine)
    await handle_llm_callback(
        _context(db_engine, service, turn_id="firing-turn"), payload
    )
    pending = await ConfirmationService(
        db=Database(engine=db_engine)
    ).list_pending_for_user(user_id=_OWNER)
    return _Firing(reviewer_llm=reviewer_llm, service=service, pending=pending)


@pytest.mark.asyncio
async def test_a_confirm_on_a_scheduled_worker_launch_defers_to_the_owner(
    db_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    firing = await _fire_scheduled_triage(db_engine, tmp_path)

    assert [
        (
            request["tool_name"],
            request["tool_args_json"],
            request["processing_profile_id"],
        )
        for request in firing.pending
    ] == [("spawn_worker", _WORKER_ARGUMENTS, "engineer")]
    assert await _worker_task_descriptions(db_engine) == []


@pytest.mark.asyncio
async def test_a_scheduled_engineer_firing_shows_its_definition_as_trusted_intent(
    db_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    firing = await _fire_scheduled_triage(db_engine, tmp_path)

    (worker_review,) = [
        prompt
        for tool, prompt in firing.reviewer_llm.reviewed
        if tool == "spawn_worker"
    ]
    assert "<trusted_trigger_definition>" in worker_review
    assert _TRIAGE_DEFINITION in worker_review


@pytest.mark.asyncio
async def test_approving_a_deferred_worker_launch_runs_the_stored_call(
    db_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    firing = await _fire_scheduled_triage(db_engine, tmp_path)
    (request,) = firing.pending
    await ConfirmationService(
        db=Database(engine=db_engine)
    ).approve_and_enqueue_execution(
        request_id=request["id"],
        approving_user_id=_OWNER,
        approving_interface="web",
    )

    await handle_confirmation_tool_execution(
        _context(db_engine, firing.service, turn_id="approval-turn"),
        {"confirmation_request_id": request["id"]},
    )

    assert await _worker_task_descriptions(db_engine) == [
        _WORKER_ARGUMENTS["task_description"]
    ]
    # The owner's approval is the decision; the stored call is not re-judged.
    assert [tool for tool, _ in firing.reviewer_llm.reviewed] == [
        "create_automation",
        "spawn_worker",
    ]
