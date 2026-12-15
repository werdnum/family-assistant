"""Functional API tests for AskUserQuestion endpoints, sync, supersede, and suggested responses."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from family_assistant.llm.messages import AssistantMessage, UserMessage
from family_assistant.security.taint import TurnTaintState
from family_assistant.services.notifier import (
    MESSAGE_CATEGORY,
    QUESTION_CATEGORY,
    NotificationMetadata,
)
from family_assistant.storage.database import Database
from family_assistant.task_worker import (
    _deliver_llm_callback_reply,  # noqa: PLC2701
)
from family_assistant.web.web_chat_interface import WebChatInterface

if TYPE_CHECKING:
    from httpx import AsyncClient
    from sqlalchemy.ext.asyncio import AsyncEngine


async def _seed_pending_question(
    db_engine: AsyncEngine,
    *,
    user_id: str = "test_user",
    conversation_id: str = "web_conv_q1",
    turn_id: str = "turn_ask_1",
    multi_select: bool = False,
) -> str:
    db = Database(db_engine)
    async with db.transaction() as tx:
        row = await tx.user_questions.create(
            request_id=f"q_{uuid.uuid4().hex[:16]}",
            target_user_id=user_id,
            interface_type="web",
            conversation_id=conversation_id,
            turn_id=turn_id,
            tool_call_id="call_ask_1",
            processing_profile_id="default_assistant",
            title="Pick a day",
            questions=[
                {
                    "id": "day",
                    "header": "Day",
                    "question": "Which day works best?",
                    "options": [
                        {"label": "Saturday", "description": "Morning"},
                        {"label": "Sunday", "description": "Afternoon"},
                    ],
                    "multi_select": multi_select,
                    "allow_other": True,
                }
            ],
        )
    now = datetime.now(UTC)
    await db.message_history.add_message(
        UserMessage(
            content="Let's schedule dinner",
            taint_metadata=TurnTaintState.empty().to_metadata(),
            authorship_taint_metadata=TurnTaintState.empty().to_metadata(),
        ),
        interface_type="web",
        conversation_id=conversation_id,
        turn_id=turn_id,
        timestamp=now,
        user_id=user_id,
        processing_profile_id="default_assistant",
    )
    await db.message_history.add_message(
        AssistantMessage(
            content="Which day works best?\n  1. Saturday — Morning\n  2. Sunday — Afternoon",
            taint_metadata=TurnTaintState.empty().to_metadata(),
            user_question_id=row["id"],
            suggested_responses=["Saturday works", "Sunday works"],
        ),
        interface_type="web",
        conversation_id=conversation_id,
        turn_id=turn_id,
        timestamp=now,
        user_id=user_id,
        processing_profile_id="default_assistant",
    )
    return row["id"]


@pytest.mark.asyncio
async def test_pending_and_single_question_endpoints_enforce_ownership(
    api_test_client: AsyncClient,
    db_engine: AsyncEngine,
) -> None:
    own_id = await _seed_pending_question(db_engine, user_id="test_user")
    other_id = await _seed_pending_question(
        db_engine,
        user_id="other_user",
        conversation_id="web_conv_other",
        turn_id="turn_other",
    )

    pending_resp = await api_test_client.get("/api/v1/chat/questions/pending")
    assert pending_resp.status_code == 200
    pending_ids = [q["request_id"] for q in pending_resp.json()["questions"]]
    assert pending_ids == [own_id]

    detail_resp = await api_test_client.get(f"/api/v1/chat/questions/{own_id}")
    assert detail_resp.status_code == 200
    detail = detail_resp.json()
    assert detail["request_id"] == own_id
    assert detail["status"] == "pending"
    assert detail["title"] == "Pick a day"
    assert detail["questions"][0]["options"][0]["label"] == "Saturday"

    forbidden_resp = await api_test_client.get(f"/api/v1/chat/questions/{other_id}")
    assert forbidden_resp.status_code == 404


@pytest.mark.asyncio
async def test_messages_endpoint_hydrates_user_question_and_suggested_responses(
    api_test_client: AsyncClient,
    db_engine: AsyncEngine,
) -> None:
    question_id = await _seed_pending_question(
        db_engine, conversation_id="web_conv_hydrate"
    )

    resp = await api_test_client.get(
        "/api/v1/chat/conversations/web_conv_hydrate/messages"
    )
    assert resp.status_code == 200
    messages = resp.json()["messages"]
    assistant_rows = [m for m in messages if m["role"] == "assistant"]
    assert len(assistant_rows) == 1
    msg = assistant_rows[0]
    assert msg["user_question_id"] == question_id
    assert msg["user_question"]["request_id"] == question_id
    assert msg["user_question"]["status"] == "pending"
    assert msg["suggested_responses"] == ["Saturday works", "Sunday works"]


@pytest.mark.asyncio
async def test_answer_question_records_answer_starts_turn_and_is_idempotent(
    api_test_client: AsyncClient,
    db_engine: AsyncEngine,
) -> None:
    question_id = await _seed_pending_question(
        db_engine, conversation_id="web_conv_answer"
    )

    answer_resp = await api_test_client.post(
        f"/api/v1/chat/questions/{question_id}/answer",
        json={"option_index": 1, "interface": "ios_notification"},
    )
    assert answer_resp.status_code == 200
    body = answer_resp.json()
    assert body["status"] == "answered"
    assert body["conversation_id"] == "web_conv_answer"
    assert body["turn_id"] is not None
    assert body["question"]["answer_text"] == "Sunday"
    assert body["question"]["answers"] == {"day": ["Sunday"]}
    assert body["question"]["answered_via_interface"] == "ios_notification"

    # Idempotent replay of exact same answer returns 200 without failing
    replay_resp = await api_test_client.post(
        f"/api/v1/chat/questions/{question_id}/answer",
        json={"option_index": 1, "interface": "ios_notification"},
    )
    assert replay_resp.status_code == 200
    assert replay_resp.json()["turn_id"] == body["turn_id"]

    # Conflicting answer returns 409
    conflict_resp = await api_test_client.post(
        f"/api/v1/chat/questions/{question_id}/answer",
        json={"option_index": 0, "interface": "web"},
    )
    assert conflict_resp.status_code == 409

    # Pending list is now empty
    pending_resp = await api_test_client.get(
        "/api/v1/chat/questions/pending?conversation_id=web_conv_answer"
    )
    assert pending_resp.status_code == 200
    assert pending_resp.json()["questions"] == []


@pytest.mark.asyncio
async def test_direct_chat_turn_supersedes_pending_question(
    api_test_client: AsyncClient,
    db_engine: AsyncEngine,
) -> None:
    question_id = await _seed_pending_question(
        db_engine, conversation_id="web_conv_supersede"
    )

    turn_resp = await api_test_client.post(
        "/api/v1/chat/turns",
        json={
            "conversation_id": "web_conv_supersede",
            "prompt": "Actually let's do Friday instead",
            "turn_id": "turn_direct_override",
            "interface_type": "web",
        },
    )
    assert turn_resp.status_code == 200

    detail_resp = await api_test_client.get(f"/api/v1/chat/questions/{question_id}")
    assert detail_resp.status_code == 200
    detail = detail_resp.json()
    assert detail["status"] == "superseded"
    assert detail["answer_text"] == "Actually let's do Friday instead"
    assert detail["answered_via_interface"] == "chat"


@pytest.mark.asyncio
async def test_sync_endpoint_includes_pending_user_questions(
    api_test_client: AsyncClient,
    db_engine: AsyncEngine,
) -> None:
    question_id = await _seed_pending_question(
        db_engine, conversation_id="web_conv_sync"
    )

    sync_resp = await api_test_client.get("/api/v1/sync")
    assert sync_resp.status_code == 200
    payload = sync_resp.json()
    assert payload["user_questions"] is not None
    assert [q["request_id"] for q in payload["user_questions"]] == [question_id]


@pytest.mark.asyncio
async def test_move_turn_relocates_pending_question_and_copy_turns_strips_link(
    api_test_client: AsyncClient,
    db_engine: AsyncEngine,
) -> None:
    db = Database(db_engine)
    now = datetime.now(UTC)

    # 1. copy_turns leaves the original pending question owned by Home and
    # strips user_question_id on the copied message so no duplicate card points back.
    copied_q_id = await _seed_pending_question(
        db_engine,
        conversation_id="web_conv_copy_src",
        turn_id="turn_copy_src",
    )
    copied_ids = await db.message_history.copy_turns(
        source_interface_type="web",
        source_conversation_id="web_conv_copy_src",
        turn_ids=["turn_copy_src"],
        destination_conversation_id="web_conv_copy_dst",
        destination_profile_id="complex_tasks",
        timestamp=now,
    )
    assert len(copied_ids) == 2
    copied_assistant = await db.message_history.get_row_by_internal_id(copied_ids[-1])
    assert copied_assistant is not None
    assert copied_assistant.get("user_question_id") is None
    original_q = await db.user_questions.get(copied_q_id)
    assert original_q is not None
    assert original_q["conversation_id"] == "web_conv_copy_src"

    # 2. move_turn transfers the linked user_questions row to the destination
    # conversation and profile so answering continues in the destination thread.
    moved_q_id = await _seed_pending_question(
        db_engine,
        conversation_id="web_conv_move_home",
        turn_id="turn_move_home",
    )
    moved = await db.message_history.move_turn(
        source_interface_type="web",
        source_conversation_id="web_conv_move_home",
        turn_id="turn_move_home",
        destination_conversation_id="web_conv_move_thread",
        destination_profile_id="complex_tasks",
        marker_content="Moved to thread",
        now=now,
    )
    moved_assistant = await db.message_history.get_row_by_internal_id(
        moved.copied_ids[-1]
    )
    assert moved_assistant is not None
    assert moved_assistant.get("user_question_id") == moved_q_id

    relocated_q = await db.user_questions.get(moved_q_id)
    assert relocated_q is not None
    assert relocated_q["conversation_id"] == "web_conv_move_thread"
    assert relocated_q["processing_profile_id"] == "complex_tasks"
    assert relocated_q["turn_id"] == moved_assistant["turn_id"]

    answer_resp = await api_test_client.post(
        f"/api/v1/chat/questions/{moved_q_id}/answer",
        json={"option_index": 0, "interface": "web"},
    )
    assert answer_resp.status_code == 200, answer_resp.text
    assert answer_resp.json()["conversation_id"] == "web_conv_move_thread"


class _RecordingNotifier:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str, NotificationMetadata | None]] = []

    @property
    def enabled(self) -> bool:
        return True

    async def send_notification(
        self,
        user_identifier: str,
        title: str,
        body: str,
        db_context: Database,
        *,
        metadata: NotificationMetadata | None = None,
    ) -> None:
        del db_context
        self.calls.append((user_identifier, title, body, metadata))


@pytest.mark.asyncio
async def test_scheduled_callback_delivery_carries_question_and_chip_metadata(
    db_engine: AsyncEngine,
) -> None:
    db = Database(db_engine)
    now = datetime.now(UTC)

    # Pending AskUserQuestion persisted by a scheduled callback
    question_id = await _seed_pending_question(
        db_engine,
        conversation_id="web_conv_cb_question",
        turn_id="turn_cb_q",
    )
    q_rows = await db.message_history.get_recent_with_metadata(
        interface_type="web",
        conversation_id="web_conv_cb_question",
        limit=10,
        max_age=None,
    )
    q_assistant_id = next(
        row["internal_id"] for row in q_rows if row["role"] == "assistant"
    )

    notifier = _RecordingNotifier()
    web_interface = WebChatInterface(db_engine, notifier=notifier)

    await _deliver_llm_callback_reply(
        db_context=db,
        chat_interface=web_interface,
        interface_type="web",
        conversation_id="web_conv_cb_question",
        content="Which day works best?",
        assistant_message_internal_id=q_assistant_id,
        attachment_ids=None,
        owner_user_id="test_user",
    )

    assert len(notifier.calls) == 1
    _, q_title, _, q_meta = notifier.calls[0]
    assert q_title == "Pick a day"
    assert q_meta is not None
    assert q_meta.category == QUESTION_CATEGORY
    assert q_meta.request_id == question_id
    assert q_meta.question_options == ["Saturday", "Sunday"]
    assert q_meta.allow_free_text is True
    assert q_meta.mutable_content is True

    # Ordinary scheduled callback reply with suggested_responses chips
    await db.message_history.add_message(
        UserMessage(
            content="Check status",
            taint_metadata=TurnTaintState.empty().to_metadata(),
            authorship_taint_metadata=TurnTaintState.empty().to_metadata(),
        ),
        interface_type="web",
        conversation_id="web_conv_cb_chips",
        turn_id="turn_cb_chips",
        timestamp=now,
        user_id="test_user",
        processing_profile_id="default_assistant",
    )
    chip_assistant_id = await db.message_history.add_message(
        AssistantMessage(
            content="Your package arrives at 3pm.",
            taint_metadata=TurnTaintState.empty().to_metadata(),
            suggested_responses=["Track package", "Add reminder"],
        ),
        interface_type="web",
        conversation_id="web_conv_cb_chips",
        turn_id="turn_cb_chips",
        timestamp=now,
        user_id="test_user",
        processing_profile_id="default_assistant",
    )
    assert chip_assistant_id is not None

    notifier.calls.clear()
    await _deliver_llm_callback_reply(
        db_context=db,
        chat_interface=web_interface,
        interface_type="web",
        conversation_id="web_conv_cb_chips",
        content="Your package arrives at 3pm.",
        assistant_message_internal_id=chip_assistant_id,
        attachment_ids=None,
        owner_user_id="test_user",
    )

    assert len(notifier.calls) == 1
    _, c_title, c_body, c_meta = notifier.calls[0]
    assert c_title == "New message"
    assert c_body == "Your package arrives at 3pm."
    assert c_meta is not None
    assert c_meta.category == MESSAGE_CATEGORY
    assert c_meta.turn_id == "turn_cb_chips"
    assert c_meta.suggested_responses == ["Track package", "Add reminder"]
    assert c_meta.allow_free_text is True
    assert c_meta.mutable_content is True


@pytest.mark.asyncio
async def test_multi_question_structured_answer_requires_every_question(
    api_test_client: AsyncClient,
    db_engine: AsyncEngine,
) -> None:
    db = Database(db_engine)
    async with db.transaction() as tx:
        row = await tx.user_questions.create(
            request_id=f"q_{uuid.uuid4().hex[:16]}",
            target_user_id="test_user",
            interface_type="web",
            conversation_id="web_conv_multi_complete",
            turn_id="turn_multi_complete",
            tool_call_id="call_multi_complete",
            processing_profile_id="default_assistant",
            title="Plan dinner",
            questions=[
                {
                    "id": "day",
                    "header": "Day",
                    "question": "Which day?",
                    "options": [{"label": "Saturday"}, {"label": "Sunday"}],
                    "multi_select": False,
                    "allow_other": True,
                },
                {
                    "id": "time",
                    "header": "Time",
                    "question": "Which time?",
                    "options": [{"label": "6pm"}, {"label": "7pm"}],
                    "multi_select": False,
                    "allow_other": True,
                },
            ],
        )
    question_id = row["id"]

    # Partial submission must be rejected with 400 and keep the request pending.
    partial_resp = await api_test_client.post(
        f"/api/v1/chat/questions/{question_id}/answer",
        json={"answers": {"day": ["Saturday"]}, "interface": "web"},
    )
    assert partial_resp.status_code == 400
    assert "time" in partial_resp.json()["detail"]

    still_pending = await api_test_client.get(f"/api/v1/chat/questions/{question_id}")
    assert still_pending.status_code == 200
    assert still_pending.json()["status"] == "pending"

    # Complete submission succeeds.
    complete_resp = await api_test_client.post(
        f"/api/v1/chat/questions/{question_id}/answer",
        json={"answers": {"day": ["Saturday"], "time": ["7pm"]}, "interface": "web"},
    )
    assert complete_resp.status_code == 200, complete_resp.text
    assert complete_resp.json()["status"] == "answered"
    assert complete_resp.json()["question"]["answers"] == {
        "day": ["Saturday"],
        "time": ["7pm"],
    }
