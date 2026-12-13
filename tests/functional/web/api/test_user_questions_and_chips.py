"""Functional API tests for AskUserQuestion endpoints, sync, supersede, and suggested responses."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from family_assistant.llm.messages import AssistantMessage, UserMessage
from family_assistant.security.taint import TurnTaintState
from family_assistant.services.user_question_service import UserQuestionService
from family_assistant.storage.database import Database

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
    service = UserQuestionService(db=Database(db_engine))
    row = await service.create_question(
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
    db = Database(db_engine)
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
