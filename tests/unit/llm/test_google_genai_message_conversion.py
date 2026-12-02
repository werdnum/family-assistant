"""Unit tests for Google GenAI message format conversion.

Tests the internal message conversion logic, particularly for thought signatures
and their association with function calls.
"""

import json
from typing import TYPE_CHECKING, cast

import pytest
from google.genai import types
from google.genai import types as genai_types

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

from family_assistant.llm import ToolCallFunction, ToolCallItem
from family_assistant.llm.messages import (
    AssistantMessage,
    LLMMessage,
    SystemMessage,
    ToolMessage,
    UserMessage,
)
from family_assistant.llm.providers.google_genai_client import (
    GeminiProviderMetadata,
    GeminiThoughtSignature,
    GoogleGenAIClient,
)
from family_assistant.tools.types import ToolAttachment


class TestThoughtSignatureConversion:
    """Tests for thought signature handling in message conversion."""

    @pytest.fixture
    def google_client(self) -> GoogleGenAIClient:
        """Create a GoogleGenAIClient instance for testing."""
        return GoogleGenAIClient(
            api_key="test_key_for_unit_tests",
            model="gemini-3.1-pro-preview",
            use_interactions_api=False,
        )

    def test_system_message_with_existing_prefix_is_not_double_prefixed(
        self, google_client: GoogleGenAIClient
    ) -> None:
        """Delegation wake system messages already include their user-facing marker."""
        messages: list[LLMMessage] = [
            SystemMessage(content="System: Delegated profile task completed."),
        ]

        contents = google_client._convert_messages_to_genai_format(messages)

        content = cast("types.Content", contents[0])
        assert content.parts is not None
        part = cast("types.Part", content.parts[0])
        assert part.text == "System: Delegated profile task completed."

    def test_thought_signature_attached_to_function_call_part(
        self, google_client: GoogleGenAIClient
    ) -> None:
        """Test that thought signatures are correctly attached to function call parts.

        This is a regression test for the bug where thought signatures were tracked
        globally with part indices, causing them to be lost or applied to wrong parts
        when reconstructing messages for the API.
        """
        # Create an assistant message with a tool call that has a thought signature
        thought_sig = GeminiThoughtSignature(b"test_signature_bytes")
        provider_metadata = GeminiProviderMetadata(thought_signature=thought_sig)

        messages: list[LLMMessage] = [
            AssistantMessage(
                role="assistant",
                content="",  # Empty content when only tool calls present
                tool_calls=[
                    ToolCallItem(
                        id="call_abc123",
                        type="function",
                        function=ToolCallFunction(
                            name="search_calendar_events",
                            arguments='{"query": "meetings today"}',
                        ),
                        provider_metadata=provider_metadata,
                    )
                ],
            )
        ]

        # Convert to GenAI format
        contents = google_client._convert_messages_to_genai_format(messages)

        # Should have exactly one content with role="model"
        assert len(contents) == 1
        content = cast("types.Content", contents[0])
        assert content.role == "model"

        # Should have exactly one part (the function call)
        assert content.parts is not None, "Content must have parts"
        assert len(content.parts) == 1
        part = cast("types.Part", content.parts[0])

        # CRITICAL: The part must have BOTH function_call AND thought_signature
        assert hasattr(part, "function_call"), "Part must have function_call attribute"
        assert part.function_call is not None, "Part.function_call must not be None"
        assert part.function_call.name == "search_calendar_events", (
            "Function call name must match"
        )

        assert hasattr(part, "thought_signature"), (
            "Part must have thought_signature attribute"
        )
        assert part.thought_signature is not None, (
            "Part.thought_signature must not be None"
        )
        assert isinstance(part.thought_signature, bytes), (
            "Thought signature must be bytes"
        )
        assert part.thought_signature == b"test_signature_bytes", (
            "Thought signature must be reconstituted as bytes"
        )

    def test_multiple_function_calls_preserve_individual_signatures(
        self, google_client: GoogleGenAIClient
    ) -> None:
        """Test that multiple function calls each preserve their own thought signatures.

        This catches the bug where all thought signatures were globally shared,
        causing all tool calls to get the same metadata.
        """
        # Create signatures for two different function calls
        sig1 = GeminiThoughtSignature(b"signature_for_call_1")
        sig2 = GeminiThoughtSignature(b"signature_for_call_2")

        messages: list[LLMMessage] = [
            AssistantMessage(
                role="assistant",
                content="I'll search the calendar and check the weather.",
                tool_calls=[
                    ToolCallItem(
                        id="call_1",
                        type="function",
                        function=ToolCallFunction(
                            name="search_calendar",
                            arguments='{"query": "meetings"}',
                        ),
                        provider_metadata=GeminiProviderMetadata(
                            thought_signature=sig1
                        ),
                    ),
                    ToolCallItem(
                        id="call_2",
                        type="function",
                        function=ToolCallFunction(
                            name="get_weather",
                            arguments='{"location": "Paris"}',
                        ),
                        provider_metadata=GeminiProviderMetadata(
                            thought_signature=sig2
                        ),
                    ),
                ],
            )
        ]

        # Convert to GenAI format
        contents = google_client._convert_messages_to_genai_format(messages)

        assert len(contents) == 1
        content = cast("types.Content", contents[0])
        assert content.role == "model"

        # Should have 3 parts: text + 2 function calls
        assert content.parts is not None, "Content must have parts"
        parts = content.parts
        assert len(parts) == 3, f"Expected 3 parts, got {len(parts)}"

        # Part 0: text (no signature)
        part0 = cast("types.Part", parts[0])
        assert hasattr(part0, "text")
        assert part0.text == "I'll search the calendar and check the weather."
        # May or may not have thought_signature attribute, but if present should be None
        if hasattr(part0, "thought_signature"):
            assert part0.thought_signature is None

        # Part 1: first function call with sig1
        part1 = cast("types.Part", parts[1])
        assert hasattr(part1, "function_call")
        assert part1.function_call is not None
        assert part1.function_call.name == "search_calendar"
        assert hasattr(part1, "thought_signature")
        assert part1.thought_signature == b"signature_for_call_1", (
            "First call should have sig1"
        )

        # Part 2: second function call with sig2
        part2 = cast("types.Part", parts[2])
        assert hasattr(part2, "function_call")
        assert part2.function_call is not None
        assert part2.function_call.name == "get_weather"
        assert hasattr(part2, "thought_signature")
        assert part2.thought_signature == b"signature_for_call_2", (
            "Second call should have sig2"
        )

    def test_function_call_without_signature_still_works(
        self, google_client: GoogleGenAIClient
    ) -> None:
        """Test that function calls without thought signatures work correctly.

        This ensures backward compatibility with models/scenarios that don't
        use thought signatures.
        """
        messages: list[LLMMessage] = [
            AssistantMessage(
                role="assistant",
                content="",
                tool_calls=[
                    ToolCallItem(
                        id="call_xyz",
                        type="function",
                        function=ToolCallFunction(
                            name="get_weather",
                            arguments='{"location": "Tokyo"}',
                        ),
                        provider_metadata=None,
                    )
                ],
            )
        ]

        # Should not raise an exception
        contents = google_client._convert_messages_to_genai_format(messages)

        assert len(contents) == 1
        content = cast("types.Content", contents[0])
        assert content.parts is not None
        assert len(content.parts) == 1

        part = cast("types.Part", content.parts[0])
        assert hasattr(part, "function_call")
        assert part.function_call is not None
        assert part.function_call.name == "get_weather"

        # Should have the dummy thought signature as a workaround
        assert hasattr(part, "thought_signature")
        assert part.thought_signature == b"skip_thought_signature_validator", (
            "Should have dummy thought signature when none provided"
        )

    def test_empty_provider_metadata_handled_gracefully(
        self, google_client: GoogleGenAIClient
    ) -> None:
        """Assistant text is preserved when provider metadata is absent."""
        messages: list[LLMMessage] = [
            AssistantMessage(
                role="assistant",
                content="Hello",
            ),
            AssistantMessage(
                role="assistant",
                content="World",
            ),
            AssistantMessage(
                role="assistant",
                content="Test",
            ),
        ]

        contents = google_client._convert_messages_to_genai_format(messages)

        assert len(contents) == 3
        assert [cast("types.Content", content).role for content in contents] == [
            "model",
            "model",
            "model",
        ]
        converted_texts: list[str | None] = []
        for content_union in contents:
            content = cast("types.Content", content_union)
            assert content.parts is not None
            assert len(content.parts) == 1
            part = cast("types.Part", content.parts[0])
            converted_texts.append(part.text)
        assert converted_texts == ["Hello", "World", "Test"]

    async def test_end_to_end_thought_signature_workflow(
        self, google_client: GoogleGenAIClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """End-to-end test: streaming response → tool call → reconstruction.

        This test simulates the actual workflow:
        1. Model returns response with thought_signature and function_call
        2. We process it through generate_response_stream()
        3. We build a conversation with the tool call and response
        4. We convert it back for the next API call
        5. We verify thought_signature is correctly attached to function_call

        This catches the bug where thought_signatures are collected globally
        and attached to all tool calls with wrong part indices.

        Response structure that causes the bug:
        - Part 0: thought (reasoning, has signature but not a function call)
        - Part 1: text "I'll check the weather"
        - Part 2: function_call with signature

        When we emit this, ALL thought signatures (0 and 2) get attached to the tool call.
        When we reconstruct, we try to apply signatures at indices 0 and 2 to a
        2-part structure [text, function_call], causing index mismatch.
        """

        test_reasoning_sig = b"signature_for_reasoning"
        test_function_sig = b"signature_for_weather_call"

        # One chunk carrying all three parts: its ``text`` is truthy, so a
        # client that reads ``chunk.text`` instead of the parts drops the call.
        chunk = genai_types.GenerateContentResponse(
            candidates=[
                genai_types.Candidate(
                    content=genai_types.Content(
                        role="model",
                        parts=[
                            genai_types.Part(
                                text="Let me think about this...",
                                thought=True,
                                thought_signature=test_reasoning_sig,
                            ),
                            genai_types.Part(text="I'll check the weather for you."),
                            genai_types.Part(
                                function_call=genai_types.FunctionCall(
                                    name="get_weather", args={"location": "Paris"}
                                ),
                                thought_signature=test_function_sig,
                            ),
                        ],
                    )
                )
            ]
        )

        async def stream() -> "AsyncIterator[genai_types.GenerateContentResponse]":
            yield chunk

        async def generate_content_stream(
            *,
            model: str,
            contents: object,
            config: object = None,
        ) -> "AsyncIterator[genai_types.GenerateContentResponse]":
            return stream()

        monkeypatch.setattr(
            google_client.client.aio.models,
            "generate_content_stream",
            generate_content_stream,
        )

        # Step 1: Process streaming response
        events = []
        async for event in google_client.generate_response_stream(
            messages=[UserMessage(role="user", content="What's the weather in Paris?")],
            tools=[
                {
                    "type": "function",
                    "function": {
                        "name": "get_weather",
                        "description": "Get weather",
                        "parameters": {
                            "type": "object",
                            "properties": {"location": {"type": "string"}},
                        },
                    },
                }
            ],
        ):
            events.append(event)

        # Extract the tool call event
        tool_call_events = [e for e in events if e.type == "tool_call"]
        assert len(tool_call_events) == 1, "Should have exactly one tool call event"

        tool_call = tool_call_events[0].tool_call
        assert tool_call is not None

        # Verify provider_metadata was created
        assert tool_call.provider_metadata is not None, (
            "Tool call must have provider_metadata"
        )

        # Step 2: Build conversation history like the real application does
        messages = [
            UserMessage(
                role="user",
                content="What's the weather in Paris?",
            ),
            AssistantMessage(
                role="assistant",
                content="I'll check the weather for you.",
                tool_calls=[
                    ToolCallItem(
                        id=tool_call.id,
                        type="function",
                        function=ToolCallFunction(
                            name="get_weather",
                            arguments='{"location": "Paris"}',
                        ),
                        provider_metadata=tool_call.provider_metadata,
                    )
                ],
            ),
            ToolMessage(
                role="tool",
                tool_call_id=tool_call.id,
                name="get_weather",
                content='{"temperature": 72, "condition": "sunny"}',
            ),
        ]

        # Step 3: Convert back for next API call (this is where the bug manifests)
        contents = google_client._convert_messages_to_genai_format(messages)

        # Step 4: Verify the assistant message has thought_signature on function_call
        # Find the assistant (model) content
        assistant_contents = [
            c for c in contents if cast("genai_types.Content", c).role == "model"
        ]
        assert len(assistant_contents) > 0, "Should have assistant content"

        assistant_content = cast("genai_types.Content", assistant_contents[0])
        assert assistant_content.parts is not None, "Assistant content must have parts"

        # Find the function_call part
        function_call_parts = [
            p
            for p in assistant_content.parts
            if hasattr(cast("genai_types.Part", p), "function_call")
            and cast("genai_types.Part", p).function_call is not None
        ]
        assert len(function_call_parts) == 1, (
            "Should have exactly one function_call part"
        )

        fc_part = cast("genai_types.Part", function_call_parts[0])

        # CRITICAL ASSERTION: The function_call part MUST have thought_signature
        assert hasattr(fc_part, "thought_signature"), (
            "Function call part must have thought_signature attribute"
        )
        assert fc_part.thought_signature is not None, (
            "Function call part must have non-None thought_signature"
        )
        assert fc_part.thought_signature == test_function_sig, (
            f"Thought signature mismatch: expected {test_function_sig}, "
            f"got {fc_part.thought_signature}"
        )

    async def test_stream_reads_only_the_first_candidate(
        self, google_client: GoogleGenAIClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Alternative candidates are not merged into the answer or run as calls."""

        def candidate(text: str, tool: str) -> genai_types.Candidate:
            return genai_types.Candidate(
                content=genai_types.Content(
                    role="model",
                    parts=[
                        genai_types.Part(text=text),
                        genai_types.Part(
                            function_call=genai_types.FunctionCall(name=tool, args={})
                        ),
                    ],
                )
            )

        chunk = genai_types.GenerateContentResponse(
            candidates=[candidate("First.", "first_tool"), candidate("Second.", "x")]
        )

        async def stream() -> "AsyncIterator[genai_types.GenerateContentResponse]":
            yield chunk

        async def generate_content_stream(
            *,
            model: str,
            contents: object,
            config: object = None,
        ) -> "AsyncIterator[genai_types.GenerateContentResponse]":
            return stream()

        monkeypatch.setattr(
            google_client.client.aio.models,
            "generate_content_stream",
            generate_content_stream,
        )

        events = [
            event
            async for event in google_client.generate_response_stream(
                messages=[UserMessage(role="user", content="Go.")]
            )
        ]

        assert [e.content for e in events if e.type == "content"] == ["First."]
        assert [
            e.tool_call.function.name
            for e in events
            if e.type == "tool_call" and e.tool_call is not None
        ] == ["first_tool"]


class TestToolAttachmentConversion:
    """Tool attachments reach Gemini as media blobs only when they are media."""

    @pytest.fixture
    def google_client(self) -> GoogleGenAIClient:
        return GoogleGenAIClient(
            api_key="test_key_for_unit_tests",
            model="gemini-3.1-pro-preview",
            use_interactions_api=False,
        )

    @staticmethod
    def _function_response(
        client: GoogleGenAIClient, attachment: ToolAttachment
    ) -> genai_types.FunctionResponse:
        messages: list[LLMMessage] = [
            AssistantMessage(
                content=None,
                tool_calls=[
                    ToolCallItem(
                        id="call_1",
                        type="function",
                        function=ToolCallFunction(name="fetch", arguments="{}"),
                    )
                ],
            ),
            ToolMessage(
                tool_call_id="call_1",
                name="fetch",
                content="Fetched",
                _attachments=[attachment],
            ),
        ]
        contents = client._convert_messages_to_genai_format(messages)
        parts = cast("genai_types.Content", contents[-1]).parts
        assert parts is not None
        function_response = parts[0].function_response
        assert function_response is not None
        return function_response

    def test_large_json_attachment_is_summarised_not_inlined(
        self, google_client: GoogleGenAIClient
    ) -> None:
        records = [
            {"entity_id": "sensor.temp", "state": str(i), "last_changed": "x" * 40}
            for i in range(20_000)
        ]
        attachment = ToolAttachment(
            mime_type="application/json",
            content=json.dumps(records).encode(),
            attachment_id="att-history",
            description="State history",
        )

        function_response = self._function_response(google_client, attachment)

        assert not function_response.parts
        rendered = json.dumps(function_response.response)
        assert len(rendered) < 10_000
        assert "att-history" in rendered
        assert "JSON Schema" in rendered

    def test_small_json_attachment_is_inlined_as_text(
        self, google_client: GoogleGenAIClient
    ) -> None:
        attachment = ToolAttachment(
            mime_type="application/json",
            content=b'{"state": "on"}',
            attachment_id="att-small",
        )

        function_response = self._function_response(google_client, attachment)

        assert not function_response.parts
        assert function_response.response is not None
        assert '{"state": "on"}' in function_response.response["attachments"][0]

    def test_image_attachment_stays_an_inline_blob(
        self, google_client: GoogleGenAIClient
    ) -> None:
        attachment = ToolAttachment(mime_type="image/png", content=b"png bytes")

        function_response = self._function_response(google_client, attachment)

        assert function_response.parts is not None
        blob = function_response.parts[0].inline_data
        assert blob is not None
        assert blob.data == b"png bytes"
        assert function_response.response == {"result": "Fetched"}
