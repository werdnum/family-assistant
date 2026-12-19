from __future__ import annotations

from datetime import UTC, datetime

from family_assistant.storage.types import MessageHistoryRow
from family_assistant.threads.listing import ThreadSummary
from family_assistant.web.conversation_stream_hub import TurnRecord
from family_assistant.web.routers.chat_api import (
    ChatTurnConflictDetail,
    _running_turn_conflict,  # noqa: PLC2701
    _serialize_active_turn,  # noqa: PLC2701
    serialize_conversation_messages,
    thread_summary_response,
)
from family_assistant.web.user_names import user_display_name
from family_assistant.web.web_mid_turn_controller import WebMidTurnController


def test_prefers_configured_user_label() -> None:
    current_user = {
        "user_label": "Andrew",
        "name": "Andrew Garrett",
        "user_identifier": "andrew@example.com",
    }

    assert user_display_name(current_user) == "Andrew"


def test_falls_back_to_oidc_name_when_label_missing() -> None:
    current_user = {
        "name": "Andrew Garrett",
        "user_identifier": "andrew@example.com",
    }

    assert user_display_name(current_user) == "Andrew Garrett"


def test_falls_back_to_user_identifier_when_name_missing() -> None:
    current_user = {"user_identifier": "andrew@example.com"}

    assert user_display_name(current_user) == "andrew@example.com"


def test_token_auth_skips_stale_name_claim() -> None:
    # For API tokens the "name" claim is a copy of the (possibly legacy) token
    # owner; resolution has rewritten user_identifier to the canonical id, so
    # the canonical id should win over the stale name.
    current_user = {
        "name": "keycloak-subject-123",
        "user_identifier": "andrew@example.com",
        "identity_source": "api_token",
    }

    assert user_display_name(current_user) == "andrew@example.com"


def test_token_auth_still_prefers_configured_label() -> None:
    current_user = {
        "user_label": "Andrew",
        "name": "keycloak-subject-123",
        "user_identifier": "andrew@example.com",
        "source": "app_token_session",
    }

    assert user_display_name(current_user) == "Andrew"


def test_blank_values_are_skipped() -> None:
    current_user = {
        "user_label": "   ",
        "name": "",
        "user_identifier": "andrew@example.com",
    }

    assert user_display_name(current_user) == "andrew@example.com"


def test_defaults_to_api_user_when_nothing_available() -> None:
    assert user_display_name({}) == "API User"


def _history_row(timestamp: datetime) -> MessageHistoryRow:
    return MessageHistoryRow(
        internal_id=1,
        interface_type="web",
        conversation_id="web_conv",
        interface_message_id=None,
        turn_id="turn-1",
        thread_root_id=None,
        timestamp=timestamp,
        role="assistant",
        content="Hello",
        tool_calls=None,
        reasoning_info=None,
        tool_call_id=None,
        error_traceback=None,
        processing_profile_id=None,
        subconversation_id=None,
        user_id=None,
        attachments=None,
        tool_name=None,
        provider_metadata=None,
        taint_metadata_json=None,
        taint_metadata_version=None,
        taint_metadata=None,
        is_internal=False,
        echoed_from_conversation_id=None,
        moved_to_conversation_id=None,
        started_thread_conversation_id=None,
        review_rejection=None,
        review_rejection_key=None,
    )


def test_serialized_review_rejection_links_each_artifact_to_its_review() -> None:
    row = _history_row(datetime(2026, 11, 16, 9, 0, tzinfo=UTC))
    row["review_rejection"] = {
        "stage": "firing",
        "automation_name": "Porch light",
        "reason": "Not aligned with the request.",
        "artifacts": [
            {"kind": "event", "id": 3, "name": "Porch light"},
            {"kind": "script", "id": 9, "name": "notify_porch"},
        ],
    }

    messages = serialize_conversation_messages([row])

    rejection = messages[0].review_rejection
    assert rejection is not None
    assert [a.review_url for a in rejection.artifacts] == [
        "/artifacts?kind=event&id=3",
        "/artifacts?kind=script&id=9",
    ]


def test_serialized_message_timestamp_carries_utc_offset() -> None:
    # SQLite returns timezone columns naive; the browser would read a naive
    # ISO string in its own local zone.
    naive = datetime(2026, 11, 10, 5, 0, 0)

    messages = serialize_conversation_messages([_history_row(naive)])

    assert len(messages) == 1
    message = messages[0]

    assert message.timestamp == naive.replace(tzinfo=UTC)
    assert message.model_dump(mode="json")["timestamp"].endswith("Z")


def test_serialize_active_turn_sets_steerable_from_status_and_controller() -> None:
    started_at = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
    steerable_turn = TurnRecord(
        turn_id="t-stream",
        user_id="alice",
        started_at=started_at,
        first_seq=0,
        status="running",
        mid_turn_controller=WebMidTurnController(),
    )
    non_steerable_turn = TurnRecord(
        turn_id="t-nonstream",
        user_id="alice",
        started_at=started_at,
        first_seq=1,
        status="running",
        mid_turn_controller=None,
    )
    finished_turn = TurnRecord(
        turn_id="t-done",
        user_id="alice",
        started_at=started_at,
        first_seq=2,
        status="complete",
        mid_turn_controller=WebMidTurnController(),
    )

    assert _serialize_active_turn(steerable_turn).steerable is True
    assert _serialize_active_turn(non_steerable_turn).steerable is False
    assert _serialize_active_turn(finished_turn).steerable is False


def test_running_turn_conflict_exposes_steerable_flag() -> None:
    started_at = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
    steerable_turn = TurnRecord(
        turn_id="t-stream",
        user_id="alice",
        started_at=started_at,
        first_seq=3,
        status="running",
        mid_turn_controller=WebMidTurnController(),
    )
    non_steerable_turn = TurnRecord(
        turn_id="t-nonstream",
        user_id="alice",
        started_at=started_at,
        first_seq=5,
        status="running",
        mid_turn_controller=None,
    )

    steerable_exc = _running_turn_conflict("conv-1", "t-rival", steerable_turn)
    assert steerable_exc.status_code == 409
    steerable_detail = ChatTurnConflictDetail.model_validate(steerable_exc.detail)
    assert steerable_detail.active_turn_id == "t-stream"
    assert steerable_detail.active_turn_first_seq == 3
    assert steerable_detail.steerable is True

    non_steerable_exc = _running_turn_conflict("conv-1", "t-rival", non_steerable_turn)
    assert non_steerable_exc.status_code == 409
    non_steerable_detail = ChatTurnConflictDetail.model_validate(
        non_steerable_exc.detail
    )
    assert non_steerable_detail.active_turn_id == "t-nonstream"
    assert non_steerable_detail.active_turn_first_seq == 5
    assert non_steerable_detail.steerable is False


def _thread_summary(
    *,
    preview: str | None,
    seed_request: str | None = None,
    one_shot: bool = False,
    latest_visible_message_id: int | None = 42,
) -> ThreadSummary:
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    return ThreadSummary(
        conversation_id="web_conv_thread",
        title="Thread",
        summary=None,
        profile_id="default_assistant",
        state="waiting",
        closed_by=None,
        closed_at=None,
        echo_message_id=None,
        unread_count=1,
        source_tool_call_id=None,
        anchor_message_id=None,
        seed_request=seed_request,
        preview=preview,
        preview_role="assistant" if preview is not None else None,
        latest_visible_message_id=latest_visible_message_id,
        one_shot=one_shot,
        question="What?" if one_shot else None,
        created_at=now,
        updated_at=now,
    )


def test_thread_summary_response_truncates_non_one_shot_preview_only() -> None:
    long_preview = "a" * 800
    long_seed = "s" * 800
    exact_preview = "b" * 500
    long_summary = _thread_summary(
        preview=long_preview,
        seed_request=long_seed,
        one_shot=False,
        latest_visible_message_id=77,
    )

    untruncated = thread_summary_response(long_summary, "web_conv_home")
    truncated = thread_summary_response(
        long_summary,
        "web_conv_home",
        truncate_preview=True,
    )
    at_limit = thread_summary_response(
        _thread_summary(preview=exact_preview, one_shot=False),
        "web_conv_home",
        truncate_preview=True,
    )

    assert untruncated.preview == long_preview
    assert untruncated.latest_visible_message_id == 77
    assert truncated.preview is not None
    assert len(truncated.preview) == 500
    assert truncated.preview == ("a" * 499) + "…"
    assert truncated.seed_request == long_seed
    assert truncated.latest_visible_message_id == 77
    assert at_limit.preview == exact_preview


def test_thread_summary_response_preserves_full_one_shot_preview() -> None:
    long_preview = "x" * 1200
    long_seed = "y" * 700

    response = thread_summary_response(
        _thread_summary(
            preview=long_preview,
            seed_request=long_seed,
            one_shot=True,
            latest_visible_message_id=108,
        ),
        "web_conv_home",
        truncate_preview=True,
    )

    assert response.preview == long_preview
    assert response.seed_request == long_seed
    assert response.latest_visible_message_id == 108
