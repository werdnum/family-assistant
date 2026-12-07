"""
Asterisk WebSocket Channel Driver Integration for Gemini Live.

This router implements the Asterisk WebSocket protocol to bridge Asterisk audio channels
with the Gemini Live API.

Protocol documentation: https://docs.asterisk.org/Configuration/Channel-Drivers/WebSocket/
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import pathlib
import secrets
import time
import uuid
import wave
from array import array
from datetime import datetime
from typing import IO, TYPE_CHECKING, Annotated, Protocol, TypeAlias, cast
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Query, WebSocket, WebSocketDisconnect
from google.genai.types import (
    AudioTranscriptionConfig,
    AutomaticActivityDetection,
    Behavior,
    Blob,
    Content,
    EndSensitivity,
    FunctionCall,
    FunctionResponse,
    LiveConnectConfig,
    LiveServerMessage,
    LiveServerToolCall,
    Modality,
    Part,
    PrebuiltVoiceConfig,
    ProactivityConfig,
    RealtimeInputConfig,
    SpeechConfig,
    StartSensitivity,
    ThinkingConfig,
    ThinkingLevel,
    Tool,
    ToolListUnion,
    ToolUnion,
    VoiceConfig,
)
from starlette.websockets import WebSocketState

from family_assistant.paths import WEB_RESOURCES_DIR
from family_assistant.processing.household_context import (
    render_live_session_context,
)
from family_assistant.security.note_provenance import NoteProvenanceStamp
from family_assistant.security.taint import InMemoryTurnTaintTracker
from family_assistant.storage.database import Database
from family_assistant.storage.repositories.notes import NoteWritePolicy
from family_assistant.tools.infrastructure import (
    get_tool_definitions_for_advertisement,
)
from family_assistant.tools.types import ToolExecutionContext, ToolResult
from family_assistant.web.audio_utils import StatefulResampler
from family_assistant.web.dependencies import get_live_audio_client
from family_assistant.web.live_tools import execute_live_tool, resolve_live_tools
from family_assistant.web.models import GeminiLiveConfig
from family_assistant.web.voice_client import (  # noqa: TC001 - FastAPI resolves this at runtime for Depends
    LiveAudioClient,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

    from google.genai.live import AsyncSession
    from starlette.applications import Starlette

    from family_assistant.events.indexing_source import IndexingSource
    from family_assistant.interfaces import ChatInterface
    from family_assistant.processing import ProcessingService
    from family_assistant.telegram.protocols import ConfirmationUIManager

logger = logging.getLogger(__name__)

_DEBUG_ENV = "ASTERISK_LIVE_DEBUG"
_DUMP_DIR_ENV = "ASTERISK_LIVE_DUMP_DIR"
_DEFAULT_DUMP_DIR = "/var/log/family-assistant/asterisk-live"
_DEFAULT_DUCK_MS = 400
_DEFAULT_DUCK_GAIN = 0.1
_PACE_LOG_EVERY = 50
_MIN_SEND_FRAME_MS = 40


def _env_flag(name: str, *, default: bool = False) -> bool:
    value = os.environ.get(name, "")
    if not value:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _env_float(name: str, *, default: float) -> float:
    value = os.environ.get(name, "")
    if not value:
        return default
    try:
        return float(value)
    except ValueError:
        return default


def _sanitize_filename(value: str) -> str:
    if not value:
        return "unknown"
    return "".join(ch if ch.isalnum() or ch in {"-", "_"} else "_" for ch in value)


def get_gemini_live_config_from_app(app: Starlette) -> GeminiLiveConfig:
    """Get the Gemini Live configuration from app state with telephone overrides."""
    return GeminiLiveConfig.from_app_state_with_telephone_overrides(app.state)


asterisk_live_router = APIRouter(tags=["Asterisk Live API"])

# Gemini Audio Constants
GEMINI_SAMPLE_RATE = 24000  # Gemini Live API output is 24kHz
GEMINI_CHANNELS = 1

JsonPrimitive: TypeAlias = str | int | float | bool | None  # noqa: UP040
JsonValue: TypeAlias = JsonPrimitive | list["JsonValue"] | dict[str, "JsonValue"]  # noqa: UP040


def build_live_connect_config(
    live_config: GeminiLiveConfig,
    *,
    system_instruction: str | None,
    tools: ToolListUnion | None,
) -> LiveConnectConfig:
    """The Live session configuration for a phone call."""
    # Build VAD configuration from gemini_live_config
    vad_config = live_config.vad

    # Map config sensitivity strings to SDK enums (None means use default)
    # Valid values: "DISABLED", "LOW", "DEFAULT", "HIGH"
    start_sensitivity: StartSensitivity | None = None
    if vad_config.start_of_speech_sensitivity != "DEFAULT":
        try:
            start_sensitivity = StartSensitivity(vad_config.start_of_speech_sensitivity)
        except ValueError:
            logger.warning(
                f"Invalid start_of_speech_sensitivity value: "
                f"'{vad_config.start_of_speech_sensitivity}', using default"
            )

    end_sensitivity: EndSensitivity | None = None
    if vad_config.end_of_speech_sensitivity != "DEFAULT":
        try:
            end_sensitivity = EndSensitivity(vad_config.end_of_speech_sensitivity)
        except ValueError:
            logger.warning(
                f"Invalid end_of_speech_sensitivity value: "
                f"'{vad_config.end_of_speech_sensitivity}', using default"
            )

    # Build AutomaticActivityDetection with all configured values
    # Only set disabled=True if automatic is False; otherwise leave as None
    is_disabled = True if not vad_config.automatic else None
    activity_detection = AutomaticActivityDetection(
        disabled=is_disabled,
        start_of_speech_sensitivity=start_sensitivity,
        end_of_speech_sensitivity=end_sensitivity,
        prefix_padding_ms=vad_config.prefix_padding_ms,
        silence_duration_ms=vad_config.silence_duration_ms,
    )

    # Only include realtime_input_config if we have non-default VAD settings
    has_custom_vad = (
        not vad_config.automatic
        or start_sensitivity is not None
        or end_sensitivity is not None
        or vad_config.prefix_padding_ms is not None
        or vad_config.silence_duration_ms is not None
    )
    realtime_input_config = None
    if has_custom_vad:
        logger.info(
            f"Applying VAD settings: automatic={vad_config.automatic}, "
            f"start_sensitivity={vad_config.start_of_speech_sensitivity}, "
            f"end_sensitivity={vad_config.end_of_speech_sensitivity}, "
            f"silence_duration_ms={vad_config.silence_duration_ms}"
        )
        realtime_input_config = RealtimeInputConfig(
            automatic_activity_detection=activity_detection
        )

    # Build proactivity configuration
    # See: https://ai.google.dev/gemini-api/docs/live-guide#proactive-audio
    proactivity = None
    if live_config.proactivity.enabled:
        proactivity = ProactivityConfig(
            proactive_audio=live_config.proactivity.proactive_audio
        )

    input_audio_transcription = None
    if live_config.transcription.input_enabled:
        input_audio_transcription = AudioTranscriptionConfig(
            language_codes=live_config.transcription.language_codes or None,
            custom_vocabulary=live_config.transcription.custom_vocabulary or None,
        )
    output_audio_transcription = (
        AudioTranscriptionConfig() if live_config.transcription.output_enabled else None
    )

    thinking_config = None
    if (
        live_config.thinking.include_thoughts
        or live_config.thinking.thinking_level is not None
    ):
        thinking_config = ThinkingConfig(
            include_thoughts=True if live_config.thinking.include_thoughts else None,
            thinking_level=(
                ThinkingLevel(live_config.thinking.thinking_level)
                if live_config.thinking.thinking_level is not None
                else None
            ),
        )

    return LiveConnectConfig(
        response_modalities=[Modality.AUDIO],
        speech_config=SpeechConfig(
            voice_config=VoiceConfig(
                prebuilt_voice_config=PrebuiltVoiceConfig(
                    voice_name=live_config.voice.name
                )
            ),
            language_code=live_config.voice.language_code,
        ),
        system_instruction=Content(parts=[Part(text=system_instruction)])
        if system_instruction
        else None,
        tools=tools if tools else None,
        input_audio_transcription=input_audio_transcription,
        output_audio_transcription=output_audio_transcription,
        realtime_input_config=realtime_input_config,
        proactivity=proactivity,
        enable_affective_dialog=True if live_config.affective_dialog.enabled else None,
        thinking_config=thinking_config,
    )


def mark_tools_non_blocking(tools: Sequence[ToolUnion]) -> ToolListUnion:
    """Return a copy of *tools* with every FunctionDeclaration set to NON_BLOCKING."""
    updated = []
    for tool in tools:
        if isinstance(tool, Tool) and tool.function_declarations:
            declarations = [
                decl.model_copy(update={"behavior": Behavior.NON_BLOCKING})
                for decl in tool.function_declarations
            ]
            updated.append(
                tool.model_copy(update={"function_declarations": declarations})
            )
        else:
            updated.append(tool)
    return cast("ToolListUnion", updated)


class SupportsRepr(Protocol):
    def __repr__(self) -> str: ...


SerializableValue: TypeAlias = (  # noqa: UP040
    JsonValue
    | bytes
    | bytearray
    | list["SerializableValue"]
    | dict[str, "SerializableValue"]
    | tuple["SerializableValue", ...]
    | SupportsRepr
)


def get_asterisk_auth_config() -> tuple[str | None, set[str]]:
    """
    Get Asterisk authentication config from environment variables.

    Returns:
        Tuple of (secret_token, allowed_extensions).
        If secret_token is None, authentication is disabled.
        If allowed_extensions is empty, all extensions are allowed.
    """
    token = os.environ.get("ASTERISK_SECRET_TOKEN")
    allowed_str = os.environ.get("ASTERISK_ALLOWED_EXTENSIONS", "")
    allowed = {e.strip() for e in allowed_str.split(",") if e.strip()}
    return token, allowed


class AsteriskLiveHandler:
    """Handles the WebSocket connection from Asterisk and bridges it to Gemini Live."""

    def __init__(
        self,
        websocket: WebSocket,
        client: LiveAudioClient,
        gemini_live_config: GeminiLiveConfig,
        processing_service: ProcessingService | None = None,
        extension: str | None = None,
        conversation_id: str | None = None,
        system_instruction: str | None = None,
        tools: ToolListUnion | None = None,
        chat_interfaces: dict[str, ChatInterface] | None = None,
        confirmation_ui_managers: dict[str, ConfirmationUIManager] | None = None,
    ) -> None:
        self.websocket = websocket
        self.client = client
        self.gemini_live_config = gemini_live_config
        self.processing_service = processing_service
        self.chat_interfaces = chat_interfaces
        self.confirmation_ui_managers = confirmation_ui_managers
        self.extension = extension  # User identity (like Telegram chat_id)
        self.conversation_id = conversation_id or str(uuid.uuid4())  # For history
        self.system_instruction = system_instruction
        self.tools = tools
        self.sample_rate = 8000  # Default to 8kHz (slin)
        self.optimal_frame_size = 320  # Default for 8kHz 20ms
        self.send_frame_size = self.optimal_frame_size
        self.send_frame_duration_ms = 20.0
        self.audio_buffer = bytearray()
        self.gemini_session: AsyncSession | None = None
        self.receive_task: asyncio.Task[None] | None = None
        self._greeting_task: asyncio.Task[None] | None = None
        self.format: str | None = None
        self.media_send_allowed: asyncio.Event = asyncio.Event()
        self.debug_enabled = _env_flag(_DEBUG_ENV, default=False)
        self.assistant_duck_ms = int(
            os.environ.get("ASTERISK_LIVE_DUCK_MS", _DEFAULT_DUCK_MS)
        )
        self.assistant_duck_gain = _env_float(
            "ASTERISK_LIVE_DUCK_GAIN", default=_DEFAULT_DUCK_GAIN
        )
        self.assistant_speaking_until = 0.0
        dump_dir_env = os.environ.get(_DUMP_DIR_ENV, "").strip()
        if dump_dir_env:
            self.dump_dir = dump_dir_env
        elif self.debug_enabled:
            self.dump_dir = _DEFAULT_DUMP_DIR
        else:
            self.dump_dir = ""
        self._dump_base_path: pathlib.Path | None = None
        self._dump_files: dict[str, IO[bytes]] = {}
        self._trace_file: IO[str] | None = None
        self._dump_lock = asyncio.Lock()
        self._packet_seq = 0
        self._pacing_samples = 0
        self._pacing_interval_sum_ms = 0.0
        self._pacing_interval_max_ms = 0.0
        self._pacing_last_send_ts = 0.0
        self._pacing_underflows = 0
        # Stateful resamplers for bidirectional audio
        self.asterisk_to_gemini_resampler: StatefulResampler | None = None
        self.gemini_to_asterisk_resampler: StatefulResampler | None = None
        # Allow media to flow by default until we receive an XOFF from Asterisk
        self.media_send_allowed.set()
        self._debug_log(
            f"Asterisk live debug: enabled={self.debug_enabled} dump_dir={self.dump_dir}"
        )
        self._debug_log(
            f"Asterisk live ducking: {self.assistant_duck_ms}ms gain={self.assistant_duck_gain}"
        )
        # One tracker per call session so taint accumulated by one tool call
        # (e.g. a note read) is visible to later calls in the same call.
        self._taint_tracker = InMemoryTurnTaintTracker()
        self._tool_execution_lock = asyncio.Lock()
        self._tool_tasks: dict[str, asyncio.Task[None]] = {}
        self._interaction_status: str | None = None
        self._transcript_segments: list[tuple[str, str, float]] = []
        self._caller_transcript_buf: list[str] = []
        self._assistant_transcript_buf: list[str] = []
        self._call_start_time = time.time()
        app = getattr(self.websocket, "app", None)
        app_state = getattr(app, "state", None)
        self.database_engine = getattr(app_state, "database_engine", None)

    def _debug_log(self, message: str) -> None:
        if self.debug_enabled:
            logger.info(message)

    def _encode_bytes(self, data: bytes | bytearray) -> str:
        return base64.b64encode(bytes(data)).decode("ascii")

    def _apply_ducking(self, audio_data: bytes) -> bytes:
        if self.format not in {"slin", "slin16"}:
            return audio_data
        if self.assistant_duck_gain >= 0.999:
            return audio_data
        if len(audio_data) % 2 != 0:
            audio_data = audio_data[:-1]
        samples = array("h")
        samples.frombytes(audio_data)
        for idx, sample in enumerate(samples):
            scaled = int(sample * self.assistant_duck_gain)
            if scaled > 32767:
                scaled = 32767
            elif scaled < -32768:
                scaled = -32768
            samples[idx] = scaled
        return samples.tobytes()

    def _safe_serialize(
        self, value: SerializableValue, *, depth: int = 4, seen: set[int] | None = None
    ) -> JsonValue:
        if value is None or isinstance(value, (str, int, float, bool)):
            return value

        if isinstance(value, (bytes, bytearray)):
            return {"b64": self._encode_bytes(value), "bytes": len(value)}

        if depth <= 0:
            return repr(value)

        if seen is None:
            seen = set()
        obj_id = id(value)
        if obj_id in seen:
            return "<cycle>"
        seen.add(obj_id)

        if isinstance(value, dict):
            return {
                str(key): self._safe_serialize(val, depth=depth - 1, seen=seen)
                for key, val in value.items()
            }
        if isinstance(value, (list, tuple, set)):
            return [
                self._safe_serialize(item, depth=depth - 1, seen=seen) for item in value
            ]

        for attr in ("model_dump", "to_dict"):
            func = getattr(value, attr, None)
            if callable(func):
                try:
                    return self._safe_serialize(func(), depth=depth - 1, seen=seen)
                except Exception:
                    pass

        if hasattr(value, "__dict__"):
            try:
                return self._safe_serialize(value.__dict__, depth=depth - 1, seen=seen)
            except Exception:
                pass

        return repr(value)

    def _ensure_dump_files(self) -> None:
        if not self.dump_dir or self._dump_base_path:
            return

        base_dir = pathlib.Path(self.dump_dir)
        base_dir.mkdir(parents=True, exist_ok=True)

        timestamp = datetime.now(ZoneInfo("UTC")).strftime("%Y%m%dT%H%M%SZ")
        safe_conv = _sanitize_filename(self.conversation_id)
        safe_ext = _sanitize_filename(self.extension or "unknown")
        session_dir = base_dir / f"{timestamp}_{safe_ext}_{safe_conv}"
        session_dir.mkdir(parents=True, exist_ok=True)

        self._dump_base_path = session_dir
        self._dump_files = {
            "asterisk_in": (session_dir / "asterisk_in.pcm").open("ab"),
            "gemini_in": (session_dir / "gemini_in.pcm").open("ab"),
            "gemini_out": (session_dir / "gemini_out.pcm").open("ab"),
            "asterisk_out": (session_dir / "asterisk_out.pcm").open("ab"),
        }
        self._trace_file = (session_dir / "packet_trace.jsonl").open(
            "a", encoding="utf-8"
        )

        self._debug_log(f"Asterisk live dump enabled: {session_dir}")

    async def _close_dump_files(self) -> None:
        if not self._dump_base_path:
            return

        async with self._dump_lock:
            for handle in self._dump_files.values():
                with contextlib.suppress(Exception):
                    handle.flush()
                    handle.close()
            self._dump_files.clear()

            if self._trace_file:
                with contextlib.suppress(Exception):
                    self._trace_file.flush()
                    self._trace_file.close()
            self._trace_file = None

    async def _trace_event(
        self, kind: str, direction: str | None, **fields: JsonValue
    ) -> None:
        if not self.dump_dir:
            return

        self._ensure_dump_files()
        if not self._trace_file:
            return

        self._packet_seq += 1
        record: dict[str, JsonValue] = {
            "ts": datetime.now(ZoneInfo("UTC")).isoformat(),
            "mono_ts": time.monotonic(),
            "seq": self._packet_seq,
            "kind": kind,
            "direction": direction,
            "conversation_id": self.conversation_id,
            "extension": self.extension,
            "format": self.format,
            "sample_rate": self.sample_rate,
            "frame_size": self.optimal_frame_size,
        }
        record.update(fields)

        line = json.dumps(record, separators=(",", ":"), default=str)
        async with self._dump_lock:
            self._trace_file.write(f"{line}\n")
            self._trace_file.flush()

    async def _dump_audio(self, stream: str, data: bytes) -> None:
        if not self.dump_dir or not data:
            return

        self._ensure_dump_files()
        handle = self._dump_files.get(stream)
        if not handle:
            return

        async with self._dump_lock:
            handle.write(data)
            handle.flush()

    async def run(self) -> None:
        """Main loop for the handler."""
        await self.websocket.accept()
        logger.info(
            f"Asterisk WebSocket accepted: conversation={self.conversation_id}, extension={self.extension}"
        )
        await self._trace_event(
            "lifecycle",
            "asterisk->fa",
            event="websocket_accept",
        )

        async def run_session() -> None:
            # Wait for initial configuration (MEDIA_START) from Asterisk
            # This ensures we know the sample rate before establishing the Gemini session
            while not self.format:
                message = await self.websocket.receive()

                if message["type"] == "websocket.disconnect":
                    logger.info("Asterisk disconnected before configuration")
                    await self._trace_event(
                        "lifecycle",
                        "asterisk->fa",
                        event="websocket_disconnect",
                        payload=self._safe_serialize(message),
                    )
                    return

                if "text" in message:
                    await self._trace_event(
                        "control",
                        "asterisk->fa",
                        raw=message["text"],
                        message_type=message.get("type"),
                    )
                    await self._handle_control_message(message["text"])

                # Ignore media messages until configured (or log warning)
                elif "bytes" in message:
                    await self._trace_event(
                        "media",
                        "asterisk->fa",
                        bytes=len(message["bytes"]),
                        b64=self._encode_bytes(message["bytes"]),
                        note="media_before_configuration",
                        message_type=message.get("type"),
                    )
                    logger.warning("Received media before configuration, ignoring")

            logger.info(f"Configuration received. Format: {self.format}")

            config = build_live_connect_config(
                self.gemini_live_config,
                system_instruction=self.system_instruction,
                tools=self.tools,
            )

            # Answer immediately so the caller stops hearing ringing.
            # Pre-canned greeting plays while Gemini connects (~200ms).
            await self._answer_call()
            await self._trace_event(
                "lifecycle",
                "fa->asterisk",
                event="answered_early",
            )

            # Start pre-canned greeting playback as a background task.
            # Store reference to prevent garbage collection of the task.
            self._greeting_task = None
            if self.gemini_live_config.greeting.enabled:
                self._greeting_task = asyncio.create_task(
                    self._send_precanned_greeting()
                )

            # Connect to Gemini (caller hears "Hello!" during this ~200ms)
            async with self.client.connect(config=config) as session:
                self.gemini_session = session
                logger.info("Connected to Gemini Live")
                await self._trace_event(
                    "lifecycle",
                    "fa->asterisk",
                    event="gemini_connected",
                )

                # Wait for greeting to finish before Gemini starts sending
                # audio — both write to the same websocket and interleaving
                # causes choppy playback.
                if self._greeting_task is not None:
                    await self._greeting_task
                    self._greeting_task = None

                # Asterisk media is only read from here on. Frames the caller
                # sent while Gemini was connecting (and the greeting played)
                # are queued by the websocket transport and relayed in order.
                # Start task to receive from Gemini and send to Asterisk
                self.receive_task = asyncio.create_task(self._receive_from_gemini())

                async def relay_asterisk_messages() -> None:
                    while True:
                        # Receive message from Asterisk
                        message = await self.websocket.receive()

                        if message["type"] == "websocket.disconnect":
                            logger.info("Asterisk disconnected")
                            await self._trace_event(
                                "lifecycle",
                                "asterisk->fa",
                                event="websocket_disconnect",
                                payload=self._safe_serialize(message),
                            )
                            break

                        if "text" in message:
                            await self._trace_event(
                                "control",
                                "asterisk->fa",
                                raw=message["text"],
                                message_type=message.get("type"),
                            )
                            await self._handle_control_message(message["text"])
                        elif "bytes" in message:
                            await self._handle_media_message(message["bytes"])
                        else:
                            await self._trace_event(
                                "websocket_message",
                                "asterisk->fa",
                                payload=self._safe_serialize(message),
                            )

                try:
                    await relay_asterisk_messages()
                except WebSocketDisconnect:
                    logger.info("WebSocket disconnected")
                    await self._trace_event(
                        "lifecycle",
                        "asterisk->fa",
                        event="websocket_disconnect",
                    )
                except Exception as e:
                    logger.exception(f"Error in Asterisk loop: {e}")
                    await self._trace_event(
                        "error",
                        "fa",
                        error=str(e),
                    )
                finally:
                    if self.receive_task:
                        self.receive_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await self.receive_task
                    await self._save_call_transcript()

        try:
            await run_session()
        except Exception as e:
            logger.exception(f"Error in AsteriskLiveHandler: {e}")
            await self._trace_event(
                "error",
                "fa",
                error=str(e),
            )
            if self.websocket.client_state == WebSocketState.CONNECTED:
                await self.websocket.close(code=1011)
        finally:
            await self._close_dump_files()

    async def _handle_control_message(self, text: str) -> None:
        """Handle control messages from Asterisk (JSON or Plain Text)."""
        data = {}
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            # Handle plain text format
            parts = text.split()
            if not parts:
                return
            data["event"] = parts[0]  # Assume event name is first
            for part in parts[1:]:
                if ":" in part:
                    key, value = part.split(":", 1)
                    data[key] = value

        event_type = data.get("event") or data.get("command")
        logger.debug(f"Received Asterisk control event: {event_type} - {data}")
        self._debug_log(f"Asterisk control event: {event_type} - {data}")

        if event_type == "MEDIA_START":
            # Parse format and optimal_frame_size
            self.format = data.get("format")
            if "optimal_frame_size" in data:
                self.optimal_frame_size = int(data["optimal_frame_size"])

            # Determine sample rate from format
            if self.format == "slin16":
                self.sample_rate = 16000
            elif self.format == "slin24":
                self.sample_rate = 24000
            elif self.format == "slin":
                self.sample_rate = 8000
            elif self.format in {"ulaw", "alaw"}:
                self.sample_rate = 8000
                logger.warning(
                    f"Codec {self.format} requested. Will attempt to treat as 8kHz PCM but requires transcoding which is not fully implemented for compressed codecs."
                )
            else:
                logger.warning(
                    f"Unknown format {self.format}, defaulting to {self.sample_rate}"
                )

            logger.info(
                f"Configured: format={self.format}, rate={self.sample_rate}, frame_size={self.optimal_frame_size}"
            )
            min_frame_bytes = int(self.sample_rate * 2 * (_MIN_SEND_FRAME_MS / 1000.0))
            self.send_frame_size = max(self.optimal_frame_size, min_frame_bytes)
            self.send_frame_duration_ms = (
                self.send_frame_size / (self.sample_rate * 2)
            ) * 1000.0
            logger.info(
                "Asterisk send pacing: "
                f"send_frame_size={self.send_frame_size} "
                f"frame_duration_ms={self.send_frame_duration_ms:.2f}"
            )
            self._pacing_samples = 0
            self._pacing_interval_sum_ms = 0.0
            self._pacing_interval_max_ms = 0.0
            self._pacing_last_send_ts = 0.0
            self._pacing_underflows = 0
            await self._trace_event(
                "control",
                "asterisk->fa",
                event=event_type,
                parsed=self._safe_serialize(data),
            )

            # Reset resamplers to prevent stale configuration on re-configuration
            self.asterisk_to_gemini_resampler = None
            self.gemini_to_asterisk_resampler = None

            # Initialize resamplers based on the sample rate
            # Asterisk -> Gemini: MUST resample to 16kHz (Gemini only accepts 16kHz input)
            # See: https://ai.google.dev/gemini-api/docs/live
            if self.sample_rate != 16000:
                self.asterisk_to_gemini_resampler = StatefulResampler(
                    self.sample_rate, 16000
                )

            # Gemini -> Asterisk: resample from 24kHz to target rate if needed
            if self.sample_rate != GEMINI_SAMPLE_RATE:
                self.gemini_to_asterisk_resampler = StatefulResampler(
                    GEMINI_SAMPLE_RATE, self.sample_rate
                )

        elif event_type == "HANGUP":
            await self._trace_event(
                "control",
                "asterisk->fa",
                event=event_type,
                parsed=self._safe_serialize(data),
            )
            await self.websocket.close()

        elif event_type == "MEDIA_XOFF":
            logger.info("Received MEDIA_XOFF; pausing media sends to Asterisk")
            await self._trace_event(
                "control",
                "asterisk->fa",
                event=event_type,
                parsed=self._safe_serialize(data),
            )
            self.media_send_allowed.clear()

        elif event_type == "MEDIA_XON":
            if not self.media_send_allowed.is_set():
                logger.info("Received MEDIA_XON; resuming media sends to Asterisk")
            await self._trace_event(
                "control",
                "asterisk->fa",
                event=event_type,
                parsed=self._safe_serialize(data),
            )
            self.media_send_allowed.set()
        else:
            await self._trace_event(
                "control",
                "asterisk->fa",
                event=event_type,
                parsed=self._safe_serialize(data),
            )

    async def _answer_call(self) -> None:
        """Send ANSWER command to Asterisk to pick up the call.

        Called early (before Gemini connects) so the caller stops hearing
        ringing immediately. A pre-recorded greeting plays while Gemini
        connects in the background.
        """
        # Send as plain text - Asterisk accepts both plain text and JSON
        await self.websocket.send_text("ANSWER")
        await self._trace_event(
            "control",
            "fa->asterisk",
            event="ANSWER",
            payload="ANSWER",
        )
        logger.info("Sent ANSWER command to Asterisk")

    async def _trigger_greeting(self) -> None:
        """Send a trigger to Gemini to initiate the greeting.

        Gemini Live API is reactive by default - it waits for user input.
        We send a brief text message to prompt it to speak first.
        """
        if not self.gemini_session:
            return

        # Send a context message to trigger the greeting
        # The system instruction already tells Gemini to greet warmly
        await self.gemini_session.send_realtime_input(
            text="[The caller has just connected. Please greet them.]"
        )
        await self._trace_event(
            "gemini_send",
            "fa->gemini",
            payload={"text": "[The caller has just connected. Please greet them.]"},
        )
        logger.info("Sent greeting trigger to Gemini")

    async def _send_precanned_greeting(self) -> None:
        """Play a pre-recorded greeting WAV file directly to Asterisk.

        Loads greeting.wav (16kHz mono 16-bit PCM), resamples to Asterisk's
        negotiated sample rate if needed, and sends in frame-sized chunks
        with pacing to match real-time playback.
        """
        resources_dir = WEB_RESOURCES_DIR
        configured_wav = self.gemini_live_config.greeting.wav_path
        if configured_wav:
            candidate = pathlib.Path(configured_wav)
            if not candidate.is_absolute():
                candidate = resources_dir / candidate
            greeting_path = candidate
        else:
            greeting_path = resources_dir / "greeting.wav"
        if not greeting_path.exists():
            logger.warning(f"Greeting file not found: {greeting_path}")
            return

        async def send_greeting() -> None:
            with wave.open(str(greeting_path), "rb") as wf:
                wav_rate = wf.getframerate()
                wav_channels = wf.getnchannels()
                wav_sampwidth = wf.getsampwidth()
                pcm_data = wf.readframes(wf.getnframes())

            if wav_channels != 1 or wav_sampwidth != 2:
                logger.warning(
                    f"Greeting WAV has unexpected format: "
                    f"channels={wav_channels} sampwidth={wav_sampwidth}"
                )
                return

            # Resample to Asterisk's negotiated rate if needed
            if wav_rate != self.sample_rate:
                resampler = StatefulResampler(wav_rate, self.sample_rate)
                pcm_data = resampler.resample(pcm_data)
                logger.info(f"Resampled greeting: {wav_rate}Hz -> {self.sample_rate}Hz")

            # Send in frame-sized chunks with real-time pacing
            frame_size = self.send_frame_size
            frame_duration_s = self.send_frame_duration_ms / 1000.0
            offset = 0
            frames_sent = 0

            while offset < len(pcm_data):
                await self.media_send_allowed.wait()
                chunk = pcm_data[offset : offset + frame_size]
                offset += frame_size
                await self.websocket.send_bytes(
                    chunk if isinstance(chunk, bytes) else bytes(chunk)
                )
                frames_sent += 1
                if offset < len(pcm_data) and frame_duration_s > 0:
                    await asyncio.sleep(frame_duration_s)

            logger.info(
                f"Pre-canned greeting sent: {frames_sent} frames, {len(pcm_data)} bytes"
            )
            await self._trace_event(
                "lifecycle",
                "fa->asterisk",
                event="precanned_greeting_sent",
                frames=frames_sent,
                total_bytes=len(pcm_data),
            )

        try:
            await send_greeting()
        except Exception:
            logger.exception("Error sending pre-canned greeting")

    async def _handle_media_message(self, audio_data: bytes) -> None:
        """Handle media (audio) from Asterisk."""
        if not self.gemini_session:
            raise RuntimeError("Asterisk media relayed before Gemini session connected")

        logger.debug(
            f"Received {len(audio_data)} bytes from Asterisk ({self.sample_rate}Hz)"
        )
        if (
            self.assistant_duck_ms > 0
            and self.assistant_duck_gain < 0.999
            and time.monotonic() < self.assistant_speaking_until
        ):
            audio_data = self._apply_ducking(audio_data)
            await self._trace_event(
                "duck",
                "fa",
                event="duck_user_audio",
                duck_ms=self.assistant_duck_ms,
                gain=self.assistant_duck_gain,
                bytes=len(audio_data),
            )
        self._debug_log(
            f"Asterisk media in: {len(audio_data)} bytes, format={self.format}, rate={self.sample_rate}"
        )
        await self._trace_event(
            "media",
            "asterisk->fa",
            bytes=len(audio_data),
            b64=self._encode_bytes(audio_data),
            hex_prefix=audio_data[:16].hex(),
            buffer_len=len(self.audio_buffer),
        )
        await self._dump_audio("asterisk_in", audio_data)

        # Resample if needed (Asterisk -> Gemini)
        # Gemini only accepts 16kHz input audio
        audio_to_send = audio_data

        if self.asterisk_to_gemini_resampler:
            audio_to_send = self.asterisk_to_gemini_resampler.resample(audio_data)
            logger.info(
                f"Resampled Asterisk audio: {len(audio_data)} -> {len(audio_to_send)} bytes"
            )
            self._debug_log(
                f"Asterisk resample: {len(audio_data)} -> {len(audio_to_send)} bytes"
            )

        # Gemini input MUST be 16kHz (see https://ai.google.dev/gemini-api/docs/live)
        mime_rate = 16000

        # Use send_realtime_input() for streaming audio to Gemini Live API
        # The audio dict must contain 'data' (bytes) and 'mime_type'
        # IMPORTANT: MIME type MUST include sample rate (e.g., audio/pcm;rate=16000)
        # Without the rate parameter, Gemini may misinterpret the audio causing distortion
        mime_type = f"audio/pcm;rate={mime_rate}"

        await self._dump_audio("gemini_in", audio_to_send)
        await self._trace_event(
            "media",
            "fa->gemini",
            bytes=len(audio_to_send),
            b64=self._encode_bytes(audio_to_send),
            mime_type=mime_type,
            resampled=self.asterisk_to_gemini_resampler is not None,
            hex_prefix=audio_to_send[:16].hex(),
        )
        await self._trace_event(
            "gemini_send",
            "fa->gemini",
            payload=self._safe_serialize({
                "audio": {"data": audio_to_send, "mime_type": mime_type}
            }),
        )
        audio_blob = Blob(data=audio_to_send, mime_type=mime_type)
        await self.gemini_session.send_realtime_input(audio=audio_blob)

    async def _receive_from_gemini(self) -> None:
        """Receive audio from Gemini and send to Asterisk."""
        if not self.gemini_session:
            return

        async def receive_messages() -> None:
            async for response in self._iter_gemini_messages():
                if response.tool_call:
                    if self.gemini_live_config.thinking.thinking_level is not None:
                        self._schedule_tool_call(response.tool_call)
                    else:
                        await self._handle_tool_call(response.tool_call)
                if (
                    response.tool_call_cancellation
                    and response.tool_call_cancellation.ids
                ):
                    self._cancel_tool_calls(response.tool_call_cancellation.ids)
                    await self._trace_event(
                        "tool_call_cancellation",
                        "gemini->fa",
                        ids=list(response.tool_call_cancellation.ids),
                    )
                await self._trace_event(
                    "gemini_message",
                    "gemini->fa",
                    payload=self._safe_serialize(response),
                )
                # Log transcripts and interaction lifecycle for debugging
                if response.server_content:
                    if response.server_content.interaction_status is not None:
                        status_raw = response.server_content.interaction_status
                        self._interaction_status = str(
                            getattr(status_raw, "value", status_raw)
                        )
                        await self._trace_event(
                            "interaction_status",
                            "gemini->fa",
                            status=self._interaction_status,
                        )
                    # Accumulate input (user) transcription chunks
                    if response.server_content.input_transcription:
                        chunk = response.server_content.input_transcription
                        if chunk.text:
                            self._caller_transcript_buf.append(chunk.text)
                        if chunk.finished:
                            full_text = "".join(self._caller_transcript_buf)
                            self._caller_transcript_buf.clear()
                            if full_text:
                                logger.info(f"[TRANSCRIPT] User: {full_text}")
                                self._transcript_segments.append((
                                    "Caller",
                                    full_text,
                                    time.time() - self._call_start_time,
                                ))
                                await self._trace_event(
                                    "transcript",
                                    "gemini->fa",
                                    speaker="user",
                                    text=full_text,
                                )

                    # Accumulate output (model) transcription chunks
                    if response.server_content.output_transcription:
                        chunk = response.server_content.output_transcription
                        if chunk.text:
                            self._assistant_transcript_buf.append(chunk.text)
                        if chunk.finished:
                            full_text = "".join(self._assistant_transcript_buf)
                            self._assistant_transcript_buf.clear()
                            if full_text:
                                logger.info(f"[TRANSCRIPT] Assistant: {full_text}")
                                self._transcript_segments.append((
                                    "Assistant",
                                    full_text,
                                    time.time() - self._call_start_time,
                                ))
                                await self._trace_event(
                                    "transcript",
                                    "gemini->fa",
                                    speaker="assistant",
                                    text=full_text,
                                )

                # Extract audio data
                server_content = response.server_content
                if server_content and server_content.model_turn:
                    parts = server_content.model_turn.parts or []
                    for part_index, part in enumerate(parts):
                        part_info: dict[str, JsonValue] = {
                            "part_index": part_index,
                        }
                        part_text = getattr(part, "text", None)
                        if part_text:
                            part_info["text"] = part_text

                        function_call = getattr(part, "function_call", None)
                        if function_call:
                            part_info["function_call"] = self._safe_serialize(
                                function_call
                            )

                        function_response = getattr(part, "function_response", None)
                        if function_response:
                            part_info["function_response"] = self._safe_serialize(
                                function_response
                            )

                        inline_data = getattr(part, "inline_data", None)
                        if inline_data and getattr(inline_data, "data", None):
                            inline_bytes = bytes(inline_data.data)
                            part_info["inline_data"] = {
                                "mime_type": getattr(inline_data, "mime_type", None),
                                "bytes": len(inline_bytes),
                                "b64": self._encode_bytes(inline_bytes),
                            }

                        await self._trace_event(
                            "gemini_part",
                            "gemini->fa",
                            payload=self._safe_serialize(part_info),
                        )

                        if (
                            part.inline_data
                            and part.inline_data.mime_type
                            and part.inline_data.mime_type.startswith("audio")
                            and part.inline_data.data
                        ):
                            raw_data = part.inline_data.data

                            # Gemini SDK returns raw audio bytes (PCM) in part.inline_data.data
                            audio_data = raw_data
                            # Gemini output is 24kHz PCM
                            self.assistant_speaking_until = time.monotonic() + (
                                self.assistant_duck_ms / 1000.0
                            )
                            await self._trace_event(
                                "media",
                                "gemini->fa",
                                bytes=len(audio_data),
                                b64=self._encode_bytes(audio_data),
                                mime_type=part.inline_data.mime_type,
                                hex_prefix=audio_data[:16].hex(),
                            )
                            await self._dump_audio("gemini_out", audio_data)

                            # Resample if needed (Gemini -> Asterisk)
                            target_audio = audio_data
                            if self.gemini_to_asterisk_resampler:
                                target_audio = (
                                    self.gemini_to_asterisk_resampler.resample(
                                        audio_data
                                    )
                                )
                                self._debug_log(
                                    "Gemini resample: "
                                    f"{len(audio_data)} -> {len(target_audio)} bytes"
                                )

                            # Buffer and send
                            await self._dump_audio("asterisk_out", target_audio)
                            self.audio_buffer.extend(target_audio)

                            while len(self.audio_buffer) >= self.send_frame_size:
                                if not self.media_send_allowed.is_set():
                                    self._debug_log(
                                        "Asterisk media flow paused; waiting for MEDIA_XON"
                                    )
                                    await self._trace_event(
                                        "flow_control",
                                        "fa",
                                        state="waiting_for_xon",
                                        buffer_len=len(self.audio_buffer),
                                    )
                                await self.media_send_allowed.wait()
                                chunk = self.audio_buffer[: self.send_frame_size]
                                del self.audio_buffer[: self.send_frame_size]
                                now = time.monotonic()
                                if self._pacing_last_send_ts:
                                    interval_ms = (
                                        now - self._pacing_last_send_ts
                                    ) * 1000.0
                                    self._pacing_interval_sum_ms += interval_ms
                                    self._pacing_interval_max_ms = max(
                                        self._pacing_interval_max_ms, interval_ms
                                    )
                                    self._pacing_samples += 1
                                    if self._pacing_samples % _PACE_LOG_EVERY == 0:
                                        avg_ms = (
                                            self._pacing_interval_sum_ms
                                            / self._pacing_samples
                                        )
                                        await self._trace_event(
                                            "pacing",
                                            "fa->asterisk",
                                            avg_interval_ms=round(avg_ms, 3),
                                            max_interval_ms=round(
                                                self._pacing_interval_max_ms, 3
                                            ),
                                            frame_bytes=self.send_frame_size,
                                            frame_duration_ms=round(
                                                self.send_frame_duration_ms, 3
                                            ),
                                            buffer_len=len(self.audio_buffer),
                                            underflows=self._pacing_underflows,
                                        )
                                        self._pacing_interval_sum_ms = 0.0
                                        self._pacing_interval_max_ms = 0.0
                                        self._pacing_samples = 0
                                        self._pacing_underflows = 0
                                # Pace to real-time: wait if we'd send faster than
                                # the frame duration. This prevents bursts when Gemini
                                # delivers audio faster than real-time.
                                if self._pacing_last_send_ts:
                                    elapsed_ms = (
                                        time.monotonic() - self._pacing_last_send_ts
                                    ) * 1000.0
                                    delay_ms = self.send_frame_duration_ms - elapsed_ms
                                    if delay_ms > 0:
                                        await asyncio.sleep(delay_ms / 1000.0)
                                        if (
                                            len(self.audio_buffer)
                                            < self.send_frame_size
                                        ):
                                            self._pacing_underflows += 1
                                self._pacing_last_send_ts = time.monotonic()
                                await self._trace_event(
                                    "media",
                                    "fa->asterisk",
                                    bytes=len(chunk),
                                    b64=self._encode_bytes(chunk),
                                    hex_prefix=chunk[:16].hex(),
                                    buffer_len=len(self.audio_buffer),
                                )
                                await self.websocket.send_bytes(bytes(chunk))

        try:
            await receive_messages()
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.exception(f"Error receiving from Gemini: {e}")
            await self._trace_event(
                "error",
                "fa",
                error=str(e),
            )
        finally:
            await self._cancel_all_tool_tasks()

    def _schedule_tool_call(self, tool_call: LiveServerToolCall) -> None:
        """Run a NON_BLOCKING tool batch in the background so filler audio keeps streaming.

        Batches serialize behind ``_tool_execution_lock`` so ``_taint_tracker``
        updates stay ordered and race-free across overlapping tool calls.
        """
        function_calls = tool_call.function_calls or []
        if not function_calls:
            return
        keys = [call.id or str(uuid.uuid4()) for call in function_calls]
        task = asyncio.create_task(self._run_tool_call_serialized(tool_call, keys))
        for key in keys:
            self._tool_tasks[key] = task

    async def _run_tool_call_serialized(
        self, tool_call: LiveServerToolCall, keys: list[str]
    ) -> None:
        try:
            async with self._tool_execution_lock:
                await self._handle_tool_call(tool_call)
        except asyncio.CancelledError:
            pass
        finally:
            for key in keys:
                self._tool_tasks.pop(key, None)

    def _cancel_tool_calls(self, ids: Sequence[str]) -> None:
        for call_id in ids:
            task = self._tool_tasks.pop(call_id, None)
            if task is not None and not task.done():
                task.cancel()

    async def _cancel_all_tool_tasks(self) -> None:
        pending = list(set(self._tool_tasks.values()))
        self._tool_tasks.clear()
        for task in pending:
            if not task.done():
                task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def _handle_tool_call(self, tool_call: LiveServerToolCall) -> None:
        if not self.gemini_session:
            return

        function_calls: list[FunctionCall] = tool_call.function_calls or []
        if not function_calls:
            return

        if not self.processing_service or not self.processing_service.tools_provider:
            provider_responses: list[FunctionResponse] = []
            for call in function_calls:
                call_id = call.id
                name = call.name or "unknown"
                provider_responses.append(
                    FunctionResponse(
                        id=call_id,
                        name=name,
                        response={"error": "Tools provider not available."},
                    )
                )
            await self.gemini_session.send_tool_response(
                function_responses=provider_responses
            )
            await self._trace_event(
                "tool_response",
                "fa->gemini",
                payload=self._safe_serialize(provider_responses),
            )
            return

        if self.database_engine is None:
            engine_responses: list[FunctionResponse] = []
            for call in function_calls:
                call_id = call.id
                name = call.name or "unknown"
                engine_responses.append(
                    FunctionResponse(
                        id=call_id,
                        name=name,
                        response={"error": "Database engine not available."},
                    )
                )
            await self.gemini_session.send_tool_response(
                function_responses=engine_responses
            )
            await self._trace_event(
                "tool_response",
                "fa->gemini",
                payload=self._safe_serialize(engine_responses),
            )
            return

        # TODO(andrew): Consider parallel tool execution and NON_BLOCKING tool calls.
        function_responses: list[FunctionResponse] = []
        for call in function_calls:
            call_id = call.id
            name = call.name
            args_raw = call.args
            if isinstance(args_raw, dict):
                args: dict[str, JsonValue] = {
                    str(key): self._safe_serialize(value)
                    for key, value in args_raw.items()
                }
            else:
                args = {}

            if not name:
                function_responses.append(
                    FunctionResponse(
                        id=call_id,
                        name="unknown",
                        response={"error": "Tool call missing name."},
                    )
                )
                continue

            await self._trace_event(
                "tool_call",
                "gemini->fa",
                tool_name=name,
                call_id=call_id,
                args=self._safe_serialize(args),
            )

            async def execute_call(
                current_call_id: str | None,
                current_name: str,
                current_args: dict[str, JsonValue],
            ) -> None:
                assert self.database_engine is not None
                assert self.processing_service is not None
                assert self.processing_service.tools_provider is not None
                db_context = Database(self.database_engine)
                exec_context = ToolExecutionContext(
                    interface_type="telephone",
                    conversation_id=self.conversation_id,
                    user_name=self.extension or "Caller",
                    user_id=None,
                    turn_id=current_call_id,
                    db_context=db_context,
                    chat_interface=None,
                    chat_interfaces=self.chat_interfaces,
                    confirmation_ui_managers=self.confirmation_ui_managers,
                    timezone=self.processing_service.service_config.timezone,
                    processing_profile_id=self.processing_service.service_config.id,
                    subconversation_id=None,
                    request_confirmation_callback=None,
                    processing_service=self.processing_service,
                    # The Live session picks no tier, so tools that call a
                    # model use the profile's default one.
                    llm_client=self.processing_service.llm_client,
                    clock=self.processing_service.clock,
                    plugins=self.processing_service.plugins,
                    event_sources=self.processing_service.event_sources,
                    indexing_source=(
                        cast(
                            "IndexingSource | None",
                            self.processing_service.event_sources.get("indexing"),
                        )
                        if self.processing_service.event_sources
                        else None
                    ),
                    attachment_registry=self.processing_service.attachment_registry,
                    tools_provider=self.processing_service.tools_provider,
                    calendar_config=self.processing_service.service_config.calendar_config,
                    visibility_grants=(
                        set(self.processing_service.service_config.visibility_grants)
                        if self.processing_service.service_config.visibility_grants
                        else None
                    ),
                    default_note_visibility_labels=(
                        self.processing_service.service_config.default_note_visibility_labels
                    ),
                    required_note_visibility_labels=(
                        self.processing_service.service_config.required_note_visibility_labels
                    ),
                    required_note_read_labels=(
                        self.processing_service.service_config.required_note_read_labels
                    ),
                    memory_read=self.processing_service.service_config.memory_read,
                    allowed_note_visibility_labels=(
                        self.processing_service.service_config.allowed_note_visibility_labels
                    ),
                    allow_wake_llm=(
                        self.processing_service.service_config.allow_wake_llm
                    ),
                    credential_resolvers=None,
                    api_backend=None,
                    taint_tracker=self._taint_tracker,
                )

                # Dispatch through the live view so `call_tool` resolves; the
                # context keeps the plain provider, because a script the model
                # starts must still see every tool policy allows.
                result = await execute_live_tool(
                    self.processing_service,
                    current_name,
                    current_args,
                    exec_context,
                    current_call_id,
                )

                if isinstance(result, ToolResult):
                    if result.data is not None:
                        response_payload: dict[str, JsonValue] = {
                            "output": self._safe_serialize(result.data)
                        }
                        if result.text:
                            response_payload["text"] = result.text
                    else:
                        response_payload = {"output": result.text or ""}
                else:
                    response_payload = {"output": self._safe_serialize(result)}

                function_responses.append(
                    FunctionResponse(
                        id=current_call_id,
                        name=current_name,
                        response=response_payload,
                    )
                )

            try:
                await execute_call(call_id, name, args)
            except Exception as e:
                logger.exception(f"Tool execution failed for '{name}': {e}")
                function_responses.append(
                    FunctionResponse(
                        id=call_id,
                        name=name,
                        response={"error": str(e)},
                    )
                )

        if function_responses:
            await self.gemini_session.send_tool_response(
                function_responses=function_responses
            )
            await self._trace_event(
                "tool_response",
                "fa->gemini",
                payload=self._safe_serialize(function_responses),
            )

    async def _save_call_transcript(self) -> None:
        """Save accumulated transcript segments as a note."""
        # Flush any remaining partial transcription buffers
        if self._caller_transcript_buf:
            remaining = "".join(self._caller_transcript_buf)
            if remaining:
                self._transcript_segments.append((
                    "Caller",
                    remaining,
                    time.time() - self._call_start_time,
                ))
            self._caller_transcript_buf.clear()
        if self._assistant_transcript_buf:
            remaining = "".join(self._assistant_transcript_buf)
            if remaining:
                self._transcript_segments.append((
                    "Assistant",
                    remaining,
                    time.time() - self._call_start_time,
                ))
            self._assistant_transcript_buf.clear()

        if not self._transcript_segments or self.database_engine is None:
            return

        async def save_transcript() -> None:
            assert self.database_engine is not None
            tz = (
                self.processing_service.service_config.timezone
                if self.processing_service
                else ZoneInfo("UTC")
            )
            call_time = datetime.fromtimestamp(self._call_start_time, tz=tz)
            iso_datetime = call_time.strftime("%Y-%m-%d %H:%M")
            ext_label = self.extension or "unknown"
            title = f"Call Transcript: {ext_label} - {iso_datetime}"

            lines: list[str] = []
            for speaker, text, offset_secs in self._transcript_segments:
                minutes = int(offset_secs) // 60
                seconds = int(offset_secs) % 60
                lines.append(f"[{minutes:02d}:{seconds:02d}] {speaker}: {text}")

            content = "\n".join(lines)

            if self.processing_service:
                # Internal system writer: apply the profile's default labels, but
                # do NOT enforce see-before-overwrite against the profile's read
                # grants (visibility_grants=None). A profile like telephone_external
                # labels transcripts outside its own grants, so enforcing the read
                # check here would reject overwriting its own transcript notes.
                cfg = self.processing_service.service_config
                write_policy = NoteWritePolicy(
                    visibility_grants=None,
                    default_labels=cfg.default_note_visibility_labels,
                    required_labels=None,
                    allowed_labels=None,
                )
                # Pass the labels explicitly: omitted visibility_labels means
                # "preserve existing" on an update, so a collision with an older
                # unlabeled transcript would otherwise stay default-visible
                # instead of being (re)stamped with the transcript label.
                transcript_labels = cfg.default_note_visibility_labels
            else:
                write_policy = NoteWritePolicy.UNCONSTRAINED
                transcript_labels = None

            db_context = Database(self.database_engine)
            await db_context.notes.add_or_update(
                title=title,
                content=content,
                include_in_prompt=False,
                visibility_labels=transcript_labels,
                write_policy=write_policy,
                # Authored by whoever was on the call; reference material only.
                provenance=NoteProvenanceStamp.external(
                    source_id=title,
                    reason="Call transcript authored by the call's participants.",
                ),
            )

            logger.info(
                f"Saved call transcript: {title} "
                f"({len(self._transcript_segments)} segments)"
            )

        try:
            await save_transcript()
        except Exception:
            logger.exception("Failed to save call transcript")

    async def _iter_gemini_messages(self) -> AsyncIterator[LiveServerMessage]:
        if not self.gemini_session:
            return

        while True:
            if self.websocket.client_state != WebSocketState.CONNECTED:
                return

            received_any = False
            async for response in self.gemini_session.receive():
                received_any = True
                yield response

            if not received_any:
                return


@asterisk_live_router.websocket("/asterisk/live")
async def asterisk_live_endpoint(
    websocket: WebSocket,
    client: Annotated[LiveAudioClient, Depends(get_live_audio_client)],
    token: Annotated[str | None, Query()] = None,
    extension: Annotated[str | None, Query()] = None,
    channel_id: Annotated[str | None, Query()] = None,
    profile: Annotated[str | None, Query()] = None,
) -> None:
    """
    WebSocket endpoint for Asterisk Live Audio.

    Authentication:
        - Set ASTERISK_SECRET_TOKEN env var to require token authentication
          (mandatory when JWT edge authentication is enabled)
        - Pass token as query parameter: ?token=<secret>
        - Set ASTERISK_ALLOWED_EXTENSIONS to restrict by extension (comma-separated)

    Query Parameters:
        - token: Authentication token (required if ASTERISK_SECRET_TOKEN is set)
        - extension: Caller's extension number (user identity)
        - channel_id: Asterisk channel ID (used as conversation ID for history)
        - profile: Processing service profile ID (default: "telephone").
          Use "telephone_external" for external/unknown callers.

    Example Asterisk Dialplan:
        Dial(WebSocket/host:8000/api/asterisk/live?token=${TOKEN}&extension=${CALLERID(num)}&channel_id=${CHANNEL})
        Dial(WebSocket/host:8000/api/asterisk/live?token=${TOKEN}&extension=${CALLERID(num)}&channel_id=${CHANNEL}&profile=telephone_external)
    """
    secret_token, allowed_extensions = get_asterisk_auth_config()
    jwt_service = getattr(websocket.app.state, "jwt_token_service", None)
    if getattr(jwt_service, "enabled", False) and not secret_token:
        logger.error(
            "Asterisk connection rejected: ASTERISK_SECRET_TOKEN is required "
            "when JWT edge authentication is enabled"
        )
        await websocket.close(code=1008, reason="Asterisk authentication required")
        return

    # Layer 1: Server authentication
    if secret_token and (not token or not secrets.compare_digest(token, secret_token)):
        logger.warning("Asterisk connection rejected: invalid or missing token")
        await websocket.close(code=1008, reason="Invalid token")
        return

    # Layer 2: Extension authorization (if allow-list configured)
    if allowed_extensions and extension not in allowed_extensions:
        logger.warning(
            f"Asterisk connection rejected: extension '{extension}' not in allowed list"
        )
        await websocket.close(code=1008, reason="Extension not authorized")
        return

    # Use channel_id as conversation_id for history, fall back to UUID
    conversation_id = channel_id or str(uuid.uuid4())

    logger.info(
        f"Asterisk connection authorized: extension={extension}, "
        f"channel={conversation_id}, profile={profile or 'telephone'}"
    )

    # Get Gemini Live configuration from app state
    gemini_live_config = get_gemini_live_config_from_app(websocket.app)

    # Get configuration from the requested profile (default: "telephone")
    profile_id = profile or "telephone"
    system_instruction = None
    tools: ToolListUnion | None = None
    telephone_service: ProcessingService | None = None

    async def load_profile_configuration() -> bool:
        nonlocal gemini_live_config, system_instruction, telephone_service, tools
        processing_services = getattr(websocket.app.state, "processing_services", {})
        telephone_service = processing_services.get(profile_id)

        if telephone_service and telephone_service.kind == "remote":
            logger.error(
                f"Profile '{profile_id}' is a remote profile, cannot use for telephony"
            )
            await websocket.close(
                code=1008,
                reason=f"Profile '{profile_id}' is a remote delegation-only profile",
            )
            return False

        if telephone_service:
            # Get system prompt
            prompts = telephone_service.service_config.prompts
            sys_prompt_template = prompts.get("system_prompt", "")
            if sys_prompt_template:
                system_instruction = sys_prompt_template
                from family_assistant.processing import (  # noqa: PLC0415
                    ProcessingService,
                )

                aggregated_context = ""
                if isinstance(telephone_service, ProcessingService):
                    addition = await telephone_service.delegation_catalog_addition(
                        only=(
                            telephone_service.app_config.gemini_live_config.tools.delegation_targets
                        )
                    )
                    if addition:
                        system_instruction = f"{system_instruction}\n\n{addition}"
                    if telephone_service.service_config.include_aggregated_context:
                        aggregated_context = (
                            await telephone_service.context_preparer.aggregate_context(
                                acting_user_id=None
                            )
                        )

                system_instruction = render_live_session_context(
                    local_now=telephone_service.local_now(),
                    aggregated_context=aggregated_context,
                    instruction=system_instruction,
                )

            # Get tools
            if telephone_service.tools_provider:
                # Import here to avoid hard dependency on google-genai at module level
                from family_assistant.llm.providers.google_genai_client import (  # noqa: PLC0415
                    convert_tools_to_genai_format,
                )

                # A Live session's declarations are fixed at setup, so on-demand
                # tools are reached through search_tools/call_tool instead of
                # being flattened into the list. A call has no confirmation UI,
                # so nothing gated on confirmation is advertised either.
                live_provider, tools_addition = await resolve_live_tools(
                    telephone_service, on_demand=gemini_live_config.tools.on_demand
                )
                raw_tools = await get_tool_definitions_for_advertisement(
                    live_provider, can_confirm=False
                )
                tools = cast("ToolListUnion", convert_tools_to_genai_format(raw_tools))
                if gemini_live_config.thinking.thinking_level is not None and tools:
                    tools = mark_tools_non_blocking(tools)
                logger.info(
                    f"Loaded {len(tools)} tools (Gemini format) for '{profile_id}' profile"
                )
                if tools_addition and system_instruction:
                    system_instruction = f"{system_instruction}\n\n{tools_addition}"

            # Override greeting WAV path if profile specifies one
            wav_path = telephone_service.service_config.greeting_wav_path
            if wav_path:
                gemini_live_config = gemini_live_config.model_copy(
                    update={
                        "greeting": gemini_live_config.greeting.model_copy(
                            update={"wav_path": wav_path}
                        )
                    }
                )
        else:
            if profile:
                logger.warning(
                    f"Asterisk connection rejected: profile '{profile_id}' not found"
                )
                await websocket.close(
                    code=1008, reason=f"Profile '{profile_id}' not found"
                )
                return False
            logger.warning(
                "Default 'telephone' profile not found, using unconfigured defaults"
            )

        return True

    try:
        if not await load_profile_configuration():
            return
    except Exception as e:
        # Continuing here would answer the call with whatever partial state had
        # been assigned -- typically no tools and no system prompt -- so the
        # caller talks to an assistant that silently cannot do anything. A
        # rejected call is a fault the operator can see. The profile-not-found
        # path above returns False instead of raising, so the deliberate
        # unconfigured-defaults fallback is unaffected.
        logger.exception(f"Error loading profile '{profile_id}' configuration: {e}")
        await websocket.close(
            code=1011, reason=f"Profile '{profile_id}' configuration failed to load"
        )
        return

    chat_interfaces = getattr(websocket.app.state, "chat_interfaces", None)
    confirmation_ui_managers = getattr(
        websocket.app.state,
        "confirmation_ui_managers",
        None,
    )
    handler = AsteriskLiveHandler(
        websocket,
        client,
        gemini_live_config=gemini_live_config,
        processing_service=telephone_service,
        extension=extension,
        conversation_id=conversation_id,
        system_instruction=system_instruction,
        tools=tools,
        chat_interfaces=chat_interfaces,
        confirmation_ui_managers=confirmation_ui_managers,
    )
    await handler.run()
