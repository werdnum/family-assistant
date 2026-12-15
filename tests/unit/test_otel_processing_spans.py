"""Tests for OpenTelemetry spans in processing, Telegram handler, and task worker."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, NamedTuple, cast
from unittest.mock import create_autospec
from zoneinfo import ZoneInfo

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from telegram import Bot, Chat, Message, Update, User
from telegram.ext import Application, CallbackContext

import family_assistant.processing.context as proc_context_module
import family_assistant.processing.service as proc_service_module
import family_assistant.processing.tool_execution as proc_tool_module
import family_assistant.task_worker as tw_module
import family_assistant.telegram.handler as tg_module
from family_assistant.config_models import AppConfig, ToolsConfig
from family_assistant.delegation_security import DelegationSecurityLevel
from family_assistant.llm import LLMOutput
from family_assistant.llm.messages import UserMessage
from family_assistant.llm.tool_call import ToolCallFunction, ToolCallItem
from family_assistant.processing import ProcessingService, ProcessingServiceConfig
from family_assistant.services.attachment_registry import AttachmentRegistry
from family_assistant.storage.database import Database
from family_assistant.storage.tasks import TaskPriority
from family_assistant.task_worker import TaskWorker
from family_assistant.telegram.service import TelegramService
from family_assistant.tools.infrastructure import ToolNotFoundError
from tests.helpers import wait_for_condition, wait_for_tasks_to_complete
from tests.mocks.idle_processing_service import make_idle_processing_service
from tests.mocks.mock_llm import RuleBasedMockLLMClient, extract_text_from_content
from tests.mocks.recording_chat_interface import ScriptedChatInterface
from tests.mocks.telegram_bot_autospec import sent_message

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path
    from unittest.mock import NonCallableMagicMock

    from sqlalchemy.ext.asyncio import AsyncEngine

    from family_assistant.context_providers import ContextProvider
    from family_assistant.telegram.types import AttachmentData
    from family_assistant.tools.types import (
        ToolDefinition,
        ToolExecutionContext,
        ToolResult,
    )


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def processing_span_exporter() -> Iterator[InMemorySpanExporter]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))

    test_tracer = provider.get_tracer("test")

    original_context_tracer = proc_context_module.tracer
    original_tool_tracer = proc_tool_module.tracer
    original_service_tracer = proc_service_module.tracer
    proc_context_module.tracer = test_tracer
    proc_tool_module.tracer = test_tracer
    proc_service_module.tracer = test_tracer

    yield exporter

    proc_context_module.tracer = original_context_tracer
    proc_tool_module.tracer = original_tool_tracer
    proc_service_module.tracer = original_service_tracer
    provider.shutdown()


@pytest.fixture
def telegram_span_exporter() -> Iterator[InMemorySpanExporter]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))

    original_tracer = tg_module.tracer
    tg_module.tracer = provider.get_tracer("test")

    yield exporter

    tg_module.tracer = original_tracer
    provider.shutdown()


@pytest.fixture
def task_worker_span_exporter() -> Iterator[InMemorySpanExporter]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))

    original_tracer = tw_module.tracer
    tw_module.tracer = provider.get_tracer("test")

    yield exporter

    tw_module.tracer = original_tracer
    provider.shutdown()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class MockContextProvider:
    def __init__(
        self, name: str = "test_provider", fragments: list[str] | None = None
    ) -> None:
        self._name = name
        self._fragments = (
            fragments if fragments is not None else ["fragment1", "fragment2"]
        )

    @property
    def name(self) -> str:
        return self._name

    async def get_context_fragments(self, acting_user_id: str | None) -> list[str]:
        return self._fragments


ToolOutcome = str | Exception


class ScriptedToolsProvider:
    """Answers every tool call with one scripted outcome: a result or an exception."""

    def __init__(self, outcome: ToolOutcome = "") -> None:
        self._outcome = outcome

    async def get_tool_definitions(self) -> list[ToolDefinition]:
        return []

    async def execute_tool(
        self,
        name: str,
        # ast-grep-ignore: no-dict-any - tool args are dynamic
        arguments: dict[str, Any],
        context: ToolExecutionContext,
        call_id: str | None = None,
    ) -> str | ToolResult:
        if isinstance(self._outcome, Exception):
            raise self._outcome
        return self._outcome

    async def close(self) -> None:
        pass


def _make_processing_service(
    context_providers: list[MockContextProvider] | None = None,
    llm_reply: str = "hello",
    tools_provider: ScriptedToolsProvider | None = None,
) -> ProcessingService:
    """Build a minimal real ProcessingService with a scripted LLM and tools."""
    service_config = ProcessingServiceConfig(
        prompts={"system": "test"},
        timezone=ZoneInfo("UTC"),
        history_compact_at_tokens=100_000,
        history_max_age_hours=1.0,
        tools_config=ToolsConfig(),
        delegation_security_level=DelegationSecurityLevel.BLOCKED,
        id="test-profile",
    )
    providers: list[ContextProvider] = (
        list(context_providers) if context_providers else []
    )
    return ProcessingService(
        llm_client=RuleBasedMockLLMClient(
            rules=[], default_response=LLMOutput(content=llm_reply)
        ),
        tools_provider=tools_provider or ScriptedToolsProvider(),
        service_config=service_config,
        context_providers=providers,
        server_url="http://localhost:8000",
        app_config=AppConfig(),
    )


# ---------------------------------------------------------------------------
# Tests for context.aggregate span
# ---------------------------------------------------------------------------


class TestContextAggregateSpan:
    @pytest.mark.asyncio
    async def test_context_aggregate_with_no_providers(
        self, processing_span_exporter: InMemorySpanExporter
    ) -> None:
        service = _make_processing_service(context_providers=[])

        result = await service.context_preparer.aggregate_context(acting_user_id=None)

        assert not result
        spans = processing_span_exporter.get_finished_spans()
        agg_spans = [s for s in spans if s.name == "context.aggregate"]
        assert len(agg_spans) == 1
        span = agg_spans[0]
        assert span.attributes is not None
        assert span.attributes["context.provider_count"] == 0
        assert span.attributes["context.fragments_count"] == 0

    @pytest.mark.asyncio
    async def test_context_aggregate_multiple_providers(
        self, processing_span_exporter: InMemorySpanExporter
    ) -> None:
        providers = [
            MockContextProvider(name="p1", fragments=["a"]),
            MockContextProvider(name="p2", fragments=["b", "c"]),
            MockContextProvider(name="p3", fragments=["d"]),
        ]
        service = _make_processing_service(context_providers=providers)

        result = await service.context_preparer.aggregate_context(acting_user_id=None)

        assert "a" in result
        assert "d" in result
        spans = processing_span_exporter.get_finished_spans()
        agg_spans = [s for s in spans if s.name == "context.aggregate"]
        assert len(agg_spans) == 1
        span = agg_spans[0]
        assert span.attributes is not None
        assert span.attributes["context.provider_count"] == 3
        assert span.attributes["context.fragments_count"] == 4

    @pytest.mark.asyncio
    async def test_context_aggregate_provider_error_raises_and_records_span(
        self, processing_span_exporter: InMemorySpanExporter
    ) -> None:
        class FailingProvider:
            name = "failing"

            async def get_context_fragments(
                self, acting_user_id: str | None
            ) -> list[str]:
                raise RuntimeError("provider broke")

        service = _make_processing_service()
        service.context_preparer.context_providers = [
            FailingProvider(),  # type: ignore[list-item]
            MockContextProvider(fragments=["ok"]),
        ]

        with pytest.raises(
            RuntimeError,
            match="Context provider 'failing' failed to provide fragments",
        ):
            await service.context_preparer.aggregate_context(acting_user_id=None)

        spans = processing_span_exporter.get_finished_spans()
        agg_spans = [s for s in spans if s.name == "context.aggregate"]
        assert len(agg_spans) == 1
        span = agg_spans[0]
        assert span.attributes is not None
        assert span.attributes["context.provider_count"] == 2
        assert "context.fragments_count" not in span.attributes


# ---------------------------------------------------------------------------
# Tests for tool.execute.* span
# ---------------------------------------------------------------------------


class TestToolExecuteSpan:
    @pytest.mark.asyncio
    async def test_tool_execute_creates_span_on_success(
        self, processing_span_exporter: InMemorySpanExporter, db_engine: AsyncEngine
    ) -> None:
        service = _make_processing_service(
            tools_provider=ScriptedToolsProvider("tool result text")
        )

        tool_call = ToolCallItem(
            id="call_abc",
            type="function",
            function=ToolCallFunction(name="get_weather", arguments='{"city": "NYC"}'),
        )

        result = await service.tool_executor.execute(
            tool_call,
            interface_type="telegram",
            conversation_id="conv1",
            user_name="user1",
            turn_id="turn1",
            db_context=Database(db_engine),
            chat_interface=None,
        )

        assert result.stream_event.tool_result is not None
        spans = processing_span_exporter.get_finished_spans()
        tool_spans = [s for s in spans if s.name.startswith("tool.execute.")]
        assert len(tool_spans) == 1
        span = tool_spans[0]
        assert span.name == "tool.execute.get_weather"
        assert span.attributes is not None
        assert span.attributes["tool.name"] == "get_weather"
        assert span.attributes["tool.call_id"] == "call_abc"
        assert span.attributes["tool.status"] == "success"

    @pytest.mark.asyncio
    async def test_tool_execute_sets_error_on_not_found(
        self, processing_span_exporter: InMemorySpanExporter, db_engine: AsyncEngine
    ) -> None:
        service = _make_processing_service(
            tools_provider=ScriptedToolsProvider(ToolNotFoundError("no_such_tool"))
        )

        tool_call = ToolCallItem(
            id="call_def",
            type="function",
            function=ToolCallFunction(name="no_such_tool", arguments="{}"),
        )

        result = await service.tool_executor.execute(
            tool_call,
            interface_type="telegram",
            conversation_id="conv1",
            user_name="user1",
            turn_id="turn1",
            db_context=Database(db_engine),
            chat_interface=None,
        )

        assert "Error" in (result.stream_event.tool_result or "")
        spans = processing_span_exporter.get_finished_spans()
        tool_spans = [s for s in spans if s.name.startswith("tool.execute.")]
        assert len(tool_spans) == 1
        span = tool_spans[0]
        assert span.status.status_code == StatusCode.ERROR
        assert span.attributes is not None
        assert span.attributes["tool.status"] == "error"

    @pytest.mark.asyncio
    async def test_tool_execute_sets_error_on_exception(
        self, processing_span_exporter: InMemorySpanExporter, db_engine: AsyncEngine
    ) -> None:
        service = _make_processing_service(
            tools_provider=ScriptedToolsProvider(RuntimeError("boom"))
        )

        tool_call = ToolCallItem(
            id="call_ghi",
            type="function",
            function=ToolCallFunction(name="exploding_tool", arguments="{}"),
        )

        result = await service.tool_executor.execute(
            tool_call,
            interface_type="telegram",
            conversation_id="conv1",
            user_name="user1",
            turn_id="turn1",
            db_context=Database(db_engine),
            chat_interface=None,
        )

        assert "Error" in (result.stream_event.tool_result or "")
        spans = processing_span_exporter.get_finished_spans()
        tool_spans = [s for s in spans if s.name.startswith("tool.execute.")]
        assert len(tool_spans) == 1
        span = tool_spans[0]
        assert span.status.status_code == StatusCode.ERROR
        assert span.attributes is not None
        assert span.attributes["tool.status"] == "error"
        exception_events = [e for e in span.events if e.name == "exception"]
        assert len(exception_events) >= 1

    @pytest.mark.asyncio
    async def test_tool_execute_records_result_size(
        self, processing_span_exporter: InMemorySpanExporter, db_engine: AsyncEngine
    ) -> None:
        service = _make_processing_service(
            tools_provider=ScriptedToolsProvider("short answer")
        )

        tool_call = ToolCallItem(
            id="call_jkl",
            type="function",
            function=ToolCallFunction(name="simple_tool", arguments="{}"),
        )

        await service.tool_executor.execute(
            tool_call,
            interface_type="telegram",
            conversation_id="conv1",
            user_name="user1",
            turn_id="turn1",
            db_context=Database(db_engine),
            chat_interface=None,
        )

        spans = processing_span_exporter.get_finished_spans()
        tool_spans = [s for s in spans if s.name.startswith("tool.execute.")]
        assert len(tool_spans) == 1
        span = tool_spans[0]
        assert span.attributes is not None
        assert span.attributes["tool.result_size"] == len("short answer")


# ---------------------------------------------------------------------------
# Tests for conversation.process span
# ---------------------------------------------------------------------------


class TestConversationProcessSpan:
    @pytest.mark.asyncio
    async def test_conversation_process_creates_span(
        self, processing_span_exporter: InMemorySpanExporter, db_engine: AsyncEngine
    ) -> None:
        service = _make_processing_service()

        async for _event in service.handle_chat_interaction_stream(
            db_context=Database(db_engine),
            trigger_content_parts=[{"type": "text", "text": "hello"}],
            trigger_interface_message_id=None,
            interface_type="test",
            conversation_id="conv123",
            user_name="TestUser",
        ):
            pass

        spans = processing_span_exporter.get_finished_spans()
        conv_spans = [s for s in spans if s.name == "conversation.process"]
        assert len(conv_spans) == 1
        span = conv_spans[0]
        assert span.attributes is not None
        assert span.attributes["conversation.interface"] == "test"
        assert span.attributes["conversation.id"] == "conv123"
        assert span.attributes["conversation.user"] == "TestUser"

    @pytest.mark.asyncio
    async def test_conversation_process_sets_subconversation_id(
        self, processing_span_exporter: InMemorySpanExporter, db_engine: AsyncEngine
    ) -> None:
        service = _make_processing_service()

        async for _event in service.handle_chat_interaction_stream(
            db_context=Database(db_engine),
            trigger_content_parts=[{"type": "text", "text": "hi"}],
            trigger_interface_message_id=None,
            interface_type="test",
            conversation_id="conv456",
            user_name="User2",
            subconversation_id="sub789",
        ):
            pass

        spans = processing_span_exporter.get_finished_spans()
        conv_spans = [s for s in spans if s.name == "conversation.process"]
        assert len(conv_spans) == 1
        span = conv_spans[0]
        assert span.attributes is not None
        assert span.attributes["conversation.subconversation_id"] == "sub789"


# ---------------------------------------------------------------------------
# Tests for telegram.process_batch span
# ---------------------------------------------------------------------------


class TelegramHarness(NamedTuple):
    handler: tg_module.TelegramUpdateHandler
    llm: RuleBasedMockLLMClient
    # The Telegram Bot API is external: an autospecced Bot stands in for it.
    bot: NonCallableMagicMock
    context: CallbackContext[Any, Any, Any, Any]


def _make_telegram_harness(db_engine: AsyncEngine, tmp_path: Path) -> TelegramHarness:
    """A real TelegramService and handler whose outbound Bot is autospecced."""
    database = Database(db_engine)
    processing_service = _make_processing_service(llm_reply="Hi Alice")
    llm = cast("RuleBasedMockLLMClient", processing_service.llm_client)
    telegram_service = TelegramService(
        telegram_token="123456:TEST-TOKEN",
        processing_service=processing_service,
        processing_services_registry={
            processing_service.service_config.id: processing_service
        },
        app_config=AppConfig.model_validate({
            "users": [{"id": "alice", "telegram": {"user_ids": [123]}}]
        }),
        attachment_registry=AttachmentRegistry(
            storage_path=str(tmp_path), db_engine=db_engine, config=None
        ),
        database=database,
    )

    bot = create_autospec(Bot, instance=True, spec_set=True)
    bot._send_message.return_value = sent_message(43)
    application = create_autospec(Application, instance=True, spec_set=True)
    application.bot = bot
    context: CallbackContext[Any, Any, Any, Any] = CallbackContext(application)
    return TelegramHarness(
        handler=telegram_service.update_handler, llm=llm, bot=bot, context=context
    )


def _text_update(
    text: str, *, message_id: int, user_id: int, first_name: str
) -> Update:
    return Update(
        update_id=message_id,
        message=Message(
            message_id=message_id,
            date=datetime.now(UTC),
            chat=Chat(id=user_id, type=Chat.PRIVATE),
            from_user=User(id=user_id, first_name=first_name, is_bot=False),
            text=text,
        ),
    )


class TestTelegramProcessBatchSpan:
    @pytest.mark.asyncio
    async def test_telegram_process_batch_creates_span(
        self,
        telegram_span_exporter: InMemorySpanExporter,
        db_engine: AsyncEngine,
        tmp_path: Path,
    ) -> None:
        harness = _make_telegram_harness(db_engine, tmp_path)
        update = _text_update("hello", message_id=42, user_id=123, first_name="Alice")
        batch: list[tuple[Update, list[AttachmentData] | None]] = [(update, None)]

        await harness.handler.process_batch(
            chat_id=123, batch=batch, context=harness.context
        )

        llm_calls = harness.llm.get_calls()
        assert len(llm_calls) == 1
        user_texts = [
            extract_text_from_content(message.content)
            for message in llm_calls[0]["kwargs"]["messages"]
            if isinstance(message, UserMessage)
        ]
        assert user_texts[-1].endswith("\nhello")
        harness.bot._send_message.assert_awaited_once()
        send_args = harness.bot._send_message.await_args
        assert send_args is not None
        assert send_args.args[0] == "sendRichMessage"
        assert send_args.kwargs["data"]["chat_id"] == 123
        assert "Hi Alice" in str(send_args.kwargs["data"]["rich_message"])

        spans = telegram_span_exporter.get_finished_spans()
        tg_spans = [s for s in spans if s.name == "telegram.process_batch"]
        assert len(tg_spans) == 1
        span = tg_spans[0]
        assert span.attributes is not None
        assert span.attributes["telegram.chat_id"] == "123"
        assert span.attributes["telegram.batch_size"] == 1
        assert span.attributes["conversation.interface"] == "telegram"
        assert span.attributes["conversation.user"] == "Alice"

    @pytest.mark.asyncio
    async def test_telegram_process_batch_empty_batch_no_span(
        self,
        telegram_span_exporter: InMemorySpanExporter,
        db_engine: AsyncEngine,
        tmp_path: Path,
    ) -> None:
        harness = _make_telegram_harness(db_engine, tmp_path)

        await harness.handler.process_batch(
            chat_id=123, batch=[], context=harness.context
        )

        assert not harness.llm.get_calls()
        spans = telegram_span_exporter.get_finished_spans()
        tg_spans = [s for s in spans if s.name == "telegram.process_batch"]
        assert len(tg_spans) == 0

    @pytest.mark.asyncio
    async def test_telegram_process_batch_sets_error_on_exception(
        self,
        telegram_span_exporter: InMemorySpanExporter,
        db_engine: AsyncEngine,
        tmp_path: Path,
    ) -> None:
        harness = _make_telegram_harness(db_engine, tmp_path)
        # A transient send failure is not a rich-message compatibility error,
        # so it is not swallowed by the plain-text fallback and escapes the batch.
        harness.bot._send_message.side_effect = RuntimeError("intentional")
        update = _text_update("test", message_id=99, user_id=123, first_name="Bob")
        batch: list[tuple[Update, list[AttachmentData] | None]] = [(update, None)]

        with pytest.raises(RuntimeError, match="intentional"):
            await harness.handler.process_batch(
                chat_id=456, batch=batch, context=harness.context
            )

        spans = telegram_span_exporter.get_finished_spans()
        tg_spans = [s for s in spans if s.name == "telegram.process_batch"]
        assert len(tg_spans) == 1
        span = tg_spans[0]
        assert span.status.status_code == StatusCode.ERROR
        exception_events = [e for e in span.events if e.name == "exception"]
        assert len(exception_events) >= 1


# ---------------------------------------------------------------------------
# Tests for task.process.* span
# ---------------------------------------------------------------------------


WorkerFactory = Callable[..., tuple[TaskWorker, asyncio.Event, asyncio.Event]]


class TestTaskProcessSpan:
    @pytest.mark.asyncio
    async def test_task_process_creates_span_on_success(
        self,
        task_worker_span_exporter: InMemorySpanExporter,
        db_engine: AsyncEngine,
        task_worker_manager: WorkerFactory,
    ) -> None:
        db = Database(db_engine)
        worker, new_task_event, _ = task_worker_manager(
            processing_service=make_idle_processing_service(),
            chat_interface=ScriptedChatInterface(),
        )
        handled = asyncio.Event()

        async def dummy_handler(exec_context: object, payload: object) -> None:
            handled.set()

        worker.register_task_handler("test_task", dummy_handler)
        await db.tasks.enqueue(
            task_id="task_001", task_type="test_task", priority=TaskPriority.INTERACTIVE
        )
        new_task_event.set()
        await wait_for_tasks_to_complete(db_engine, task_ids={"task_001"})

        assert handled.is_set()
        assert (await db.tasks.get_all(limit=1))[0]["status"] == "done"
        await wait_for_condition(
            lambda: any(
                span.name == "task.process.test_task"
                for span in task_worker_span_exporter.get_finished_spans()
            ),
            timeout=30.0,
            description="completed task span",
        )
        spans = task_worker_span_exporter.get_finished_spans()
        task_spans = [s for s in spans if s.name.startswith("task.process.")]
        assert len(task_spans) == 1
        span = task_spans[0]
        assert span.name == "task.process.test_task"
        assert span.attributes is not None
        assert span.attributes["task.type"] == "test_task"
        assert span.attributes["task.id"] == "task_001"
        assert span.attributes["task.status"] == "success"

    @pytest.mark.asyncio
    async def test_task_process_no_span_when_no_handler(
        self,
        task_worker_span_exporter: InMemorySpanExporter,
        db_engine: AsyncEngine,
        task_worker_manager: WorkerFactory,
    ) -> None:
        db = Database(db_engine)
        worker, wake_up_event, _ = task_worker_manager(
            processing_service=make_idle_processing_service(),
            chat_interface=ScriptedChatInterface(),
        )
        await db.tasks.enqueue(
            task_id="task_002",
            task_type="unknown_type",
            priority=TaskPriority.INTERACTIVE,
        )

        task = (await db.tasks.get_all(limit=1))[0]
        await worker._process_task(db, task, wake_up_event)

        assert (await db.tasks.get_all(limit=1))[0]["status"] == "failed"
        spans = task_worker_span_exporter.get_finished_spans()
        task_spans = [s for s in spans if s.name.startswith("task.process.")]
        assert len(task_spans) == 0

    @pytest.mark.asyncio
    async def test_task_process_sets_error_on_handler_exception(
        self,
        task_worker_span_exporter: InMemorySpanExporter,
        db_engine: AsyncEngine,
        task_worker_manager: WorkerFactory,
    ) -> None:
        db = Database(db_engine)
        worker, new_task_event, _ = task_worker_manager(
            processing_service=make_idle_processing_service(),
            chat_interface=ScriptedChatInterface(),
        )

        async def failing_handler(exec_context: object, payload: object) -> None:
            raise RuntimeError("handler exploded")

        worker.register_task_handler("fail_task", failing_handler)
        await db.tasks.enqueue(
            task_id="task_003",
            task_type="fail_task",
            max_retries_override=0,
            priority=TaskPriority.INTERACTIVE,
        )
        new_task_event.set()
        await wait_for_tasks_to_complete(
            db_engine, task_ids={"task_003"}, allow_failures=True
        )

        assert (await db.tasks.get_all(limit=1))[0]["status"] == "failed"
        await wait_for_condition(
            lambda: any(
                span.name == "task.process.fail_task"
                for span in task_worker_span_exporter.get_finished_spans()
            ),
            timeout=30.0,
            description="failed task span",
        )
        spans = task_worker_span_exporter.get_finished_spans()
        task_spans = [s for s in spans if s.name.startswith("task.process.")]
        assert len(task_spans) == 1
        span = task_spans[0]
        assert span.status.status_code == StatusCode.ERROR
        assert span.attributes is not None
        assert span.attributes["task.status"] == "error"
        exception_events = [e for e in span.events if e.name == "exception"]
        assert len(exception_events) >= 1
