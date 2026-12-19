import json
import logging
import uuid
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncEngine

from family_assistant.config_models import AppConfig, ToolsConfig
from family_assistant.context_providers import (
    KnownUsersContextProvider,
    NotesContextProvider,
)
from family_assistant.delegation_security import DelegationSecurityLevel
from family_assistant.llm import (
    LLMInterface,
    LLMOutput,
    ToolCallFunction,
    ToolCallItem,
)
from family_assistant.llm.messages import (
    AssistantMessage,
    MessageAttachmentMetadata,
    ToolMessage,
    UserMessage,
)
from family_assistant.processing import ProcessingService, ProcessingServiceConfig
from family_assistant.security.taint import TurnTaintState
from family_assistant.services.attachment_registry import AttachmentRegistry
from family_assistant.storage import init_db, message_history_table
from family_assistant.storage.database import Database
from family_assistant.storage.repositories.notes import NoteReadPolicy
from family_assistant.tools.catalog import (
    LOCAL_TOOL_REGISTRATIONS as local_tool_registrations,
)
from family_assistant.tools.infrastructure import (
    CompositeToolsProvider,
    LocalToolsProvider,
    PolicyEnforcingToolsProvider,
    ToolsProvider,
)
from family_assistant.tools.policy import (
    PolicyEngine,
    ToolPolicyConfig,
    ToolPolicyDecision,
)
from family_assistant.web.app_creator import app as actual_app
from family_assistant.web.dependencies import get_current_user
from family_assistant.web.models import ChatMessageResponse
from family_assistant.web.web_chat_interface import WebChatInterface
from tests.mocks.mock_llm import (
    MatcherArgs,
    RuleBasedMockLLMClient,
    get_last_message_text,
)

logger = logging.getLogger(__name__)


# --- Fixtures ---


@pytest_asyncio.fixture(scope="function")
async def db_context(
    db_engine: AsyncEngine,
) -> AsyncGenerator[Database]:
    """Provides a Database for a single test function."""
    ctx = Database(engine=db_engine)
    yield ctx


@pytest.fixture(scope="function")
def mock_processing_service_config() -> ProcessingServiceConfig:
    """Provides a mock ProcessingServiceConfig for tests."""
    return ProcessingServiceConfig(
        prompts={
            "system_prompt": "You are a test assistant. Server URL: {server_url}."
        },
        timezone=ZoneInfo("UTC"),
        history_compact_at_tokens=100_000,
        history_max_age_hours=24,
        tools_config=ToolsConfig(),
        delegation_security_level=DelegationSecurityLevel.CONFIRM,  # Added
        id="chat_api_test_profile",  # Added
    )


@pytest.fixture(scope="function")
def mock_llm_client() -> RuleBasedMockLLMClient:
    """Provides a RuleBasedMockLLMClient for tests."""
    return RuleBasedMockLLMClient(rules=[])  # Rules will be set per-test


@pytest_asyncio.fixture(scope="function")
async def test_tools_provider(
    mock_processing_service_config: ProcessingServiceConfig,
) -> ToolsProvider:
    """
    Provides a policy-enforced ToolsProvider stack configured for testing.
    """
    local_provider = LocalToolsProvider(
        registrations=local_tool_registrations,
        embedding_generator=None,  # Not needed for add_note
    )

    composite_provider = CompositeToolsProvider(providers=[local_provider])
    await composite_provider.get_tool_definitions()  # Initialize

    policy_provider = PolicyEnforcingToolsProvider(
        wrapped_provider=composite_provider,
        policy_engine=PolicyEngine.from_policy_config(
            ToolPolicyConfig(default_decision=ToolPolicyDecision.ALLOW)
        ),
    )
    await policy_provider.get_tool_definitions()
    return policy_provider


@pytest.fixture(scope="function")
def test_processing_service(
    mock_llm_client: RuleBasedMockLLMClient,
    test_tools_provider: ToolsProvider,
    mock_processing_service_config: ProcessingServiceConfig,
    db_context: Database,  # This is an instance of Database from the fixture
) -> ProcessingService:
    """Creates a ProcessingService instance with mock/test components."""

    # NotesContextProvider expects get_db_context_func to be Callable[[], Awaitable[Database]]
    # This means it wants a function that, when called and awaited, returns an *entered* Database.
    # The db_context fixture provides an already entered Database instance.
    # We need its engine to create new contexts for the provider if it manages its own lifecycle.
    captured_engine = db_context.engine

    def get_entered_db_context_for_provider() -> Database:
        """
        Returns an awaitable that resolves to an entered Database.
        This matches the expected type for NotesContextProvider's get_db_context_func.
        """
        new_ctx = Database(engine=captured_engine)
        return new_ctx

    # Create mock context providers
    notes_provider = NotesContextProvider(
        get_db_context_func=get_entered_db_context_for_provider,
        prompts=mock_processing_service_config.prompts,
        read_policy=NoteReadPolicy.UNRESTRICTED,
    )
    known_users_provider = KnownUsersContextProvider(
        chat_id_to_name_map={}, prompts=mock_processing_service_config.prompts
    )
    context_providers = [notes_provider, known_users_provider]

    return ProcessingService(
        llm_client=mock_llm_client,
        tools_provider=test_tools_provider,
        service_config=mock_processing_service_config,
        context_providers=context_providers,
        server_url="http://testserver",
        app_config=AppConfig(),  # Minimal app_config for this test
    )


@pytest_asyncio.fixture(scope="function")
async def app_fixture(
    db_engine: AsyncEngine,  # Use the main db_engine fixture
    test_processing_service: ProcessingService,
    test_tools_provider: ToolsProvider,
    mock_llm_client: LLMInterface,
) -> FastAPI:
    """
    Creates a FastAPI application instance for testing, with a mock
    ProcessingService.
    """
    # Make a copy of the actual app to avoid modifying it globally
    app = FastAPI(
        title=actual_app.title,
        docs_url=actual_app.docs_url,
        redoc_url=actual_app.redoc_url,
        middleware=actual_app.user_middleware,  # Use actual middleware
    )
    app.include_router(actual_app.router)  # Include actual routers

    # Override dependencies in app.state
    app.state.processing_service = test_processing_service
    app.state.tools_provider = test_tools_provider  # For /api/tools/execute if needed
    app.state.database_engine = db_engine  # For get_db dependency
    app.state.config = AppConfig(
        database_url=str(db_engine.url),
    )
    app.state.llm_client = mock_llm_client  # For other parts that might use it
    app.state.debug_mode = False  # Explicitly set for tests

    # Initialize WebChatInterface for web API tests
    app.state.web_chat_interface = WebChatInterface(db_engine)

    # Ensure database is initialized for this app instance
    temp_db_ctx = Database(engine=db_engine)
    await init_db(db_engine)  # Initialize main schema
    await temp_db_ctx.init_vector_db()  # Initialize vector schema

    return app


@pytest_asyncio.fixture(scope="function")
async def test_client(app_fixture: FastAPI) -> AsyncGenerator[AsyncClient]:
    """Provides an HTTPX AsyncClient for the test FastAPI app."""
    transport = ASGITransport(app=app_fixture)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client


# --- Test Cases ---


@pytest.mark.asyncio
async def test_api_chat_add_note_tool(
    test_client: AsyncClient,
    db_context: Database,
    mock_llm_client: RuleBasedMockLLMClient,  # To set rules
    test_processing_service: ProcessingService,  # To access its config
) -> None:
    """
    Test sending a prompt that triggers the 'add_or_update_note' tool,
    verifies the tool call, database change, and final response.
    """
    # Arrange
    user_prompt = (
        "Please add a note. Title: API Test Note. Content: This is a test from the API."
    )
    note_title = "API Test Note"
    note_content = "This is a test from the API."
    tool_call_id = f"call_{uuid.uuid4()}"
    llm_intermediate_reply = "Okay, I will add that note for you."
    llm_final_reply = f"I have added the note titled '{note_title}'."

    # Configure mock LLM rules
    # Rule 1: User prompt -> LLM requests add_or_update_note tool
    def rule1_matcher(kwargs: MatcherArgs) -> bool:
        # get_last_message_text skips the trailing <turn_context> block, so
        # "the last message" still means the newest real one -- the user prompt
        # on the first call, the tool result on the second.
        return "Please add a note" in get_last_message_text(kwargs.get("messages", []))

    rule1_output = LLMOutput(
        content=llm_intermediate_reply,
        tool_calls=[
            ToolCallItem(
                id=tool_call_id,
                type="function",
                function=ToolCallFunction(
                    name="add_or_update_note",
                    arguments=json.dumps({
                        "title": note_title,
                        "content": note_content,
                    }),
                ),
            )
        ],
    )
    # Rule 2: Tool result -> LLM gives final confirmation

    def rule2_matcher(kwargs: MatcherArgs) -> bool:
        messages = kwargs.get("messages", [])
        return any(
            msg.role == "tool" and msg.tool_call_id == tool_call_id for msg in messages
        )

    rule2_output = LLMOutput(content=llm_final_reply)
    mock_llm_client.rules = [
        (rule1_matcher, rule1_output),
        (rule2_matcher, rule2_output),
    ]

    # Act
    response = await test_client.post(
        "/api/v1/chat/send_message",
        json={"prompt": user_prompt},
        # No headers needed as authentication is off
    )

    # Assert API Response
    assert response.status_code == 200
    response_data = ChatMessageResponse(**response.json())
    assert response_data.reply == llm_final_reply
    assert response_data.conversation_id is not None
    assert response_data.turn_id is not None
    logger.info(f"API Response: {response_data}")

    # Assert LLM was called twice (initial prompt, then tool result)
    assert len(mock_llm_client.get_calls()) == 2

    # Assert Database State (Note created)
    note = await db_context.notes.get_by_title(
        note_title, read_policy=NoteReadPolicy.UNRESTRICTED
    )
    assert note is not None
    assert note.content == note_content

    # Assert Message History
    # Fetch history for the conversation_id from the response
    history = await db_context.message_history.get_recent(
        interface_type="api",
        conversation_id=response_data.conversation_id,
        limit=10,  # Get enough messages
        max_age=timedelta(minutes=5),  # Recent enough
    )
    assert (
        len(history) >= 3
    )  # User prompt, Assistant tool request, Tool response, Final Assistant reply

    # Check for user message (history now contains typed LLMMessage objects)
    user_msg_found = any(
        isinstance(h, UserMessage) and h.content == user_prompt for h in history
    )
    assert user_msg_found, "User prompt not found in history"

    # Check for assistant message with tool call
    assistant_tool_call_msg_found = any(
        isinstance(h, AssistantMessage)
        and h.tool_calls is not None
        and h.tool_calls[0].id == tool_call_id
        and h.tool_calls[0].function.name == "add_or_update_note"
        for h in history
    )
    assert assistant_tool_call_msg_found, (
        "Assistant tool call request not found in history"
    )

    # Check for tool response message
    tool_response_msg_found = any(
        isinstance(h, ToolMessage)
        and h.tool_call_id == tool_call_id
        and "has been" in str(h.content)
        and "successfully" in str(h.content)
        for h in history
    )
    assert tool_response_msg_found, (
        "Tool response with expected success message not found in history"
    )

    # Check for final assistant reply
    final_assistant_reply_found = any(
        isinstance(h, AssistantMessage)
        and h.content == llm_final_reply
        and h.tool_calls is None
        for h in history
    )
    assert final_assistant_reply_found, "Final assistant reply not found in history"

    logger.info("Message history assertions passed.")


@pytest.mark.asyncio
async def test_api_chat_send_message_persists_user_id(
    test_client: AsyncClient,
    mock_llm_client: RuleBasedMockLLMClient,
    db_context: Database,
) -> None:
    """Test that user_id is correctly persisted when sending a message."""
    # Arrange
    user_prompt = "Does this message save my user ID?"
    llm_response = "Yes, it should."
    expected_user_id = "test_user"  # From get_current_user dependency when auth is off

    # Configure mock LLM to give a simple response
    mock_llm_client.rules.append((
        lambda args: user_prompt in str(args.get("messages", [])),
        LLMOutput(content=llm_response),
    ))

    # Act
    response = await test_client.post(
        "/api/v1/chat/send_message",
        json={"prompt": user_prompt},
    )

    # Assert API Response
    assert response.status_code == 200
    response_data = ChatMessageResponse(**response.json())
    conversation_id = response_data.conversation_id

    # Assert Database State
    history = await db_context.message_history.get_recent_with_metadata(
        interface_type="api",
        conversation_id=conversation_id,
        limit=10,
        max_age=timedelta(minutes=1),
    )

    assert len(history) == 2  # Should be user message and assistant message

    # Check user message
    user_message = next((m for m in history if m["role"] == "user"), None)
    assert user_message is not None
    assert user_message["content"] == user_prompt
    assert user_message["user_id"] == expected_user_id

    # Check assistant message
    assistant_message = next((m for m in history if m["role"] == "assistant"), None)
    assert assistant_message is not None
    assert assistant_message["content"] == llm_response
    assert assistant_message["user_id"] == expected_user_id

    logger.info(
        f"Successfully verified user_id '{expected_user_id}' was persisted for all messages."
    )


@pytest.mark.asyncio
async def test_conversation_share_is_authenticated_read_only_and_revocable(
    test_client: AsyncClient,
    app_fixture: FastAPI,
    db_context: Database,
    tmp_path: Path,
) -> None:
    conversation_id = str(uuid.uuid4())
    await db_context.message_history.add_message(
        UserMessage.from_trusted_user(content="Please help me choose a gift"),
        interface_type="web",
        conversation_id=conversation_id,
        timestamp=datetime.now(UTC),
        user_id="test_user",
    )
    attachment_registry = AttachmentRegistry(str(tmp_path), db_context.engine)
    app_fixture.state.attachment_registry = attachment_registry
    attachment = await attachment_registry.register_user_attachment(
        db_context,
        b"shared details",
        "details.txt",
        "text/plain",
        conversation_id=conversation_id,
        user_id="test_user",
    )
    await db_context.message_history.add_message(
        AssistantMessage(content="Here are the gift options."),
        interface_type="web",
        conversation_id=conversation_id,
        timestamp=datetime.now(UTC),
        user_id="test_user",
        attachments=[
            MessageAttachmentMetadata(
                type="attachment_reference",
                attachment_id=attachment.attachment_id,
            )
        ],
    )
    foreign_attachment = await attachment_registry.register_user_attachment(
        db_context,
        b"private",
        "private.txt",
        "text/plain",
        conversation_id=str(uuid.uuid4()),
        user_id="test_user",
    )

    create_response = await test_client.post(
        f"/api/v1/chat/conversations/{conversation_id}/share"
    )
    assert create_response.status_code == 200
    share_url = create_response.json()["share_url"]
    token = share_url.rsplit("/", 1)[-1]
    stored_share = await db_context.conversation_shares.get_by_conversation(
        conversation_id
    )
    assert stored_share is not None
    assert token not in stored_share.token_hash
    status_response = await test_client.get(
        f"/api/v1/chat/conversations/{conversation_id}/share"
    )
    assert status_response.json() == {"active": True}

    replacement_response = await test_client.post(
        f"/api/v1/chat/conversations/{conversation_id}/share"
    )
    replacement_token = replacement_response.json()["share_url"].rsplit("/", 1)[-1]
    assert replacement_token != token

    async def wife_user() -> dict[str, str]:
        return {"user_identifier": "wife"}

    app_fixture.dependency_overrides[get_current_user] = wife_user
    non_owner_share = await test_client.post(
        f"/api/v1/chat/conversations/{conversation_id}/share"
    )
    assert non_owner_share.status_code == 404
    replaced_read = await test_client.get(
        f"/api/v1/shared-conversations/{token}/messages"
    )
    assert replaced_read.status_code == 404
    token = replacement_token
    owner_read = await test_client.get(
        f"/api/v1/chat/conversations/{conversation_id}/messages"
    )
    assert owner_read.status_code == 404

    shared_read = await test_client.get(
        f"/api/v1/shared-conversations/{token}/messages"
    )
    assert shared_read.status_code == 200
    payload = shared_read.json()
    assert [message["content"] for message in payload["messages"]] == [
        "Please help me choose a gift",
        "Here are the gift options.",
    ]
    shared_attachment_url = payload["messages"][1]["attachments"][0]["content_url"]
    attachment_response = await test_client.get(shared_attachment_url)
    assert attachment_response.status_code == 200
    assert attachment_response.content == b"shared details"
    foreign_attachment_response = await test_client.get(
        f"/api/v1/shared-conversations/{token}/attachments/"
        f"{foreign_attachment.attachment_id}"
    )
    assert foreign_attachment_response.status_code == 404

    conversation_list = await test_client.get(
        "/api/v1/chat/conversations?interface_type=web"
    )
    assert conversation_list.status_code == 200
    assert conversation_list.json()["conversations"] == []

    app_fixture.dependency_overrides.pop(get_current_user)
    revoke_response = await test_client.delete(
        f"/api/v1/chat/conversations/{conversation_id}/share"
    )
    assert revoke_response.status_code == 204
    app_fixture.dependency_overrides[get_current_user] = wife_user
    revoked_read = await test_client.get(
        f"/api/v1/shared-conversations/{token}/messages"
    )
    assert revoked_read.status_code == 404
    app_fixture.dependency_overrides.pop(get_current_user)


@pytest.mark.asyncio
async def test_shared_conversation_leaves_out_review_rejection_cards(
    test_client: AsyncClient,
    app_fixture: FastAPI,
    db_context: Database,
    tmp_path: Path,
) -> None:
    app_fixture.state.attachment_registry = AttachmentRegistry(
        str(tmp_path), db_context.engine
    )
    conversation_id = str(uuid.uuid4())
    await db_context.message_history.add_message(
        UserMessage.from_trusted_user(content="Turn on the porch light at dusk"),
        interface_type="web",
        conversation_id=conversation_id,
        timestamp=datetime.now(UTC),
        user_id="test_user",
    )
    await db_context.message_history.add_review_rejection_notice(
        interface_type="web",
        conversation_id=conversation_id,
        notice={
            "stage": "firing",
            "automation_name": "Porch light",
            "reason": "It sends the calendar to an address read from an email.",
            "artifacts": [{"kind": "event", "id": 3, "name": "Porch light"}],
        },
        key="porch-light",
        content="Script review stopped “Porch light” from running.",
        taint_metadata=TurnTaintState.empty().to_metadata(),
        now=datetime.now(UTC),
    )
    share = await test_client.post(
        f"/api/v1/chat/conversations/{conversation_id}/share"
    )
    token = share.json()["share_url"].rsplit("/", 1)[-1]

    shared_read = await test_client.get(
        f"/api/v1/shared-conversations/{token}/messages"
    )

    assert shared_read.status_code == 200, shared_read.text
    assert [m["content"] for m in shared_read.json()["messages"]] == [
        "Turn on the porch light at dusk"
    ]


@dataclass(frozen=True)
class SharedReply:
    """A conversation with a user message, a reply and a later reply."""

    conversation_id: str
    reply_id: int
    reply_attachment_id: str
    elsewhere_attachment_id: str

    @property
    def share_path(self) -> str:
        return (
            f"/api/v1/chat/conversations/{self.conversation_id}"
            f"/messages/{self.reply_id}/share"
        )


@pytest_asyncio.fixture
async def shared_reply(
    app_fixture: FastAPI, db_context: Database, tmp_path: Path
) -> SharedReply:
    conversation_id = str(uuid.uuid4())
    now = datetime.now(UTC)
    await db_context.message_history.add_message(
        UserMessage.from_trusted_user(content="My private question"),
        interface_type="web",
        conversation_id=conversation_id,
        timestamp=now,
        user_id="test_user",
    )
    attachment_registry = AttachmentRegistry(str(tmp_path), db_context.engine)
    app_fixture.state.attachment_registry = attachment_registry
    shown = await attachment_registry.register_user_attachment(
        db_context,
        b"the recipe",
        "recipe.txt",
        "text/plain",
        conversation_id=conversation_id,
        user_id="test_user",
    )
    elsewhere = await attachment_registry.register_user_attachment(
        db_context,
        b"elsewhere in Home",
        "private.txt",
        "text/plain",
        conversation_id=conversation_id,
        user_id="test_user",
    )
    reply_id = await db_context.message_history.add_message(
        AssistantMessage(
            content="Here is the recipe.",
            tool_calls=[
                ToolCallItem(
                    id="call_1",
                    type="function",
                    function=ToolCallFunction(
                        name="search_notes", arguments='{"query": "private notes"}'
                    ),
                )
            ],
        ),
        interface_type="web",
        conversation_id=conversation_id,
        timestamp=now + timedelta(seconds=1),
        user_id="test_user",
        attachments=[
            MessageAttachmentMetadata(
                type="attachment_reference", attachment_id=shown.attachment_id
            )
        ],
    )
    await db_context.message_history.add_message(
        AssistantMessage(content="An unrelated later reply."),
        interface_type="web",
        conversation_id=conversation_id,
        timestamp=now + timedelta(seconds=2),
        user_id="test_user",
    )
    return SharedReply(
        conversation_id=conversation_id,
        reply_id=reply_id,
        reply_attachment_id=shown.attachment_id,
        elsewhere_attachment_id=elsewhere.attachment_id,
    )


def _share_token(response: Response) -> str:
    return response.json()["share_url"].rsplit("/", 1)[-1]


@pytest.mark.asyncio
async def test_message_share_shows_only_that_message(
    test_client: AsyncClient, shared_reply: SharedReply
) -> None:
    token = _share_token(await test_client.post(shared_reply.share_path))

    payload = (
        await test_client.get(f"/api/v1/shared-conversations/{token}/messages")
    ).json()

    assert payload["share_scope"] == "message"
    assert [message["content"] for message in payload["messages"]] == [
        "Here is the recipe."
    ]
    assert payload["messages"][0]["tool_calls"] is None
    assert "private notes" not in json.dumps(payload)


@pytest.mark.asyncio
async def test_message_share_serves_only_that_messages_attachments(
    test_client: AsyncClient, shared_reply: SharedReply
) -> None:
    token = _share_token(await test_client.post(shared_reply.share_path))
    base = f"/api/v1/shared-conversations/{token}/attachments"

    shown = await test_client.get(f"{base}/{shared_reply.reply_attachment_id}")
    elsewhere = await test_client.get(f"{base}/{shared_reply.elsewhere_attachment_id}")

    assert shown.content == b"the recipe"
    assert elsewhere.status_code == 404


@pytest.mark.asyncio
async def test_a_reply_that_is_only_an_attachment_can_be_shared(
    test_client: AsyncClient, db_context: Database, shared_reply: SharedReply
) -> None:
    picture_id = await db_context.message_history.add_message(
        AssistantMessage(content=None),
        interface_type="web",
        conversation_id=shared_reply.conversation_id,
        timestamp=datetime.now(UTC),
        user_id="test_user",
        attachments=[
            MessageAttachmentMetadata(
                type="attachment_reference",
                attachment_id=shared_reply.reply_attachment_id,
            )
        ],
    )

    created = await test_client.post(
        f"/api/v1/chat/conversations/{shared_reply.conversation_id}"
        f"/messages/{picture_id}/share"
    )

    assert created.status_code == 200


@pytest.mark.asyncio
async def test_message_share_is_independent_of_the_conversations_share(
    test_client: AsyncClient, shared_reply: SharedReply
) -> None:
    await test_client.post(shared_reply.share_path)

    conversation_status = await test_client.get(
        f"/api/v1/chat/conversations/{shared_reply.conversation_id}/share"
    )
    message_status = await test_client.get(shared_reply.share_path)

    assert conversation_status.json() == {"active": False}
    assert message_status.json() == {"active": True}


@pytest.mark.asyncio
async def test_replacing_a_message_share_stops_the_old_link(
    test_client: AsyncClient, shared_reply: SharedReply
) -> None:
    old = _share_token(await test_client.post(shared_reply.share_path))
    new = _share_token(await test_client.post(shared_reply.share_path))

    old_read = await test_client.get(f"/api/v1/shared-conversations/{old}/messages")
    new_read = await test_client.get(f"/api/v1/shared-conversations/{new}/messages")

    assert old_read.status_code == 404
    assert new_read.status_code == 200


@pytest.mark.asyncio
async def test_revoking_a_message_share_stops_the_link(
    test_client: AsyncClient, shared_reply: SharedReply
) -> None:
    token = _share_token(await test_client.post(shared_reply.share_path))

    revoked = await test_client.delete(shared_reply.share_path)

    assert revoked.status_code == 204
    read = await test_client.get(f"/api/v1/shared-conversations/{token}/messages")
    assert read.status_code == 404


@pytest.mark.asyncio
async def test_only_the_owner_manages_a_message_share(
    test_client: AsyncClient, app_fixture: FastAPI, shared_reply: SharedReply
) -> None:
    token = _share_token(await test_client.post(shared_reply.share_path))

    async def other_user() -> dict[str, str]:
        return {"user_identifier": "wife"}

    app_fixture.dependency_overrides[get_current_user] = other_user
    try:
        created = await test_client.post(shared_reply.share_path)
        revoked = await test_client.delete(shared_reply.share_path)
        read = await test_client.get(f"/api/v1/shared-conversations/{token}/messages")
    finally:
        app_fixture.dependency_overrides.pop(get_current_user)

    assert created.status_code == 404
    assert revoked.status_code == 404
    assert read.status_code == 200


@pytest.mark.asyncio
async def test_only_a_message_of_the_conversation_can_be_shared(
    test_client: AsyncClient,
    db_context: Database,
) -> None:
    conversation_id = str(uuid.uuid4())
    now = datetime.now(UTC)

    async def add(
        message: UserMessage | AssistantMessage | ToolMessage,
        *,
        into: str = conversation_id,
        subconversation_id: str | None = None,
        is_internal: bool = False,
    ) -> int:
        return await db_context.message_history.add_message(
            message,
            interface_type="web",
            conversation_id=into,
            timestamp=now,
            user_id="test_user",
            subconversation_id=subconversation_id,
            is_internal=is_internal,
        )

    await add(UserMessage.from_trusted_user(content="Start"))
    unshareable = {
        "a tool row": await add(
            ToolMessage(
                tool_call_id="call_1", content="tool output", name="search_notes"
            )
        ),
        "an empty row": await add(AssistantMessage(content="")),
        "a delegate's row": await add(
            AssistantMessage(content="Working"), subconversation_id="delegate"
        ),
        "an internal row": await add(
            UserMessage.from_trusted_user(content="Wake"), is_internal=True
        ),
        "a thread marker": await db_context.message_history.add_thread_start_marker(
            interface_type="web",
            home_conversation_id=conversation_id,
            thread_conversation_id=str(uuid.uuid4()),
            content="Started a thread",
            now=now,
        ),
        "another conversation's row": await add(
            UserMessage.from_trusted_user(content="Elsewhere"),
            into=str(uuid.uuid4()),
        ),
        "no row": 999_999,
    }

    statuses = {
        name: (
            await test_client.post(
                f"/api/v1/chat/conversations/{conversation_id}"
                f"/messages/{message_id}/share"
            )
        ).status_code
        for name, message_id in unshareable.items()
    }

    assert statuses == dict.fromkeys(unshareable, 404)


@pytest.mark.asyncio
async def test_history_reports_each_tool_calls_outcome(
    test_client: AsyncClient,
    app_fixture: FastAPI,
    db_context: Database,
    tmp_path: Path,
) -> None:
    """A tool row carries its outcome, so no client has to guess it from text."""
    app_fixture.state.attachment_registry = AttachmentRegistry(
        str(tmp_path), db_context.engine
    )
    conversation_id = str(uuid.uuid4())
    results = {
        "call_ok": ("Note 'Groceries' saved.", None),
        "call_failed": ("Error: Database temporarily unavailable", None),
        "call_raised": ("Error executing add_or_update_note: boom", "Traceback ..."),
        "call_declined": ("OK. Action cancelled by user for tool 'delete_note'.", None),
    }
    await db_context.message_history.add_message(
        AssistantMessage(
            content=None,
            tool_calls=[
                ToolCallItem(
                    id=call_id,
                    type="function",
                    function=ToolCallFunction(
                        name="add_or_update_note", arguments="{}"
                    ),
                )
                for call_id in results
            ],
        ),
        interface_type="web",
        conversation_id=conversation_id,
        timestamp=datetime.now(UTC),
        user_id="test_user",
    )
    for call_id, (content, error_traceback) in results.items():
        await db_context.message_history.add_message(
            ToolMessage(
                tool_call_id=call_id,
                content=content,
                name="add_or_update_note",
                error_traceback=error_traceback,
            ),
            interface_type="web",
            conversation_id=conversation_id,
            timestamp=datetime.now(UTC),
            user_id="test_user",
        )

    response = await test_client.get(
        f"/api/v1/chat/conversations/{conversation_id}/messages"
    )

    assert response.status_code == 200, response.text
    messages = response.json()["messages"]
    outcomes = {
        message["tool_call_id"]: message["tool_outcome"]
        for message in messages
        if message["role"] == "tool"
    }
    assert outcomes == {
        "call_ok": "succeeded",
        "call_failed": "failed",
        "call_raised": "failed",
        "call_declined": "rejected",
    }
    assert all(
        message["tool_outcome"] is None
        for message in messages
        if message["role"] != "tool"
    )


@pytest.mark.asyncio
async def test_conversation_list_carries_the_generated_summary(
    test_client: AsyncClient,
    db_context: Database,
) -> None:
    conversation_id = str(uuid.uuid4())
    await db_context.message_history.add_message(
        UserMessage.from_trusted_user(content="Can you scale this paella for 8?"),
        interface_type="web",
        conversation_id=conversation_id,
        timestamp=datetime.now(UTC),
        user_id="test_user",
    )
    await db_context.conversation_summaries.record(
        conversation_id,
        summary="Paella recipe scaled for 8",
        through_id=1,
        now=datetime.now(UTC),
    )

    response = await test_client.get("/api/v1/chat/conversations?interface_type=web")

    assert response.status_code == 200
    [listed] = response.json()["conversations"]
    assert listed["summary"] == "Paella recipe scaled for 8"
    assert listed["last_message"] == "Can you scale this paella for 8?"


@pytest.mark.asyncio
async def test_conversation_list_can_leave_out_the_count(
    test_client: AsyncClient,
    db_context: Database,
) -> None:
    for _ in range(2):
        await db_context.message_history.add_message(
            UserMessage.from_trusted_user(content="Where is the passport?"),
            interface_type="web",
            conversation_id=str(uuid.uuid4()),
            timestamp=datetime.now(UTC),
            user_id="test_user",
        )

    response = await test_client.get(
        "/api/v1/chat/conversations",
        params={
            "interface_type": "web",
            "q": "passport",
            "limit": 1,
            "include_count": "false",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert len(body["conversations"]) == 1
    assert body["count"] is None


@pytest.mark.asyncio
async def test_history_tool_calls_carry_display_phrases(
    test_client: AsyncClient,
    app_fixture: FastAPI,
    db_context: Database,
    tmp_path: Path,
) -> None:
    """Clients show the server's phrase for a call rather than building their own."""
    app_fixture.state.attachment_registry = AttachmentRegistry(
        str(tmp_path), db_context.engine
    )
    conversation_id = str(uuid.uuid4())
    await db_context.message_history.add_message(
        AssistantMessage(
            content=None,
            tool_calls=[
                ToolCallItem(
                    id="call_note",
                    type="function",
                    function=ToolCallFunction(
                        name="add_or_update_note",
                        arguments='{"title": "Groceries", "content": "milk"}',
                    ),
                )
            ],
        ),
        interface_type="web",
        conversation_id=conversation_id,
        timestamp=datetime.now(UTC),
        user_id="test_user",
    )

    response = await test_client.get(
        f"/api/v1/chat/conversations/{conversation_id}/messages"
    )

    assert response.status_code == 200, response.text
    (assistant,) = [m for m in response.json()["messages"] if m["role"] == "assistant"]
    assert assistant["tool_calls"][0]["display"] == {
        "active": "Saving note “Groceries”",
        "done": "Saved note “Groceries”",
        "changes": True,
    }


@pytest.mark.asyncio
async def test_messages_after_id_paginates_microsecond_spaced_rows_without_overlap(
    test_client: AsyncClient,
    app_fixture: FastAPI,
    db_context: Database,
    tmp_path: Path,
) -> None:
    """Paging with after_id walks 105 microsecond-spaced rows cleanly with zero overlap."""
    app_fixture.state.attachment_registry = AttachmentRegistry(
        str(tmp_path), db_context.engine
    )
    conversation_id = str(uuid.uuid4())
    start = datetime(2026, 12, 1, 10, 0, 0, tzinfo=UTC)
    inserted_ids: list[int] = []
    for index in range(105):
        msg_id = await db_context.message_history.add_message(
            UserMessage.from_trusted_user(content=f"msg-{index}")
            if index == 0
            else AssistantMessage(content=f"msg-{index}"),
            interface_type="web",
            conversation_id=conversation_id,
            timestamp=start + timedelta(microseconds=index),
            user_id="test_user" if index == 0 else None,
        )
        assert msg_id is not None
        inserted_ids.append(msg_id)

    url = f"/api/v1/chat/conversations/{conversation_id}/messages"
    collected_ids: list[int] = []
    cursor = 0
    page_sizes: list[int] = []

    while True:
        response = await test_client.get(url, params={"after_id": cursor, "limit": 30})
        assert response.status_code == 200, response.text
        body = response.json()
        page_ids = [msg["internal_id"] for msg in body["messages"]]
        page_sizes.append(len(page_ids))
        assert page_ids == sorted(page_ids)
        assert not (set(collected_ids) & set(page_ids))
        collected_ids.extend(page_ids)

        if cursor == 0:
            assert body["has_more_before"] is False
        else:
            assert body["has_more_before"] is True

        if not body["has_more_after"]:
            break
        cursor = page_ids[-1]

    assert page_sizes == [30, 30, 30, 15]
    assert collected_ids == inserted_ids

    # Polling past the last row yields no rows and reports history exists before it.
    tail = (
        await test_client.get(url, params={"after_id": inserted_ids[-1], "limit": 30})
    ).json()
    assert tail["messages"] == []
    assert tail["has_more_before"] is True
    assert tail["has_more_after"] is False


@pytest.mark.asyncio
async def test_messages_after_id_handles_deleted_anchor_row(
    test_client: AsyncClient,
    app_fixture: FastAPI,
    db_context: Database,
    tmp_path: Path,
) -> None:
    """Deleting the anchor row still returns rows with internal_id > after_id."""
    app_fixture.state.attachment_registry = AttachmentRegistry(
        str(tmp_path), db_context.engine
    )
    conversation_id = str(uuid.uuid4())
    base = datetime(2026, 12, 1, 11, 0, 0, tzinfo=UTC)
    ids: list[int] = []
    for index in range(4):
        msg_id = await db_context.message_history.add_message(
            UserMessage.from_trusted_user(content=f"row-{index}")
            if index in {0, 2}
            else AssistantMessage(content=f"row-{index}"),
            interface_type="web",
            conversation_id=conversation_id,
            timestamp=base + timedelta(seconds=index),
            user_id="test_user" if index in {0, 2} else None,
        )
        assert msg_id is not None
        ids.append(msg_id)

    await db_context.execute(
        message_history_table.delete().where(
            message_history_table.c.internal_id == ids[1]
        )
    )
    url = f"/api/v1/chat/conversations/{conversation_id}/messages"
    body = (await test_client.get(url, params={"after_id": ids[1], "limit": 10})).json()

    assert [msg["internal_id"] for msg in body["messages"]] == [ids[2], ids[3]]
    assert body["has_more_before"] is True
    assert body["has_more_after"] is False

    # Deleting the only remaining row <= after_id flips has_more_before to False.
    await db_context.execute(
        message_history_table.delete().where(
            message_history_table.c.internal_id == ids[0]
        )
    )
    after_deleting_earlier = (
        await test_client.get(url, params={"after_id": ids[1], "limit": 10})
    ).json()
    assert [msg["internal_id"] for msg in after_deleting_earlier["messages"]] == [
        ids[2],
        ids[3],
    ]
    assert after_deleting_earlier["has_more_before"] is False
    assert after_deleting_earlier["has_more_after"] is False


@pytest.mark.asyncio
async def test_messages_after_id_takes_precedence_over_after_timestamp(
    test_client: AsyncClient,
    app_fixture: FastAPI,
    db_context: Database,
    tmp_path: Path,
) -> None:
    """When both after_id and after are supplied, after_id governs the query."""
    app_fixture.state.attachment_registry = AttachmentRegistry(
        str(tmp_path), db_context.engine
    )
    conversation_id = str(uuid.uuid4())
    base = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
    ids: list[int] = []
    for index in range(3):
        msg_id = await db_context.message_history.add_message(
            UserMessage.from_trusted_user(content=f"msg-{index}")
            if index == 0
            else AssistantMessage(content=f"msg-{index}"),
            interface_type="web",
            conversation_id=conversation_id,
            timestamp=base + timedelta(seconds=index),
            user_id="test_user" if index == 0 else None,
        )
        assert msg_id is not None
        ids.append(msg_id)

    url = f"/api/v1/chat/conversations/{conversation_id}/messages"
    # Timestamp far in the future would return nothing if `after` were used.
    future_after = (base + timedelta(hours=1)).isoformat()
    response = await test_client.get(
        url,
        params={"after_id": ids[0], "after": future_after, "limit": 10},
    )
    assert response.status_code == 200, response.text
    body = response.json()

    assert [msg["internal_id"] for msg in body["messages"]] == [ids[1], ids[2]]
    assert body["has_more_before"] is True
    assert body["has_more_after"] is False


@pytest.mark.asyncio
async def test_messages_after_id_returns_later_inserted_row_with_earlier_timestamp(
    test_client: AsyncClient,
    app_fixture: FastAPI,
    db_context: Database,
    tmp_path: Path,
) -> None:
    """A row inserted after the anchor with an earlier timestamp is still returned."""
    app_fixture.state.attachment_registry = AttachmentRegistry(
        str(tmp_path), db_context.engine
    )
    conversation_id = str(uuid.uuid4())
    base = datetime(2026, 12, 1, 13, 0, 0, tzinfo=UTC)
    first_id = await db_context.message_history.add_message(
        UserMessage.from_trusted_user(content="first"),
        interface_type="web",
        conversation_id=conversation_id,
        timestamp=base,
        user_id="test_user",
    )
    anchor_id = await db_context.message_history.add_message(
        AssistantMessage(content="anchor"),
        interface_type="web",
        conversation_id=conversation_id,
        timestamp=base + timedelta(seconds=10),
    )
    # Inserted later (higher internal_id) but stamped earlier than the anchor.
    backdated_id = await db_context.message_history.add_message(
        UserMessage.from_trusted_user(content="steer-backdated"),
        interface_type="web",
        conversation_id=conversation_id,
        timestamp=base - timedelta(seconds=30),
        user_id="test_user",
    )
    assert first_id is not None and anchor_id is not None and backdated_id is not None

    url = f"/api/v1/chat/conversations/{conversation_id}/messages"
    body = (
        await test_client.get(url, params={"after_id": anchor_id, "limit": 10})
    ).json()
    assert [msg["internal_id"] for msg in body["messages"]] == [backdated_id]
    assert body["has_more_before"] is True
    assert body["has_more_after"] is False

    from_first = (
        await test_client.get(url, params={"after_id": first_id, "limit": 10})
    ).json()
    assert [msg["internal_id"] for msg in from_first["messages"]] == [
        anchor_id,
        backdated_id,
    ]


@pytest.mark.asyncio
async def test_messages_after_id_rejects_conflicting_cursors_and_zero_limit(
    test_client: AsyncClient,
    app_fixture: FastAPI,
    db_context: Database,
    tmp_path: Path,
) -> None:
    """Conflicting cursors or limit=0 with after_id return 400 and raise ValueError."""
    app_fixture.state.attachment_registry = AttachmentRegistry(
        str(tmp_path), db_context.engine
    )
    conversation_id = str(uuid.uuid4())
    base = datetime(2026, 12, 1, 14, 0, 0, tzinfo=UTC)
    first_id = await db_context.message_history.add_message(
        UserMessage.from_trusted_user(content="hello"),
        interface_type="web",
        conversation_id=conversation_id,
        timestamp=base,
        user_id="test_user",
    )
    assert first_id is not None

    url = f"/api/v1/chat/conversations/{conversation_id}/messages"
    for params in (
        {"after_id": first_id, "before_id": first_id + 10},
        {"after_id": first_id, "before": (base + timedelta(minutes=1)).isoformat()},
        {"after_id": first_id, "limit": 0},
    ):
        response = await test_client.get(url, params=params)
        assert response.status_code == 400, (params, response.text)

    with pytest.raises(ValueError, match="after_id cannot be combined"):
        await db_context.message_history.get_conversation_messages_paginated(
            conversation_id=conversation_id,
            after_id=first_id,
            before_id=first_id + 10,
        )

    with pytest.raises(ValueError, match="after_id cannot be combined"):
        await db_context.message_history.get_conversation_messages_paginated(
            conversation_id=conversation_id,
            after_id=first_id,
            before=base + timedelta(minutes=1),
        )
