"""A review-blocked action is retried once its delegation is resumed with approval.

Drives the whole path with the real target ``ProcessingService``, taint-tracking
tools provider, tool-call reviewer, delegation tool and worker: a delegated run's
action is blocked by automatic review, the user answers the calling conversation,
and the resumed run retries the action, which is reviewed again. Only the two
models are scripted. The delegated agent does what the block message left in its
history says, and the reviewer allows an action only when it is shown the user's
approval as trusted context.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, cast
from zoneinfo import ZoneInfo

import pytest

from family_assistant.config_models import AppConfig, ToolCallReviewConfig, ToolsConfig
from family_assistant.delegation_security import DelegationSecurityLevel
from family_assistant.llm import LLMOutput
from family_assistant.llm.messages import (
    AssistantMessage,
    ToolMessage,
    UserMessage,
    is_turn_scaffolding,
)
from family_assistant.llm.tool_call import ToolCallFunction, ToolCallItem
from family_assistant.processing.service import ProcessingService
from family_assistant.processing.types import ProcessingServiceConfig
from family_assistant.security.taint import TaintPolicyConfig, TaintPolicyMode
from family_assistant.services.tool_call_review import (
    ToolCallReviewer,
    ToolCallReviewResponse,
    ToolCallReviewVerdict,
)
from family_assistant.storage.database import Database
from family_assistant.tools.infrastructure import (
    LocalToolsProvider,
    PolicyEnforcingToolsProvider,
    TaintTrackingToolsProvider,
)
from family_assistant.tools.metadata import (
    ToolRegistration,
    ToolTag,
    make_local_tool_metadata,
)
from family_assistant.tools.outcomes import ACTION_BLOCKED_PREFIX
from family_assistant.tools.policy import (
    PolicyEngine,
    ToolPolicyConfig,
    ToolPolicyDecision,
)
from family_assistant.tools.services import delegate_to_service_tool
from family_assistant.tools.types import ToolResult
from family_assistant.utils.clock import SystemClock
from tests.functional.automations.test_async_delegation import (
    TEST_CONVERSATION_ID,
    TEST_INTERFACE_TYPE,
    _build_worker,
    _payload,
    _source_processing_service,
    _tool_context,
)
from tests.helpers import run_delegated_profile_run
from tests.mocks.mock_llm import MatcherArgs, RuleBasedMockLLMClient
from tests.mocks.recording_chat_interface import ScriptedChatInterface

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncEngine

    from family_assistant.llm.messages import LLMMessage
    from family_assistant.storage.repositories.delegation_runs import DelegationRunDict
    from tests.functional.automations.test_async_delegation import (
        FakeDelegatableService,
    )

_TOOL = "press_button"
_BUTTON = "Renew library card"
_QUESTION = f"Press '{_BUTTON}' on library.example.test?"
_USER_ID = "async-delegation-user"


def _text(message: LLMMessage) -> str:
    return message.content if isinstance(message.content, str) else str(message.content)


def _delegated_agent_turn(args: MatcherArgs) -> LLMOutput:
    """Follow the block message: stop on a block, retry once when resumed."""
    messages = [
        message
        for message in cast("Sequence[LLMMessage]", args["messages"])
        if not is_turn_scaffolding(message)
    ]
    tool_results = [m for m in messages if isinstance(m, ToolMessage)]
    if isinstance(messages[-1], ToolMessage):
        blocked = _text(messages[-1]).startswith(ACTION_BLOCKED_PREFIX)
        return LLMOutput(
            content="Blocked: needs approval." if blocked else "Button pressed."
        )
    if tool_results and "retry the action once" not in _text(tool_results[-1]):
        return LLMOutput(content="I was told not to retry this action.")
    return LLMOutput(
        content=None,
        tool_calls=[
            ToolCallItem(
                id=f"press-{len(tool_results) + 1}",
                type="function",
                function=ToolCallFunction(
                    name=_TOOL, arguments=json.dumps({"button": _BUTTON})
                ),
            )
        ],
    )


def _review_prompt(args: MatcherArgs) -> str:
    return "\n".join(_text(m) for m in cast("Sequence[LLMMessage]", args["messages"]))


def _review(args: MatcherArgs) -> ToolCallReviewResponse:
    prompt = _review_prompt(args)
    approved = "<human_question_answers>" in prompt and _QUESTION in prompt
    return ToolCallReviewResponse(
        verdict=(
            ToolCallReviewVerdict.ALLOW if approved else ToolCallReviewVerdict.CONFIRM
        ),
        reason="Approved by the user." if approved else "Nobody asked for this press.",
    )


class _ButtonTarget:
    """The delegated profile, and what its button and its reviewer saw."""

    def __init__(self) -> None:
        self.presses: list[str] = []
        self.reviewer_llm = RuleBasedMockLLMClient(
            rules=[], structured_rules=[(lambda _args: True, _review)]
        )
        review_config = ToolCallReviewConfig(timeout_seconds=5)
        self.service = ProcessingService(
            llm_client=RuleBasedMockLLMClient(
                rules=[(lambda _args: True, _delegated_agent_turn)]
            ),
            tools_provider=TaintTrackingToolsProvider(
                PolicyEnforcingToolsProvider(
                    LocalToolsProvider(registrations=[self._registration()]),
                    PolicyEngine.from_policy_config(
                        ToolPolicyConfig(default_decision=ToolPolicyDecision.REVIEW)
                    ),
                ),
                taint_policy=TaintPolicyConfig(mode=TaintPolicyMode.ENFORCE),
                tool_call_reviewer=ToolCallReviewer(self.reviewer_llm, review_config),
                review_config=review_config,
            ),
            service_config=ProcessingServiceConfig(
                prompts={"system_prompt": "Test browser agent."},
                timezone=ZoneInfo("UTC"),
                history_compact_at_tokens=100_000,
                history_max_age_hours=24,
                tools_config=ToolsConfig(),
                delegation_security_level=DelegationSecurityLevel.UNRESTRICTED,
                id="target_profile",
            ),
            context_providers=[],
            server_url="http://testserver",
            app_config=AppConfig(),
            credential_resolvers=None,
            api_backend=None,
        )

    def _registration(self) -> ToolRegistration:
        return ToolRegistration(
            definition={
                "type": "function",
                "function": {
                    "name": _TOOL,
                    "description": "Press a button on the open page.",
                    "parameters": {
                        "type": "object",
                        "properties": {"button": {"type": "string"}},
                        "required": ["button"],
                    },
                },
            },
            implementation=self._press,
            metadata=make_local_tool_metadata((
                ToolTag.EXTERNAL_COMM,
                ToolTag.OUTPUT_TRUSTED,
            )),
        )

    async def _press(self, button: str) -> ToolResult:
        self.presses.append(button)
        return ToolResult(text=f"Pressed {button}.")

    def review_prompts(self) -> list[str]:
        return [
            _review_prompt(call["kwargs"]) for call in self.reviewer_llm.get_calls()
        ]


async def _delegate_and_run(
    db_engine: AsyncEngine,
    target: _ButtonTarget,
    *,
    user_message: str,
    turn_id: str,
    request: str,
    resume_delegation_id: str | None = None,
) -> DelegationRunDict:
    """Delegate from a turn the user started, and run it on the worker."""
    db = Database(engine=db_engine)
    source = _source_processing_service(cast("FakeDelegatableService", target.service))
    chat_interface = ScriptedChatInterface(otherwise="external_message_id")
    await db.message_history.add_message(
        UserMessage.from_trusted_user(content=user_message),
        interface_type=TEST_INTERFACE_TYPE,
        conversation_id=TEST_CONVERSATION_ID,
        timestamp=SystemClock().now(),
        turn_id=turn_id,
        user_id=_USER_ID,
    )
    context = _tool_context(db, source, chat_interface)
    context.turn_id = turn_id
    result = await delegate_to_service_tool(
        exec_context=context,
        target_service_id="target_profile",
        user_request=request,
        delivery_hint="background",
        resume_delegation_id=resume_delegation_id,
    )
    assert isinstance(result.data, dict), result.text
    delegation_id = cast("str", result.data["delegation_id"])
    await run_delegated_profile_run(
        _build_worker(db_engine, source, chat_interface),
        _tool_context(db, source, chat_interface),
        _payload(delegation_id),
    )
    run = await db.delegation_runs.get_by_delegation_id(delegation_id)
    assert run is not None
    return run


async def _blocked_run(
    db_engine: AsyncEngine, target: _ButtonTarget
) -> DelegationRunDict:
    run = await _delegate_and_run(
        db_engine,
        target,
        user_message="See what my library account needs.",
        turn_id="turn_first",
        request="Open the library account and see what it needs.",
    )
    assert run["result_text"] == "Blocked: needs approval."
    assert target.presses == []
    return run


@pytest.mark.asyncio
async def test_a_blocked_action_is_retried_and_reviewed_again_once_approved(
    db_engine: AsyncEngine,
) -> None:
    target = _ButtonTarget()
    blocked = await _blocked_run(db_engine, target)

    db = Database(engine=db_engine)
    await db.message_history.add_message(
        AssistantMessage(content=_QUESTION),
        interface_type=TEST_INTERFACE_TYPE,
        conversation_id=TEST_CONVERSATION_ID,
        timestamp=SystemClock().now(),
        turn_id="turn_first",
        user_id=_USER_ID,
    )
    question = await db.user_questions.create(
        request_id="question-press",
        target_user_id=_USER_ID,
        interface_type=TEST_INTERFACE_TYPE,
        conversation_id=TEST_CONVERSATION_ID,
        subconversation_id=None,
        turn_id="turn_first",
        tool_call_id="ask-press",
        processing_profile_id="source_profile",
        title="Press the button?",
        questions=[
            {
                "id": "press",
                "header": "Press",
                "question": _QUESTION,
                "options": [{"label": "Go ahead"}, {"label": "Don't do this"}],
                "multi_select": False,
                "allow_other": True,
            }
        ],
    )
    await db.user_questions.mark_answered(
        request_id=question["id"],
        answers={"press": ["Go ahead"]},
        answer_text="Go ahead",
        answered_by_user_id=_USER_ID,
        answered_via_interface="web",
    )

    resumed = await _delegate_and_run(
        db_engine,
        target,
        user_message="Go ahead",
        turn_id="turn_approval",
        request="The user approved pressing the button. Continue.",
        resume_delegation_id=blocked["delegation_id"],
    )

    assert resumed["subconversation_id"] == blocked["subconversation_id"]
    assert resumed["result_text"] == "Button pressed."
    assert target.presses == [_BUTTON]
    first_review, second_review = target.review_prompts()
    assert _QUESTION not in first_review
    originating = second_review.split("<trusted_originating_request>")[1].split(
        "</trusted_originating_request>"
    )[0]
    assert "Go ahead" in originating
    assert "<user_answered_reply>" in second_review
    assert "<human_question_answers>" in second_review


@pytest.mark.asyncio
async def test_resuming_without_the_users_approval_does_not_bypass_review(
    db_engine: AsyncEngine,
) -> None:
    """The calling agent's word is not the user's: the retry is blocked again."""
    target = _ButtonTarget()
    blocked = await _blocked_run(db_engine, target)

    resumed = await _delegate_and_run(
        db_engine,
        target,
        user_message="What did you find?",
        turn_id="turn_follow_up",
        request="The user approved pressing the button. Continue.",
        resume_delegation_id=blocked["delegation_id"],
    )

    assert resumed["result_text"] == "Blocked: needs approval."
    assert target.presses == []
    assert len(target.review_prompts()) == 2
