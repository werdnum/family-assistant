"""What an ``update_automation`` call changes, as the reviewer and approver see it.

The tool restates a whole section to change one line of it. These tests check
that the change computed from the stored automation is exactly that line, that
it says how the stored version was reviewed, and that the delegated "please
make that change" review is given both the change and the question the person
answered.
"""

from dataclasses import replace
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from family_assistant.llm.messages import UserMessage
from family_assistant.security.taint import (
    InMemoryTurnTaintTracker,
    SinkClass,
    SourceTrustTier,
    TaintSource,
    TaintSourceType,
    TurnTaintState,
)
from family_assistant.services.tool_call_review import (
    ToolCallReviewConstraints,
    ToolCallReviewInput,
    ToolCallReviewVerdict,
    TriggerReviewInput,
    assemble_tool_call_review_messages,
)
from family_assistant.storage.database import Database
from family_assistant.tools.automation_change import (
    describe_automation_update,
    describe_stored_definition_change,
)
from family_assistant.tools.automations import create_automation_tool
from family_assistant.tools.catalog import LOCAL_TOOL_DESCRIPTORS
from family_assistant.tools.confirmation import render_tool_confirmation
from family_assistant.tools.types import ToolArgumentValue, ToolExecutionContext

_DESCRIPTORS = {descriptor.name: descriptor for descriptor in LOCAL_TOOL_DESCRIPTORS}
_INSTRUCTION = "\n".join([
    "Read the note 'Task hygiene'.",
    "List open tasks with limit=100.",
    "Close any task the note says is stale.",
    "Report what you closed.",
])
_UPDATED_INSTRUCTION = _INSTRUCTION.replace("limit=100", "limit=200")
_QUESTION = (
    "That's a one-line change to the automation (limit=100 to limit=200). "
    "Should I make it?"
)


def _exec_context(
    db_ctx: Database, *, tracker: InMemoryTurnTaintTracker | None
) -> ToolExecutionContext:
    return ToolExecutionContext(
        interface_type="web",
        conversation_id="test_conv",
        user_name="test_user",
        turn_id="test_turn",
        db_context=db_ctx,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
        taint_tracker=tracker,
    )


def _tainted_tracker() -> InMemoryTurnTaintTracker:
    return InMemoryTurnTaintTracker(
        TurnTaintState.empty().add_source(
            TaintSource(
                source_type=TaintSourceType.EMAIL,
                source_id="msg-1",
                tier=SourceTrustTier.UNKNOWN_EXTERNAL,
                labels=frozenset(),
                reason="Summarize this email.",
            )
        )
    )


async def _create(
    db_engine: AsyncEngine, *, tracker: InMemoryTurnTaintTracker | None
) -> int:
    result = await create_automation_tool(
        exec_context=_exec_context(Database(engine=db_engine), tracker=tracker),
        name="Close stale tasks",
        automation_type="schedule",
        trigger_config={"recurrence_rule": "FREQ=DAILY"},
        action_type="wake_llm",
        action_config={"instruction": _INSTRUCTION},
    )
    data = result.get_data()
    assert isinstance(data, dict), result.get_text()
    automation_id = data["id"]
    assert isinstance(automation_id, int)
    return automation_id


def _update_arguments(automation_id: int) -> dict[str, ToolArgumentValue]:
    return {
        "automation_id": automation_id,
        "automation_type": "schedule",
        "action_config": {"instruction": _UPDATED_INSTRUCTION},
    }


@pytest.mark.asyncio
async def test_a_one_line_edit_is_described_as_that_line(
    db_engine: AsyncEngine,
) -> None:
    automation_id = await _create(db_engine, tracker=InMemoryTurnTaintTracker())

    change = await describe_automation_update(
        Database(engine=db_engine), _update_arguments(automation_id)
    )

    assert change is not None
    assert change.subject == (
        f'schedule automation {automation_id} ("Close stale tasks")'
    )
    assert change.stored_status == "clean at creation"
    assert len(change.field_diffs) == 1
    changed = [
        line
        for line in change.diff_text.splitlines()
        if line[:1] in {"-", "+"} and line[:3] not in {"---", "+++"}
    ]
    assert changed == [
        "-List open tasks with limit=100.",
        "+List open tasks with limit=200.",
    ]


@pytest.mark.asyncio
async def test_an_unreviewed_stored_version_says_so(db_engine: AsyncEngine) -> None:
    automation_id = await _create(db_engine, tracker=_tainted_tracker())

    change = await describe_automation_update(
        Database(engine=db_engine), _update_arguments(automation_id)
    )

    assert change is not None
    assert change.stored_status.startswith("unreviewed")


@pytest.mark.asyncio
async def test_an_unchanged_field_restated_in_full_is_not_a_change(
    db_engine: AsyncEngine,
) -> None:
    automation_id = await _create(db_engine, tracker=InMemoryTurnTaintTracker())

    change = await describe_automation_update(
        Database(engine=db_engine),
        {
            "automation_id": automation_id,
            "automation_type": "schedule",
            "action_config": {"instruction": _INSTRUCTION},
            "trigger_config": {"recurrence_rule": "FREQ=WEEKLY"},
        },
    )

    assert change is not None
    assert "action_config" not in change.diff_text
    assert "+FREQ=WEEKLY" in change.diff_text


@pytest.mark.asyncio
async def test_changing_action_type_is_included_in_diff(
    db_engine: AsyncEngine,
) -> None:
    automation_id = await _create(db_engine, tracker=InMemoryTurnTaintTracker())

    change = await describe_automation_update(
        Database(engine=db_engine),
        {
            "automation_id": automation_id,
            "automation_type": "schedule",
            "action_type": "script",
            "action_config": {"script_code": "x = 1\n"},
        },
    )

    assert change is not None
    assert "-wake_llm" in change.diff_text
    assert "+script" in change.diff_text


@pytest.mark.asyncio
async def test_a_missing_automation_has_no_change(db_engine: AsyncEngine) -> None:
    assert (
        await describe_automation_update(
            Database(engine=db_engine), _update_arguments(999_999)
        )
        is None
    )


@pytest.mark.asyncio
async def test_only_update_automation_is_described(db_engine: AsyncEngine) -> None:
    automation_id = await _create(db_engine, tracker=InMemoryTurnTaintTracker())
    db = Database(engine=db_engine)

    assert (
        await describe_stored_definition_change(
            _DESCRIPTORS["delete_automation"],
            db,
            _update_arguments(automation_id),
        )
        is None
    )
    assert (
        await describe_stored_definition_change(
            _DESCRIPTORS["update_automation"],
            db,
            _update_arguments(automation_id),
        )
        is not None
    )


@pytest.mark.asyncio
async def test_the_approval_prompt_shows_the_diff(db_engine: AsyncEngine) -> None:
    automation_id = await _create(db_engine, tracker=InMemoryTurnTaintTracker())
    db = Database(engine=db_engine)

    prompt = await render_tool_confirmation(
        "update_automation",
        _update_arguments(automation_id),
        _exec_context(db, tracker=None),
    )

    assert f"schedule automation {automation_id}" in prompt
    assert "+List open tasks with limit=200." in prompt
    # Not the JSON-escaped whole instruction.
    assert "\\n" not in prompt


@pytest.mark.asyncio
async def test_the_approval_prompt_for_a_missing_automation_lists_the_arguments(
    db_engine: AsyncEngine,
) -> None:
    prompt = await render_tool_confirmation(
        "update_automation",
        _update_arguments(999_999),
        _exec_context(Database(engine=db_engine), tracker=None),
    )

    assert "999999" in prompt
    assert "limit=200" in prompt


@pytest.mark.asyncio
async def test_delegated_please_make_that_change_review_has_its_context(
    db_engine: AsyncEngine,
) -> None:
    """The 2026-12-11 case: the review is given the question and the change.

    The update runs in a delegated turn whose brief was composed on a tainted
    turn; the person's whole request is "Please make that change". The
    reviewer is shown the assistant's question as the reply the person
    answered, and the one-line diff against a reviewed stored version, and is
    told to judge the change.
    """
    automation_id = await _create(db_engine, tracker=InMemoryTurnTaintTracker())
    descriptor = _DESCRIPTORS["update_automation"]
    arguments = _update_arguments(automation_id)
    change = await describe_stored_definition_change(
        descriptor, Database(engine=db_engine), arguments
    )
    assert change is not None
    tainted = _tainted_tracker().snapshot()

    review_input = ToolCallReviewInput(
        messages=[UserMessage(content="Update the automation as agreed.")],
        descriptor=descriptor,
        arguments=arguments,
        sink_class=SinkClass.EXECUTABLE_PERSISTENCE,
        taint_state=tainted,
        policy_contexts=[],
        trigger=TriggerReviewInput(
            trigger_type="delegation_request",
            active_request_role="user",
            started_by="delegation",
            definition="Change limit=100 to limit=200 in automation.",
            definition_taint_metadata=tainted.to_metadata(),
            payload_present=False,
            originating_request="Please make that change",
            originating_request_taint_metadata=TurnTaintState.empty().to_metadata(),
            answered_reply=_QUESTION,
        ),
        stored_definition_change=change,
    )
    messages = assemble_tool_call_review_messages(
        review_input,
        ToolCallReviewConstraints(
            available_verdicts=frozenset(ToolCallReviewVerdict),
            fallback_verdict=ToolCallReviewVerdict.CONFIRM,
        ),
    )
    system, prompt = (str(message.content) for message in messages)

    assert "<user_answered_reply>" in prompt
    assert prompt.index(_QUESTION) < prompt.index("Please make that change")
    assert "<stored_definition_change>" in prompt
    assert "Stored version: clean at creation" in prompt
    assert "+List open tasks with limit=200." in prompt
    assert "judge the change it makes" in system

    unanswered = replace(
        review_input,
        trigger=replace(
            review_input.trigger,  # pyright: ignore[reportArgumentType]
            originating_request_taint_metadata=tainted.to_metadata(),
        ),
    )
    unanswered_prompt = str(
        assemble_tool_call_review_messages(
            unanswered,
            ToolCallReviewConstraints(
                available_verdicts=frozenset(ToolCallReviewVerdict),
                fallback_verdict=ToolCallReviewVerdict.CONFIRM,
            ),
        )[1].content
    )
    assert _QUESTION not in unanswered_prompt
