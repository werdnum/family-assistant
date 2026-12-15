import json
import logging
import uuid  # Added for turn_id
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import text  # To query DB directly for assertion
from sqlalchemy.ext.asyncio import AsyncEngine  # Added for type hints

from family_assistant.context_providers import (
    NotesContextProvider,
)

# Import ContextProvider and NotesContextProvider
from family_assistant.delegation_security import DelegationSecurityLevel

if TYPE_CHECKING:
    from family_assistant.llm import LLMInterface  # Keep Interface

# Import necessary classes for instantiation
# _generate_llm_response_for_chat was moved to ProcessingService
# Import Database and getter
from family_assistant.config_models import AppConfig, ToolsConfig
from family_assistant.llm import ToolCallFunction, ToolCallItem

# Import the rule-based mock
from family_assistant.llm.messages import ContentPartDict, ToolMessage, text_content
from family_assistant.processing import (
    ProcessingService,
    ProcessingServiceConfig,
)
from family_assistant.storage.database import Database
from family_assistant.storage.repositories.notes import NoteReadPolicy
from family_assistant.tools.catalog import (
    AVAILABLE_FUNCTIONS as local_tool_implementations,
)
from family_assistant.tools.catalog import TOOLS_DEFINITION as local_tools_definition
from family_assistant.tools.infrastructure import (
    CompositeToolsProvider,
    LocalToolsProvider,
)
from family_assistant.tools.mcp import MCPToolsProvider
from tests.mocks.mock_llm import (
    LLMOutput as MockLLMOutput,  # Import the mock's LLMOutput
)
from tests.mocks.mock_llm import (
    MatcherArgs,  # Added import
    Rule,
    RuleBasedMockLLMClient,
    get_last_message_text,
    last_real_message,
)
from tests.mocks.recording_chat_interface import RecordingChatInterface

logger = logging.getLogger(__name__)

# --- Test Configuration ---
# Use a unique title for each test run to avoid collisions
TEST_NOTE_TITLE_BASE = "Smoketest Note"
TEST_NOTE_CONTENT = "This is the content for the smoke test."
TEST_CHAT_ID = 12345  # Dummy chat ID
TEST_USER_ID = 98765  # Added User ID
TEST_USER_NAME = "NotesTestUser"
# TEST_MODEL_NAME is no longer needed for the mock


@pytest.mark.asyncio
async def test_add_and_retrieve_note_rule_mock(
    db_engine: AsyncEngine,
) -> None:  # Renamed test
    """
    Rule-based mock test:
    1. Define rules for adding and retrieving a specific note.
    2. Instantiate RuleBasedMockLLMClient with these rules.
    3. Simulate adding a note, triggering the 'add' rule and tool call.
    4. Verify the note exists in the database.
    5. Simulate asking about the note, triggering a get_note tool call.
    6. Verify the final reply, built from the get_note result, carries the
       stored note's title and content.
    """
    # --- Setup ---
    user_message_id_add = 171  # Message ID for adding the note
    user_message_id_retrieve = 235  # Message ID for retrieving the note
    test_note_title = f"{TEST_NOTE_TITLE_BASE} {uuid.uuid4()}"
    test_tool_call_id = f"call_{uuid.uuid4()}"  # Pre-generate ID for the rule
    logger.info("\n--- Running Rule-Based Mock Test: Add/Retrieve Note ---")
    logger.info(f"Using Note Title: {test_note_title}")

    # --- Define Rules ---

    # Rule 1: Match Add Note Request
    def add_note_matcher(kwargs: MatcherArgs) -> bool:
        messages = kwargs.get("messages", [])
        tools = kwargs.get("tools")

        last_text = get_last_message_text(messages).lower()
        return (
            "remember this note" in last_text
            and f"title: {test_note_title}".lower() in last_text
            and f"content: {TEST_NOTE_CONTENT}".lower() in last_text
            and tools is not None  # Check that tools were actually provided
        )

    add_note_response = MockLLMOutput(  # Use the mock's LLMOutput
        content="OK, I will add that note via the rule-based mock.",
        tool_calls=[
            ToolCallItem(
                id=test_tool_call_id,  # Use pre-generated ID
                type="function",
                function=ToolCallFunction(
                    name="add_or_update_note",
                    arguments=json.dumps({  # Arguments must be JSON string
                        "title": test_note_title,
                        "content": TEST_NOTE_CONTENT,
                    }),
                ),
            )
        ],
    )
    add_note_rule: Rule = (add_note_matcher, add_note_response)

    # Rule 2: Match Retrieve Note Request and look the note up with get_note
    retrieve_tool_call_id = f"call_{uuid.uuid4()}"

    def retrieve_note_matcher(kwargs: MatcherArgs) -> bool:
        messages = kwargs.get("messages", [])

        last_text = get_last_message_text(messages).lower()
        return (
            "what do you know about" in last_text
            and f"note titled '{test_note_title}'".lower() in last_text
        )

    retrieve_note_response = MockLLMOutput(
        content=None,
        tool_calls=[
            ToolCallItem(
                id=retrieve_tool_call_id,
                type="function",
                function=ToolCallFunction(
                    name="get_note",
                    arguments=json.dumps({"title": test_note_title}),
                ),
            )
        ],
    )
    retrieve_note_rule: Rule = (retrieve_note_matcher, retrieve_note_response)

    # Rule 3: Answer from whatever get_note returned, so the final reply can
    # only contain the note's content if the tool read it back from the store.
    def note_result_matcher(kwargs: MatcherArgs) -> bool:
        last_message = last_real_message(kwargs.get("messages", []))
        return (
            isinstance(last_message, ToolMessage)
            and last_message.tool_call_id == retrieve_tool_call_id
        )

    def answer_from_note_result(kwargs: MatcherArgs) -> MockLLMOutput:
        tool_result_text = get_last_message_text(kwargs.get("messages", []))
        return MockLLMOutput(content=f"From your notes: {tool_result_text}")

    note_result_rule: Rule = (note_result_matcher, answer_from_note_result)

    # --- Instantiate Mock LLM ---
    llm_client: LLMInterface = RuleBasedMockLLMClient(
        rules=[add_note_rule, note_result_rule, retrieve_note_rule]
    )
    logger.info("Using RuleBasedMockLLMClient for testing.")

    # --- Instantiate other dependencies (Tool Providers remain the same) ---
    local_provider = LocalToolsProvider(
        definitions=local_tools_definition, implementations=local_tool_implementations
    )
    # Mock MCP provider as it's not needed for this test
    mcp_provider = MCPToolsProvider(mcp_server_configs={})  # Use correct argument name
    composite_provider = CompositeToolsProvider(
        providers=[local_provider, mcp_provider]
    )
    # Eagerly fetch definitions (optional in test, but good practice)
    await composite_provider.get_tool_definitions()

    # Processing Service - Add dummy config values needed by the new __init__
    dummy_prompts = {"system_prompt": "Test system prompt."}
    dummy_timezone_str = "UTC"
    dummy_history_age = 24
    dummy_app_config = AppConfig()  # Typed app_config

    # --- Instantiate Context Providers ---
    # Function to get DB context for the specific test engine.
    # This function will be called by NotesContextProvider.
    # It returns the Database async manager for the Notes provider to use.
    def get_test_db_context_func() -> Database:
        return Database(engine=db_engine)

    notes_provider = NotesContextProvider(
        get_db_context_func=get_test_db_context_func,
        prompts=dummy_prompts,
        read_policy=NoteReadPolicy.UNRESTRICTED,
    )

    # --- Create ServiceConfig ---
    test_service_config_obj_notes = ProcessingServiceConfig(
        prompts=dummy_prompts,
        timezone=ZoneInfo(dummy_timezone_str),
        history_compact_at_tokens=100_000,
        history_max_age_hours=dummy_history_age,
        tools_config=ToolsConfig(),
        delegation_security_level=DelegationSecurityLevel.CONFIRM,  # Added
        id="test_smoke_notes_profile",  # Added
    )

    processing_service = ProcessingService(
        llm_client=llm_client,
        tools_provider=composite_provider,
        context_providers=[notes_provider],  # Pass the notes provider
        service_config=test_service_config_obj_notes,  # Use renamed variable
        server_url=None,  # Added server_url
        app_config=dummy_app_config,  # Added app_config
    )
    logger.info(
        f"Instantiated ProcessingService with {type(llm_client).__name__}, {type(composite_provider).__name__}, service_config, server_url, and app_config"
    )

    # mock_application is no longer needed for ToolExecutionContext

    # --- Part 1: Add the note ---
    add_note_text = f"Please remember this note. Title: {test_note_title}. Content: {TEST_NOTE_CONTENT}"
    add_note_trigger: list[ContentPartDict] = [text_content(add_note_text)]

    # Create a Database using the test engine provided by the fixture
    # Note: db_engine fixture comes from the root conftest.py
    db_context = Database(engine=db_engine)
    # Call the method on the ProcessingService instance
    result = await processing_service.handle_chat_interaction(
        db_context=db_context,
        chat_interface=RecordingChatInterface(),
        interface_type="test",  # Added interface type
        conversation_id=str(TEST_CHAT_ID),  # Added conversation ID as string
        # turn_id is generated by handle_chat_interaction
        trigger_content_parts=add_note_trigger,
        trigger_interface_message_id=str(user_message_id_add),  # Added missing argument
        user_name=TEST_USER_NAME,
    )

    add_final_text_reply = result.text_reply
    _add_final_assistant_msg_id = result.assistant_message_internal_id  # Not used here
    _add_reasoning_info = result.reasoning_info  # Not used here
    add_error = result.error_traceback
    _response_attachment_ids = result.attachment_ids  # Not used in test
    # Assertions remain outside the context manager
    assert add_error is None, f"Error during add note: {add_error}"
    assert add_final_text_reply is not None, (
        "No final text reply generated during add note turn"
    )

    # Assertion 1: Check the database directly to confirm the note was added
    # The tool call itself is now an internal detail of handle_chat_interaction,
    # but we still expect the note to be in the DB if the LLM rule for tool call was matched.
    # We can't directly inspect `add_turn_messages` for the tool call as it's not returned.
    # We rely on the LLM mock rule being correct and the tool execution succeeding.

    note_in_db = None

    logger.info("Checking database for the new note...")
    async with db_engine.connect() as connection:  # Correct indentation
        result = await connection.execute(
            text("SELECT title, content FROM notes WHERE title = :title"),
            {"title": test_note_title},
        )
        note_in_db = result.fetchone()

    assert note_in_db is not None, (
        f"Note '{test_note_title}' not found in the database after rule-based mock add attempt."
    )
    assert note_in_db.content == TEST_NOTE_CONTENT, "Note content in DB does not match."
    logger.info("Tool info check passed.")

    logger.info("\n--- Running Rule-Based Mock Test: Retrieve Note ---")
    # --- Part 2: Retrieve the note ---
    retrieve_note_text = f"What do you know about the note titled '{test_note_title}'?"
    retrieve_note_trigger: list[ContentPartDict] = [text_content(retrieve_note_text)]

    # Create a new context for the retrieval part (or reuse if appropriate, but new is safer for isolation)
    db_context = Database(engine=db_engine)
    # Call the method on the ProcessingService instance again
    result = await processing_service.handle_chat_interaction(
        db_context=db_context,
        chat_interface=RecordingChatInterface(),
        interface_type="test",  # Added missing interface type
        conversation_id=str(TEST_CHAT_ID),  # Added missing conversation ID
        # turn_id is generated by handle_chat_interaction
        trigger_content_parts=retrieve_note_trigger,
        trigger_interface_message_id=str(
            user_message_id_retrieve
        ),  # Added missing argument
        user_name=TEST_USER_NAME,
    )

    retrieve_final_text_reply = result.text_reply
    _retrieve_final_assistant_msg_id = result.assistant_message_internal_id  # Not used
    _retrieve_final_reasoning_info = result.reasoning_info  # Not used
    retrieve_error = result.error_traceback
    _response_attachment_ids = result.attachment_ids  # Not used in test

    # model_name argument removed
    assert retrieve_error is None, (
        f"Error during retrieve note: {retrieve_error}"
    )  # Check retrieve_error
    assert retrieve_final_text_reply is not None, (
        "No final text reply generated during retrieve note turn"
    )

    assert retrieve_final_text_reply.startswith("From your notes:"), (
        f"The get_note result never reached the model. Response: {retrieve_final_text_reply}"
    )
    assert TEST_NOTE_CONTENT in retrieve_final_text_reply, (
        f"get_note did not return the stored note content ('{TEST_NOTE_CONTENT}'). Response: {retrieve_final_text_reply}"
    )
    assert test_note_title in retrieve_final_text_reply, (
        f"get_note did not return the stored note title ('{test_note_title}'). Response: {retrieve_final_text_reply}"
    )

    logger.info("Verified get_note returned the stored note to the model.")
    logger.info("--- Rule-Based Mock Test Passed ---")
