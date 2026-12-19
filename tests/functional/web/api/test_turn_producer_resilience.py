"""Resilience tests for the turn producer and WebChatInterface.

These cover review findings that the happy-path streaming tests don't:

* The producer task being cancelled mid-turn must still end the turn, so the
  ``TurnRecord`` never wedges at status='running' (pruning/eviction skip running
  turns).
* ``WebChatInterface.send_message`` must let a post-commit hub ``publish``
  failure propagate, instead of swallowing it and returning ``None`` (which
  would make a durably-saved message look like a failed send).

The fixtures reuse the shared ``app_fixture`` / ``api_test_client`` /
``api_mock_llm_client`` stack from ``tests/functional/web/conftest.py``.
"""

import asyncio
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine

from family_assistant.llm import LLMOutput
from family_assistant.llm.messages import MessageReasoningInfo, UserMessage
from family_assistant.security.taint import TurnTaintState
from family_assistant.services.turn_resumption import (
    TURN_RESUME_TASK_TYPE,
    TurnLeaseRegistry,
)
from family_assistant.storage import init_db
from family_assistant.storage.database import Database
from family_assistant.web.routers import chat_api
from family_assistant.web.web_chat_interface import WebChatInterface
from tests.helpers import wait_for_condition
from tests.mocks.mock_llm import RuleBasedMockLLMClient

if TYPE_CHECKING:
    from family_assistant.web.conversation_stream_hub import (
        ConversationStreamHub,
        StreamEvent,
    )


def _add_simple_llm_rule(
    mock_llm_client: RuleBasedMockLLMClient,
    *,
    prompt_marker: str,
    reply: str,
) -> None:
    """Reply ``reply`` whenever a user message contains ``prompt_marker``."""
    mock_llm_client.rules.append((
        lambda args: any(
            msg.role == "user" and prompt_marker in str(msg.content or "")
            for msg in args.get("messages", [])
        ),
        LLMOutput(
            content=reply,
            tool_calls=None,
            reasoning_info=MessageReasoningInfo(
                prompt_tokens=10, completion_tokens=10, total_tokens=20
            ),
        ),
    ))


async def test_producer_cancellation_ends_running_turn(
    app_fixture: FastAPI,
    api_test_client: AsyncClient,
    api_mock_llm_client: RuleBasedMockLLMClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling the producer task mid-turn must still end the turn.

    Without the CancelledError handler the TurnRecord stays status='running'
    forever (pruning/eviction skip running turns), so the conversation wedges.
    Gate the LLM so the producer is mid-flight, cancel its task, and assert the
    turn is no longer 'running' (a failed turn_ended was published).
    """
    user_prompt = "Cancel mid-turn"
    _add_simple_llm_rule(
        api_mock_llm_client, prompt_marker=user_prompt, reply="never sent"
    )

    started = asyncio.Event()
    release = asyncio.Event()
    original_generate = api_mock_llm_client.generate_response

    async def gated_generate(*args: object, **kwargs: object) -> LLMOutput:
        started.set()
        await release.wait()
        return await original_generate(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(api_mock_llm_client, "generate_response", gated_generate)

    turn_id = str(uuid.uuid4())
    conversation_id = f"conv_cancel_{uuid.uuid4().hex[:8]}"

    post_response = await api_test_client.post(
        "/api/v1/chat/turns",
        json={
            "turn_id": turn_id,
            "conversation_id": conversation_id,
            "prompt": user_prompt,
            "interface_type": "web",
        },
    )
    assert post_response.status_code == 200, post_response.text

    hub: ConversationStreamHub = app_fixture.state.conversation_stream_hub

    # Subscribe so we can observe the failed turn_ended the cancellation path
    # publishes.
    handle = await hub.subscribe(conversation_id, from_seq=0)

    await asyncio.wait_for(started.wait(), timeout=5.0)

    turn = hub.get_turn(conversation_id, turn_id)
    assert turn is not None
    assert turn.status == "running"

    producer_tasks = hub.get_active_producer_tasks(conversation_id)
    assert producer_tasks, "Expected an active producer task to cancel"
    # Cancel while the producer is parked on the gated LLM await. The cancel
    # interrupts that await directly; we deliberately do NOT release the gate
    # first (releasing would let the LLM run to completion and race the
    # cancellation, leaving a producer using a torn-down DB context).
    for task in producer_tasks:
        task.cancel()
    await asyncio.gather(*producer_tasks, return_exceptions=True)
    release.set()

    # The turn must no longer be running, and a failed turn_ended must have
    # been published to subscribers.
    turn = hub.get_turn(conversation_id, turn_id)
    assert turn is not None
    assert turn.status != "running"

    ended_events: list[StreamEvent] = []
    while not handle.queue.empty():
        ended_events.append(handle.queue.get_nowait())
    assert any(
        e.type == "turn_ended" and e.payload.get("status") == "failed"
        for e in ended_events
    ), f"Expected a failed turn_ended after cancellation, got {ended_events}"

    hub.unsubscribe(conversation_id, handle.queue)


async def test_send_message_propagates_publish_failure(
    db_engine: AsyncEngine,
) -> None:
    """A hub publish failure in send_message must surface, not return None.

    The publish runs AFTER the DB commit, so swallowing its exception would make
    a durably-saved message look like a failed send — callers would then resend
    or retry an already-approved confirmation, causing duplicate side effects.
    """

    class _FailingPublishHub:
        async def publish(self, *args: object, **kwargs: object) -> None:
            raise RuntimeError("hub publish exploded")

    ctx = Database(engine=db_engine)
    await init_db(db_engine)
    await ctx.init_vector_db()

    interface = WebChatInterface(
        db_engine,
        stream_hub=cast("Any", _FailingPublishHub()),
    )
    conversation_id = f"conv_pubfail_{uuid.uuid4().hex[:8]}"

    with pytest.raises(RuntimeError, match="hub publish exploded"):
        await interface.send_message(
            conversation_id=conversation_id,
            text="committed but publish fails",
        )

    # The message was durably committed before the publish failure.
    ctx = Database(engine=db_engine)
    rows = await ctx.message_history.get_recent_with_metadata(
        interface_type="web",
        conversation_id=conversation_id,
        limit=20,
    )
    assert len(rows) == 1
    assert rows[0]["role"] == "assistant"


async def _seed_pending_question(
    db_engine: AsyncEngine,
    *,
    conversation_id: str,
    user_id: str = "test_user",
) -> str:
    """Seed an existing conversation with a pending AskUserQuestion prompt."""
    db = Database(db_engine)
    prior_turn_id = f"prior_{uuid.uuid4().hex[:8]}"
    async with db.transaction() as tx:
        question = await tx.user_questions.create(
            request_id=f"q_{uuid.uuid4().hex[:16]}",
            target_user_id=user_id,
            interface_type="web",
            conversation_id=conversation_id,
            turn_id=prior_turn_id,
            tool_call_id="call_ask_1",
            processing_profile_id="default_assistant",
            title="Confirm option",
            questions=[
                {
                    "id": "opt",
                    "header": "Option",
                    "question": "Which option?",
                    "options": [{"label": "A", "description": "First"}],
                    "multi_select": False,
                    "allow_other": True,
                }
            ],
        )
        await tx.message_history.add_message(
            UserMessage(
                content="Earlier message",
                taint_metadata=TurnTaintState.empty().to_metadata(),
                authorship_taint_metadata=TurnTaintState.empty().to_metadata(),
            ),
            interface_type="web",
            conversation_id=conversation_id,
            turn_id=prior_turn_id,
            timestamp=datetime.now(UTC),
            user_id=user_id,
            processing_profile_id="default_assistant",
        )
    return question["id"]


async def test_failed_prompt_persistence_ends_and_discards_turn_allowing_same_turn_id_retry(
    app_fixture: FastAPI,
    api_test_client: AsyncClient,
    api_mock_llm_client: RuleBasedMockLLMClient,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An overlapping identical POST during failed prompt persistence receives
    ``turn_ended(status="failed")``, and discarding the failed record lets a
    later retry with the same ``turn_id`` actually persist and run."""
    user_prompt = "Retry after persistence failure"
    _add_simple_llm_rule(
        api_mock_llm_client, prompt_marker=user_prompt, reply="Recovered reply!"
    )

    conversation_id = f"conv_persistfail_{uuid.uuid4().hex[:8]}"
    in_persist = asyncio.Event()
    release_persist = asyncio.Event()
    original_initial_taint = chat_api.initial_turn_taint
    should_fail = True

    async def failing_once_taint(*args: object, **kwargs: object) -> object:
        nonlocal should_fail
        if should_fail:
            should_fail = False
            in_persist.set()
            await release_persist.wait()
            raise RuntimeError("transient persistence failure before commit")
        return await original_initial_taint(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(chat_api, "initial_turn_taint", failing_once_taint)

    turn_id = str(uuid.uuid4())
    post_payload = {
        "turn_id": turn_id,
        "conversation_id": conversation_id,
        "prompt": user_prompt,
        "interface_type": "web",
    }

    hub: ConversationStreamHub = app_fixture.state.conversation_stream_hub
    first_post = asyncio.create_task(
        api_test_client.post("/api/v1/chat/turns", json=post_payload)
    )
    await asyncio.wait_for(in_persist.wait(), timeout=5.0)

    # Subscribe while the first POST is mid-persist: sees turn_started.
    sub = await hub.subscribe(conversation_id, from_seq=0)
    try:
        assert any(
            e.type == "turn_started" and e.turn_id == turn_id
            for e in sub.replayed_events
        )

        # Overlapping identical POST hits the in-flight hub TurnRecord.
        overlapping = await api_test_client.post(
            "/api/v1/chat/turns", json=post_payload
        )
        assert overlapping.status_code == 200, overlapping.text
        assert overlapping.json()["turn_id"] == turn_id

        # Let the first POST fail inside persist_user_message().
        release_persist.set()
        with pytest.raises(
            RuntimeError, match="transient persistence failure before commit"
        ):
            await asyncio.wait_for(first_post, timeout=5.0)

        # Subscriber / overlapping POST receives turn_ended(status="failed").
        live_events: list[StreamEvent] = []
        while not sub.queue.empty():
            live_events.append(sub.queue.get_nowait())
        assert any(
            e.type == "turn_ended"
            and e.turn_id == turn_id
            and e.payload.get("status") == "failed"
            for e in live_events
        ), f"Expected failed turn_ended on failure, got {live_events}"
    finally:
        hub.unsubscribe(conversation_id, sub.queue)

    # The turn_id must be discarded from the hub and the conversation unlocked.
    assert hub.get_turn(conversation_id, turn_id) is None
    assert not hub.has_running_turn(conversation_id)

    db = Database(db_engine)
    assert await db.message_history.get_user_row_by_turn_id(turn_id) is None

    # Retrying with the EXACT same turn_id must actually run and complete.
    retry_resp = await api_test_client.post("/api/v1/chat/turns", json=post_payload)
    assert retry_resp.status_code == 200, retry_resp.text
    retry_body = retry_resp.json()
    assert retry_body["turn_id"] == turn_id
    assert retry_body["already_complete"] is False

    await wait_for_condition(
        lambda: (
            (t := hub.get_turn(conversation_id, turn_id)) is not None
            and t.status == "complete"
        ),
        description="retried turn completes",
    )
    assert await db.message_history.has_terminal_reply_for_turn(turn_id)


async def test_user_question_supersede_rolls_back_atomically_on_persist_failure(
    app_fixture: FastAPI,
    api_test_client: AsyncClient,
    api_mock_llm_client: RuleBasedMockLLMClient,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When persist_user_message() fails inside its DB transaction after
    superseding pending user questions, both the user message and the question
    superseding roll back atomically and the same turn_id can be retried."""
    user_prompt = "Supersede atomically"
    _add_simple_llm_rule(
        api_mock_llm_client, prompt_marker=user_prompt, reply="Atomic retry reply!"
    )

    conversation_id = f"conv_atomicq_{uuid.uuid4().hex[:8]}"
    question_id = await _seed_pending_question(
        db_engine, conversation_id=conversation_id
    )

    registry = TurnLeaseRegistry()
    app_fixture.state.turn_lease_registry = registry

    original_arm = registry.arm
    should_fail = True

    async def failing_once_arm(*args: object, **kwargs: object) -> object:
        nonlocal should_fail
        if should_fail:
            should_fail = False
            raise RuntimeError("transient DB failure inside transaction")
        return await original_arm(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(registry, "arm", failing_once_arm)

    turn_id = str(uuid.uuid4())
    post_payload = {
        "turn_id": turn_id,
        "conversation_id": conversation_id,
        "prompt": user_prompt,
        "interface_type": "web",
    }

    hub: ConversationStreamHub = app_fixture.state.conversation_stream_hub
    with pytest.raises(RuntimeError, match="transient DB failure inside transaction"):
        await api_test_client.post("/api/v1/chat/turns", json=post_payload)

    assert hub.get_turn(conversation_id, turn_id) is None
    assert not hub.has_running_turn(conversation_id)

    # Both the user message AND the question superseding rolled back.
    db = Database(db_engine)
    assert await db.message_history.get_user_row_by_turn_id(turn_id) is None
    question_after_fail = await db.user_questions.get(question_id)
    assert question_after_fail is not None
    assert question_after_fail["status"] == "pending"

    # Retrying with the same turn_id commits both and completes the turn.
    retry_resp = await api_test_client.post("/api/v1/chat/turns", json=post_payload)
    assert retry_resp.status_code == 200, retry_resp.text
    assert retry_resp.json()["already_complete"] is False

    await wait_for_condition(
        lambda: (
            (t := hub.get_turn(conversation_id, turn_id)) is not None
            and t.status == "complete"
        ),
        description="retried turn completes after atomic rollback",
    )

    assert await db.message_history.has_terminal_reply_for_turn(turn_id)
    question_after_retry = await db.user_questions.get(question_id)
    assert question_after_retry is not None
    assert question_after_retry["status"] == "superseded"
    assert question_after_retry["answer_turn_id"] == turn_id


async def test_post_commit_failure_before_producer_launch_ends_turn_and_releases_lease(
    app_fixture: FastAPI,
    api_test_client: AsyncClient,
    api_mock_llm_client: RuleBasedMockLLMClient,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failure after persist_user_message() commits but before producer launch
    must end the hub turn as failed (without discarding the committed turn),
    delete the untracked recovery lease, and leave the conversation unwedged.
    """
    _add_simple_llm_rule(
        api_mock_llm_client, prompt_marker="Follow-up turn", reply="Unwedged!"
    )

    conversation_id = f"conv_postcommit_{uuid.uuid4().hex[:8]}"
    question_id = await _seed_pending_question(
        db_engine, conversation_id=conversation_id
    )

    registry = TurnLeaseRegistry()
    app_fixture.state.turn_lease_registry = registry
    hub: ConversationStreamHub = app_fixture.state.conversation_stream_hub

    original_launch = chat_api.launch_turn_producer
    fail_once = True

    def failing_once_launch(*args: object, **kwargs: object) -> object:
        nonlocal fail_once
        if fail_once:
            fail_once = False
            raise RuntimeError("boom before producer spawn")
        return original_launch(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(chat_api, "launch_turn_producer", failing_once_launch)

    sub = await hub.subscribe(conversation_id, from_seq=0)
    turn_id = str(uuid.uuid4())
    try:
        with pytest.raises(RuntimeError, match="boom before producer spawn"):
            await api_test_client.post(
                "/api/v1/chat/turns",
                json={
                    "turn_id": turn_id,
                    "conversation_id": conversation_id,
                    "prompt": "Committed before boom",
                    "interface_type": "web",
                },
            )

        events: list[StreamEvent] = []
        while not sub.queue.empty():
            events.append(sub.queue.get_nowait())
        assert any(e.type == "user_question_answered" for e in events)
        assert any(
            e.type == "turn_ended"
            and e.turn_id == turn_id
            and e.payload.get("status") == "failed"
            for e in events
        ), f"Expected failed turn_ended, got {events}"
    finally:
        hub.unsubscribe(conversation_id, sub.queue)

    # Committed turn stays retained in the hub (not discarded) as failed, not running.
    failed_turn = hub.get_turn(conversation_id, turn_id)
    assert failed_turn is not None
    assert failed_turn.status == "failed"
    assert not hub.has_running_turn(conversation_id)

    # Prompt and question superseding committed atomically.
    db = Database(db_engine)
    assert await db.message_history.get_user_row_by_turn_id(turn_id) is not None
    question = await db.user_questions.get(question_id)
    assert question is not None
    assert question["status"] == "superseded"

    # The armed recovery lease must have been released so the worker won't
    # later try to resume the failed turn.
    pending_leases = await db.tasks.get_all(
        task_type=TURN_RESUME_TASK_TYPE, status="pending"
    )
    assert pending_leases == []

    # The conversation is not wedged: a new turn immediately succeeds (not 409).
    follow_up_id = str(uuid.uuid4())
    follow_up = await api_test_client.post(
        "/api/v1/chat/turns",
        json={
            "turn_id": follow_up_id,
            "conversation_id": conversation_id,
            "prompt": "Follow-up turn",
            "interface_type": "web",
        },
    )
    assert follow_up.status_code == 200, follow_up.text
    await wait_for_condition(
        lambda: (
            (t := hub.get_turn(conversation_id, follow_up_id)) is not None
            and t.status == "complete"
        ),
        description="follow-up turn completes",
    )


async def test_post_commit_cancellation_before_producer_launch_ends_turn_and_releases_lease(
    app_fixture: FastAPI,
    api_test_client: AsyncClient,
    api_mock_llm_client: RuleBasedMockLLMClient,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A CancelledError after commit but before producer launch (e.g. client
    disconnect) must still end the hub turn and release the untracked lease."""
    _add_simple_llm_rule(
        api_mock_llm_client, prompt_marker="After cancel", reply="Still alive!"
    )

    conversation_id = f"conv_postcancel_{uuid.uuid4().hex[:8]}"
    registry = TurnLeaseRegistry()
    app_fixture.state.turn_lease_registry = registry
    hub: ConversationStreamHub = app_fixture.state.conversation_stream_hub

    original_publish_activity = hub.publish_activity
    cancel_once = True

    async def cancel_once_activity(*args: object, **kwargs: object) -> None:
        nonlocal cancel_once
        if cancel_once:
            cancel_once = False
            raise asyncio.CancelledError
        await original_publish_activity(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(hub, "publish_activity", cancel_once_activity)

    turn_id = str(uuid.uuid4())
    with pytest.raises(asyncio.CancelledError):
        await api_test_client.post(
            "/api/v1/chat/turns",
            json={
                "turn_id": turn_id,
                "conversation_id": conversation_id,
                "prompt": "Cancelled after commit",
                "interface_type": "web",
            },
        )

    cancelled_turn = hub.get_turn(conversation_id, turn_id)
    assert cancelled_turn is not None
    assert cancelled_turn.status == "failed"
    assert not hub.has_running_turn(conversation_id)

    db = Database(db_engine)
    assert await db.message_history.get_user_row_by_turn_id(turn_id) is not None
    pending_leases = await db.tasks.get_all(
        task_type=TURN_RESUME_TASK_TYPE, status="pending"
    )
    assert pending_leases == []

    follow_up_id = str(uuid.uuid4())
    follow_up = await api_test_client.post(
        "/api/v1/chat/turns",
        json={
            "turn_id": follow_up_id,
            "conversation_id": conversation_id,
            "prompt": "After cancel",
            "interface_type": "web",
        },
    )
    assert follow_up.status_code == 200, follow_up.text
    await wait_for_condition(
        lambda: (
            (t := hub.get_turn(conversation_id, follow_up_id)) is not None
            and t.status == "complete"
        ),
        description="follow-up turn completes after cancellation",
    )
