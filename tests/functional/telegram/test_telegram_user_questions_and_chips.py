"""Functional tests for Telegram AskUserQuestion inline keyboards and suggested chips."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

import pytest
from telegram import Bot, CallbackQuery, Chat, Message, Update, User

from family_assistant import task_worker
from family_assistant.llm import ToolCallFunction, ToolCallItem
from family_assistant.llm.messages import AssistantMessage
from family_assistant.storage.user_questions import UserQuestionItemDict
from tests.functional.telegram.helpers import (
    assert_bot_sent_message,
    assert_bot_sent_message_with_keyboard,
    extract_callback_data_from_keyboard,
)
from tests.functional.telegram.test_telegram_handler import (
    create_context,
    create_mock_update,
)
from tests.mocks.mock_llm import (
    LLMOutput as MockLLMOutput,
)
from tests.mocks.mock_llm import (
    MatcherArgs,
    Rule,
    RuleBasedMockLLMClient,
    get_last_message_text,
)

if TYPE_CHECKING:
    from pathlib import Path

    from tests.mocks.telegram_test_server import TestServerUpdate

    from .conftest import TelegramHandlerTestFixture

USER_CHAT_ID = 123
USER_ID = 12345
UNAUTHORIZED_USER_ID = 999999


def _extract_message_and_keyboard(
    update: TestServerUpdate,
    # ast-grep-ignore: no-dict-any - Telegram test server returns raw JSON button dicts
) -> tuple[int, str, list[list[dict[str, Any]]]]:
    """Extract required message_id, text, and inline_keyboard rows from a test server update."""
    message = update.get("message")
    assert message is not None
    message_id = message.get("message_id")
    text = message.get("text")
    reply_markup = message.get("reply_markup")
    assert message_id is not None
    assert text is not None
    assert reply_markup is not None
    keyboard = reply_markup.get("inline_keyboard")
    assert keyboard is not None
    return message_id, text, keyboard


@pytest.fixture
# ast-grep-ignore: no-dict-any - config overrides mirror the raw AppConfig schema
def telegram_config_overrides(tmp_path: Path) -> dict[str, Any]:
    """Enable ask_user_question and suggest_responses on the test profile."""
    return {
        "document_storage_path": str(tmp_path / "docs"),
        "attachment_storage_path": str(tmp_path / "attachments"),
        "chat_attachment_storage_path": str(tmp_path / "chat_attachments"),
        "global_tools_policy": {
            "default_decision": "deny",
            "rules": [
                {
                    "match": {
                        "names": [
                            "ask_user_question",
                            "suggest_responses",
                        ]
                    },
                    "decision": "allow",
                    "priority": 10,
                }
            ],
        },
    }


def _make_callback_update(
    *,
    bot: Bot,
    callback_data: str,
    message_id: int,
    message_text: str,
    chat_id: int = USER_CHAT_ID,
    user_id: int = USER_ID,
) -> Update:
    user = User(id=user_id, first_name="TestUser", is_bot=False)
    chat = Chat(id=chat_id, type="private")
    message = Message(
        message_id=message_id,
        date=datetime.now(UTC),
        chat=chat,
        text=message_text,
    )
    message.set_bot(bot)
    query = CallbackQuery(
        id=f"cbq_{uuid.uuid4().hex[:8]}",
        from_user=user,
        chat_instance="chat-instance",
        message=message,
        data=callback_data,
    )
    query.set_bot(bot)
    return Update(update_id=int(uuid.uuid4().int % 1_000_000), callback_query=query)


async def _dispatch_callback_update(
    fixture: TelegramHandlerTestFixture,
    *,
    callback_data: str,
    message_id: int,
    message_text: str,
    chat_id: int = USER_CHAT_ID,
    user_id: int = USER_ID,
) -> None:
    if not fixture.application._initialized:
        await fixture.application.initialize()
    cb_update = _make_callback_update(
        bot=fixture.bot,
        callback_data=callback_data,
        message_id=message_id,
        message_text=message_text,
        chat_id=chat_id,
        user_id=user_id,
    )
    await fixture.application.process_update(cb_update)


@pytest.mark.asyncio
async def test_telegram_single_select_ask_user_question_renders_and_continues(
    telegram_handler_fixture: TelegramHandlerTestFixture,
) -> None:
    """Single-question single-select renders 1-tap inline buttons, records answer, and continues."""
    fixture = telegram_handler_fixture
    mock_llm = cast("RuleBasedMockLLMClient", fixture.mock_llm)

    ask_rule: Rule = (
        lambda args: (
            "ask me a question"
            in get_last_message_text(args.get("messages", [])).lower()
        ),
        MockLLMOutput(
            content=None,
            tool_calls=[
                ToolCallItem(
                    id="call_ask_1",
                    type="function",
                    function=ToolCallFunction(
                        name="ask_user_question",
                        arguments={
                            "title": "AskUserQuestion Test",
                            "questions": [
                                {
                                    "id": "works",
                                    "header": "Check",
                                    "question": "Can you see these buttons?",
                                    "options": [
                                        {
                                            "label": "Yes, it works!",
                                            "description": "Confirm options work",
                                        },
                                        {
                                            "label": "Something looks off",
                                            "description": "Report an issue",
                                        },
                                    ],
                                }
                            ],
                        },
                    ),
                )
            ],
        ),
    )

    followup_rule: Rule = (
        lambda args: (
            "yes, it works!" in get_last_message_text(args.get("messages", [])).lower()
        ),
        MockLLMOutput(content="Awesome, glad the inline buttons work!"),
    )
    mock_llm.rules = [ask_rule, followup_rule]

    update = create_mock_update(
        message_text="Please ask me a question",
        chat_id=USER_CHAT_ID,
        user_id=USER_ID,
        message_id=101,
    )
    context = create_context(fixture.application)
    await fixture.handler.message_handler(update, context)

    question_update = await assert_bot_sent_message_with_keyboard(
        fixture.telegram_client
    )
    msg_id, msg_text, keyboard = _extract_message_and_keyboard(question_update)
    assert len(keyboard) == 2
    assert keyboard[0][0]["text"] == "Yes, it works!"
    assert keyboard[1][0]["text"] == "Something looks off"

    cb_data = extract_callback_data_from_keyboard(question_update, row_index=0)
    assert cb_data.startswith("uq:a:")
    request_id = cb_data.split(":")[2]

    # Simulate user tapping the first button.
    await _dispatch_callback_update(
        fixture,
        callback_data=cb_data,
        message_id=msg_id,
        message_text=msg_text,
    )

    await assert_bot_sent_message(
        fixture.telegram_client,
        "Answered: Yes, it works!",
    )
    await assert_bot_sent_message(
        fixture.telegram_client,
        "Awesome, glad the inline buttons work",
    )

    stored = await fixture.database.user_questions.get(request_id)
    assert stored is not None
    assert stored["status"] == "answered"
    assert stored["answer_text"] == "Yes, it works!"
    assert stored["answers_json"] == {"works": ["Yes, it works!"]}
    assert stored["answered_via_interface"] == "telegram"
    assert stored["answer_turn_id"] is not None


@pytest.mark.asyncio
async def test_telegram_multi_question_toggle_and_submit(
    telegram_handler_fixture: TelegramHandlerTestFixture,
) -> None:
    """Multi-question / multi-select toggles selections and submits once complete."""
    fixture = telegram_handler_fixture
    mock_llm = cast("RuleBasedMockLLMClient", fixture.mock_llm)

    ask_rule: Rule = (
        lambda args: (
            "plan weekend" in get_last_message_text(args.get("messages", [])).lower()
        ),
        MockLLMOutput(
            content=None,
            tool_calls=[
                ToolCallItem(
                    id="call_ask_multi",
                    type="function",
                    function=ToolCallFunction(
                        name="ask_user_question",
                        arguments={
                            "title": "Weekend Plan",
                            "questions": [
                                {
                                    "id": "day",
                                    "header": "Day",
                                    "question": "Which day?",
                                    "options": [
                                        {"label": "Saturday"},
                                        {"label": "Sunday"},
                                    ],
                                    "multi_select": False,
                                },
                                {
                                    "id": "activities",
                                    "header": "Activities",
                                    "question": "Pick activities",
                                    "options": [
                                        {"label": "Hike"},
                                        {"label": "Museum"},
                                        {"label": "Coffee"},
                                    ],
                                    "multi_select": True,
                                },
                            ],
                        },
                    ),
                )
            ],
        ),
    )

    def _matches_multi_answer(args: MatcherArgs) -> bool:
        last_text = get_last_message_text(args.get("messages", []))
        return "Sunday" in last_text and "Hike, Coffee" in last_text

    followup_rule: Rule = (
        _matches_multi_answer,
        MockLLMOutput(content="Booked Sunday with Hike and Coffee!"),
    )
    mock_llm.rules = [ask_rule, followup_rule]

    update = create_mock_update(
        message_text="Let's plan weekend",
        chat_id=USER_CHAT_ID,
        user_id=USER_ID,
        message_id=201,
    )
    context = create_context(fixture.application)
    await fixture.handler.message_handler(update, context)

    question_update = await assert_bot_sent_message_with_keyboard(
        fixture.telegram_client
    )
    msg_id, msg_text, keyboard = _extract_message_and_keyboard(question_update)
    # 2 options for q0 + 3 options for q1 + 1 Submit button = 6 rows.
    assert len(keyboard) == 6
    assert keyboard[-1][0]["text"] == "Submit answers (0/2)"

    submit_cb = keyboard[-1][0]["callback_data"]
    request_id = submit_cb.split(":")[2]

    # Premature submit must not resolve the question.
    await _dispatch_callback_update(
        fixture,
        callback_data=submit_cb,
        message_id=msg_id,
        message_text=msg_text,
    )
    still_pending = await fixture.database.user_questions.get(request_id)
    assert still_pending is not None
    assert still_pending["status"] == "pending"

    # Toggle q0 -> Sunday (row 1), q1 -> Hike (row 2), q1 -> Coffee (row 4).
    for row_idx in (1, 2, 4):
        cb = extract_callback_data_from_keyboard(question_update, row_index=row_idx)
        await _dispatch_callback_update(
            fixture,
            callback_data=cb,
            message_id=msg_id,
            message_text=msg_text,
        )

    # Now submit completes and triggers continuation turn.
    await _dispatch_callback_update(
        fixture,
        callback_data=submit_cb,
        message_id=msg_id,
        message_text=msg_text,
    )
    await assert_bot_sent_message(
        fixture.telegram_client,
        "Booked Sunday with Hike and Coffee",
    )

    stored = await fixture.database.user_questions.get(request_id)
    assert stored is not None
    assert stored["status"] == "answered"
    assert stored["answers_json"] == {
        "day": ["Sunday"],
        "activities": ["Hike", "Coffee"],
    }
    assert stored["answered_via_interface"] == "telegram"


@pytest.mark.asyncio
async def test_telegram_text_reply_supersedes_pending_question(
    telegram_handler_fixture: TelegramHandlerTestFixture,
) -> None:
    """Replying with a normal Telegram message supersedes a pending AskUserQuestion."""
    fixture = telegram_handler_fixture
    mock_llm = cast("RuleBasedMockLLMClient", fixture.mock_llm)

    ask_rule: Rule = (
        lambda args: (
            "pick dinner" in get_last_message_text(args.get("messages", [])).lower()
        ),
        MockLLMOutput(
            content=None,
            tool_calls=[
                ToolCallItem(
                    id="call_ask_dinner",
                    type="function",
                    function=ToolCallFunction(
                        name="ask_user_question",
                        arguments={
                            "questions": [
                                {
                                    "id": "dinner",
                                    "header": "Dinner",
                                    "question": "What for dinner?",
                                    "options": [
                                        {"label": "Pasta"},
                                        {"label": "Tacos"},
                                    ],
                                }
                            ]
                        },
                    ),
                )
            ],
        ),
    )
    text_reply_rule: Rule = (
        lambda args: (
            "sushi instead" in get_last_message_text(args.get("messages", [])).lower()
        ),
        MockLLMOutput(content="Sushi sounds great!"),
    )
    mock_llm.rules = [ask_rule, text_reply_rule]

    context = create_context(fixture.application)
    await fixture.handler.message_handler(
        create_mock_update(
            message_text="Help me pick dinner",
            chat_id=USER_CHAT_ID,
            user_id=USER_ID,
            message_id=301,
        ),
        context,
    )

    question_update = await assert_bot_sent_message_with_keyboard(
        fixture.telegram_client
    )
    cb_data = extract_callback_data_from_keyboard(question_update, row_index=0)
    request_id = cb_data.split(":")[2]

    # User types a direct reply instead of tapping a button.
    await fixture.handler.message_handler(
        create_mock_update(
            message_text="Let's do sushi instead",
            chat_id=USER_CHAT_ID,
            user_id=USER_ID,
            message_id=302,
        ),
        context,
    )
    await assert_bot_sent_message(fixture.telegram_client, "Sushi sounds great")

    stored = await fixture.database.user_questions.get(request_id)
    assert stored is not None
    assert stored["status"] == "superseded"
    assert stored["answer_text"] == "Let's do sushi instead"
    assert stored["answered_via_interface"] == "telegram"
    assert stored["answer_turn_id"] is not None


@pytest.mark.asyncio
async def test_telegram_suggested_responses_chips_render_and_dispatch(
    telegram_handler_fixture: TelegramHandlerTestFixture,
) -> None:
    """suggest_responses renders clickable chips and tapping one starts a follow-up turn."""
    fixture = telegram_handler_fixture
    mock_llm = cast("RuleBasedMockLLMClient", fixture.mock_llm)

    called_suggest = False

    def _suggest_matcher(args: MatcherArgs) -> bool:
        nonlocal called_suggest
        if called_suggest:
            return False
        if "weather report" in get_last_message_text(args.get("messages", [])).lower():
            called_suggest = True
            return True
        return False

    suggest_tool_rule: Rule = (
        _suggest_matcher,
        MockLLMOutput(
            content=None,
            tool_calls=[
                ToolCallItem(
                    id="call_suggest_1",
                    type="function",
                    function=ToolCallFunction(
                        name="suggest_responses",
                        arguments={
                            "suggestions": [
                                "Check tomorrow too",
                                "Set an umbrella reminder",
                            ]
                        },
                    ),
                )
            ],
        ),
    )

    def _after_suggest_tool(args: MatcherArgs) -> bool:
        msgs = args.get("messages", [])
        return any(getattr(m, "role", None) == "tool" for m in msgs) and (
            "umbrella reminder" not in get_last_message_text(msgs).lower()
        )

    after_suggest_rule: Rule = (
        _after_suggest_tool,
        MockLLMOutput(content="It will be rainy this afternoon."),
    )
    chip_followup_rule: Rule = (
        lambda args: (
            "set an umbrella reminder"
            in get_last_message_text(args.get("messages", [])).lower()
        ),
        MockLLMOutput(content="Done! Umbrella reminder set."),
    )
    mock_llm.rules = [chip_followup_rule, suggest_tool_rule, after_suggest_rule]

    context = create_context(fixture.application)
    await fixture.handler.message_handler(
        create_mock_update(
            message_text="Give me a weather report",
            chat_id=USER_CHAT_ID,
            user_id=USER_ID,
            message_id=401,
        ),
        context,
    )

    chip_update = await assert_bot_sent_message_with_keyboard(fixture.telegram_client)
    msg_id, msg_text, keyboard = _extract_message_and_keyboard(chip_update)
    assert [row[0]["text"] for row in keyboard] == [
        "Check tomorrow too",
        "Set an umbrella reminder",
    ]
    chip_cb = extract_callback_data_from_keyboard(chip_update, row_index=1)
    assert chip_cb.startswith("sr:")

    await _dispatch_callback_update(
        fixture,
        callback_data=chip_cb,
        message_id=msg_id,
        message_text=msg_text,
    )
    await assert_bot_sent_message(fixture.telegram_client, "Umbrella reminder set")


@pytest.mark.asyncio
async def test_telegram_unauthorized_callback_is_rejected(
    telegram_handler_fixture: TelegramHandlerTestFixture,
) -> None:
    """An unauthorized Telegram user cannot answer a pending question via callback."""
    fixture = telegram_handler_fixture
    async with fixture.database.transaction() as tx:
        created = await tx.user_questions.create(
            request_id=f"q_{uuid.uuid4().hex[:16]}",
            target_user_id=str(USER_ID),
            interface_type="telegram",
            conversation_id=str(USER_CHAT_ID),
            questions=[
                UserQuestionItemDict(
                    id="q1",
                    header="Auth",
                    question="Allow action?",
                    options=[{"label": "Allow"}, {"label": "Deny"}],
                    multi_select=False,
                    allow_other=False,
                )
            ],
        )

    await _dispatch_callback_update(
        fixture,
        callback_data=f"uq:a:{created['id']}:0",
        message_id=501,
        message_text="Allow action?",
        user_id=UNAUTHORIZED_USER_ID,
    )

    stored = await fixture.database.user_questions.get(created["id"])
    assert stored is not None
    assert stored["status"] == "pending"


@pytest.mark.asyncio
async def test_scheduled_callback_delivery_to_telegram_attaches_question_keyboard(
    telegram_handler_fixture: TelegramHandlerTestFixture,
) -> None:
    """Scheduled callbacks delivered via TelegramChatInterface attach inline keyboards."""
    fixture = telegram_handler_fixture
    assert fixture.assistant.telegram_service is not None
    chat_interface = fixture.assistant.telegram_service.chat_interface

    async with fixture.database.transaction() as tx:
        created = await tx.user_questions.create(
            request_id=f"q_{uuid.uuid4().hex[:16]}",
            target_user_id=str(USER_ID),
            interface_type="telegram",
            conversation_id=str(USER_CHAT_ID),
            turn_id="sched-turn-1",
            questions=[
                UserQuestionItemDict(
                    id="remind",
                    header="Reminder",
                    question="Did you take your meds?",
                    options=[{"label": "Yes"}, {"label": "Snooze 30m"}],
                    multi_select=False,
                    allow_other=True,
                )
            ],
        )
    saved_internal_id = await fixture.database.message_history.add_message(
        AssistantMessage(
            content="Did you take your meds?",
            user_question_id=created["id"],
        ),
        interface_type="telegram",
        conversation_id=str(USER_CHAT_ID),
        timestamp=datetime.now(UTC),
        turn_id="sched-turn-1",
    )

    await task_worker._send_llm_callback_reply(
        db_context=fixture.database,
        chat_interface=chat_interface,
        interface_type="telegram",
        conversation_id=str(USER_CHAT_ID),
        content="Did you take your meds?",
        assistant_message_internal_id=saved_internal_id,
        attachment_ids=None,
        owner_user_id=str(USER_ID),
    )

    sent = await assert_bot_sent_message_with_keyboard(fixture.telegram_client)
    _, _, keyboard = _extract_message_and_keyboard(sent)
    assert [row[0]["text"] for row in keyboard] == ["Yes", "Snooze 30m"]
    assert keyboard[0][0]["callback_data"] == f"uq:a:{created['id']}:0"


@pytest.mark.asyncio
async def test_telegram_multichunk_question_callback_preserves_thread_root(
    telegram_handler_fixture: TelegramHandlerTestFixture,
) -> None:
    """Clicking a keyboard on a later chunk still resolves the originating thread_root_id."""
    fixture = telegram_handler_fixture
    mock_llm = cast("RuleBasedMockLLMClient", fixture.mock_llm)
    mock_llm.rules = [
        (
            lambda args: (
                "proceed now" in get_last_message_text(args.get("messages", [])).lower()
            ),
            MockLLMOutput(content="Continued on the same thread"),
        )
    ]

    # Persist an originating turn whose first-chunk Telegram message ID is 700,
    # belonging to an existing thread root, while the inline keyboard sits on
    # a later chunk (message ID 701).
    root_internal_id = await fixture.database.message_history.add_message(
        AssistantMessage(content="Original thread root message"),
        interface_type="telegram",
        conversation_id=str(USER_CHAT_ID),
        timestamp=datetime.now(UTC),
        interface_message_id="699",
        turn_id="root-turn-1",
    )

    async with fixture.database.transaction() as tx:
        created = await tx.user_questions.create(
            request_id=f"q_{uuid.uuid4().hex[:16]}",
            target_user_id=str(USER_ID),
            interface_type="telegram",
            conversation_id=str(USER_CHAT_ID),
            turn_id="multi-chunk-turn-1",
            questions=[
                UserQuestionItemDict(
                    id="confirm",
                    header="Confirm",
                    question="Long multi-chunk question?",
                    options=[{"label": "Proceed now"}, {"label": "Hold off"}],
                    multi_select=False,
                    allow_other=True,
                )
            ],
        )
    await fixture.database.message_history.add_message(
        AssistantMessage(
            content="Long multi-chunk question?",
            user_question_id=created["id"],
        ),
        interface_type="telegram",
        conversation_id=str(USER_CHAT_ID),
        timestamp=datetime.now(UTC),
        interface_message_id="700",
        turn_id="multi-chunk-turn-1",
        thread_root_id=root_internal_id,
    )

    # Tap button on chunk 2 (message_id=701, NOT 700).
    await _dispatch_callback_update(
        fixture,
        callback_data=f"uq:a:{created['id']}:0",
        message_id=701,
        message_text="Long multi-chunk question?",
    )

    await assert_bot_sent_message(
        fixture.telegram_client, "Continued on the same thread"
    )

    stored = await fixture.database.user_questions.get(created["id"])
    assert stored is not None
    assert stored["status"] == "answered"
    assert stored["answer_turn_id"] is not None

    answer_rows = await fixture.database.message_history.get_rows_by_turn_id(
        stored["answer_turn_id"]
    )
    assert answer_rows
    assert all(row["thread_root_id"] == root_internal_id for row in answer_rows)
