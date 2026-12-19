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
from family_assistant.storage.database import Database, DatabaseTransaction
from family_assistant.storage.repositories.message_history import (
    MessageHistoryRepository,
)
from family_assistant.storage.types import MessageHistoryRow
from family_assistant.web.routers import chat_api
from family_assistant.web.routers.threads_api import (
    _at_rest,  # noqa: PLC2701
)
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


async def _wait_for_turn_complete_and_lease_released(
    api_test_client: AsyncClient,
    hub: ConversationStreamHub,
    db: Database,
    conversation_id: str,
    turn_id: str,
) -> None:
    """Wait for turn completion, ack delivery, and wait for producer & lease cleanup."""
    await wait_for_condition(
        lambda: (
            (t := hub.get_turn(conversation_id, turn_id)) is not None
            and t.status == "complete"
        ),
        description=f"turn {turn_id} completes",
    )
    completed = hub.get_turn(conversation_id, turn_id)
    assert completed is not None
    ack_seq = (
        completed.ended_seq if completed.ended_seq is not None else completed.latest_seq
    )
    ack_resp = await api_test_client.post(
        "/api/v1/chat/ack",
        json={"conversation_id": conversation_id, "ack_seq": ack_seq},
    )
    assert ack_resp.status_code == 200, ack_resp.text

    async def cleaned_up() -> bool:
        turn = hub.get_turn(conversation_id, turn_id)
        if turn is not None and turn.task is not None and not turn.task.done():
            return False
        pending = await db.tasks.get_all(
            task_type=TURN_RESUME_TASK_TYPE, status="pending"
        )
        return not any(
            isinstance((row_payload := row.get("payload")), dict)
            and row_payload.get("turn_id") == turn_id
            for row in pending
        )

    await wait_for_condition(
        cleaned_up,
        description=f"producer finished and lease released for turn {turn_id}",
    )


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

    await _wait_for_turn_complete_and_lease_released(
        api_test_client, hub, db, conversation_id, turn_id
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

    await _wait_for_turn_complete_and_lease_released(
        api_test_client, hub, db, conversation_id, turn_id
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
    must persist a durable terminal failure marker, end the hub turn as failed
    (without discarding the committed turn), delete the untracked recovery lease,
    and leave the conversation unwedged and at rest.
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

    # Prompt, question superseding, and durable terminal failure marker are committed.
    db = Database(db_engine)
    assert await db.message_history.get_user_row_by_turn_id(turn_id) is not None
    assert await db.message_history.has_terminal_reply_for_turn(turn_id)
    assert await _at_rest(db, hub, conversation_id)
    question = await db.user_questions.get(question_id)
    assert question is not None
    assert question["status"] == "superseded"

    # The armed recovery lease must have been released so the worker won't
    # later try to resume the failed turn.
    pending_leases = await db.tasks.get_all(
        task_type=TURN_RESUME_TASK_TYPE, status="pending"
    )
    assert pending_leases == []

    # Same-ID retry while retained in the hub returns the failed turn identity.
    same_id_hub = await api_test_client.post(
        "/api/v1/chat/turns",
        json={
            "turn_id": turn_id,
            "conversation_id": conversation_id,
            "prompt": "Committed before boom",
            "interface_type": "web",
        },
    )
    assert same_id_hub.status_code == 200, same_id_hub.text
    assert same_id_hub.json()["turn_id"] == turn_id
    assert same_id_hub.json()["already_complete"] is False

    # Same-ID retry after hub eviction sees the durable terminal failure marker
    # (already_complete=True, incomplete=False) rather than an unfinished turn.
    await hub.discard_turn(conversation_id, turn_id)
    same_id_durable = await api_test_client.post(
        "/api/v1/chat/turns",
        json={
            "turn_id": turn_id,
            "conversation_id": conversation_id,
            "prompt": "Committed before boom",
            "interface_type": "web",
        },
    )
    assert same_id_durable.status_code == 200, same_id_durable.text
    durable_body = same_id_durable.json()
    assert durable_body["turn_id"] == turn_id
    assert durable_body["already_complete"] is True
    assert durable_body["incomplete"] is False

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
    await _wait_for_turn_complete_and_lease_released(
        api_test_client, hub, db, conversation_id, follow_up_id
    )


async def test_post_commit_cancellation_before_producer_launch_ends_turn_and_releases_lease(
    app_fixture: FastAPI,
    api_test_client: AsyncClient,
    api_mock_llm_client: RuleBasedMockLLMClient,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A CancelledError after commit but before producer launch (e.g. client
    disconnect) must close the durable turn, end the hub turn, and release the
    untracked lease."""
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
    assert await db.message_history.has_terminal_reply_for_turn(turn_id)
    assert await _at_rest(db, hub, conversation_id)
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
    await _wait_for_turn_complete_and_lease_released(
        api_test_client, hub, db, conversation_id, follow_up_id
    )


async def test_cancel_during_transaction_exit_after_commit_does_not_duplicate_prompt_or_lease(
    app_fixture: FastAPI,
    api_test_client: AsyncClient,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancellation arriving inside DatabaseTransaction.__aexit__ AFTER commit
    must NOT discard the hub reservation, so an overlapping identical POST that
    already passed durable idempotency cannot insert a second user row or arm a
    second recovery lease for the same turn_id."""
    conversation_id = f"conv_aexitcancel_{uuid.uuid4().hex[:8]}"
    turn_id = str(uuid.uuid4())
    post_payload = {
        "turn_id": turn_id,
        "conversation_id": conversation_id,
        "prompt": "Commit then cancel on exit",
        "interface_type": "web",
    }

    registry = TurnLeaseRegistry()
    app_fixture.state.turn_lease_registry = registry
    hub: ConversationStreamHub = app_fixture.state.conversation_stream_hub

    arm_count = 0
    original_arm = registry.arm

    async def counting_arm(*args: object, **kwargs: object) -> object:
        nonlocal arm_count
        arm_count += 1
        return await original_arm(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(registry, "arm", counting_arm)

    # Gate the overlapping identical POST right after it misses both hub.get_turn
    # and durable get_user_row_by_turn_id (inside turn_was_moved_out), before it
    # reaches the running-turn check / start_turn.
    req2_past_idem = asyncio.Event()
    release_req2 = asyncio.Event()
    original_moved_out = chat_api.turn_was_moved_out
    park_first_moved_out = True

    async def gated_moved_out(db_context: Database, cid: str, tid: str) -> bool:
        nonlocal park_first_moved_out
        result = await original_moved_out(db_context, cid, tid)
        if park_first_moved_out and tid == turn_id:
            park_first_moved_out = False
            req2_past_idem.set()
            await release_req2.wait()
        return result

    monkeypatch.setattr(chat_api, "turn_was_moved_out", gated_moved_out)

    # Start the overlapping POST first and park it past DB idempotency.
    overlapping_task = asyncio.create_task(
        api_test_client.post("/api/v1/chat/turns", json=post_payload)
    )
    await asyncio.wait_for(req2_past_idem.wait(), timeout=5.0)

    # Now arm the post-commit cancellation on DatabaseTransaction.__aexit__ for
    # the first request's persist_user_message() commit.
    original_aexit = DatabaseTransaction.__aexit__
    cancel_after_commit_once = True

    async def cancel_after_commit_aexit(
        self: DatabaseTransaction,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object,
    ) -> None:
        nonlocal cancel_after_commit_once
        await original_aexit(self, exc_type, exc_val, exc_tb)  # type: ignore[arg-type]
        if cancel_after_commit_once and exc_type is None and arm_count == 1:
            cancel_after_commit_once = False
            raise asyncio.CancelledError

    monkeypatch.setattr(DatabaseTransaction, "__aexit__", cancel_after_commit_aexit)

    # Request 1 commits the user row + lease, then cancels during __aexit__.
    with pytest.raises(asyncio.CancelledError):
        await api_test_client.post("/api/v1/chat/turns", json=post_payload)

    # Release Request 2: it must hit the retained TurnRecord (200 idempotent),
    # NEVER re-acquiring the reservation or persisting a duplicate prompt/lease.
    release_req2.set()
    overlapping_resp = await asyncio.wait_for(overlapping_task, timeout=5.0)
    assert overlapping_resp.status_code == 200, overlapping_resp.text
    assert overlapping_resp.json()["turn_id"] == turn_id

    db = Database(db_engine)
    turn_rows = await db.message_history.get_rows_by_turn_id(turn_id)
    user_rows = [row for row in turn_rows if row["role"] == "user"]
    assert len(user_rows) == 1, f"Expected exactly 1 user row, got {len(user_rows)}"
    assert arm_count == 1, f"Expected exactly 1 lease armed, got {arm_count}"

    pending_leases = await db.tasks.get_all(
        task_type=TURN_RESUME_TASK_TYPE, status="pending"
    )
    assert pending_leases == []

    retained = hub.get_turn(conversation_id, turn_id)
    assert retained is not None
    assert retained.status == "failed"
    assert await db.message_history.has_terminal_reply_for_turn(turn_id)
    assert await _at_rest(db, hub, conversation_id)


async def test_identical_concurrent_posts_do_not_return_misleading_409(
    app_fixture: FastAPI,
    api_test_client: AsyncClient,
    api_mock_llm_client: RuleBasedMockLLMClient,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two identical concurrent POSTs where the second misses the initial hub
    lookup must both return 200 for the same turn_id — never a misleading 409
    from the early running-turn check."""
    user_prompt = "Concurrent identical kickoff"
    _add_simple_llm_rule(
        api_mock_llm_client, prompt_marker=user_prompt, reply="Single reply"
    )

    conversation_id = f"conv_sameidrace_{uuid.uuid4().hex[:8]}"
    turn_id = str(uuid.uuid4())
    post_payload = {
        "turn_id": turn_id,
        "conversation_id": conversation_id,
        "prompt": user_prompt,
        "interface_type": "web",
    }

    registry = TurnLeaseRegistry()
    app_fixture.state.turn_lease_registry = registry
    hub: ConversationStreamHub = app_fixture.state.conversation_stream_hub

    llm_started = asyncio.Event()
    llm_release = asyncio.Event()
    original_generate = api_mock_llm_client.generate_response

    async def gated_generate(*args: object, **kwargs: object) -> LLMOutput:
        llm_started.set()
        await llm_release.wait()
        return await original_generate(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(api_mock_llm_client, "generate_response", gated_generate)

    # Park the second POST inside turn_was_moved_out after it missed hub.get_turn
    # and before it reaches the early running-turn check.
    req2_parked = asyncio.Event()
    release_req2 = asyncio.Event()
    original_moved_out = chat_api.turn_was_moved_out
    park_first = True

    async def park_second_post(db_context: Database, cid: str, tid: str) -> bool:
        nonlocal park_first
        result = await original_moved_out(db_context, cid, tid)
        if park_first and tid == turn_id:
            park_first = False
            req2_parked.set()
            await release_req2.wait()
        return result

    monkeypatch.setattr(chat_api, "turn_was_moved_out", park_second_post)

    req2_task = asyncio.create_task(
        api_test_client.post("/api/v1/chat/turns", json=post_payload)
    )
    await asyncio.wait_for(req2_parked.wait(), timeout=5.0)

    try:
        # First POST registers and starts running the turn.
        req1_resp = await api_test_client.post("/api/v1/chat/turns", json=post_payload)
        assert req1_resp.status_code == 200, req1_resp.text
        await asyncio.wait_for(llm_started.wait(), timeout=5.0)

        # Release second POST while turn_id is running in the hub.
        release_req2.set()
        req2_resp = await asyncio.wait_for(req2_task, timeout=5.0)
        assert req2_resp.status_code == 200, req2_resp.text
        assert req2_resp.json() == req1_resp.json()
        assert req2_resp.json()["already_complete"] is False
        assert req2_resp.json()["incomplete"] is False
    finally:
        release_req2.set()
        llm_release.set()

    db = Database(db_engine)
    await _wait_for_turn_complete_and_lease_released(
        api_test_client, hub, db, conversation_id, turn_id
    )
    turn_rows = await db.message_history.get_rows_by_turn_id(turn_id)
    user_rows = [row for row in turn_rows if row["role"] == "user"]
    assert len(user_rows) == 1


async def test_identical_retry_pausing_before_db_lookup_returns_live_turn_not_incomplete(
    app_fixture: FastAPI,
    api_test_client: AsyncClient,
    api_mock_llm_client: RuleBasedMockLLMClient,
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An identical retry that misses the initial hub lookup and pauses before
    its durable DB lookup must NOT report the live running turn as
    ``already_complete=True, incomplete=True`` once the original POST commits
    its prompt and starts the producer."""
    user_prompt = "Retry pauses before DB lookup"
    _add_simple_llm_rule(
        api_mock_llm_client, prompt_marker=user_prompt, reply="Live reply"
    )

    conversation_id = f"conv_liveidem_{uuid.uuid4().hex[:8]}"
    turn_id = str(uuid.uuid4())
    post_payload = {
        "turn_id": turn_id,
        "conversation_id": conversation_id,
        "prompt": user_prompt,
        "interface_type": "web",
    }

    registry = TurnLeaseRegistry()
    app_fixture.state.turn_lease_registry = registry
    hub: ConversationStreamHub = app_fixture.state.conversation_stream_hub

    llm_started = asyncio.Event()
    llm_release = asyncio.Event()
    original_generate = api_mock_llm_client.generate_response

    async def gated_generate(*args: object, **kwargs: object) -> LLMOutput:
        llm_started.set()
        await llm_release.wait()
        return await original_generate(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(api_mock_llm_client, "generate_response", gated_generate)

    req2_before_db = asyncio.Event()
    release_req2 = asyncio.Event()
    original_get_user_row = MessageHistoryRepository.get_user_row_by_turn_id
    park_first = True

    async def park_before_db_lookup(
        self: MessageHistoryRepository, tid: str
    ) -> MessageHistoryRow | None:
        nonlocal park_first
        if park_first and tid == turn_id:
            park_first = False
            req2_before_db.set()
            await release_req2.wait()
        return await original_get_user_row(self, tid)

    monkeypatch.setattr(
        MessageHistoryRepository, "get_user_row_by_turn_id", park_before_db_lookup
    )

    req2_task = asyncio.create_task(
        api_test_client.post("/api/v1/chat/turns", json=post_payload)
    )
    await asyncio.wait_for(req2_before_db.wait(), timeout=5.0)

    try:
        # Original POST registers in the hub, commits the user row, and starts
        # the producer (parked on the gated LLM call).
        req1_resp = await api_test_client.post("/api/v1/chat/turns", json=post_payload)
        assert req1_resp.status_code == 200, req1_resp.text
        await asyncio.wait_for(llm_started.wait(), timeout=5.0)

        # Release the retry: its DB lookup sees the committed user row with no
        # terminal reply yet, so it must re-check the hub and return the live
        # turn identity (already_complete=False, incomplete=False).
        release_req2.set()
        req2_resp = await asyncio.wait_for(req2_task, timeout=5.0)
        assert req2_resp.status_code == 200, req2_resp.text
        assert req2_resp.json() == req1_resp.json()
        assert req2_resp.json()["already_complete"] is False
        assert req2_resp.json()["incomplete"] is False
    finally:
        release_req2.set()
        llm_release.set()

    db = Database(db_engine)
    await _wait_for_turn_complete_and_lease_released(
        api_test_client, hub, db, conversation_id, turn_id
    )
    turn_rows = await db.message_history.get_rows_by_turn_id(turn_id)
    user_rows = [row for row in turn_rows if row["role"] == "user"]
    assert len(user_rows) == 1
