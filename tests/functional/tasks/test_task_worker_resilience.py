"""
Tests for TaskWorker resilience features including timeout and health monitoring.
"""

import asyncio
import contextlib
import inspect
import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from family_assistant.config_models import AppConfig, ToolsConfig
from family_assistant.delegation_security import DelegationSecurityLevel
from family_assistant.embeddings import MockEmbeddingGenerator
from family_assistant.llm.messages import UserMessage
from family_assistant.processing import ProcessingService, ProcessingServiceConfig
from family_assistant.processing.types import ChatInteractionResult
from family_assistant.storage.database import Database
from family_assistant.storage.message_history import message_history_table
from family_assistant.storage.repositories.tasks import TasksRepository
from family_assistant.storage.tasks import TaskPriority, tasks_table
from family_assistant.storage.types import ActionConfig, TaskDict
from family_assistant.task_worker import (
    SCHEDULE_AUTOMATION_ADVANCE_TASK_TYPE,
    TaskWorker,
    handle_llm_callback,
)
from family_assistant.tools.infrastructure import LocalToolsProvider
from family_assistant.tools.types import ToolExecutionContext
from family_assistant.utils.clock import MockClock
from tests.helpers import wait_for_condition, wait_for_tasks_to_complete
from tests.mocks.idle_processing_service import make_idle_processing_service
from tests.mocks.mock_llm import RuleBasedMockLLMClient
from tests.mocks.recording_chat_interface import RecordingChatInterface

logger = logging.getLogger(__name__)


async def _get_tasks_for_automation(
    engine: AsyncEngine,
    automation_id: int,
) -> list[TaskDict]:
    db_context = Database(engine=engine)
    rows = await db_context.fetch_all(
        select(tasks_table).order_by(tasks_table.c.created_at)
    )

    tasks: list[TaskDict] = []
    for row in rows:
        task = cast("TaskDict", dict(row))
        payload = task.get("payload") or {}
        if payload.get("automation_id") == str(automation_id):
            tasks.append(task)
    return tasks


async def _get_task(engine: AsyncEngine, task_id: str) -> TaskDict | None:
    db_context = Database(engine=engine)
    row = await db_context.fetch_one(
        select(tasks_table).where(tasks_table.c.task_id == task_id)
    )
    if row is None:
        return None
    return cast("TaskDict", dict(row))


async def _make_schedule_task_due_now(
    engine: AsyncEngine,
    automation_id: int,
    scheduled_at: datetime,
    *,
    max_retries: int,
) -> TaskDict:
    tasks = await _get_tasks_for_automation(engine, automation_id)
    pending_tasks = [task for task in tasks if task["status"] == "pending"]
    assert len(pending_tasks) == 1
    task = pending_tasks[0]

    db_context = Database(engine=engine)
    await db_context.execute(
        update(tasks_table)
        .where(tasks_table.c.task_id == task["task_id"])
        .values(scheduled_at=scheduled_at, max_retries=max_retries)
    )

    updated_task = await _get_task(engine, task["task_id"])
    assert updated_task is not None
    return updated_task


class ScriptedTurnProcessingService(ProcessingService):
    """A real ``ProcessingService`` whose turns return scripted outcomes.

    Each ``handle_chat_interaction`` call consumes the next outcome: a result is
    returned, an exception is raised. Calls are counted so a test can tell
    whether a retry re-ran the turn.
    """

    def __init__(self, *outcomes: ChatInteractionResult | Exception) -> None:
        super().__init__(
            llm_client=RuleBasedMockLLMClient(rules=[]),
            tools_provider=LocalToolsProvider(definitions=[], implementations={}),
            service_config=ProcessingServiceConfig(
                id="test_profile",
                prompts={"system_prompt": "You are a helpful assistant."},
                timezone=ZoneInfo("UTC"),
                history_compact_at_tokens=100_000,
                history_max_age_hours=24,
                tools_config=ToolsConfig(),
                delegation_security_level=DelegationSecurityLevel.UNRESTRICTED,
            ),
            context_providers=[],
            server_url=None,
            app_config=AppConfig(),
        )
        self._outcomes = list(outcomes)
        self.turn_count = 0

    async def handle_chat_interaction(
        self,
        *args: object,
        **kwargs: object,
    ) -> ChatInteractionResult:
        # Checked against the real signature, so a call the real service would
        # reject fails here too.
        inspect.signature(ProcessingService.handle_chat_interaction).bind(
            self, *args, **kwargs
        )
        self.turn_count += 1
        assert self._outcomes, f"unexpected turn #{self.turn_count}"
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


async def _create_schedule_automation(
    engine: AsyncEngine,
    *,
    action_type: str,
    action_config: dict[str, str | bool],
    conversation_id: str,
) -> int:
    db_context = Database(engine=engine)
    return await db_context.schedule_automations.create(
        name=f"Resilience {action_type} {conversation_id}",
        recurrence_rule="FREQ=MINUTELY",
        action_type=action_type,
        action_config=cast("ActionConfig", action_config),
        conversation_id=conversation_id,
        interface_type="telegram",
        timezone=ZoneInfo("UTC"),
    )


async def _wait_for_one_next_schedule_task(
    engine: AsyncEngine,
    automation_id: int,
    original_task_id: str,
) -> TaskDict:
    async def next_schedule_task_exists() -> TaskDict | None:
        tasks = await _get_tasks_for_automation(engine, automation_id)
        original = next(task for task in tasks if task["task_id"] == original_task_id)
        pending_next = [
            task
            for task in tasks
            if task["status"] == "pending"
            and task["task_id"] != original_task_id
            and task["task_type"] != SCHEDULE_AUTOMATION_ADVANCE_TASK_TYPE
        ]
        if original["status"] in {"done", "failed"} and len(pending_next) == 1:
            return pending_next[0]
        return None

    next_task = await wait_for_condition(
        next_schedule_task_exists,
        timeout=10.0,
        description="next schedule automation task",
    )
    assert next_task is not None
    return next_task


@pytest.mark.asyncio
async def test_task_handler_timeout(
    db_engine: AsyncEngine,
) -> None:
    """Test that a handler timeout causes task failure."""
    test_timeout = 1.0  # Use 1 second timeout

    # Create events for worker coordination
    shutdown_event = asyncio.Event()
    new_task_event = asyncio.Event()

    # Create worker with custom timeout - no global patching needed
    worker = TaskWorker(
        processing_service=make_idle_processing_service(),
        chat_interface=RecordingChatInterface(),
        calendar_config={},
        timezone=ZoneInfo("UTC"),
        embedding_generator=MockEmbeddingGenerator(),
        shutdown_event_instance=shutdown_event,
        engine=db_engine,
        handler_timeout=test_timeout,  # Set timeout per instance
    )

    # Handler that will definitely timeout: it never completes on its own, so
    # only the handler timeout can end it.
    async def hanging_handler(
        # ast-grep-ignore: no-dict-any - task handler context has dynamic external dependency fields
        exec_context: ToolExecutionContext,
        # ast-grep-ignore: no-dict-any - task payload has dynamic mixed-type fields
        payload: dict[str, Any],
    ) -> None:
        logger.info("Hanging handler started, will block forever")
        await asyncio.Event().wait()
        logger.info("Hanging handler finished (should not reach here)")

    worker.register_task_handler("hang", hanging_handler)

    # Start worker task
    worker_task = asyncio.create_task(worker.run(new_task_event))
    logger.info("Started TaskWorker in background")

    # Create a task with 0 retries allowed to avoid retry delays
    db_context = Database(engine=db_engine)
    await db_context.tasks.enqueue(
        task_id="timeout_test",
        task_type="hang",
        payload={},
        max_retries_override=0,  # No retries to avoid retry delays in test
        priority=TaskPriority.INTERACTIVE,
    )
    logger.info("Created test task with ID: timeout_test")

    # Wake up worker to process task immediately
    new_task_event.set()
    logger.info("Signaled worker to process task")

    # Wait for task to be processed (it should timeout and fail immediately with no retries)
    await wait_for_tasks_to_complete(
        engine=db_engine,
        timeout_seconds=10.0,  # Give enough time for timeout + processing
        task_ids={"timeout_test"},
        allow_failures=True,
    )
    logger.info("Task processing completed")

    # Stop the worker
    shutdown_event.set()
    new_task_event.set()  # Wake worker so it sees shutdown

    try:
        await asyncio.wait_for(worker_task, timeout=5.0)
    except TimeoutError:
        logger.warning("Worker did not shut down cleanly, canceling")
        worker_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await worker_task

    # Check task was marked as failed due to timeout
    db_context = Database(engine=db_engine)
    stmt = select(tasks_table).where(tasks_table.c.task_id == "timeout_test")
    tasks = await db_context.fetch_all(stmt)
    task = tasks[0] if tasks else None

    assert task is not None, "Task not found in database"
    # Task should have failed immediately since max_retries=0
    assert task["status"] == "failed", (
        f"Expected status 'failed', got '{task['status']}'"
    )
    assert task["retry_count"] == 0, (
        f"Expected retry_count 0, got {task['retry_count']}"
    )  # No retries were allowed
    assert "TimeoutError" in (task["error"] or ""), (
        f"Expected 'TimeoutError' in error, got: {task['error']}"
    )
    logger.info(f"Task correctly failed with timeout: {task['error']}")


@pytest.mark.asyncio
async def test_successful_handler_completes(
    task_worker_manager: Callable[..., tuple[TaskWorker, asyncio.Event, asyncio.Event]],
) -> None:
    """Test that successful handlers mark tasks as completed."""
    # Create worker using the fixture factory
    worker, new_task_event, shutdown_event = task_worker_manager(
        processing_service=make_idle_processing_service(),
        chat_interface=RecordingChatInterface(),
    )
    engine = worker.engine
    assert engine is not None

    # Quick handler that completes
    async def quick_handler(
        # ast-grep-ignore: no-dict-any - task handler context has dynamic external dependency fields
        exec_context: ToolExecutionContext,
        # ast-grep-ignore: no-dict-any - task payload has dynamic mixed-type fields
        payload: dict[str, Any],
    ) -> None:
        logger.info("Quick handler executed")

    worker.register_task_handler("quick", quick_handler)

    # Create a task
    db_context = Database(engine=engine)
    await db_context.tasks.enqueue(
        task_id="success_test",
        task_type="quick",
        payload={},
        priority=TaskPriority.INTERACTIVE,
    )

    # Small delay to ensure task is committed (important for postgres)
    # ast-grep-ignore: no-asyncio-sleep-in-tests - Testing task worker timing behavior
    await asyncio.sleep(0.1)

    # Wake up worker to process task (the fixture has already started the worker)
    new_task_event.set()

    # Wait for task to complete
    await wait_for_tasks_to_complete(
        engine=engine,
        timeout_seconds=10.0,
        task_ids={"success_test"},
    )

    # Check task completed
    db_context = Database(engine=engine)
    stmt = select(tasks_table).where(tasks_table.c.task_id == "success_test")
    tasks = await db_context.fetch_all(stmt)
    task = tasks[0] if tasks else None

    assert task is not None, "Task not found in database"
    assert task["status"] == "done", f"Expected status 'done', got '{task['status']}'"


@pytest.mark.asyncio
async def test_task_worker_context_includes_taint_tracker(
    task_worker_manager: Callable[..., tuple[TaskWorker, asyncio.Event, asyncio.Event]],
) -> None:
    """Task, automation, and script handlers must not run taint-blind."""
    worker, new_task_event, _shutdown_event = task_worker_manager(
        processing_service=make_idle_processing_service(),
        chat_interface=RecordingChatInterface(),
    )
    engine = worker.engine
    assert engine is not None
    received_contexts: list[ToolExecutionContext] = []

    async def handler(
        # ast-grep-ignore: no-dict-any - task handler context has dynamic external dependency fields
        exec_context: ToolExecutionContext,
        # ast-grep-ignore: no-dict-any - task payload has dynamic mixed-type fields
        payload: dict[str, Any],
    ) -> None:
        received_contexts.append(exec_context)

    worker.register_task_handler("captures_context", handler)

    db_context = Database(engine=engine)
    await db_context.tasks.enqueue(
        task_id="taint_context_test",
        task_type="captures_context",
        payload={},
        priority=TaskPriority.INTERACTIVE,
    )

    # ast-grep-ignore: no-asyncio-sleep-in-tests - Testing task worker timing behavior
    await asyncio.sleep(0.1)
    new_task_event.set()

    await wait_for_tasks_to_complete(
        engine=engine,
        timeout_seconds=10.0,
        task_ids={"taint_context_test"},
    )

    assert len(received_contexts) == 1
    assert received_contexts[0].taint_tracker is not None


@pytest.mark.asyncio
async def test_retry_exhaustion_leads_to_failure(
    task_worker_manager: Callable[..., tuple[TaskWorker, asyncio.Event, asyncio.Event]],
    mock_clock: MockClock,
) -> None:
    """Test that a task retries once on failure, then fails permanently once retries are exhausted."""
    # Create worker using the fixture factory with short timeout
    worker, new_task_event, shutdown_event = task_worker_manager(
        processing_service=make_idle_processing_service(),
        chat_interface=RecordingChatInterface(),
        handler_timeout=0.1,  # Very short timeout to make test fast
    )
    engine = worker.engine
    assert engine is not None

    # Handler that always times out: it never completes on its own, so only
    # the handler timeout can end an attempt.
    async def timeout_handler(
        # ast-grep-ignore: no-dict-any - task handler context has dynamic external dependency fields
        exec_context: ToolExecutionContext,
        # ast-grep-ignore: no-dict-any - task payload has dynamic mixed-type fields
        payload: dict[str, Any],
    ) -> None:
        await asyncio.Event().wait()

    worker.register_task_handler("timeout", timeout_handler)

    # Create task with exactly one retry allowed
    db_context = Database(engine=engine)
    await db_context.tasks.enqueue(
        task_id="retry_exhaustion_test",
        task_type="timeout",
        payload={},
        max_retries_override=1,
        priority=TaskPriority.INTERACTIVE,
    )

    # Wake up worker to process task
    new_task_event.set()

    async def task_rescheduled_for_retry() -> TaskDict | None:
        task = await _get_task(engine, "retry_exhaustion_test")
        if (
            task is not None
            and task["status"] == "pending"
            and task["retry_count"] == 1
        ):
            return task
        return None

    retried_task = await wait_for_condition(
        task_rescheduled_for_retry,
        timeout=10.0,
        description="task rescheduled for retry after first timeout",
    )
    assert retried_task is not None
    assert "TimeoutError" in (retried_task["error"] or "")

    # Advance past the exponential backoff delay and wake the worker so it
    # picks the retried attempt back up, which then also times out.
    mock_clock.advance(timedelta(seconds=10))
    new_task_event.set()

    await wait_for_tasks_to_complete(
        engine=engine,
        timeout_seconds=10.0,
        task_ids={"retry_exhaustion_test"},
        allow_failures=True,
    )

    # Check task failed permanently after exhausting its single retry
    task = await _get_task(engine, "retry_exhaustion_test")
    assert task is not None
    assert task["status"] == "failed"
    assert task["retry_count"] == 1
    assert "TimeoutError" in (task["error"] or "")


@pytest.mark.asyncio
async def test_failed_schedule_script_reschedules_after_retry_exhaustion(
    task_worker_manager: Callable[..., tuple[TaskWorker, asyncio.Event, asyncio.Event]],
) -> None:
    """A schedule automation script keeps recurring after an exhausted failure."""
    worker, new_task_event, shutdown_event = task_worker_manager(
        processing_service=make_idle_processing_service(),
        chat_interface=RecordingChatInterface(),
    )
    engine = worker.engine
    assert engine is not None

    async def failing_handler(
        # ast-grep-ignore: no-dict-any - task handler context has dynamic external dependency fields
        exec_context: ToolExecutionContext,
        # ast-grep-ignore: no-dict-any - task payload has dynamic mixed-type fields
        payload: dict[str, Any],
    ) -> None:
        raise RuntimeError("scheduled script failed")

    worker.register_task_handler("script_execution", failing_handler)

    automation_id = await _create_schedule_automation(
        engine,
        action_type="script",
        action_config={
            "script_code": "raise RuntimeError('scheduled script failed')",
            "notify_on_failure": False,
        },
        conversation_id="schedule-script-failure",
    )
    original_task = await _make_schedule_task_due_now(
        engine,
        automation_id,
        worker.clock.now(),
        max_retries=0,
    )

    new_task_event.set()
    await wait_for_tasks_to_complete(
        engine=engine,
        timeout_seconds=10.0,
        task_ids={original_task["task_id"]},
        allow_failures=True,
    )

    next_task = await _wait_for_one_next_schedule_task(
        engine, automation_id, original_task["task_id"]
    )
    assert next_task["task_type"] == "script_execution"

    db_context = Database(engine=engine)
    automation = await db_context.schedule_automations.get_by_id(automation_id)
    assert automation is not None
    assert automation["execution_count"] == 1
    assert automation["last_execution_at"] is not None


@pytest.mark.asyncio
async def test_failed_schedule_llm_callback_delivers_error_once_and_reschedules(
    task_worker_manager: Callable[..., tuple[TaskWorker, asyncio.Event, asyncio.Event]],
) -> None:
    """A delivered callback error fails once and still advances the schedule."""
    processing_service = ScriptedTurnProcessingService(
        ChatInteractionResult.error(
            text_reply="User-visible callback error.",
            error_traceback="callback exploded",
        )
    )
    chat_interface = RecordingChatInterface()
    worker, new_task_event, shutdown_event = task_worker_manager(
        processing_service=processing_service,
        chat_interface=chat_interface,
    )
    engine = worker.engine
    assert engine is not None
    worker.register_task_handler("llm_callback", handle_llm_callback)

    automation_id = await _create_schedule_automation(
        engine,
        action_type="wake_llm",
        action_config={"context": "trigger a failing callback"},
        conversation_id="schedule-llm-failure",
    )
    original_task = await _make_schedule_task_due_now(
        engine,
        automation_id,
        worker.clock.now(),
        max_retries=3,
    )

    new_task_event.set()
    await wait_for_tasks_to_complete(
        engine=engine,
        timeout_seconds=10.0,
        task_ids={original_task["task_id"]},
        allow_failures=True,
    )

    completed_task = await _get_task(engine, original_task["task_id"])
    assert completed_task is not None
    assert completed_task["status"] == "failed"
    assert completed_task["retry_count"] == 0
    assert "callback exploded" in (completed_task["error"] or "")

    next_task = await _wait_for_one_next_schedule_task(
        engine, automation_id, original_task["task_id"]
    )
    assert next_task["task_type"] == "llm_callback"
    assert [message.text for message in chat_interface.sent] == [
        "User-visible callback error."
    ]


@pytest.mark.asyncio
async def test_retryable_schedule_failure_does_not_reschedule_next_run(
    task_worker_manager: Callable[..., tuple[TaskWorker, asyncio.Event, asyncio.Event]],
) -> None:
    """Schedule automations wait for retries before advancing the recurrence."""
    worker, new_task_event, shutdown_event = task_worker_manager(
        processing_service=make_idle_processing_service(),
        chat_interface=RecordingChatInterface(),
    )
    engine = worker.engine
    assert engine is not None

    async def failing_handler(
        # ast-grep-ignore: no-dict-any - task handler context has dynamic external dependency fields
        exec_context: ToolExecutionContext,
        # ast-grep-ignore: no-dict-any - task payload has dynamic mixed-type fields
        payload: dict[str, Any],
    ) -> None:
        raise RuntimeError("retry me")

    worker.register_task_handler("script_execution", failing_handler)

    automation_id = await _create_schedule_automation(
        engine,
        action_type="script",
        action_config={"script_code": "raise RuntimeError('retry me')"},
        conversation_id="schedule-retryable-failure",
    )
    original_task = await _make_schedule_task_due_now(
        engine,
        automation_id,
        worker.clock.now(),
        max_retries=1,
    )

    new_task_event.set()

    async def task_was_rescheduled_for_retry() -> TaskDict | None:
        task = await _get_task(engine, original_task["task_id"])
        if (
            task is not None
            and task["status"] == "pending"
            and task["retry_count"] == 1
            and task["error"]
        ):
            return task
        return None

    retried_task = await wait_for_condition(
        task_was_rescheduled_for_retry,
        timeout=10.0,
        description="schedule automation task retry",
    )
    assert retried_task is not None
    assert retried_task["task_id"] == original_task["task_id"]

    tasks = await _get_tasks_for_automation(engine, automation_id)
    assert [task for task in tasks if task["task_id"] != original_task["task_id"]] == []

    db_context = Database(engine=engine)
    automation = await db_context.schedule_automations.get_by_id(automation_id)
    assert automation is not None
    assert automation["execution_count"] == 0
    assert automation["last_execution_at"] is None


@pytest.mark.asyncio
async def test_schedule_advance_enqueued_when_retry_reschedule_fails(
    task_worker_manager: Callable[..., tuple[TaskWorker, asyncio.Event, asyncio.Event]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If retry rescheduling fails into terminal failure, schedule advancement remains retryable."""
    worker, new_task_event, shutdown_event = task_worker_manager(
        processing_service=make_idle_processing_service(),
        chat_interface=RecordingChatInterface(),
    )
    engine = worker.engine
    assert engine is not None

    async def failing_handler(
        # ast-grep-ignore: no-dict-any - task handler context has dynamic external dependency fields
        exec_context: ToolExecutionContext,
        # ast-grep-ignore: no-dict-any - task payload has dynamic mixed-type fields
        payload: dict[str, Any],
    ) -> None:
        raise RuntimeError("scheduled action failed")

    worker.register_task_handler("script_execution", failing_handler)

    async def fail_reschedule_for_retry(
        repository: TasksRepository,
        task_id: str,
        next_scheduled_at: datetime,
        new_retry_count: int,
        error: str,
    ) -> bool:
        raise RuntimeError("retry reschedule failed")

    monkeypatch.setattr(
        TasksRepository, "reschedule_for_retry", fail_reschedule_for_retry
    )

    automation_id = await _create_schedule_automation(
        engine,
        action_type="script",
        action_config={
            "script_code": "raise RuntimeError('scheduled action failed')",
            "notify_on_failure": False,
        },
        conversation_id="schedule-retry-reschedule-failure",
    )
    original_task = await _make_schedule_task_due_now(
        engine,
        automation_id,
        worker.clock.now(),
        max_retries=1,
    )

    new_task_event.set()
    await wait_for_tasks_to_complete(
        engine=engine,
        timeout_seconds=10.0,
        task_ids={original_task["task_id"]},
        allow_failures=True,
    )

    completed_task = await _get_task(engine, original_task["task_id"])
    assert completed_task is not None
    assert completed_task["status"] == "failed"
    assert "Reschedule Failed" in (completed_task["error"] or "")

    # The run loop drains the outbox on its own, enqueuing (and, since the
    # advance handler is registered, then processing) the schedule
    # advancement despite the retry-reschedule failure.
    async def automation_advanced() -> Mapping[str, Any] | None:
        automation = await Database(engine=engine).schedule_automations.get_by_id(
            automation_id
        )
        if automation is not None and automation["execution_count"] == 1:
            return automation
        return None

    automation = await wait_for_condition(
        automation_advanced,
        timeout=10.0,
        description="schedule automation advanced despite reschedule failure",
    )
    assert automation is not None
    assert automation["last_execution_at"] is not None


@pytest.mark.asyncio
async def test_schedule_advance_enqueue_failure_does_not_retry_completed_action(
    task_worker_manager: Callable[..., tuple[TaskWorker, asyncio.Event, asyncio.Event]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A completed schedule action stays done if advancing its schedule cannot enqueue."""
    worker, new_task_event, shutdown_event = task_worker_manager(
        processing_service=make_idle_processing_service(),
        chat_interface=RecordingChatInterface(),
    )
    engine = worker.engine
    assert engine is not None

    handler_calls = 0

    async def successful_handler(
        # ast-grep-ignore: no-dict-any - task handler context has dynamic external dependency fields
        exec_context: ToolExecutionContext,
        # ast-grep-ignore: no-dict-any - task payload has dynamic mixed-type fields
        payload: dict[str, Any],
    ) -> None:
        nonlocal handler_calls
        handler_calls += 1

    worker.register_task_handler("script_execution", successful_handler)

    automation_id = await _create_schedule_automation(
        engine,
        action_type="script",
        action_config={"script_code": "print('done')"},
        conversation_id="schedule-success-advance-enqueue-failure",
    )
    # Patch before the task is due: the running worker can pick it up unprompted.
    original_enqueue = TasksRepository.enqueue
    advance_enqueue_attempted = asyncio.Event()

    async def fail_advance_enqueue(
        repository: TasksRepository,
        task_id: str,
        task_type: str,
        payload: Mapping[str, Any] | None = None,
        scheduled_at: datetime | None = None,
        max_retries_override: int | None = None,
        recurrence_rule: str | None = None,
        original_task_id: str | None = None,
        *,
        priority: TaskPriority,
    ) -> None:
        if task_type == SCHEDULE_AUTOMATION_ADVANCE_TASK_TYPE:
            advance_enqueue_attempted.set()
            raise RuntimeError("advance enqueue failed")
        await original_enqueue(
            repository,
            task_id,
            task_type,
            payload,
            scheduled_at,
            max_retries_override,
            recurrence_rule,
            original_task_id,
            priority=priority,
        )

    monkeypatch.setattr(TasksRepository, "enqueue", fail_advance_enqueue)

    original_task = await _make_schedule_task_due_now(
        engine,
        automation_id,
        worker.clock.now(),
        max_retries=3,
    )

    new_task_event.set()
    await wait_for_tasks_to_complete(
        engine=engine,
        timeout_seconds=10.0,
        task_ids={original_task["task_id"]},
    )
    await wait_for_condition(
        advance_enqueue_attempted.is_set,
        timeout=10.0,
        description="schedule advance enqueue attempt",
    )

    completed_task = await _get_task(engine, original_task["task_id"])
    assert completed_task is not None
    assert completed_task["status"] == "done"
    assert completed_task["retry_count"] == 0
    assert completed_task["payload"] is not None
    assert "_schedule_automation_advance" in completed_task["payload"]
    assert handler_calls == 1


@pytest.mark.asyncio
async def test_schedule_advance_enqueue_failure_preserves_failed_source_status(
    task_worker_manager: Callable[..., tuple[TaskWorker, asyncio.Event, asyncio.Event]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An exhausted schedule failure stays failed if advance enqueue fails."""
    worker, new_task_event, shutdown_event = task_worker_manager(
        processing_service=make_idle_processing_service(),
        chat_interface=RecordingChatInterface(),
    )
    engine = worker.engine
    assert engine is not None

    async def failing_handler(
        # ast-grep-ignore: no-dict-any - task handler context has dynamic external dependency fields
        exec_context: ToolExecutionContext,
        # ast-grep-ignore: no-dict-any - task payload has dynamic mixed-type fields
        payload: dict[str, Any],
    ) -> None:
        raise RuntimeError("scheduled action failed")

    worker.register_task_handler("script_execution", failing_handler)

    automation_id = await _create_schedule_automation(
        engine,
        action_type="script",
        action_config={
            "script_code": "raise RuntimeError('scheduled action failed')",
            "notify_on_failure": False,
        },
        conversation_id="schedule-failed-advance-enqueue-failure",
    )
    # Patch before the task is due: the running worker can pick it up unprompted.
    original_enqueue = TasksRepository.enqueue
    advance_enqueue_attempted = asyncio.Event()

    async def fail_advance_enqueue(
        repository: TasksRepository,
        task_id: str,
        task_type: str,
        payload: Mapping[str, Any] | None = None,
        scheduled_at: datetime | None = None,
        max_retries_override: int | None = None,
        recurrence_rule: str | None = None,
        original_task_id: str | None = None,
        *,
        priority: TaskPriority,
    ) -> None:
        if task_type == SCHEDULE_AUTOMATION_ADVANCE_TASK_TYPE:
            advance_enqueue_attempted.set()
            raise RuntimeError("advance enqueue failed")
        await original_enqueue(
            repository,
            task_id,
            task_type,
            payload,
            scheduled_at,
            max_retries_override,
            recurrence_rule,
            original_task_id,
            priority=priority,
        )

    monkeypatch.setattr(TasksRepository, "enqueue", fail_advance_enqueue)

    original_task = await _make_schedule_task_due_now(
        engine,
        automation_id,
        worker.clock.now(),
        max_retries=0,
    )

    new_task_event.set()
    await wait_for_tasks_to_complete(
        engine=engine,
        timeout_seconds=10.0,
        task_ids={original_task["task_id"]},
        allow_failures=True,
    )
    await wait_for_condition(
        advance_enqueue_attempted.is_set,
        timeout=10.0,
        description="schedule advance enqueue attempt",
    )

    completed_task = await _get_task(engine, original_task["task_id"])
    assert completed_task is not None
    assert completed_task["status"] == "failed"
    assert completed_task["retry_count"] == 0
    assert "scheduled action failed" in (completed_task["error"] or "")
    assert completed_task["payload"] is not None
    assert "_schedule_automation_advance" in completed_task["payload"]


def _make_fail_advance_enqueue(
    original_enqueue: Callable[..., Awaitable[None]],
) -> Callable[..., Awaitable[None]]:
    """Build a TasksRepository.enqueue replacement that fails only advance-task enqueues.

    Returns a plain function (not a bound method or functools.partial) so that
    monkeypatch.setattr(TasksRepository, "enqueue", ...) still binds ``self``
    normally through the descriptor protocol.
    """

    async def fail_advance_enqueue(
        repository: TasksRepository,
        task_id: str,
        task_type: str,
        payload: Mapping[str, Any] | None = None,
        scheduled_at: datetime | None = None,
        max_retries_override: int | None = None,
        recurrence_rule: str | None = None,
        original_task_id: str | None = None,
        *,
        priority: TaskPriority,
    ) -> None:
        if task_type == SCHEDULE_AUTOMATION_ADVANCE_TASK_TYPE:
            raise RuntimeError("advance enqueue failed")
        await original_enqueue(
            repository,
            task_id,
            task_type,
            payload,
            scheduled_at,
            max_retries_override,
            recurrence_rule,
            original_task_id,
            priority=priority,
        )

    return fail_advance_enqueue


async def _wait_for_stuck_outbox_entry(engine: AsyncEngine, task_id: str) -> TaskDict:
    async def outbox_is_stuck() -> TaskDict | None:
        task = await _get_task(engine, task_id)
        if (
            task is not None
            and task["payload"]
            and "_schedule_automation_advance" in task["payload"]
        ):
            return task
        return None

    stuck_task = await wait_for_condition(
        outbox_is_stuck,
        timeout=10.0,
        description="source task with stuck schedule advancement outbox entry",
    )
    assert stuck_task is not None
    return stuck_task


async def _wait_for_automation_advanced(
    engine: AsyncEngine, automation_id: int
) -> Mapping[str, Any]:
    async def automation_advanced() -> Mapping[str, Any] | None:
        automation = await Database(engine=engine).schedule_automations.get_by_id(
            automation_id
        )
        if automation is not None and automation["execution_count"] == 1:
            return automation
        return None

    automation = await wait_for_condition(
        automation_advanced,
        timeout=10.0,
        description="schedule automation advanced after outbox recovery",
    )
    assert automation is not None
    return automation


@pytest.mark.asyncio
async def test_schedule_advance_outbox_drains_after_source_commit(
    task_worker_manager: Callable[..., tuple[TaskWorker, asyncio.Event, asyncio.Event]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A schedule advancement outbox stuck by a failed enqueue drains once enqueue recovers."""
    worker, new_task_event, shutdown_event = task_worker_manager(
        processing_service=make_idle_processing_service(),
        chat_interface=RecordingChatInterface(),
    )
    engine = worker.engine
    assert engine is not None

    async def successful_handler(
        # ast-grep-ignore: no-dict-any - task handler context has dynamic external dependency fields
        exec_context: ToolExecutionContext,
        # ast-grep-ignore: no-dict-any - task payload has dynamic mixed-type fields
        payload: dict[str, Any],
    ) -> None:
        pass

    worker.register_task_handler("script_execution", successful_handler)

    automation_id = await _create_schedule_automation(
        engine,
        action_type="script",
        action_config={"script_code": "print('done')"},
        conversation_id="schedule-outbox-recovery",
    )
    # Patch before the task is due: the running worker can pick it up unprompted.
    original_enqueue = TasksRepository.enqueue
    monkeypatch.setattr(
        TasksRepository,
        "enqueue",
        _make_fail_advance_enqueue(original_enqueue),
    )

    original_task = await _make_schedule_task_due_now(
        engine,
        automation_id,
        worker.clock.now(),
        max_retries=0,
    )

    new_task_event.set()
    await wait_for_tasks_to_complete(
        engine=engine,
        timeout_seconds=10.0,
        task_ids={original_task["task_id"]},
    )
    stuck_task = await _wait_for_stuck_outbox_entry(engine, original_task["task_id"])
    assert stuck_task["payload"] is not None
    outbox_payload = dict(stuck_task["payload"])
    advance_request = dict(outbox_payload["_schedule_automation_advance"])
    advance_request["schedule_next"] = False
    outbox_payload["_schedule_automation_advance"] = advance_request
    await Database(engine=engine).tasks.update_status(
        task_id=original_task["task_id"], status="done", payload=outbox_payload
    )

    # Enqueue recovers; the run loop drains the outbox on its own on the next
    # iteration, without needing to reprocess the source task.
    monkeypatch.undo()
    new_task_event.set()

    await _wait_for_automation_advanced(engine, automation_id)

    recovered_task = await _get_task(engine, original_task["task_id"])
    assert recovered_task is not None
    assert recovered_task["payload"] is not None
    assert "_schedule_automation_advance" not in recovered_task["payload"]

    advance_tasks = [
        task
        for task in await _get_tasks_for_automation(engine, automation_id)
        if task["task_type"] == SCHEDULE_AUTOMATION_ADVANCE_TASK_TYPE
    ]
    assert len(advance_tasks) == 1
    advance_payload = advance_tasks[0]["payload"]
    assert advance_payload is not None
    assert advance_payload["source_task_id"] == original_task["task_id"]
    assert advance_payload["schedule_next"] is False


@pytest.mark.asyncio
async def test_schedule_advance_outbox_drain_finds_buried_entries(
    task_worker_manager: Callable[..., tuple[TaskWorker, asyncio.Event, asyncio.Event]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Outbox recovery finds a stuck entry even behind many unrelated terminal tasks."""
    worker, new_task_event, shutdown_event = task_worker_manager(
        processing_service=make_idle_processing_service(),
        chat_interface=RecordingChatInterface(),
    )
    engine = worker.engine
    assert engine is not None

    async def successful_handler(
        # ast-grep-ignore: no-dict-any - task handler context has dynamic external dependency fields
        exec_context: ToolExecutionContext,
        # ast-grep-ignore: no-dict-any - task payload has dynamic mixed-type fields
        payload: dict[str, Any],
    ) -> None:
        pass

    # Register before any await lets the already-scheduled run loop start:
    # it reads its handled task types once, at startup.
    worker.register_task_handler("script_execution", successful_handler)

    db_context = Database(engine=engine)
    for index in range(25):
        task_id = f"noise_terminal_task_{index}"
        await db_context.tasks.enqueue(
            task_id=task_id,
            task_type="script_execution",
            payload={"noise": index},
            priority=TaskPriority.INTERACTIVE,
        )
        await db_context.tasks.update_status(task_id=task_id, status="done")

    automation_id = await _create_schedule_automation(
        engine,
        action_type="script",
        action_config={"script_code": "print('done')"},
        conversation_id="schedule-outbox-buried",
    )
    # Patch before the task is due: the running worker can pick it up unprompted.
    original_enqueue = TasksRepository.enqueue
    monkeypatch.setattr(
        TasksRepository,
        "enqueue",
        _make_fail_advance_enqueue(original_enqueue),
    )

    original_task = await _make_schedule_task_due_now(
        engine,
        automation_id,
        worker.clock.now(),
        max_retries=0,
    )

    new_task_event.set()
    await wait_for_tasks_to_complete(
        engine=engine,
        timeout_seconds=10.0,
        task_ids={original_task["task_id"]},
    )
    await _wait_for_stuck_outbox_entry(engine, original_task["task_id"])

    monkeypatch.undo()
    new_task_event.set()

    await _wait_for_automation_advanced(engine, automation_id)

    recovered_task = await _get_task(engine, original_task["task_id"])
    assert recovered_task is not None
    assert recovered_task["payload"] is not None
    assert "_schedule_automation_advance" not in recovered_task["payload"]


@pytest.mark.asyncio
async def test_schedule_advance_uses_source_execution_time(
    task_worker_manager: Callable[..., tuple[TaskWorker, asyncio.Event, asyncio.Event]],
    mock_clock: MockClock,
) -> None:
    """Delayed schedule advancement records the source task terminal time."""
    source_execution_time = datetime(2026, 6, 22, 4, 28, tzinfo=UTC)
    mock_clock.set_time(source_execution_time + timedelta(hours=6))
    worker, new_task_event, shutdown_event = task_worker_manager(
        processing_service=make_idle_processing_service(),
        chat_interface=RecordingChatInterface(),
    )
    engine = worker.engine
    assert engine is not None

    automation_id = await _create_schedule_automation(
        engine,
        action_type="script",
        action_config={"script_code": "print('scheduled')"},
        conversation_id="schedule-advance-source-time",
    )

    advance_task_id = "schedule_advance_source_time"
    db_context = Database(engine=engine)
    await db_context.tasks.enqueue(
        task_id=advance_task_id,
        task_type=SCHEDULE_AUTOMATION_ADVANCE_TASK_TYPE,
        payload={
            "automation_id": str(automation_id),
            "source_task_id": "source-schedule-task",
            "execution_time": source_execution_time.isoformat(),
        },
        max_retries_override=0,
        priority=TaskPriority.INTERACTIVE,
    )

    new_task_event.set()
    await wait_for_tasks_to_complete(
        engine=engine,
        timeout_seconds=10.0,
        task_ids={advance_task_id},
    )

    completed_advance = await _get_task(engine, advance_task_id)
    assert completed_advance is not None
    assert completed_advance["status"] == "done"

    db_context = Database(engine=engine)
    automation = await db_context.schedule_automations.get_by_id(automation_id)
    assert automation is not None
    assert automation["execution_count"] == 1
    assert automation["last_execution_at"] == source_execution_time


@pytest.mark.asyncio
async def test_successful_schedule_llm_callback_reschedules_once(
    task_worker_manager: Callable[..., tuple[TaskWorker, asyncio.Event, asyncio.Event]],
) -> None:
    """A successful schedule callback should enqueue exactly one next run."""
    processing_service = ScriptedTurnProcessingService(
        ChatInteractionResult.success(text_reply="Callback completed.")
    )
    chat_interface = RecordingChatInterface()
    worker, new_task_event, shutdown_event = task_worker_manager(
        processing_service=processing_service,
        chat_interface=chat_interface,
    )
    engine = worker.engine
    assert engine is not None
    worker.register_task_handler("llm_callback", handle_llm_callback)

    automation_id = await _create_schedule_automation(
        engine,
        action_type="wake_llm",
        action_config={"context": "trigger a successful callback"},
        conversation_id="schedule-llm-success",
    )
    original_task = await _make_schedule_task_due_now(
        engine,
        automation_id,
        worker.clock.now(),
        max_retries=0,
    )

    new_task_event.set()
    await wait_for_tasks_to_complete(
        engine=engine,
        timeout_seconds=10.0,
        task_ids={original_task["task_id"]},
    )

    next_task = await _wait_for_one_next_schedule_task(
        engine, automation_id, original_task["task_id"]
    )
    assert next_task["task_type"] == "llm_callback"
    assert [message.text for message in chat_interface.sent] == ["Callback completed."]

    db_context = Database(engine=engine)
    automation = await db_context.schedule_automations.get_by_id(automation_id)
    assert automation is not None
    assert automation["execution_count"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("genuine_response", [False, True])
async def test_follow_up_reminder_retry_distinguishes_trigger_from_user_response(
    db_engine: AsyncEngine,
    mock_clock: MockClock,
    genuine_response: bool,
) -> None:
    """A retry ignores only its trigger, while a real response still cancels."""
    callback_turn_id = "retrying-follow-up-reminder-turn"
    conversation_id = "retrying-follow-up-reminder-conversation"
    processing_service = ScriptedTurnProcessingService(
        RuntimeError("fail after persisting trigger"),
        ChatInteractionResult.success(text_reply="Reminder delivered after retry."),
    )
    chat_interface = RecordingChatInterface()
    db_context = Database(engine=db_engine)
    exec_context = ToolExecutionContext(
        interface_type="telegram",
        conversation_id=conversation_id,
        user_name="Reminder User",
        turn_id=callback_turn_id,
        db_context=db_context,
        task_priority=TaskPriority.INTERACTIVE,
        processing_service=processing_service,
        clock=mock_clock,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        credential_resolvers=None,
        api_backend=None,
        timezone=ZoneInfo("UTC"),
        chat_interface=chat_interface,
    )
    payload = {
        "interface_type": "telegram",
        "conversation_id": conversation_id,
        "user_name": "Reminder User",
        "callback_context": "Take the medication",
        "scheduling_timestamp": (mock_clock.now() - timedelta(minutes=1)).isoformat(),
        "reminder_config": {
            "is_reminder": True,
            "follow_up": True,
            "follow_up_interval": "30 minutes",
            "max_follow_ups": 2,
            "current_attempt": 1,
        },
    }

    with pytest.raises(RuntimeError, match="fail after persisting trigger"):
        await handle_llm_callback(exec_context, cast("Any", payload))

    trigger_rows_after_failure = await db_context.fetch_all(
        select(message_history_table.c.internal_id).where(
            message_history_table.c.turn_id == callback_turn_id,
            message_history_table.c.role == "user",
            message_history_table.c.interface_message_id.is_(None),
        )
    )
    assert len(trigger_rows_after_failure) == 1

    if genuine_response:
        await db_context.message_history.add_message(
            UserMessage.from_trusted_user(content="I handled the reminder already."),
            interface_type="telegram",
            conversation_id=conversation_id,
            interface_message_id="genuine-user-response-id",
            turn_id=callback_turn_id,
            timestamp=mock_clock.now() + timedelta(seconds=1),
            user_id="reminder-user",
        )

    await handle_llm_callback(exec_context, cast("Any", payload))

    trigger_rows_after_retry = await db_context.fetch_all(
        select(message_history_table.c.internal_id).where(
            message_history_table.c.turn_id == callback_turn_id,
            message_history_table.c.role == "user",
            message_history_table.c.interface_message_id.is_(None),
        )
    )
    assert trigger_rows_after_retry == trigger_rows_after_failure
    follow_ups = await db_context.fetch_all(
        select(tasks_table).where(
            tasks_table.c.task_type == "llm_callback",
            tasks_table.c.status == "pending",
        )
    )
    if genuine_response:
        assert processing_service.turn_count == 1
        assert chat_interface.sent == []
        assert follow_ups == []
    else:
        assert processing_service.turn_count == 2
        assert [message.text for message in chat_interface.sent] == [
            "Reminder delivered after retry."
        ]
        assert len(follow_ups) == 1
        assert follow_ups[0]["payload"]["reminder_config"]["current_attempt"] == 2


@pytest.mark.asyncio
async def test_worker_activity_tracking(
    db_engine: AsyncEngine, mock_clock: MockClock
) -> None:
    """Test that worker advances last_activity to the clock time it processed a task at."""
    t0 = datetime(2026, 6, 1, tzinfo=UTC)
    mock_clock.set_time(t0)
    worker = TaskWorker(
        processing_service=make_idle_processing_service(),
        chat_interface=RecordingChatInterface(),
        calendar_config={},
        timezone=ZoneInfo("UTC"),
        embedding_generator=MockEmbeddingGenerator(),
        engine=db_engine,
        clock=mock_clock,
        shutdown_event_instance=asyncio.Event(),  # Create fresh shutdown event for test
    )

    # Initial activity should be set to the clock's current time
    assert worker.last_activity == t0

    # Create and run a simple task
    async def simple_handler(
        # ast-grep-ignore: no-dict-any - task handler context has dynamic external dependency fields
        exec_context: ToolExecutionContext,
        # ast-grep-ignore: no-dict-any - task payload has dynamic mixed-type fields
        payload: dict[str, Any],
    ) -> None:
        pass

    worker.register_task_handler("simple", simple_handler)

    db_context = Database(engine=db_engine)
    await db_context.tasks.enqueue(
        task_id="activity_test",
        task_type="simple",
        payload={},
        priority=TaskPriority.INTERACTIVE,
    )

    mock_clock.advance(timedelta(minutes=5))

    # Create wake up event and run worker to process task
    wake_up_event = asyncio.Event()
    worker_task = asyncio.create_task(worker.run(wake_up_event))
    wake_up_event.set()  # Wake up worker to process task

    # Wait for task to complete
    await wait_for_tasks_to_complete(
        engine=db_engine,
        timeout_seconds=10.0,
        task_ids={"activity_test"},
    )

    # Stop worker
    worker.shutdown_event.set()
    wake_up_event.set()  # Wake up worker if it's waiting
    worker_task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await worker_task

    # The run loop's own activity updates advanced last_activity to the clock
    # time it observed while processing, strictly after the initial value.
    assert worker.last_activity == t0 + timedelta(minutes=5)


@pytest.mark.asyncio
async def test_shutdown_stops_worker(db_engine: AsyncEngine) -> None:
    """Test that shutdown event stops a worker parked in its poll wait."""

    class _ParkTrackingEvent(asyncio.Event):
        """A wake event that records when the worker starts waiting on it."""

        def __init__(self) -> None:
            super().__init__()
            self.parked = asyncio.Event()

        async def wait(self) -> bool:
            self.parked.set()
            return await super().wait()

    worker = TaskWorker(
        processing_service=make_idle_processing_service(),
        chat_interface=RecordingChatInterface(),
        calendar_config={},
        timezone=ZoneInfo("UTC"),
        embedding_generator=MockEmbeddingGenerator(),
        engine=db_engine,
        shutdown_event_instance=asyncio.Event(),  # Create fresh shutdown event for test
    )

    # Register a handler so the run loop has task types to dequeue and parks
    # waiting for work, rather than exiting immediately regardless of shutdown.
    async def noop_handler(
        # ast-grep-ignore: no-dict-any - task handler context has dynamic external dependency fields
        exec_context: ToolExecutionContext,
        # ast-grep-ignore: no-dict-any - task payload has dynamic mixed-type fields
        payload: dict[str, Any],
    ) -> None:
        pass

    worker.register_task_handler("noop", noop_handler)

    wake_up_event = _ParkTrackingEvent()
    worker_task = asyncio.create_task(worker.run(wake_up_event))

    await asyncio.wait_for(wake_up_event.parked.wait(), timeout=10.0)

    # Set shutdown event and wake the worker, as production shutdown does.
    worker.shutdown_event.set()
    wake_up_event.set()

    # Worker should stop within reasonable time
    try:
        await asyncio.wait_for(worker_task, timeout=2.0)
    except TimeoutError:
        pytest.fail("Worker did not stop after shutdown event")

    # Task should be done
    assert worker_task.done()


@pytest.mark.asyncio
async def test_success_after_retry_clears_the_earlier_error(
    task_worker_manager: Callable[..., tuple[TaskWorker, asyncio.Event, asyncio.Event]],
    mock_clock: MockClock,
) -> None:
    """A task that succeeds on retry does not keep the failed attempt's error."""
    worker, new_task_event, _ = task_worker_manager(
        processing_service=make_idle_processing_service(),
        chat_interface=RecordingChatInterface(),
    )
    engine = worker.engine
    assert engine is not None
    attempts = 0

    async def flaky_handler(
        exec_context: ToolExecutionContext,
        # ast-grep-ignore: no-dict-any - task payload has dynamic mixed-type fields
        payload: dict[str, Any],
    ) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("first attempt fails")

    worker.register_task_handler("flaky", flaky_handler)
    await Database(engine=engine).tasks.enqueue(
        task_id="succeeds_on_retry",
        task_type="flaky",
        payload={},
        max_retries_override=1,
        priority=TaskPriority.INTERACTIVE,
    )
    new_task_event.set()

    async def task_rescheduled_for_retry() -> TaskDict | None:
        task = await _get_task(engine, "succeeds_on_retry")
        if task is not None and task["status"] == "pending" and task["error"]:
            return task
        return None

    await wait_for_condition(
        task_rescheduled_for_retry,
        timeout=10.0,
        description="task rescheduled for retry after first failure",
    )
    mock_clock.advance(timedelta(seconds=10))
    new_task_event.set()
    # The pending retry still carries its error, which this helper would
    # otherwise report as a failure before the second attempt runs.
    await wait_for_tasks_to_complete(
        engine=engine,
        timeout_seconds=10.0,
        task_ids={"succeeds_on_retry"},
        allow_failures=True,
    )

    task = await _get_task(engine, "succeeds_on_retry")
    assert task is not None
    assert task["status"] == "done"
    assert task["error"] is None
