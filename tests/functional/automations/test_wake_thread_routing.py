"""A new-conversation wake can pick its thread instead of opening a fresh one.

An action's ``thread_key`` sends every firing with the same key to one thread,
``thread_id`` continues a named thread, and ``thread_title`` names the thread a
firing opens -- each filled from the triggering event. A named thread is used
only when it is the owner's web thread on the wake's own profile.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from family_assistant.actions import (
    ActionType,
    WakeDestinationError,
    execute_action,
    validate_wake_destination,
)
from family_assistant.config_models import (
    AppConfig,
    ConversationThreadsConfig,
    ToolsConfig,
)
from family_assistant.delegation_security import DelegationSecurityLevel
from family_assistant.llm.messages import UserMessage
from family_assistant.processing import ProcessingService, ProcessingServiceConfig
from family_assistant.security.taint import (
    TurnTaintState,
    machine_authored_taint_metadata,
)
from family_assistant.storage.database import Database
from family_assistant.storage.message_history import message_history_table
from family_assistant.storage.tasks import tasks_table
from family_assistant.task_worker import (
    TaskWorker,
    handle_llm_callback,
    handle_script_execution,
    host_callback_turn,
)
from family_assistant.threads.home import find_home
from family_assistant.threads.wake_routing import keyed_wake_conversation_id
from family_assistant.threads.wakes import ensure_wake_thread
from family_assistant.tools.infrastructure import (
    CompositeToolsProvider,
    LocalToolsProvider,
)
from family_assistant.tools.types import ToolExecutionContext
from family_assistant.web.conversation_stream_hub import ConversationStreamHub
from tests.helpers import wait_for_condition, wait_for_tasks_to_complete
from tests.mocks.mock_llm import LLMOutput, RuleBasedMockLLMClient
from tests.mocks.recording_chat_interface import ScriptedChatInterface

if TYPE_CHECKING:
    from collections.abc import Callable

    from sqlalchemy.ext.asyncio import AsyncEngine

    from family_assistant.utils.clock import MockClock

SOURCE_CONVERSATION_ID = "web_conv_source"
OWNER = "alice@example.com"
REPLY = "On it."
ROUTED_CONFIG = {
    "context": "A Tuit task changed",
    "conversation": "new",
    "thread_id": "{data.task.external_keys.fa_thread_alice}",
    "thread_key": "tuit:task:{data.task.id}",
    "thread_title": "{data.task.title}",
}


def _processing_service(profile_id: str = "default_assistant") -> ProcessingService:
    return ProcessingService(
        llm_client=RuleBasedMockLLMClient(
            rules=[], default_response=LLMOutput(content=REPLY)
        ),
        tools_provider=CompositeToolsProvider(
            providers=[LocalToolsProvider(definitions=[], implementations={})]
        ),
        service_config=ProcessingServiceConfig(
            id=profile_id,
            prompts={"system_prompt": "Assistant"},
            timezone=ZoneInfo("UTC"),
            history_budget_chars=0,
            history_min_turns=0,
            history_max_age_hours=1,
            web_history_budget_chars=120_000,
            tools_config=ToolsConfig(),
            delegation_security_level=DelegationSecurityLevel.BLOCKED,
        ),
        app_config=AppConfig(
            conversation_threads=ConversationThreadsConfig(enabled=True)
        ),
        context_providers=[],
        server_url=None,
    )


async def _start_worker(
    task_worker_manager: Callable[..., tuple[TaskWorker, asyncio.Event, asyncio.Event]],
    service: ProcessingService,
) -> tuple[ScriptedChatInterface, asyncio.Event]:
    await service.tools_provider.get_tool_definitions()
    chat_interface = ScriptedChatInterface(otherwise="sent_message_id")
    task_worker, new_task_event, _ = task_worker_manager(
        processing_service=service,
        chat_interface=chat_interface,
        register_delegation_handler=False,
    )
    task_worker.register_task_handler("llm_callback", handle_llm_callback)
    task_worker.register_task_handler("script_execution", handle_script_execution)
    return chat_interface, new_task_event


def _task_event(task_id: str, title: str, **external_keys: str) -> dict[str, object]:
    task: dict[str, object] = {"id": task_id, "title": title, "state": "open"}
    if external_keys:
        task["external_keys"] = external_keys
    return {"data": {"task": task}}


async def _fire(
    db: Database,
    db_engine: AsyncEngine,
    new_task_event: asyncio.Event,
    event: dict[str, object],
    *,
    action_config: dict[str, object] | None = None,
) -> None:
    await execute_action(
        db_ctx=db,
        action_type=ActionType.WAKE_LLM,
        action_config=dict(action_config or ROUTED_CONFIG),
        conversation_id=SOURCE_CONVERSATION_ID,
        interface_type="web",
        context={"trigger": "Event listener 'Tuit' matched", "event_data": event},
        processing_profile_id="default_assistant",
        created_by_user_id=OWNER,
        routing_data=event,
    )
    new_task_event.set()
    await wait_for_tasks_to_complete(db_engine, task_types={"llm_callback"})


async def _prompts(db: Database, conversation_id: str) -> list[str]:
    rows = await db.fetch_all(
        select(message_history_table.c.content)
        .where(
            message_history_table.c.conversation_id == conversation_id,
            message_history_table.c.role == "user",
        )
        .order_by(message_history_table.c.internal_id)
    )
    return [row["content"] for row in rows]


async def _existing_thread(
    db: Database,
    service: ProcessingService,
    conversation_id: str,
    *,
    owner: str = OWNER,
    clock: MockClock,
) -> None:
    await ensure_wake_thread(
        db,
        service.app_config,
        conversation_id=conversation_id,
        owner_user_id=owner,
        profile=service.service_config,
        title="Earlier chat",
        title_taint=machine_authored_taint_metadata(TurnTaintState.empty()),
        turn_id="earlier_turn",
        now=clock.now(),
        publisher=None,
    )


@pytest.mark.asyncio
async def test_events_for_one_task_share_a_keyed_thread(
    db_engine: AsyncEngine,
    task_worker_manager: Callable[..., tuple[TaskWorker, asyncio.Event, asyncio.Event]],
) -> None:
    db = Database(engine=db_engine)
    service = _processing_service()
    chat_interface, new_task_event = await _start_worker(task_worker_manager, service)

    await _fire(db, db_engine, new_task_event, _task_event("t1", "Book the plumber"))
    await _fire(db, db_engine, new_task_event, _task_event("t1", "Book the plumber"))
    await _fire(db, db_engine, new_task_event, _task_event("t2", "Water the ferns"))

    first, second, other = [sent.conversation_id for sent in chat_interface.sent]
    assert first == second == keyed_wake_conversation_id(OWNER, "tuit:task:t1")
    assert other != first
    thread = await db.conversation_threads.get_thread(first)
    assert thread is not None
    assert thread.title == "Book the plumber"
    opening, follow_up = await _prompts(db, first)
    assert "opened a new conversation" in opening
    assert "continues the conversation above" in follow_up


@pytest.mark.asyncio
async def test_a_stored_thread_id_continues_that_thread(
    db_engine: AsyncEngine,
    task_worker_manager: Callable[..., tuple[TaskWorker, asyncio.Event, asyncio.Event]],
    mock_clock: MockClock,
) -> None:
    db = Database(engine=db_engine)
    service = _processing_service()
    chat_interface, new_task_event = await _start_worker(task_worker_manager, service)
    await _existing_thread(db, service, "web_conv_earlier", clock=mock_clock)
    await db.message_history.add_message(
        UserMessage(
            content="Can you book the plumber for Tuesday?",
            authorship_taint_metadata=machine_authored_taint_metadata(
                TurnTaintState.empty()
            ),
        ),
        interface_type="web",
        conversation_id="web_conv_earlier",
        timestamp=mock_clock.now(),
        turn_id="earlier_turn",
        processing_profile_id="default_assistant",
        user_id=OWNER,
    )

    await _fire(
        db,
        db_engine,
        new_task_event,
        _task_event("t1", "Book the plumber", fa_thread_alice="web_conv_earlier"),
    )

    [sent] = chat_interface.sent
    assert sent.conversation_id == "web_conv_earlier"
    _, wake_prompt = await _prompts(db, "web_conv_earlier")
    assert "continues the conversation above" in wake_prompt


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("thread_owner", "thread_profile"),
    [
        pytest.param("bob@example.com", "default_assistant", id="another-user"),
        pytest.param(OWNER, "event_handler", id="another-profile"),
    ],
)
async def test_a_thread_id_outside_the_wakes_reach_falls_back_to_the_key(
    db_engine: AsyncEngine,
    task_worker_manager: Callable[..., tuple[TaskWorker, asyncio.Event, asyncio.Event]],
    mock_clock: MockClock,
    thread_owner: str,
    thread_profile: str,
) -> None:
    db = Database(engine=db_engine)
    service = _processing_service()
    chat_interface, new_task_event = await _start_worker(task_worker_manager, service)
    await _existing_thread(
        db,
        _processing_service(thread_profile),
        "web_conv_elsewhere",
        owner=thread_owner,
        clock=mock_clock,
    )

    await _fire(
        db,
        db_engine,
        new_task_event,
        _task_event("t1", "Book the plumber", fa_thread_alice="web_conv_elsewhere"),
    )

    [sent] = chat_interface.sent
    assert sent.conversation_id == keyed_wake_conversation_id(OWNER, "tuit:task:t1")
    assert await _prompts(db, "web_conv_elsewhere") == []


@pytest.mark.asyncio
async def test_a_wake_naming_a_home_does_not_land_in_it(
    db_engine: AsyncEngine,
    task_worker_manager: Callable[..., tuple[TaskWorker, asyncio.Event, asyncio.Event]],
) -> None:
    db = Database(engine=db_engine)
    service = _processing_service()
    chat_interface, new_task_event = await _start_worker(task_worker_manager, service)
    await _fire(db, db_engine, new_task_event, _task_event("t1", "Book the plumber"))
    home = await find_home(db, service.app_config, user_id=OWNER, interface_type="web")
    assert home is not None

    await _fire(
        db,
        db_engine,
        new_task_event,
        _task_event("t2", "Water the ferns", fa_thread_alice=home),
    )

    assert chat_interface.sent[-1].conversation_id == keyed_wake_conversation_id(
        OWNER, "tuit:task:t2"
    )


@pytest.mark.asyncio
async def test_unfilled_routing_fields_leave_a_fresh_thread_per_firing(
    db_engine: AsyncEngine,
    task_worker_manager: Callable[..., tuple[TaskWorker, asyncio.Event, asyncio.Event]],
) -> None:
    db = Database(engine=db_engine)
    service = _processing_service()
    chat_interface, new_task_event = await _start_worker(task_worker_manager, service)

    await _fire(db, db_engine, new_task_event, {"data": {}})
    await _fire(db, db_engine, new_task_event, {"data": {}})

    first, second = [sent.conversation_id for sent in chat_interface.sent]
    assert first != second
    thread = await db.conversation_threads.get_thread(first)
    assert thread is not None
    assert thread.title.startswith("A Tuit task changed")


@pytest.mark.asyncio
async def test_script_wakes_naming_different_threads_are_separate_wakes(
    db_engine: AsyncEngine,
    task_worker_manager: Callable[..., tuple[TaskWorker, asyncio.Event, asyncio.Event]],
) -> None:
    db = Database(engine=db_engine)
    service = _processing_service()
    chat_interface, new_task_event = await _start_worker(task_worker_manager, service)
    await execute_action(
        db_ctx=db,
        action_type=ActionType.SCRIPT,
        action_config={
            "script_code": (
                'wake_llm("about a", new_conversation=True, thread_key="k:a")\n'
                'wake_llm("about a again", new_conversation=True, thread_key="k:a")\n'
                'wake_llm("about b", new_conversation=True, thread_key="k:b")\n'
            )
        },
        conversation_id=SOURCE_CONVERSATION_ID,
        interface_type="web",
        processing_profile_id="default_assistant",
        created_by_user_id=OWNER,
    )
    new_task_event.set()
    await wait_for_tasks_to_complete(
        db_engine, task_types={"script_execution", "llm_callback"}
    )

    wakes = await db.fetch_all(
        select(tasks_table.c.task_id).where(tasks_table.c.task_type == "llm_callback")
    )
    assert len(wakes) == 2
    assert {sent.conversation_id for sent in chat_interface.sent} == {
        keyed_wake_conversation_id(OWNER, "k:a"),
        keyed_wake_conversation_id(OWNER, "k:b"),
    }


@pytest.mark.parametrize("destination", ["source", "home"])
def test_routing_settings_need_a_new_conversation(destination: str) -> None:
    with pytest.raises(WakeDestinationError, match="only apply"):
        validate_wake_destination(
            ActionType.WAKE_LLM,
            {"conversation": destination, "thread_key": "x"},
            interface_type="web",
            owner_user_id=OWNER,
            threads_enabled=True,
        )


def test_a_routing_setting_must_be_text() -> None:
    with pytest.raises(WakeDestinationError, match="string template"):
        validate_wake_destination(
            ActionType.WAKE_LLM,
            {"conversation": "new", "thread_key": 7},
            interface_type="web",
            owner_user_id=OWNER,
            threads_enabled=True,
        )


@pytest.mark.asyncio
async def test_a_routed_wake_waits_for_the_turn_running_in_its_thread(
    db_engine: AsyncEngine,
    mock_clock: MockClock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="family_assistant.task_worker")
    db = Database(engine=db_engine)
    service = _processing_service()
    hub = ConversationStreamHub()
    await hub.start_turn(
        "web_conv_busy",
        turn_id="user_turn",
        user_id=OWNER,
        started_at=mock_clock.now(),
        reject_if_running=True,
    )
    entered = asyncio.Event()

    async def run_wake() -> None:
        async with host_callback_turn(
            hub,
            _callback_context(db, service, mock_clock),
            conversation_id="web_conv_busy",
            turn_id="wake_turn",
            user_id=OWNER,
        ):
            entered.set()

    wake = asyncio.create_task(run_wake())
    await wait_for_condition(
        lambda: "waiting for the turn running" in caplog.text,
        description="the wake to start waiting",
    )
    assert not entered.is_set()
    await hub.end_turn("web_conv_busy", turn_id="user_turn", status="complete")
    await asyncio.wait_for(wake, timeout=10)

    assert entered.is_set()
    turn = hub.get_turn("web_conv_busy", "wake_turn")
    assert turn is not None and turn.status == "complete"


def _callback_context(
    db: Database, service: ProcessingService, clock: MockClock
) -> ToolExecutionContext:
    return ToolExecutionContext(
        interface_type="web",
        conversation_id="web_conv_busy",
        user_name="Alice",
        user_id=OWNER,
        turn_id="wake_turn",
        db_context=db,
        processing_service=service,
        clock=clock,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        timezone=ZoneInfo("UTC"),
        credential_resolvers=None,
        api_backend=None,
    )
