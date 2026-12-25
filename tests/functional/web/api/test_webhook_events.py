"""Tests for the generic webhook events endpoint."""

import asyncio
import hashlib
import hmac
import uuid
from typing import Any
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient, Response
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from family_assistant.config_models import (
    AppConfig,
    EventSourcesConfig,
    EventSystemConfig,
    WebhookSourceConfig,
)
from family_assistant.events.processor import EventProcessor
from family_assistant.events.webhook_source import WebhookEventSource
from family_assistant.storage.database import Database
from family_assistant.storage.events import recent_events_table
from family_assistant.storage.repositories.worker_tasks import WorkerTasksRepository
from family_assistant.storage.tasks import tasks_table
from family_assistant.web.app_creator import app as fastapi_app


class _RecordingEventProcessor(EventProcessor):
    """An event processor that records what its sources emit and routes nothing."""

    def __init__(self) -> None:
        super().__init__(sources={})
        # ast-grep-ignore: no-dict-any - webhook payloads have arbitrary structure
        self.events: list[tuple[str, dict[str, Any]]] = []

    # ast-grep-ignore: no-dict-any - webhook payloads have arbitrary structure
    async def process_event(self, source_id: str, event_data: dict[str, Any]) -> None:
        self.events.append((source_id, event_data))


async def _started_webhook_source() -> tuple[
    WebhookEventSource, _RecordingEventProcessor
]:
    source = WebhookEventSource()
    processor = _RecordingEventProcessor()
    await source.start(processor)
    return source, processor


def _config_with_webhook_secrets(secrets: dict[str, SecretStr]) -> AppConfig:
    return AppConfig(
        event_system=EventSystemConfig(
            sources=EventSourcesConfig(webhook=WebhookSourceConfig(secrets=secrets))
        )
    )


@pytest.fixture
def webhook_source() -> WebhookEventSource:
    """Create a WebhookEventSource for testing."""
    return WebhookEventSource()


@pytest.fixture(autouse=True)
def _set_db_engine_on_app(db_engine: AsyncEngine) -> None:
    """Set database_engine on the shared fastapi_app state for get_db dependency."""
    fastapi_app.state.database_engine = db_engine


@pytest.mark.asyncio
async def test_webhook_event_basic_acceptance(
    db_engine: AsyncEngine,
) -> None:
    """Test that webhook endpoint accepts valid events."""
    transport = ASGITransport(app=fastapi_app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/webhook/event",
            json={
                "event_type": "alert",
                "source": "grafana",
                "title": "CPU High",
                "message": "Server CPU > 90%",
                "severity": "warning",
            },
        )

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "accepted"
        assert "event_id" in data
        # Verify event_id is a valid UUID
        uuid.UUID(data["event_id"])


@pytest.mark.asyncio
async def test_webhook_event_minimal_payload(
    db_engine: AsyncEngine,
) -> None:
    """Test that webhook endpoint accepts minimal payload with only event_type."""
    transport = ASGITransport(app=fastapi_app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/webhook/event",
            json={
                "event_type": "test",
            },
        )

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "accepted"


@pytest.mark.asyncio
async def test_webhook_event_with_extra_fields(
    db_engine: AsyncEngine,
) -> None:
    """Test that webhook endpoint accepts extra fields in payload."""
    transport = ASGITransport(app=fastapi_app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/webhook/event",
            json={
                "event_type": "build",
                "source": "github",
                "custom_field": "custom_value",
                "nested": {"key": "value"},
            },
        )

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "accepted"


@pytest.mark.asyncio
async def test_webhook_event_missing_event_type(
    db_engine: AsyncEngine,
) -> None:
    """Test that webhook endpoint rejects payload without event_type."""
    transport = ASGITransport(app=fastapi_app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            "/webhook/event",
            json={
                "source": "grafana",
                "message": "No event_type",
            },
        )

        assert response.status_code == 422


@pytest.mark.asyncio
async def test_webhook_event_signature_required_when_secret_configured(
    db_engine: AsyncEngine,
) -> None:
    """Test that signature is required when source has a configured secret."""
    transport = ASGITransport(app=fastapi_app)

    config = _config_with_webhook_secrets({"grafana": SecretStr("test-secret")})

    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        with patch.object(fastapi_app.state, "config", config, create=True):
            # Request without signature should be rejected
            response = await client.post(
                "/webhook/event",
                json={
                    "event_type": "alert",
                    "source": "grafana",
                    "message": "Test alert",
                },
            )

            assert response.status_code == 401
            assert "Signature required" in response.json()["detail"]


@pytest.mark.asyncio
async def test_webhook_event_invalid_signature_rejected(
    db_engine: AsyncEngine,
) -> None:
    """Test that invalid signature is rejected."""
    transport = ASGITransport(app=fastapi_app)

    config = _config_with_webhook_secrets({"grafana": SecretStr("test-secret")})

    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        with patch.object(fastapi_app.state, "config", config, create=True):
            response = await client.post(
                "/webhook/event",
                headers={"X-Webhook-Signature": "sha256=invalid"},
                json={
                    "event_type": "alert",
                    "source": "grafana",
                    "message": "Test alert",
                },
            )

            assert response.status_code == 403
            assert "Invalid signature" in response.json()["detail"]


@pytest.mark.asyncio
async def test_webhook_event_valid_signature_accepted(
    db_engine: AsyncEngine,
) -> None:
    """Test that valid signature is accepted."""
    transport = ASGITransport(app=fastapi_app)

    secret = "test-secret"
    payload = b'{"event_type": "alert", "source": "grafana", "message": "Test alert"}'

    # Compute valid signature
    expected_signature = hmac.new(
        secret.encode(),
        payload,
        hashlib.sha256,
    ).hexdigest()

    config = _config_with_webhook_secrets({"grafana": SecretStr(secret)})

    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        with patch.object(fastapi_app.state, "config", config, create=True):
            response = await client.post(
                "/webhook/event",
                headers={
                    "X-Webhook-Signature": f"sha256={expected_signature}",
                    "Content-Type": "application/json",
                },
                content=payload,
            )

            assert response.status_code == 200
            data = response.json()
            assert data["status"] == "accepted"


@pytest.mark.asyncio
async def test_webhook_event_no_signature_needed_for_unconfigured_source(
    db_engine: AsyncEngine,
) -> None:
    """Test that no signature is needed for sources without configured secrets."""
    transport = ASGITransport(app=fastapi_app)

    config = _config_with_webhook_secrets({"grafana": SecretStr("test-secret")})

    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        with patch.object(fastapi_app.state, "config", config, create=True):
            # Request from 'github' (no secret configured) should succeed without signature
            response = await client.post(
                "/webhook/event",
                json={
                    "event_type": "build",
                    "source": "github",
                    "message": "Build completed",
                },
            )

            assert response.status_code == 200
            data = response.json()
            assert data["status"] == "accepted"


@pytest.mark.asyncio
async def test_worker_started_uses_nonpersisted_callback_token_header(
    db_engine: AsyncEngine,
) -> None:
    """Worker start proof bypasses source signing and is excluded from event data."""
    callback_token = "worker-callback-token"
    db_context = Database(engine=db_engine)
    await db_context.worker_tasks.create_task(
        task_id="worker-start-task",
        conversation_id="conv-1",
        interface_type="test",
        task_description="Worker start callback",
        callback_token=callback_token,
    )

    config = _config_with_webhook_secrets({"worker": SecretStr("source-secret")})
    event_source, processor = await _started_webhook_source()
    transport = ASGITransport(app=fastapi_app)

    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        with (
            patch.object(fastapi_app.state, "config", config, create=True),
            patch.object(
                fastapi_app.state,
                "webhook_source",
                event_source,
                create=True,
            ),
        ):
            response = await client.post(
                "/webhook/event?event_type=worker_started",
                headers={"X-Worker-Callback-Token": callback_token},
                json={
                    "title": "Worker task started",
                    "data": {
                        "task_id": "worker-start-task",
                        "callback_token": callback_token,
                    },
                },
            )

    assert response.status_code == 200
    assert len(processor.events) == 1
    emitted_event = processor.events[0][1]
    assert emitted_event["source"] is None
    assert emitted_event["data"] == {"task_id": "worker-start-task"}
    db_context = Database(engine=db_engine)
    task = await db_context.worker_tasks.get_task("worker-start-task")
    assert task is not None
    assert task["status"] == "running"


async def _create_worker_task(db: Database, task_id: str, token: str | None) -> None:
    await db.worker_tasks.create_task(
        task_id=task_id,
        conversation_id="conv-1",
        interface_type="test",
        task_description="Worker completion callback",
        callback_token=token,
    )


async def _post_completion(
    # ast-grep-ignore: no-dict-any - webhook payloads have arbitrary structure
    data: dict[str, Any] | None,
    *,
    raise_app_exceptions: bool = True,
) -> Response:
    transport = ASGITransport(
        app=fastapi_app, raise_app_exceptions=raise_app_exceptions
    )
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        return await client.post(
            "/webhook/event?event_type=worker_completion",
            json={"source": "ai-worker", "data": data},
        )


@pytest.mark.asyncio
async def test_worker_completion_fires_listener_once_without_callback_token(
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A repeated completion neither rewrites the result nor fires a listener.

    The listener is a persistent one, so nothing but the completion path itself
    keeps the duplicate from firing it.
    """
    token = "synthetic-callback-token"
    db = Database(engine=db_engine)
    await _create_worker_task(db, "worker-done", token)
    await db.events.create_event_listener(
        name="worker-done-listener",
        source_id="webhook",
        match_conditions={
            "event_type": "worker_completion",
            "data.task_id": "worker-done",
        },
        conversation_id="conv-1",
        interface_type="test",
        action_config={"context": "Worker finished."},
    )
    source = WebhookEventSource()
    processor = EventProcessor(
        sources={"webhook": source}, get_db_context_func=lambda: db
    )
    await processor.start()
    monkeypatch.setattr(fastapi_app.state, "webhook_source", source, raising=False)

    payload = {
        "task_id": "worker-done",
        "outcome": "success",
        "output": "first result",
        "exit_code": 0,
        "callback_token": token,
    }
    first = await _post_completion(payload)
    recorded = await db.worker_tasks.get_task("worker-done")
    repeat = await _post_completion({
        **payload,
        "outcome": "failure",
        "output": "second result",
    })

    assert first.json()["status"] == "accepted"
    assert repeat.status_code == 200
    assert repeat.json()["status"] == "ignored"
    assert recorded is not None
    assert recorded["status"] == "success"
    assert recorded.get("summary") == "first result"
    assert await db.worker_tasks.get_task("worker-done") == recorded

    actions = await db.fetch_all(
        select(tasks_table).where(tasks_table.c.task_type == "llm_callback")
    )
    assert len(actions) == 1
    assert "first result" in str(actions[0]["payload"])
    assert token not in str(actions[0]["payload"])
    events = await db.fetch_all(select(recent_events_table))
    assert len(events) == 1
    assert "first result" in str(events[0]["event_data"])
    assert token not in str(events[0]["event_data"])


@pytest.mark.asyncio
async def test_concurrent_worker_completions_publish_once(
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Of several simultaneous completions, exactly one is accepted."""
    db = Database(engine=db_engine)
    await _create_worker_task(db, "worker-race", None)
    source, processor = await _started_webhook_source()
    monkeypatch.setattr(fastapi_app.state, "webhook_source", source, raising=False)

    responses = await asyncio.gather(*[
        _post_completion({"task_id": "worker-race", "outcome": "success"})
        for _ in range(4)
    ])

    statuses = sorted(response.json()["status"] for response in responses)
    assert statuses == ["accepted", "ignored", "ignored", "ignored"]
    assert len(processor.events) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "data",
    [
        pytest.param(None, id="no-data"),
        pytest.param({"outcome": "success"}, id="no-task-id"),
        pytest.param({"task_id": "unknown", "outcome": "success"}, id="unknown-task"),
        pytest.param(
            {"task_id": "worker-guarded", "outcome": "success"}, id="missing-token"
        ),
        pytest.param(
            {
                "task_id": "worker-guarded",
                "outcome": "success",
                "callback_token": "wrong-token",
            },
            id="invalid-token",
        ),
    ],
)
async def test_rejected_worker_completion_is_not_published(
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    # ast-grep-ignore: no-dict-any - webhook payloads have arbitrary structure
    data: dict[str, Any] | None,
) -> None:
    """A completion that fails validation leaves the task alone and emits nothing."""
    db = Database(engine=db_engine)
    await _create_worker_task(db, "worker-guarded", "synthetic-callback-token")
    source, processor = await _started_webhook_source()
    monkeypatch.setattr(fastapi_app.state, "webhook_source", source, raising=False)

    response = await _post_completion(data)

    assert response.status_code == 200
    assert response.json()["status"] == "ignored"
    assert processor.events == []
    task = await db.worker_tasks.get_task("worker-guarded")
    assert task is not None
    assert task["status"] == "pending"


@pytest.mark.asyncio
async def test_worker_completion_for_cancelled_task_is_not_published(
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A late completion does not revive a task the user cancelled."""
    db = Database(engine=db_engine)
    await _create_worker_task(db, "worker-cancelled", None)
    await db.worker_tasks.update_task_status("worker-cancelled", "cancelled")
    source, processor = await _started_webhook_source()
    monkeypatch.setattr(fastapi_app.state, "webhook_source", source, raising=False)

    response = await _post_completion({
        "task_id": "worker-cancelled",
        "outcome": "success",
    })

    assert response.json()["status"] == "ignored"
    assert processor.events == []
    task = await db.worker_tasks.get_task("worker-cancelled")
    assert task is not None
    assert task["status"] == "cancelled"


@pytest.mark.asyncio
async def test_worker_completion_replaces_inferred_failure(
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A worker that outlived a restart still delivers its real result.

    Startup reconciliation fails tasks the new process does not know about,
    though their workers may still be running.
    """
    db = Database(engine=db_engine)
    await _create_worker_task(db, "worker-survivor", None)
    await db.worker_tasks.update_task_status(
        "worker-survivor", "failed", error_message="Task not found: job-1"
    )
    source, processor = await _started_webhook_source()
    monkeypatch.setattr(fastapi_app.state, "webhook_source", source, raising=False)

    response = await _post_completion(
        {"task_id": "worker-survivor", "outcome": "success", "output": "real result"},
    )

    assert response.json()["status"] == "accepted"
    assert len(processor.events) == 1
    task = await db.worker_tasks.get_task("worker-survivor")
    assert task is not None
    assert task["status"] == "success"
    assert task.get("summary") == "real result"
    assert task.get("error_message") is None


@pytest.mark.asyncio
async def test_worker_completion_write_failure_is_not_published(
    db_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A completion that could not be saved errors, and a retry then succeeds."""
    db = Database(engine=db_engine)
    await _create_worker_task(db, "worker-write-fails", None)
    source, processor = await _started_webhook_source()
    monkeypatch.setattr(fastapi_app.state, "webhook_source", source, raising=False)
    payload = {"task_id": "worker-write-fails", "outcome": "success"}

    with patch.object(
        WorkerTasksRepository,
        "record_completion",
        autospec=True,
        side_effect=RuntimeError("injected write failure"),
    ):
        failed = await _post_completion(payload, raise_app_exceptions=False)

    assert failed.status_code == 500
    assert processor.events == []

    retried = await _post_completion(payload)
    assert retried.json()["status"] == "accepted"
    assert len(processor.events) == 1


@pytest.mark.asyncio
async def test_webhook_source_emit_event() -> None:
    """Test WebhookEventSource emit_event method."""
    source = WebhookEventSource()

    processor = _RecordingEventProcessor()
    await source.start(processor)

    event_data = {
        "event_type": "test",
        "source": "test-source",
        "message": "Test message",
    }

    await source.emit_event(event_data)

    assert processor.events == [("webhook", event_data)]


@pytest.mark.asyncio
async def test_webhook_source_emit_event_not_running() -> None:
    """Test WebhookEventSource emit_event returns None when not running."""
    source = WebhookEventSource()

    # Source is not started, should return None
    result = await source.emit_event({"event_type": "test"})

    assert result is None


@pytest.mark.asyncio
async def test_webhook_source_lifecycle() -> None:
    """Test WebhookEventSource start/stop lifecycle."""
    source = WebhookEventSource()
    processor = _RecordingEventProcessor()
    await source.start(processor)
    event_data = {"event_type": "test", "event_id": "event-1"}

    assert await source.emit_event(event_data) == "event-1"
    assert processor.events == [("webhook", event_data)]

    await source.stop()
    assert await source.emit_event(event_data) is None
    assert processor.events == [("webhook", event_data)]


@pytest.mark.asyncio
async def test_webhook_event_type_via_query_param(
    db_engine: AsyncEngine,
) -> None:
    """Test that event_type can be provided via query parameter."""
    transport = ASGITransport(app=fastapi_app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        # Provide event_type in query param, not in body
        response = await client.post(
            "/webhook/event?event_type=alert",
            json={
                "source": "alertmanager",
                "message": "Test alert from alertmanager",
            },
        )

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "accepted"


@pytest.mark.asyncio
async def test_webhook_event_type_query_param_overrides_body(
    db_engine: AsyncEngine,
) -> None:
    """Test that query param event_type overrides body event_type."""
    transport = ASGITransport(app=fastapi_app)

    event_source, processor = await _started_webhook_source()

    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        with patch.object(
            fastapi_app.state, "webhook_source", event_source, create=True
        ):
            response = await client.post(
                "/webhook/event?event_type=query_type",
                json={
                    "event_type": "body_type",
                    "source": "test",
                },
            )

            assert response.status_code == 200

            assert len(processor.events) == 1
            event_data = processor.events[0][1]
            assert event_data["event_type"] == "query_type"


@pytest.mark.asyncio
async def test_webhook_source_via_query_param(
    db_engine: AsyncEngine,
) -> None:
    """Test that source can be provided via query parameter."""
    transport = ASGITransport(app=fastapi_app)

    event_source, processor = await _started_webhook_source()

    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        with patch.object(
            fastapi_app.state, "webhook_source", event_source, create=True
        ):
            response = await client.post(
                "/webhook/event?source=query_source",
                json={
                    "event_type": "test",
                },
            )

            assert response.status_code == 200

            assert len(processor.events) == 1
            event_data = processor.events[0][1]
            assert event_data["source"] == "query_source"


@pytest.mark.asyncio
async def test_webhook_source_priority_header_over_query(
    db_engine: AsyncEngine,
) -> None:
    """Test that header source takes priority over query param source."""
    transport = ASGITransport(app=fastapi_app)

    event_source, processor = await _started_webhook_source()

    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        with patch.object(
            fastapi_app.state, "webhook_source", event_source, create=True
        ):
            response = await client.post(
                "/webhook/event?source=query_source",
                headers={"X-Webhook-Source": "header_source"},
                json={
                    "event_type": "test",
                    "source": "body_source",
                },
            )

            assert response.status_code == 200

            assert len(processor.events) == 1
            event_data = processor.events[0][1]
            assert event_data["source"] == "header_source"


@pytest.mark.asyncio
async def test_webhook_alertmanager_style_request(
    db_engine: AsyncEngine,
) -> None:
    """Test that alertmanager-style requests work (event_type and source in URL)."""
    transport = ASGITransport(app=fastapi_app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        # Alertmanager sends event_type in URL, alerts in body
        response = await client.post(
            "/webhook/event?event_type=alertmanager&source=prometheus",
            json={
                "alerts": [
                    {
                        "status": "firing",
                        "labels": {"alertname": "HighCPU"},
                        "annotations": {"summary": "CPU is high"},
                    }
                ],
            },
        )

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "accepted"


@pytest.mark.asyncio
async def test_webhook_system_fields_cannot_be_overwritten(
    db_engine: AsyncEngine,
) -> None:
    """Test that system-generated fields cannot be overwritten by payload extra fields."""
    transport = ASGITransport(app=fastapi_app)

    event_source, processor = await _started_webhook_source()

    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        with patch.object(
            fastapi_app.state, "webhook_source", event_source, create=True
        ):
            response = await client.post(
                "/webhook/event",
                json={
                    "event_type": "test",
                    "source": "test_source",
                    # Try to inject malicious values via extra fields
                    "event_id": "malicious-id",
                },
            )

            assert response.status_code == 200

            assert len(processor.events) == 1
            event_data = processor.events[0][1]
            assert event_data["event_id"] == response.json()["event_id"]
            assert event_data["event_id"] != "malicious-id"
            uuid.UUID(event_data["event_id"])
