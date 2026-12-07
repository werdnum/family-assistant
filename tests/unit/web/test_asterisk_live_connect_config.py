"""The phone-call Live session carries every configured Gemini Live setting."""

import asyncio
from collections.abc import AsyncIterator
from typing import Any, cast

import pytest
from google.genai.types import (
    AudioTranscriptionConfig,
    Behavior,
    FunctionCall,
    FunctionDeclaration,
    InteractionStatus,
    LiveServerContent,
    LiveServerMessage,
    LiveServerToolCall,
    LiveServerToolCallCancellation,
    ThinkingConfig,
    ThinkingLevel,
    Tool,
)

from family_assistant.web.models import (
    GeminiLiveAffectiveDialogConfig,
    GeminiLiveConfig,
    GeminiLiveProactivityConfig,
    GeminiLiveThinkingConfig,
    GeminiLiveTranscriptionConfig,
)
from family_assistant.web.routers.asterisk_live_api import (
    AsteriskLiveHandler,
    build_live_connect_config,
    mark_tools_non_blocking,
)


def test_defaults_leave_optional_features_unset() -> None:
    config = build_live_connect_config(
        GeminiLiveConfig(), system_instruction=None, tools=None
    )

    assert config.enable_affective_dialog is None
    assert config.thinking_config is None
    assert config.proactivity is None
    assert config.input_audio_transcription == AudioTranscriptionConfig()
    assert config.output_audio_transcription == AudioTranscriptionConfig()


def test_configured_features_reach_the_session() -> None:
    live_config = GeminiLiveConfig(
        affective_dialog=GeminiLiveAffectiveDialogConfig(enabled=True),
        proactivity=GeminiLiveProactivityConfig(enabled=True, proactive_audio=True),
        thinking=GeminiLiveThinkingConfig(include_thoughts=True, thinking_level="LOW"),
        transcription=GeminiLiveTranscriptionConfig(
            input_enabled=True,
            output_enabled=True,
            language_codes=["en-AU"],
            custom_vocabulary=["Teija", "Parramatta"],
        ),
    )

    config = build_live_connect_config(
        live_config, system_instruction="Be brief.", tools=None
    )

    assert config.enable_affective_dialog is True
    assert config.thinking_config == ThinkingConfig(
        include_thoughts=True, thinking_level=ThinkingLevel.LOW
    )
    assert config.proactivity is not None
    assert config.proactivity.proactive_audio is True
    assert config.input_audio_transcription == AudioTranscriptionConfig(
        language_codes=["en-AU"],
        custom_vocabulary=["Teija", "Parramatta"],
    )
    assert config.output_audio_transcription == AudioTranscriptionConfig()


def test_thinking_level_without_include_thoughts_configures_thinking() -> None:
    live_config = GeminiLiveConfig(
        thinking=GeminiLiveThinkingConfig(
            include_thoughts=False, thinking_level="MEDIUM"
        ),
    )

    config = build_live_connect_config(live_config, system_instruction=None, tools=None)

    assert config.thinking_config == ThinkingConfig(
        include_thoughts=None, thinking_level=ThinkingLevel.MEDIUM
    )


def test_mark_tools_non_blocking_returns_non_blocking_copy() -> None:
    original = [
        Tool(
            function_declarations=[
                FunctionDeclaration(name="get_weather", description="Weather"),
                FunctionDeclaration(name="list_notes", description="Notes"),
            ]
        )
    ]

    updated = mark_tools_non_blocking(original)

    assert original[0].function_declarations is not None
    assert original[0].function_declarations[0].behavior is None
    updated_tool = updated[0]
    assert isinstance(updated_tool, Tool)
    assert updated_tool.function_declarations is not None
    assert [d.behavior for d in updated_tool.function_declarations] == [
        Behavior.NON_BLOCKING,
        Behavior.NON_BLOCKING,
    ]


def test_disabled_transcription_omits_audio_transcription_config() -> None:
    live_config = GeminiLiveConfig(
        transcription=GeminiLiveTranscriptionConfig(
            input_enabled=False,
            output_enabled=False,
            language_codes=["en-AU"],
            custom_vocabulary=["Teija"],
        ),
    )

    config = build_live_connect_config(live_config, system_instruction=None, tools=None)

    assert config.input_audio_transcription is None
    assert config.output_audio_transcription is None


@pytest.mark.asyncio
async def test_asterisk_non_blocking_tool_runs_in_background_and_honors_cancellation() -> (
    None
):
    tool_started = asyncio.Event()
    tool_cancelled = asyncio.Event()
    proceed_to_cancel = asyncio.Event()

    class _FakeWebSocket:
        app = None

    class _FakeSession:
        def __init__(self) -> None:
            self.tool_responses: list[object] = []

        async def send_tool_response(self, *, function_responses: object) -> None:
            self.tool_responses.append(function_responses)

    handler = AsteriskLiveHandler(
        websocket=cast("Any", _FakeWebSocket()),
        client=cast("Any", object()),
        gemini_live_config=GeminiLiveConfig(
            thinking=GeminiLiveThinkingConfig(thinking_level="LOW")
        ),
    )
    fake_session = _FakeSession()
    handler.gemini_session = cast("Any", fake_session)

    async def slow_handle_tool_call(_tool_call: LiveServerToolCall) -> None:
        tool_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            tool_cancelled.set()
            raise

    handler._handle_tool_call = slow_handle_tool_call  # type: ignore[method-assign]

    async def fake_iter_messages() -> AsyncIterator[LiveServerMessage]:
        yield LiveServerMessage(
            tool_call=LiveServerToolCall(
                function_calls=[FunctionCall(id="call-1", name="slow_tool", args={})]
            )
        )
        # Must be reached while slow_tool is still blocked — proves receive loop isn't blocked.
        await asyncio.wait_for(tool_started.wait(), timeout=2.0)
        yield LiveServerMessage(
            server_content=LiveServerContent(
                turn_complete=True,
                interaction_status=InteractionStatus.IN_PROGRESS,
            )
        )
        proceed_to_cancel.set()
        yield LiveServerMessage(
            tool_call_cancellation=LiveServerToolCallCancellation(ids=["call-1"])
        )
        await asyncio.wait_for(tool_cancelled.wait(), timeout=2.0)
        yield LiveServerMessage(
            server_content=LiveServerContent(
                turn_complete=True,
                interaction_status=InteractionStatus.IDLE,
            )
        )

    handler._iter_gemini_messages = fake_iter_messages  # type: ignore[method-assign]

    await handler._receive_from_gemini()

    assert proceed_to_cancel.is_set()
    assert tool_cancelled.is_set()
    assert handler._interaction_status == "IDLE"
    assert fake_session.tool_responses == []
