"""Unit tests for the Anthropic provider client."""

import base64
import os
import tempfile
from typing import TYPE_CHECKING, Self, cast
from unittest.mock import patch

import pytest
from anthropic.types import (
    CacheCreation,
    Message,
    RawContentBlockDeltaEvent,
    RawMessageStartEvent,
    TextBlockParam,
    TextDelta,
    Usage,
)
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from family_assistant.llm.messages import (
    AssistantMessage,
    LLMMessage,
    SystemMessage,
    ToolMessage,
    UserMessage,
)
from family_assistant.llm.providers import anthropic_client as anthropic_client_module
from family_assistant.llm.providers.anthropic_client import AnthropicClient
from family_assistant.llm.tool_call import ToolCallFunction, ToolCallItem
from family_assistant.tools.types import ToolDefinition

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from family_assistant.llm import LLMStreamEvent


@pytest.mark.no_db
async def test_closing_stream_immediately_exits_provider_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class TrackingStream:
        def __init__(self) -> None:
            self.closed = False
            self._yielded = False

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(
            self,
            exc_type: object,
            exc: object,
            traceback: object,
        ) -> None:
            self.closed = True

        def __aiter__(self) -> Self:
            return self

        async def __anext__(self) -> RawContentBlockDeltaEvent:
            if self._yielded:
                raise StopAsyncIteration
            self._yielded = True
            return RawContentBlockDeltaEvent(
                type="content_block_delta",
                index=0,
                delta=TextDelta(type="text_delta", text="partial"),
            )

    async def no_vcr_replay(_params: dict[str, object]) -> None:
        return None

    provider_stream = TrackingStream()
    client = AnthropicClient(api_key="test", model="claude-sonnet-4-6")
    monkeypatch.setattr(
        client.client.messages, "stream", lambda **_kwargs: provider_stream
    )

    with patch.object(client, "_maybe_parse_vcr_stream", new=no_vcr_replay):
        stream = cast(
            "AsyncGenerator[LLMStreamEvent]",
            client.generate_response_stream([UserMessage(content="hello")]),
        )
        event = await anext(stream)
        assert event.content == "partial"
        await stream.aclose()

    assert provider_stream.closed


@pytest.mark.no_db
class TestAnthropicFormatUserMessageWithFile:
    """Test format_user_message_with_file for various file types."""

    async def test_no_file_returns_text_only(self) -> None:
        """Test message with no file returns plain text."""
        client = AnthropicClient(api_key="test", model="claude-3-sonnet")
        result = await client.format_user_message_with_file(
            prompt_text="Hello", file_path=None, mime_type=None, max_text_length=None
        )
        assert result == {"role": "user", "content": "Hello"}

    async def test_image_file_returns_base64_content(self) -> None:
        """Test image file is encoded as base64 in image block."""
        client = AnthropicClient(api_key="test", model="claude-3-sonnet")

        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            f.write(b"fake png data")
            tmp_path = f.name

        try:
            result = await client.format_user_message_with_file(
                prompt_text="Describe this",
                file_path=tmp_path,
                mime_type="image/png",
                max_text_length=None,
            )
            assert result["role"] == "user"
            content = result["content"]
            assert isinstance(content, list)
            assert content[0] == {"type": "text", "text": "Describe this"}
            assert content[1]["type"] == "image"
            assert content[1]["source"]["type"] == "base64"
            assert content[1]["source"]["media_type"] == "image/png"
            decoded = base64.b64decode(content[1]["source"]["data"])
            assert decoded == b"fake png data"
        finally:
            os.unlink(tmp_path)

    async def test_pdf_file_returns_document_block(self) -> None:
        """Test PDF file uses native document block instead of crashing."""
        client = AnthropicClient(api_key="test", model="claude-3-sonnet")

        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
            f.write(b"%PDF-1.4 fake pdf content")
            tmp_path = f.name

        try:
            result = await client.format_user_message_with_file(
                prompt_text="Analyze this",
                file_path=tmp_path,
                mime_type="application/pdf",
                max_text_length=None,
            )
            assert result["role"] == "user"
            content = result["content"]
            assert isinstance(content, list)
            assert content[0] == {"type": "text", "text": "Analyze this"}
            assert content[1]["type"] == "document"
            assert content[1]["source"]["type"] == "base64"
            assert content[1]["source"]["media_type"] == "application/pdf"
            decoded = base64.b64decode(content[1]["source"]["data"])
            assert decoded == b"%PDF-1.4 fake pdf content"
        finally:
            os.unlink(tmp_path)

    async def test_text_file_returns_inline_content(self) -> None:
        """Test text file is read and inlined."""
        client = AnthropicClient(api_key="test", model="claude-3-sonnet")

        with tempfile.NamedTemporaryFile(
            suffix=".txt", mode="w", delete=False, encoding="utf-8"
        ) as f:
            f.write("Hello world")
            tmp_path = f.name

        try:
            result = await client.format_user_message_with_file(
                prompt_text="Read this",
                file_path=tmp_path,
                mime_type="text/plain",
                max_text_length=None,
            )
            assert result["role"] == "user"
            content_str = str(result["content"])
            assert "Hello world" in content_str
            assert "Read this" in content_str
        finally:
            os.unlink(tmp_path)

    async def test_binary_file_does_not_crash(self) -> None:
        """Test binary file with non-UTF8 content doesn't crash."""
        client = AnthropicClient(api_key="test", model="claude-3-sonnet")

        with tempfile.NamedTemporaryFile(suffix=".bin", delete=False) as f:
            f.write(b"\x00\x01\x02\xff\xfe\xfd")
            tmp_path = f.name

        try:
            result = await client.format_user_message_with_file(
                prompt_text="What is this?",
                file_path=tmp_path,
                mime_type="application/octet-stream",
                max_text_length=None,
            )
            assert result["role"] == "user"
            content = result["content"]
            assert isinstance(content, str)
            assert "Binary file" in content
            assert "What is this?" in content
        finally:
            os.unlink(tmp_path)

    async def test_text_file_truncation(self) -> None:
        """Test text file content is truncated when max_text_length is set."""
        client = AnthropicClient(api_key="test", model="claude-3-sonnet")

        with tempfile.NamedTemporaryFile(
            suffix=".txt", mode="w", delete=False, encoding="utf-8"
        ) as f:
            f.write("A" * 1000)
            tmp_path = f.name

        try:
            result = await client.format_user_message_with_file(
                prompt_text=None,
                file_path=tmp_path,
                mime_type="text/plain",
                max_text_length=100,
            )
            assert result["role"] == "user"
            content_str = str(result["content"])
            assert len(content_str) == 100
        finally:
            os.unlink(tmp_path)


@pytest.mark.no_db
class TestAnthropicPromptCacheBreakpoint:
    """Placement of the prompt-cache breakpoint in the top-level system value."""

    @staticmethod
    def _convert(
        messages: list[LLMMessage],
    ) -> str | list[TextBlockParam] | None:
        client = AnthropicClient(api_key="test", model="claude-sonnet-4-6")
        system_value, _ = client._convert_messages_to_anthropic_format(
            messages, cache_conversation=True
        )
        return system_value

    def test_splits_at_stable_prefix_and_marks_only_the_prefix_cacheable(self) -> None:
        stable = "You are a helpful assistant."
        volatile = "\n\nCurrent time: 2026-07-25 10:00:00 UTC"
        system_value = self._convert([
            SystemMessage(content=stable + volatile, stable_prefix_len=len(stable)),
            UserMessage(content="hi"),
        ])

        assert system_value == [
            {
                "type": "text",
                "text": stable,
                "cache_control": {"type": "ephemeral", "ttl": "1h"},
            },
            {"type": "text", "text": volatile},
        ]

    def test_split_preserves_the_exact_prompt_text(self) -> None:
        """The model must see identical bytes whether or not we split."""
        content = "stable part\n\nCurrent time: 2026-07-25"
        system_value = self._convert([
            SystemMessage(content=content, stable_prefix_len=len("stable part")),
            UserMessage(content="hi"),
        ])

        assert isinstance(system_value, list)
        assert "".join(block["text"] for block in system_value) == content

    def test_falls_back_to_plain_string_without_a_boundary(self) -> None:
        """No boundary means nothing cacheable, so keep the pre-existing shape."""
        system_value = self._convert([
            SystemMessage(content="You are a helpful assistant."),
            UserMessage(content="hi"),
        ])

        assert system_value == "You are a helpful assistant."

    def test_zero_offset_does_not_split(self) -> None:
        """Nothing stable to cache, so keep the pre-existing shape."""
        content = "You are a helpful assistant."
        system_value = self._convert([
            SystemMessage(content=content, stable_prefix_len=0),
            UserMessage(content="hi"),
        ])

        assert system_value == content

    @pytest.mark.parametrize("offset", [28, 99])
    def test_fully_stable_prompt_is_cached_as_one_block(self, offset: int) -> None:
        """A prompt stable to the end is the ideal case and must still cache.

        `offset == len(content)` is what a template with no volatile
        placeholders produces; a larger offset can only mean the content was
        trimmed after the boundary was computed. Neither is a reason to skip
        caching the whole thing.
        """
        content = "You are a helpful assistant."
        assert offset >= len(content)

        system_value = self._convert([
            SystemMessage(content=content, stable_prefix_len=offset),
            UserMessage(content="hi"),
        ])

        assert system_value == [
            {
                "type": "text",
                "text": content,
                "cache_control": {"type": "ephemeral", "ttl": "1h"},
            }
        ]

    def test_a_later_system_message_leaves_the_system_value_untouched(
        self,
    ) -> None:
        """The history's cache entry must survive a notice arriving or leaving.

        ``system`` precedes the history in the cache key, so a notice hoisted
        into it would rewrite the cache for every message before it.
        """
        stable = "You are a helpful assistant."
        before: list[LLMMessage] = [
            SystemMessage(content=stable, stable_prefix_len=len(stable)),
            UserMessage(content="hi"),
            AssistantMessage(content="hello"),
        ]

        with_notice = self._convert([
            *before,
            SystemMessage(content="Delegation finished."),
            UserMessage(content="and?"),
        ])

        assert with_notice == self._convert(before)

    def test_a_later_system_message_is_a_labelled_user_block_where_it_occurred(
        self,
    ) -> None:
        client = AnthropicClient(api_key="test", model="claude-sonnet-4-6")
        _, api_messages = client._convert_messages_to_anthropic_format(
            [
                SystemMessage(content="You are helpful."),
                UserMessage(content="hi"),
                AssistantMessage(content="hello"),
                SystemMessage(content="Delegation finished."),
            ],
            cache_conversation=False,
        )

        assert api_messages[-1] == {
            "role": "user",
            "content": [
                {"type": "text", "text": "[System notice]\nDelegation finished."}
            ],
        }

    def test_no_system_messages_yields_none(self) -> None:
        assert self._convert([UserMessage(content="hi")]) is None


@pytest.mark.no_db
class TestAnthropicCacheUsageReporting:
    """Anthropic reports cache tokens as buckets disjoint from input_tokens."""

    @staticmethod
    def _usage(**kwargs: int | None) -> Usage:
        return Usage(
            input_tokens=kwargs.get("input_tokens") or 0,
            output_tokens=kwargs.get("output_tokens") or 0,
            cache_read_input_tokens=kwargs.get("cache_read_input_tokens"),
            cache_creation_input_tokens=kwargs.get("cache_creation_input_tokens"),
        )

    def test_cache_read_is_reported_and_added_to_the_total(self) -> None:
        info = AnthropicClient._reasoning_info_from_usage(
            self._usage(
                input_tokens=100, output_tokens=20, cache_read_input_tokens=4000
            )
        )

        assert info.get("cached_prompt_tokens") == 4000
        assert info.get("prompt_tokens") == 100
        # Without adding the cache bucket back, a cached turn would report a
        # prompt ~40x smaller than the one actually sent.
        assert info.get("total_tokens") == 4120

    def test_cache_write_is_reported_and_added_to_the_total(self) -> None:
        info = AnthropicClient._reasoning_info_from_usage(
            self._usage(
                input_tokens=100, output_tokens=20, cache_creation_input_tokens=4000
            )
        )

        assert info.get("cache_write_tokens") == 4000
        assert info.get("total_tokens") == 4120

    def test_absent_cache_fields_are_omitted_not_zeroed(self) -> None:
        """Absent must stay distinguishable from a genuine zero-hit turn."""
        info = AnthropicClient._reasoning_info_from_usage(
            self._usage(input_tokens=100, output_tokens=20)
        )

        assert "cached_prompt_tokens" not in info
        assert "cache_write_tokens" not in info
        assert info.get("total_tokens") == 120

    def test_one_hour_cache_writes_are_reported_apart(self) -> None:
        """Billed at 2x the input price, against 1.25x for five-minute writes."""
        usage = Usage(
            input_tokens=100,
            output_tokens=20,
            cache_creation_input_tokens=5000,
            cache_creation=CacheCreation(
                ephemeral_1h_input_tokens=4200, ephemeral_5m_input_tokens=800
            ),
        )

        info = AnthropicClient._reasoning_info_from_usage(usage)

        assert info.get("cache_write_tokens") == 5000
        assert info.get("cache_write_1h_tokens") == 4200

    def test_reported_zero_cache_tokens_are_preserved(self) -> None:
        """Anthropic always reports these fields, so 0 is a known miss."""
        info = AnthropicClient._reasoning_info_from_usage(
            self._usage(
                input_tokens=100,
                output_tokens=20,
                cache_read_input_tokens=0,
                cache_creation_input_tokens=0,
            )
        )

        assert info.get("cached_prompt_tokens") == 0
        assert info.get("cache_write_tokens") == 0
        assert info.get("total_tokens") == 120


def _without_markers(
    api_messages: list[dict[str, object]],
) -> list[dict[str, object]]:
    """The same messages with every cache_control directive removed."""
    stripped: list[dict[str, object]] = []
    for message in api_messages:
        content = message["content"]
        if isinstance(content, list):
            content = [
                {k: v for k, v in block.items() if k != "cache_control"}
                if isinstance(block, dict)
                else block
                for block in content
            ]
        stripped.append({**message, "content": content})
    return stripped


def _breakpoint_positions(
    api_messages: list[dict[str, object]],
) -> list[tuple[int, int]]:
    """(message index, block index) of every cache_control marker."""
    found: list[tuple[int, int]] = []
    for message_index, message in enumerate(api_messages):
        content = message["content"]
        if not isinstance(content, list):
            continue
        for block_index, block in enumerate(content):
            if isinstance(block, dict) and "cache_control" in block:
                found.append((message_index, block_index))
    return found


@pytest.mark.no_db
class TestConversationCacheBreakpoints:
    """Anthropic caches only to an explicit breakpoint.

    Every request is the previous one plus appended messages, so a breakpoint at
    the end of the conversation is what the next request reads back, and a
    second one where the previous request ended names the entry to read.
    """

    def _client(self) -> AnthropicClient:
        return AnthropicClient(api_key="test", model="claude-sonnet-5")

    def test_next_turn_extends_the_previous_request(self) -> None:
        """The property the append-only layout exists for, at the API boundary."""
        client = self._client()
        history: list[LLMMessage] = [
            SystemMessage(content="You are helpful.", stable_prefix_len=16),
            UserMessage(content="Earlier question"),
            AssistantMessage(content="Earlier answer"),
            UserMessage(content="What is on my calendar?"),
        ]

        _, turn_one = client._convert_messages_to_anthropic_format(
            history, cache_conversation=True
        )
        _, turn_two = client._convert_messages_to_anthropic_format(
            [
                *history,
                AssistantMessage(content="Nothing today."),
                UserMessage(content="Thanks"),
            ],
            cache_conversation=True,
        )

        assert _without_markers(turn_two[: len(turn_one)]) == _without_markers(turn_one)
        turn_one_tail = (len(turn_one) - 1, 0)
        assert _breakpoint_positions(turn_one)[-1] == turn_one_tail
        assert _breakpoint_positions(turn_two) == [
            turn_one_tail,
            (len(turn_two) - 1, 0),
        ]

    def test_only_the_streamed_agent_loop_marks_the_conversation(self) -> None:
        """A one-shot request's tail is unique, so a breakpoint there is a write
        that nothing ever reads."""
        client = self._client()
        messages: list[LLMMessage] = [
            SystemMessage(content="You are helpful.", stable_prefix_len=16),
            UserMessage(content="What is on my calendar?"),
        ]

        streamed = client._assemble_request(messages, None, None, streaming=True)
        one_shot = client._assemble_request(messages, None, None, streaming=False)

        assert _breakpoint_positions(streamed["messages"]) == [(0, 0)]
        assert _breakpoint_positions(one_shot["messages"]) == []
        assert one_shot["system"] == streamed["system"]

    def test_user_text_is_always_a_block_list(self) -> None:
        """A message keeps one wire shape whether or not it merges.

        A bare string that becomes a list when a tool result or a steering
        message merges into it would change bytes the cache and every later
        thinking block were computed against.
        """
        client = self._client()
        _, api_messages = client._convert_messages_to_anthropic_format(
            [
                UserMessage(content="Summarize this."),
            ],
            cache_conversation=True,
        )

        assert _without_markers(api_messages) == [
            {"role": "user", "content": [{"type": "text", "text": "Summarize this."}]}
        ]

    def test_trailing_breakpoint_follows_the_tool_loop(self) -> None:
        """Without it each iteration re-reads every result accumulated so far."""
        client = self._client()
        messages: list[LLMMessage] = [
            SystemMessage(content="You are helpful.", stable_prefix_len=16),
            UserMessage(content="Check the weather"),
            AssistantMessage(
                content=None,
                tool_calls=[
                    ToolCallItem(
                        id="call_1",
                        type="function",
                        function=ToolCallFunction(name="weather", arguments="{}"),
                    )
                ],
            ),
            ToolMessage(content="sunny", tool_call_id="call_1", name="weather"),
        ]

        _, api_messages = client._convert_messages_to_anthropic_format(
            messages, cache_conversation=True
        )

        assert _breakpoint_positions(api_messages) == [
            (len(api_messages) - 3, 0),
            (len(api_messages) - 1, 0),
        ]

    def test_previous_breakpoint_survives_a_step_wider_than_the_lookback(self) -> None:
        """The API looks only 20 blocks behind a breakpoint for an earlier entry.

        Activating a server's tools appends a block per tool, which alone
        outruns that, so the previous request's position is marked outright.
        """
        client = AnthropicClient(api_key="test", model="claude-opus-5-5")
        names = [f"tool_{index}" for index in range(24)]
        tools = [_tool(name, deferred=True) for name in names]
        first_request: list[LLMMessage] = [
            *_activation_turn()[:-1],
            ToolMessage(
                content="Activated.",
                tool_call_id="call_activate",
                name="activate_tools",
                activated_tools=names,
            ),
        ]
        second_request: list[LLMMessage] = [
            *first_request,
            AssistantMessage(
                content=None,
                tool_calls=[
                    ToolCallItem(
                        id="call_2",
                        type="function",
                        function=ToolCallFunction(name="tool_0", arguments="{}"),
                    )
                ],
            ),
            ToolMessage(content="done", tool_call_id="call_2", name="tool_0"),
        ]

        first = client._assemble_request(first_request, tools, "auto", streaming=True)
        second = client._assemble_request(second_request, tools, "auto", streaming=True)

        first_tail = _breakpoint_positions(first["messages"])[-1]
        second_marks = _breakpoint_positions(second["messages"])
        blocks_between = sum(
            len(message["content"])
            for message in second["messages"][first_tail[0] + 1 :]
        )
        assert blocks_between > 20
        assert first_tail in second_marks
        assert second_marks[-1] == (len(second["messages"]) - 1, 0)

    def test_thinking_blocks_are_never_annotated(self) -> None:
        """Their signatures are validated against exactly what came back."""
        client = self._client()
        messages: list[LLMMessage] = [
            SystemMessage(content="You are helpful."),
            UserMessage(content="Think about it"),
            AssistantMessage(
                content=None,
                provider_metadata={
                    "provider": "anthropic",
                    "thinking_blocks": [
                        {
                            "type": "thinking",
                            "thinking": "reasoning",
                            "signature": "sig",
                        },
                        {"type": "redacted_thinking", "data": "opaque"},
                    ],
                },
                tool_calls=[
                    ToolCallItem(
                        id="call_1",
                        type="function",
                        function=ToolCallFunction(name="noop", arguments="{}"),
                    )
                ],
            ),
        ]

        _, api_messages = client._convert_messages_to_anthropic_format(
            messages, cache_conversation=True
        )

        assert api_messages[-1]["content"][:2] == [
            {"type": "thinking", "thinking": "reasoning", "signature": "sig"},
            {"type": "redacted_thinking", "data": "opaque"},
        ]
        assert api_messages[-1]["content"][2] == {
            "type": "tool_use",
            "id": "call_1",
            "name": "noop",
            "input": {},
            "cache_control": {"type": "ephemeral"},
        }


@pytest.mark.no_db
async def test_stream_setup_failure_surfaces_original_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A request that fails to serialize raises its own error, not UnboundLocalError."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(anthropic_client_module, "tracer", provider.get_tracer("test"))
    client = AnthropicClient(api_key="test", model="claude-sonnet-4-6")
    malformed = cast("LLMMessage", object())

    stream = cast(
        "AsyncGenerator[LLMStreamEvent]",
        client.generate_response_stream([UserMessage(content="hello"), malformed]),
    )

    with pytest.raises(TypeError, match="Unsupported message type for serialization"):
        await anext(stream)

    assert [span.name for span in exporter.get_finished_spans()] == [
        "llm.provider.generate_stream"
    ]


def _tool(name: str, *, deferred: bool = False) -> ToolDefinition:
    definition: ToolDefinition = {
        "type": "function",
        "function": {
            "name": name,
            "description": f"The {name} tool",
            "parameters": {"type": "object", "properties": {}},
        },
    }
    if deferred:
        definition["defer_loading"] = True
    return definition


def _activation_turn() -> list[LLMMessage]:
    return [
        SystemMessage(content="You are helpful."),
        UserMessage(content="Turn on the lights"),
        AssistantMessage(
            content=None,
            tool_calls=[
                ToolCallItem(
                    id="call_activate",
                    type="function",
                    function=ToolCallFunction(
                        name="activate_tools",
                        arguments='{"tool_names": ["lights"]}',
                    ),
                )
            ],
        ),
        ToolMessage(
            content="Activated tools: lights.",
            tool_call_id="call_activate",
            name="activate_tools",
            activated_tools=["lights"],
        ),
    ]


@pytest.mark.no_db
class TestDeferredTools:
    """On-demand tools are declared once and surfaced by appended messages."""

    @pytest.mark.parametrize(
        "model",
        [
            "claude-opus-5-5",
            "claude-opus-5-6",
            "claude-sonnet-5-5",
            "claude-sonnet-5-6",
            "claude-haiku-5-5",
        ],
    )
    def test_deferred_tools_stay_declared_and_activation_is_appended(
        self, model: str
    ) -> None:
        client = AnthropicClient(api_key="test", model=model)
        tools = [_tool("weather"), _tool("lights", deferred=True)]

        params = client._assemble_request(
            _activation_turn(), tools, "auto", streaming=True
        )

        assert [
            (tool["name"], tool.get("defer_loading")) for tool in params["tools"]
        ] == [("weather", None), ("lights", True)]
        assert params["messages"][-1] == {
            "role": "system",
            "content": [
                {
                    "type": "tool_addition",
                    "tool": {"type": "tool_reference", "name": "lights"},
                }
            ],
        }
        assert (
            "mid-conversation-tool-changes-2026-07-01"
            in (params["extra_headers"]["anthropic-beta"])
        )

    def test_activation_does_not_change_the_earlier_request(self) -> None:
        """The request after an activation extends the one before it."""
        client = AnthropicClient(api_key="test", model="claude-opus-5-5")
        tools = [_tool("weather"), _tool("lights", deferred=True)]
        before = client._assemble_request(
            _activation_turn()[:3], tools, "auto", streaming=True
        )
        after = client._assemble_request(
            _activation_turn(), tools, "auto", streaming=True
        )

        assert after["tools"] == before["tools"]
        assert after["system"] == before["system"]
        assert _without_markers(after["messages"][: len(before["messages"])]) == (
            _without_markers(before["messages"])
        )

    def test_trailing_tool_addition_carries_no_breakpoint(self) -> None:
        client = AnthropicClient(api_key="test", model="claude-opus-5-5")
        tools = [_tool("lights", deferred=True)]

        params = client._assemble_request(
            _activation_turn(), tools, "auto", streaming=True
        )

        assert params["messages"][-1]["role"] == "system"
        assert _breakpoint_positions(params["messages"])[-1] == (
            len(params["messages"]) - 2,
            0,
        )

    def test_models_without_tool_changes_get_the_active_tools_only(self) -> None:
        client = AnthropicClient(api_key="test", model="claude-haiku-4-5")
        tools = [
            _tool("weather"),
            _tool("lights", deferred=True),
            _tool("dim", deferred=True),
        ]

        params = client._assemble_request(
            _activation_turn(), tools, "auto", streaming=True
        )

        assert [tool["name"] for tool in params["tools"]] == ["weather", "lights"]
        assert all("defer_loading" not in tool for tool in params["tools"])
        assert all(message["role"] != "system" for message in params["messages"])
        assert "extra_headers" not in params


@pytest.mark.no_db
class TestCacheDiagnostics:
    """Each agent-loop request asks the API where its prompt diverged."""

    def _client(self) -> AnthropicClient:
        return AnthropicClient(api_key="test", model="claude-opus-5-5")

    def _turn(self, response_id: str | None) -> AssistantMessage:
        metadata: dict[str, object] = {"provider": "anthropic", "thinking_blocks": []}
        if response_id is not None:
            metadata["response_id"] = response_id
        return AssistantMessage(content="Nothing today.", provider_metadata=metadata)

    def _previous_message_id(self, messages: list[LLMMessage]) -> object:
        params = self._client()._assemble_request(messages, None, None, streaming=True)
        return params["extra_body"]["diagnostics"]["previous_message_id"]

    def test_names_the_response_behind_the_newest_assistant_turn(self) -> None:
        assert (
            self._previous_message_id([
                UserMessage(content="What is on my calendar?"),
                self._turn("msg_old"),
                UserMessage(content="And tomorrow?"),
                self._turn("msg_new"),
                UserMessage(content="Thanks"),
            ])
            == "msg_new"
        )

    def test_opts_in_without_a_predecessor_at_the_start(self) -> None:
        """The fingerprint the next request compares against is stored only
        for a request that carried the object."""
        assert self._previous_message_id([UserMessage(content="Hello")]) is None

    def test_does_not_reach_past_a_turn_another_provider_served(self) -> None:
        """An older Anthropic turn is not the request this one extends."""
        assert (
            self._previous_message_id([
                UserMessage(content="Hello"),
                self._turn("msg_old"),
                UserMessage(content="Again"),
                AssistantMessage(content="Hi from Gemini"),
                UserMessage(content="Thanks"),
            ])
            is None
        )

    def test_one_shot_requests_do_not_ask(self) -> None:
        params = self._client()._assemble_request(
            [UserMessage(content="Summarize this.")], None, None, streaming=False
        )

        assert "extra_body" not in params

    @staticmethod
    def _message(diagnostics: object) -> Message:
        """A response as the SDK parses it, with the field it does not model."""
        return Message.model_validate({
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "claude-opus-5-5",
            "content": [],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 10, "output_tokens": 1},
            "diagnostics": diagnostics,
        })

    def test_records_where_the_prompt_diverged(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        info = AnthropicClient._reasoning_info_from_usage(
            Usage(input_tokens=10, output_tokens=1)
        )

        self._client()._record_cache_diagnosis(
            info,
            self._message({
                "cache_miss_reason": {
                    "type": "system_changed",
                    "cache_missed_input_tokens": 41850,
                }
            }),
        )

        assert info.get("cache_miss_reason") == "system_changed"
        assert info.get("cache_missed_input_tokens") == 41850
        assert "system_changed" in caplog.text

    def test_no_divergence_records_nothing(self) -> None:
        info = AnthropicClient._reasoning_info_from_usage(
            Usage(input_tokens=10, output_tokens=1)
        )

        self._client()._record_cache_diagnosis(info, self._message(None))

        assert "cache_miss_reason" not in info

    def test_a_comparison_still_running_is_recorded_as_pending(self) -> None:
        info = AnthropicClient._reasoning_info_from_usage(
            Usage(input_tokens=10, output_tokens=1)
        )

        self._client()._record_cache_diagnosis(
            info, self._message({"cache_miss_reason": None})
        )

        assert info.get("cache_miss_reason") == "pending"

    async def test_a_streamed_turn_carries_its_diagnosis_and_its_response_id(
        self,
    ) -> None:
        """The diagnosis arrives on message_start; the id is what the next
        request will name."""
        started = self._message({
            "cache_miss_reason": {
                "type": "messages_changed",
                "cache_missed_input_tokens": 900,
            }
        })

        class FakeStream:
            async def __aenter__(self) -> Self:
                return self

            async def __aexit__(self, *_exc: object) -> None:
                return None

            async def __aiter__(self) -> "AsyncGenerator[object]":
                yield RawMessageStartEvent(type="message_start", message=started)

            async def get_final_message(self) -> Message:
                return started

        client = self._client()

        async def no_vcr_replay(_params: dict[str, object]) -> None:
            return None

        with (
            patch.object(client, "_maybe_parse_vcr_stream", new=no_vcr_replay),
            patch.object(
                client.client.messages, "stream", new=lambda **_kwargs: FakeStream()
            ),
        ):
            events = [
                event
                async for event in client.generate_response_stream([
                    UserMessage(content="Hello")
                ])
            ]

        done = events[-1].metadata
        assert done is not None
        assert done.get("provider_metadata") == {
            "provider": "anthropic",
            "thinking_blocks": [],
            "response_id": "msg_1",
        }
        reasoning_info = done.get("reasoning_info")
        assert reasoning_info is not None
        assert reasoning_info.get("cache_miss_reason") == "messages_changed"
