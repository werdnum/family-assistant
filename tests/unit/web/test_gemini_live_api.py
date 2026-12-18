from __future__ import annotations

# pylint: disable=no-name-in-module
import sys
import types
from typing import TYPE_CHECKING, Any, cast
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from family_assistant.config_loader import load_config
from family_assistant.config_models import AppConfig, ToolsConfig
from family_assistant.delegation_security import DelegationSecurityLevel
from family_assistant.llm import LLMOutput
from family_assistant.processing import ProcessingService, ProcessingServiceConfig
from family_assistant.storage.database import Database
from family_assistant.storage.repositories.voice_sessions import (
    system_instruction_sha256,
)
from family_assistant.tools.infrastructure import LocalToolsProvider
from family_assistant.tools.metadata import (
    ToolRegistration,
    ToolTag,
    make_local_tool_metadata,
)
from family_assistant.tools.on_demand import OnDemandToolsView
from family_assistant.web.models import GeminiLiveConfig
from family_assistant.web.routers.gemini_live_api import (
    VOICE_SILENCE_REMINDER_AFTER_SECONDS,
    VOICE_SILENCE_REMINDER_KEY,
    _convert_json_schema_type_to_gemini,  # noqa: PLC2701 - unit tests need direct access to internal helper
    _convert_properties_to_gemini,  # noqa: PLC2701 - unit tests need direct access to internal helper
    convert_tools_to_interactions_format,
    gemini_live_router,
)
from tests.mocks.mock_llm import RuleBasedMockLLMClient

if TYPE_CHECKING:
    from google.genai.types import HttpOptions
    from sqlalchemy.ext.asyncio import AsyncEngine

    from family_assistant.tools.types import (
        ToolDefinition,
        ToolExecutionContext,
        ToolResult,
    )


def test_convert_scalar_type_to_gemini() -> None:
    assert _convert_json_schema_type_to_gemini("string") == ("STRING", False)


def test_convert_nullable_list_type_to_gemini() -> None:
    assert _convert_json_schema_type_to_gemini(["string", "null"]) == ("STRING", True)


def test_convert_properties_marks_nullable_field() -> None:
    properties = {"note": {"type": ["string", "null"], "description": "Optional"}}

    converted = _convert_properties_to_gemini(properties)

    assert converted["note"]["type"] == "STRING"
    assert converted["note"]["nullable"] is True


def test_convert_properties_nullable_array_items() -> None:
    properties = {"tags": {"type": "array", "items": {"type": ["string", "null"]}}}

    converted = _convert_properties_to_gemini(properties)

    assert converted["tags"]["type"] == "ARRAY"
    assert converted["tags"]["items"]["type"] == "STRING"
    assert converted["tags"]["items"]["nullable"] is True


def test_convert_properties_non_nullable_field_omits_flag() -> None:
    properties = {"query": {"type": "string"}}

    converted = _convert_properties_to_gemini(properties)

    assert "nullable" not in converted["query"]


class VoiceModeStubToolsProvider:
    def __init__(self) -> None:
        self.calls: list[bool] = []

    async def get_tool_definitions(
        self,
        *,
        can_confirm: bool = True,
    ) -> list[ToolDefinition]:
        self.calls.append(can_confirm)
        tools: list[ToolDefinition] = [
            cast(
                "ToolDefinition",
                {
                    "type": "function",
                    "function": {
                        "name": "safe_tool",
                        "description": "Always allowed",
                        "parameters": {"type": "object", "properties": {}},
                    },
                },
            )
        ]
        if can_confirm:
            tools.append(
                cast(
                    "ToolDefinition",
                    {
                        "type": "function",
                        "function": {
                            "name": "confirm_tool",
                            "description": "Requires confirmation",
                            "parameters": {"type": "object", "properties": {}},
                        },
                    },
                )
            )
        return tools

    async def execute_tool(
        self,
        name: str,
        arguments: dict[str, object],
        context: ToolExecutionContext,
        call_id: str | None = None,
    ) -> str | ToolResult:
        return f"Executed {name}"

    async def close(self) -> None:
        return None


class _FakeAuthTokens:
    @staticmethod
    def create(*, config: dict[str, object]) -> types.SimpleNamespace:
        assert config["uses"] == 1
        return types.SimpleNamespace(name="ephemeral-token")


class _FakeInteractionAuthTokens:
    calls: list[dict[str, object]] = []

    @classmethod
    async def create(
        cls, interaction_id: str, **kwargs: object
    ) -> types.SimpleNamespace:
        cls.calls.append({"interaction_id": interaction_id, **kwargs})
        return types.SimpleNamespace(
            auth_token=f"auth_tokens/tok-{interaction_id}",
            expires_at="2026-12-18T05:30:00+00:00",
        )


class _FakeAioInteractions:
    create_calls: list[dict[str, object]] = []

    def __init__(self) -> None:
        self.auth_tokens = _FakeInteractionAuthTokens()

    @classmethod
    async def create(cls, **kwargs: object) -> types.SimpleNamespace:
        cls.create_calls.append(dict(kwargs))
        return types.SimpleNamespace(id=f"v1_inter_{len(cls.create_calls)}")


class _FakeGenAIClient:
    requested_api_versions: list[str | None] = []

    def __init__(self, *, api_key: str, http_options: HttpOptions) -> None:
        assert api_key == "test-api-key"
        assert http_options.api_version in {"v1alpha", "v1beta"}
        self.requested_api_versions.append(http_options.api_version)
        self.auth_tokens = _FakeAuthTokens()
        self.aio = types.SimpleNamespace(interactions=_FakeAioInteractions())


@pytest.mark.asyncio
async def test_ephemeral_token_uses_confirmation_aware_tool_advertisement(
    monkeypatch: pytest.MonkeyPatch,
    db_engine: AsyncEngine,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-api-key")

    fake_google = cast("Any", types.ModuleType("google"))
    fake_google.genai = types.SimpleNamespace(Client=_FakeGenAIClient)
    monkeypatch.setitem(sys.modules, "google", fake_google)

    tools_provider = VoiceModeStubToolsProvider()
    processing_service = ProcessingService(
        llm_client=RuleBasedMockLLMClient(
            rules=[],
            default_response=LLMOutput(content="ok", tool_calls=None),
        ),
        tools_provider=tools_provider,
        service_config=ProcessingServiceConfig(
            prompts={"system_prompt": "You are a voice assistant."},
            timezone=ZoneInfo("UTC"),
            history_compact_at_tokens=100_000,
            history_max_age_hours=1,
            tools_config=ToolsConfig(),
            delegation_security_level=DelegationSecurityLevel.CONFIRM,
            id="voice-profile",
        ),
        context_providers=[],
        server_url="http://testserver",
        app_config=AppConfig(),
    )

    app = FastAPI()
    app.include_router(gemini_live_router, prefix="/api")
    app.state.database_engine = db_engine
    app.state.processing_service = processing_service
    app.state.config = AppConfig()

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/gemini/ephemeral-token", json={})

    assert response.status_code == 200
    body = response.json()
    declarations = body["tools"][0]["functionDeclarations"]
    assert [declaration["name"] for declaration in declarations] == ["safe_tool"]
    assert tools_provider.calls == [False]
    # Tool calls are silent on the user's end, so voice opens with one short
    # acknowledgement -- and then stays quiet rather than narrating every step.
    instruction = body["system_instruction"]
    assert "say one short thing before you start" in instruction
    assert "Do NOT narrate each step" in instruction
    # Only the progress update in between waits on a reminder; the answer itself
    # must never be gated behind one that a quick lookup never earns.
    assert "Answering is never held back" in instruction
    # The model is told to wait to be told, and the client is served the same key
    # and threshold it is told to wait for.
    assert f"`{VOICE_SILENCE_REMINDER_KEY}`" in instruction
    assert body["voice_reminder_key"] == VOICE_SILENCE_REMINDER_KEY
    assert body["voice_reminder_after_seconds"] == VOICE_SILENCE_REMINDER_AFTER_SECONDS


class _RecordingContextProvider:
    """Records the acting user each context request is made for."""

    def __init__(self) -> None:
        self.acting_user_ids: list[str | None] = []

    @property
    def name(self) -> str:
        return "recording"

    async def get_context_fragments(self, acting_user_id: str | None) -> list[str]:
        self.acting_user_ids.append(acting_user_id)
        return ["Upcoming: dentist"]


@pytest.mark.asyncio
async def test_ephemeral_token_builds_context_for_the_signed_in_user(
    monkeypatch: pytest.MonkeyPatch,
    db_engine: AsyncEngine,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-api-key")
    fake_google = cast("Any", types.ModuleType("google"))
    fake_google.genai = types.SimpleNamespace(Client=_FakeGenAIClient)
    monkeypatch.setitem(sys.modules, "google", fake_google)

    context_provider = _RecordingContextProvider()
    processing_service = ProcessingService(
        llm_client=RuleBasedMockLLMClient(
            rules=[],
            default_response=LLMOutput(content="ok", tool_calls=None),
        ),
        tools_provider=VoiceModeStubToolsProvider(),
        service_config=ProcessingServiceConfig(
            prompts={"system_prompt": "You are a voice assistant."},
            timezone=ZoneInfo("UTC"),
            history_compact_at_tokens=100_000,
            history_max_age_hours=1,
            tools_config=ToolsConfig(),
            delegation_security_level=DelegationSecurityLevel.CONFIRM,
            id="voice-profile",
            include_aggregated_context=True,
        ),
        context_providers=[context_provider],
        server_url="http://testserver",
        app_config=AppConfig(),
    )
    app = FastAPI()
    app.include_router(gemini_live_router, prefix="/api")
    app.state.database_engine = db_engine
    app.state.processing_service = processing_service
    app.state.config = AppConfig()

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/gemini/ephemeral-token", json={})

    assert response.status_code == 200
    # Auth is disabled here, so the request resolves to the dev identity.
    assert context_provider.acting_user_ids == ["test_user"]


def _voice_processing_service(
    profile_id: str, voice_system_prompt: str | None = None
) -> ProcessingService:
    """A minimal live-capable service, identified only by its profile id."""
    return ProcessingService(
        llm_client=RuleBasedMockLLMClient(
            rules=[],
            default_response=LLMOutput(content="ok", tool_calls=None),
        ),
        tools_provider=VoiceModeStubToolsProvider(),
        service_config=ProcessingServiceConfig(
            prompts={
                "system_prompt": "You are a voice assistant.",
                **(
                    {"voice_system_prompt": voice_system_prompt}
                    if voice_system_prompt
                    else {}
                ),
            },
            timezone=ZoneInfo("UTC"),
            history_compact_at_tokens=100_000,
            history_max_age_hours=1,
            tools_config=ToolsConfig(),
            delegation_security_level=DelegationSecurityLevel.CONFIRM,
            id=profile_id,
        ),
        context_providers=[],
        server_url="http://testserver",
        app_config=AppConfig(),
    )


@pytest.mark.asyncio
async def test_profile_with_a_voice_prompt_uses_it_and_others_keep_their_own(
    monkeypatch: pytest.MonkeyPatch,
    db_engine: AsyncEngine,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-api-key")
    fake_google = cast("Any", types.ModuleType("google"))
    fake_google.genai = types.SimpleNamespace(Client=_FakeGenAIClient)
    monkeypatch.setitem(sys.modules, "google", fake_google)

    app = FastAPI()
    app.include_router(gemini_live_router, prefix="/api")
    app.state.database_engine = db_engine
    app.state.processing_service = _voice_processing_service(
        "default-profile", voice_system_prompt="On a call as {profile_id}."
    )
    app.state.processing_services = {
        "other-profile": _voice_processing_service("other-profile")
    }
    app.state.config = AppConfig()

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        default = await client.post("/api/gemini/ephemeral-token", json={})
        other = await client.post(
            "/api/gemini/ephemeral-token", json={"profile_id": "other-profile"}
        )

    default_instruction = default.json()["system_instruction"]
    assert "On a call as default-profile." in default_instruction
    assert "You are a voice assistant." not in default_instruction
    assert "You are a voice assistant." in other.json()["system_instruction"]


@pytest.mark.asyncio
async def test_voice_prompt_names_the_authenticated_user(
    monkeypatch: pytest.MonkeyPatch,
    db_engine: AsyncEngine,
) -> None:
    # The native app authenticates with a token and has no browser session, so
    # the name has to come from the authenticated user, not the session.
    monkeypatch.setenv("GEMINI_API_KEY", "test-api-key")
    fake_google = cast("Any", types.ModuleType("google"))
    fake_google.genai = types.SimpleNamespace(Client=_FakeGenAIClient)
    monkeypatch.setitem(sys.modules, "google", fake_google)

    app = FastAPI()
    app.include_router(gemini_live_router, prefix="/api")
    app.state.database_engine = db_engine
    app.state.processing_service = _voice_processing_service(
        "default-profile", voice_system_prompt="On a call with {user_name}."
    )
    app.state.config = AppConfig()

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/gemini/ephemeral-token", json={})

    assert "On a call with test_user." in response.json()["system_instruction"]


@pytest.mark.asyncio
async def test_ephemeral_token_reports_the_profile_it_resolved(
    monkeypatch: pytest.MonkeyPatch,
    db_engine: AsyncEngine,
) -> None:
    """The token names the profile whose prompt and tools it carries.

    The client has no other way to know: a request naming no profile, or one no
    profile answers to, silently lands on the default. It echoes this back when
    it saves the transcript, so the conversation is filed under the profile that
    actually held the call.
    """
    monkeypatch.setenv("GEMINI_API_KEY", "test-api-key")

    fake_google = cast("Any", types.ModuleType("google"))
    fake_google.genai = types.SimpleNamespace(Client=_FakeGenAIClient)
    monkeypatch.setitem(sys.modules, "google", fake_google)

    default_service = _voice_processing_service("default-profile")
    named_service = _voice_processing_service("named-profile")

    app = FastAPI()
    app.include_router(gemini_live_router, prefix="/api")
    app.state.database_engine = db_engine
    app.state.processing_service = default_service
    app.state.processing_services = {"named-profile": named_service}
    app.state.config = AppConfig()

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        omitted = await client.post("/api/gemini/ephemeral-token", json={})
        named = await client.post(
            "/api/gemini/ephemeral-token", json={"profile_id": "named-profile"}
        )
        unknown = await client.post(
            "/api/gemini/ephemeral-token", json={"profile_id": "no-such-profile"}
        )

    assert omitted.json()["profile_id"] == "default-profile"
    assert named.json()["profile_id"] == "named-profile"
    # An unknown profile falls back to the default, and says so rather than
    # echoing back a profile that never ran.
    assert unknown.json()["profile_id"] == "default-profile"


@pytest.mark.asyncio
async def test_ephemeral_token_records_the_setup_it_handed_out(
    monkeypatch: pytest.MonkeyPatch,
    db_engine: AsyncEngine,
) -> None:
    """A voice call can be investigated from what the server gave the client.

    The record holds the time line exactly as the instruction states it, and
    the instruction itself, under the id the client was given.
    """
    monkeypatch.setenv("GEMINI_API_KEY", "test-api-key")
    fake_google = cast("Any", types.ModuleType("google"))
    fake_google.genai = types.SimpleNamespace(Client=_FakeGenAIClient)
    monkeypatch.setitem(sys.modules, "google", fake_google)

    app = FastAPI()
    app.include_router(gemini_live_router, prefix="/api")
    app.state.database_engine = db_engine
    app.state.processing_service = _voice_processing_service("default-profile")
    app.state.config = AppConfig()

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/gemini/ephemeral-token", json={})

    body = response.json()
    record = await Database(db_engine).voice_sessions.get(body["voice_session_id"])
    assert record is not None
    assert record.user_id == "test_user"
    assert record.profile_id == "default-profile"
    assert record.model == body["model"]
    assert record.tool_names == ["safe_tool"]
    assert record.timezone == "UTC"
    assert record.live_config["vad"] == body["config"]["vad"]
    assert record.session_time_line is not None
    assert body["system_instruction"].startswith(record.session_time_line)
    assert record.system_instruction == body["system_instruction"]
    assert record.system_instruction_sha256 == system_instruction_sha256(
        body["system_instruction"]
    )


async def _live_noop_tool(**_kwargs: object) -> str:
    return "ok"


def _live_registration(name: str) -> ToolRegistration:
    return ToolRegistration(
        definition=cast(
            "ToolDefinition",
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": f"Description of {name}.",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
        ),
        implementation=_live_noop_tool,
        metadata=make_local_tool_metadata([
            ToolTag.READ_ONLY,
            ToolTag.OUTPUT_TRUSTED,
        ]),
    )


@pytest.mark.asyncio
async def test_ephemeral_token_declares_meta_tools_for_on_demand_tools(
    monkeypatch: pytest.MonkeyPatch,
    db_engine: AsyncEngine,
) -> None:
    """A live session cannot gain declarations later, so it gets the meta-tools.

    The on-demand tool is left out of the declaration list and named in the
    system instruction instead, which is the only place the model can learn it
    is worth a ``search_tools`` call.
    """
    monkeypatch.setenv("GEMINI_API_KEY", "test-api-key")

    fake_google = cast("Any", types.ModuleType("google"))
    fake_google.genai = types.SimpleNamespace(Client=_FakeGenAIClient)
    monkeypatch.setitem(sys.modules, "google", fake_google)

    tools_provider = LocalToolsProvider(
        registrations=[
            _live_registration("list_notes"),
            _live_registration("generate_image"),
        ]
    )
    processing_service = ProcessingService(
        llm_client=RuleBasedMockLLMClient(
            rules=[],
            default_response=LLMOutput(content="ok", tool_calls=None),
        ),
        tools_provider=tools_provider,
        service_config=ProcessingServiceConfig(
            prompts={"system_prompt": "You are a voice assistant."},
            timezone=ZoneInfo("UTC"),
            history_compact_at_tokens=100_000,
            history_max_age_hours=1,
            tools_config=ToolsConfig(),
            delegation_security_level=DelegationSecurityLevel.CONFIRM,
            id="voice-profile",
        ),
        context_providers=[],
        server_url="http://testserver",
        app_config=AppConfig(),
        on_demand_view=OnDemandToolsView(
            wrapped_provider=tools_provider,
            on_demand_tool_names={"generate_image"},
        ),
    )

    app = FastAPI()
    app.include_router(gemini_live_router, prefix="/api")
    app.state.database_engine = db_engine
    app.state.processing_service = processing_service
    app.state.config = AppConfig()

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/gemini/ephemeral-token", json={})

    assert response.status_code == 200
    body = response.json()
    declared = {
        declaration["name"] for declaration in body["tools"][0]["functionDeclarations"]
    }
    assert declared == {"list_notes", "search_tools", "call_tool"}
    assert "generate_image" in body["system_instruction"]


@pytest.mark.asyncio
async def test_voice_only_on_demand_tools_leave_chat_declarations_alone(
    monkeypatch: pytest.MonkeyPatch,
    db_engine: AsyncEngine,
) -> None:
    """A voice-only on-demand tool moves behind search_tools in the call only."""
    monkeypatch.setenv("GEMINI_API_KEY", "test-api-key")

    fake_google = cast("Any", types.ModuleType("google"))
    fake_google.genai = types.SimpleNamespace(Client=_FakeGenAIClient)
    monkeypatch.setitem(sys.modules, "google", fake_google)

    tools_provider = LocalToolsProvider(
        registrations=[
            _live_registration("list_notes"),
            _live_registration("gmail_search"),
            _live_registration("generate_image"),
        ]
    )
    on_demand_view = OnDemandToolsView(
        wrapped_provider=tools_provider,
        on_demand_tool_names={"generate_image"},
    )
    app_config = AppConfig.model_validate({
        "gemini_live_config": {"tools": {"on_demand_tools": ["gmail_search"]}}
    })
    processing_service = ProcessingService(
        llm_client=RuleBasedMockLLMClient(
            rules=[],
            default_response=LLMOutput(content="ok", tool_calls=None),
        ),
        tools_provider=tools_provider,
        service_config=ProcessingServiceConfig(
            prompts={"system_prompt": "You are a voice assistant."},
            timezone=ZoneInfo("UTC"),
            history_compact_at_tokens=100_000,
            history_max_age_hours=1,
            tools_config=ToolsConfig(),
            delegation_security_level=DelegationSecurityLevel.CONFIRM,
            id="voice-profile",
        ),
        context_providers=[],
        server_url="http://testserver",
        app_config=app_config,
        on_demand_view=on_demand_view,
    )

    app = FastAPI()
    app.include_router(gemini_live_router, prefix="/api")
    app.state.database_engine = db_engine
    app.state.processing_service = processing_service
    app.state.config = app_config

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/gemini/ephemeral-token", json={})

    body = response.json()
    declared = {
        declaration["name"] for declaration in body["tools"][0]["functionDeclarations"]
    }
    assert declared == {"list_notes", "search_tools", "call_tool"}
    assert "gmail_search" in body["system_instruction"]
    chat_visible = await on_demand_view.get_visible_definitions(can_confirm=True)
    assert {d["function"]["name"] for d in chat_visible.definitions} == {
        "list_notes",
        "gmail_search",
    }


@pytest.mark.asyncio
async def test_ephemeral_token_declares_everything_when_on_demand_is_off(
    monkeypatch: pytest.MonkeyPatch,
    db_engine: AsyncEngine,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-api-key")

    fake_google = cast("Any", types.ModuleType("google"))
    fake_google.genai = types.SimpleNamespace(Client=_FakeGenAIClient)
    monkeypatch.setitem(sys.modules, "google", fake_google)

    tools_provider = LocalToolsProvider(
        registrations=[
            _live_registration("list_notes"),
            _live_registration("generate_image"),
        ]
    )
    processing_service = ProcessingService(
        llm_client=RuleBasedMockLLMClient(
            rules=[],
            default_response=LLMOutput(content="ok", tool_calls=None),
        ),
        tools_provider=tools_provider,
        service_config=ProcessingServiceConfig(
            prompts={"system_prompt": "You are a voice assistant."},
            timezone=ZoneInfo("UTC"),
            history_compact_at_tokens=100_000,
            history_max_age_hours=1,
            tools_config=ToolsConfig(),
            delegation_security_level=DelegationSecurityLevel.CONFIRM,
            id="voice-profile",
        ),
        context_providers=[],
        server_url="http://testserver",
        app_config=AppConfig(),
        on_demand_view=OnDemandToolsView(
            wrapped_provider=tools_provider,
            on_demand_tool_names={"generate_image"},
        ),
    )

    app = FastAPI()
    app.include_router(gemini_live_router, prefix="/api")
    app.state.database_engine = db_engine
    app.state.processing_service = processing_service
    app.state.config = AppConfig.model_validate({
        "gemini_live_config": {"tools": {"on_demand": False}}
    })

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/api/gemini/ephemeral-token", json={})

    assert response.status_code == 200
    declared = {
        declaration["name"]
        for declaration in response.json()["tools"][0]["functionDeclarations"]
    }
    assert declared == {"list_notes", "generate_image"}


def test_client_config_carries_car_audio_vad_by_default() -> None:
    config = GeminiLiveConfig.from_dict(AppConfig().gemini_live_config.model_dump())

    assert config.vad.start_of_speech_sensitivity == "DEFAULT"
    assert config.car_audio_vad.start_of_speech_sensitivity == "START_SENSITIVITY_LOW"
    assert config.car_audio_vad.prefix_padding_ms == 300


def test_client_config_takes_operator_car_audio_vad() -> None:
    app_config = AppConfig.model_validate({
        "gemini_live_config": {
            "car_audio_vad": {
                "start_of_speech_sensitivity": "START_SENSITIVITY_HIGH",
                "silence_duration_ms": 900,
            }
        }
    })

    config = GeminiLiveConfig.from_dict(app_config.gemini_live_config.model_dump())

    assert config.car_audio_vad.start_of_speech_sensitivity == "START_SENSITIVITY_HIGH"
    assert config.car_audio_vad.silence_duration_ms == 900
    assert config.car_audio_vad.prefix_padding_ms is None


def test_client_config_carries_transcription_language_codes() -> None:
    app_config = AppConfig.model_validate({
        "gemini_live_config": {"transcription": {"language_codes": ["en-AU"]}}
    })

    config = GeminiLiveConfig.from_dict(app_config.gemini_live_config.model_dump())

    assert config.transcription.language_codes == ["en-AU"]


def test_client_config_carries_voice_language_code() -> None:
    app_config = AppConfig.model_validate({
        "gemini_live_config": {"voice": {"name": "Leda", "language_code": "en-AU"}}
    })

    config = GeminiLiveConfig.from_dict(app_config.gemini_live_config.model_dump())

    assert config.voice.name == "Leda"
    assert config.voice.language_code == "en-AU"


def test_client_config_carries_transcription_custom_vocabulary() -> None:
    app_config = AppConfig.model_validate({
        "gemini_live_config": {
            "transcription": {"custom_vocabulary": ["Teija", "Parramatta"]}
        }
    })

    config = GeminiLiveConfig.from_dict(app_config.gemini_live_config.model_dump())

    assert config.transcription.custom_vocabulary == ["Teija", "Parramatta"]


def test_transcription_custom_vocabulary_enforces_gemini_cap() -> None:
    with pytest.raises(ValueError, match="1000"):
        AppConfig.model_validate({
            "gemini_live_config": {
                "transcription": {
                    "custom_vocabulary": [f"term_{i}" for i in range(1001)]
                }
            }
        })


@pytest.mark.asyncio
async def test_ephemeral_token_negotiates_api_version_with_v1alpha_default(
    monkeypatch: pytest.MonkeyPatch,
    db_engine: AsyncEngine,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-api-key")
    _FakeGenAIClient.requested_api_versions.clear()

    fake_google = cast("Any", types.ModuleType("google"))
    fake_google.genai = types.SimpleNamespace(Client=_FakeGenAIClient)
    monkeypatch.setitem(sys.modules, "google", fake_google)

    processing_service = ProcessingService(
        llm_client=RuleBasedMockLLMClient(
            rules=[],
            default_response=LLMOutput(content="ok", tool_calls=None),
        ),
        tools_provider=VoiceModeStubToolsProvider(),
        service_config=ProcessingServiceConfig(
            prompts={"system_prompt": "You are a voice assistant."},
            timezone=ZoneInfo("UTC"),
            history_compact_at_tokens=100_000,
            history_max_age_hours=1,
            tools_config=ToolsConfig(),
            delegation_security_level=DelegationSecurityLevel.CONFIRM,
            id="voice-profile",
        ),
        context_providers=[],
        server_url="http://testserver",
        app_config=AppConfig(),
    )

    app = FastAPI()
    app.include_router(gemini_live_router, prefix="/api")
    app.state.database_engine = db_engine
    app.state.processing_service = processing_service
    app.state.config = AppConfig()

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        legacy = await client.post("/api/gemini/ephemeral-token", json={})
        modern = await client.post(
            "/api/gemini/ephemeral-token", json={"api_version": "v1beta"}
        )
        invalid = await client.post(
            "/api/gemini/ephemeral-token", json={"api_version": "v2"}
        )

    assert legacy.status_code == 200
    assert legacy.json()["api_version"] == "v1alpha"
    assert modern.status_code == 200
    assert modern.json()["api_version"] == "v1beta"
    assert invalid.status_code == 422
    assert _FakeGenAIClient.requested_api_versions == ["v1alpha", "v1beta"]


def test_default_voice_model_is_gemini_4_live() -> None:
    shipped = load_config(
        config_file_path="nonexistent-so-only-defaults.yaml",
        defaults_file_path="defaults.yaml",
        load_dotenv_file=False,
    )
    assert shipped.gemini_live_config.model == "gemini-4-live"
    assert AppConfig().gemini_live_config.model == "gemini-4-live"
    assert GeminiLiveConfig().model == "gemini-4-live"
    assert shipped.gemini_live_config.api_mode == "auto"
    assert shipped.gemini_live_config.resolved_api_mode() == "bidi"
    assert shipped.gemini_live_config.transport == "webrtc"


def test_live_api_mode_validation_and_resolution() -> None:
    duplex_auto = AppConfig.model_validate({
        "gemini_live_config": {"model": "gemini-live-duplex-1"}
    })
    assert duplex_auto.gemini_live_config.resolved_api_mode() == "interactions"

    live_interactions = AppConfig.model_validate({
        "gemini_live_config": {
            "model": "gemini-live-1",
            "api_mode": "interactions",
            "transport": "websocket",
        }
    })
    assert live_interactions.gemini_live_config.resolved_api_mode() == "interactions"
    assert live_interactions.gemini_live_config.transport == "websocket"

    with pytest.raises(ValueError, match="Live Interactions API"):
        AppConfig.model_validate({
            "gemini_live_config": {
                "model": "gemini-live-duplex-1",
                "api_mode": "bidi",
            }
        })

    with pytest.raises(ValueError, match="does not support"):
        AppConfig.model_validate({
            "gemini_live_config": {
                "model": "gemini-4-live",
                "api_mode": "interactions",
            }
        })


def test_convert_tools_to_interactions_format_normalizes_json_schema() -> None:
    converted = convert_tools_to_interactions_format(
        [
            {
                "type": "function",
                "function": {
                    "name": "get_weather",
                    "description": "Look up weather",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "city": {"type": ["string", "null"], "description": "City"},
                            "days": {"type": "integer"},
                        },
                        "required": ["city"],
                    },
                },
            }
        ],
        set(),
    )
    assert converted == [
        {
            "type": "function",
            "name": "get_weather",
            "description": "Look up weather",
            "parameters": {
                "type": "object",
                "properties": {
                    "city": {"type": "string", "description": "City"},
                    "days": {"type": "integer"},
                },
                "required": ["city"],
            },
        }
    ]


def test_thinking_level_normalizes_and_validates() -> None:
    app_config = AppConfig.model_validate({
        "gemini_live_config": {"thinking": {"thinking_level": "low"}}
    })

    config = GeminiLiveConfig.from_dict(app_config.gemini_live_config.model_dump())
    assert config.thinking.thinking_level == "LOW"

    with pytest.raises(ValueError):
        AppConfig.model_validate({
            "gemini_live_config": {"thinking": {"thinking_level": "EXTREME"}}
        })


@pytest.mark.asyncio
async def test_ephemeral_token_gates_thinking_level_and_non_blocking_on_client_capability(
    monkeypatch: pytest.MonkeyPatch,
    db_engine: AsyncEngine,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-api-key")

    fake_google = cast("Any", types.ModuleType("google"))
    fake_google.genai = types.SimpleNamespace(Client=_FakeGenAIClient)
    monkeypatch.setitem(sys.modules, "google", fake_google)

    configured = AppConfig.model_validate({
        "gemini_live_config": {"thinking": {"thinking_level": "LOW"}}
    })
    processing_service = ProcessingService(
        llm_client=RuleBasedMockLLMClient(
            rules=[],
            default_response=LLMOutput(content="ok", tool_calls=None),
        ),
        tools_provider=VoiceModeStubToolsProvider(),
        service_config=ProcessingServiceConfig(
            prompts={"system_prompt": "You are a voice assistant."},
            timezone=ZoneInfo("UTC"),
            history_compact_at_tokens=100_000,
            history_max_age_hours=1,
            tools_config=ToolsConfig(),
            delegation_security_level=DelegationSecurityLevel.CONFIRM,
            id="voice-profile",
        ),
        context_providers=[],
        server_url="http://testserver",
        app_config=configured,
    )

    app = FastAPI()
    app.include_router(gemini_live_router, prefix="/api")
    app.state.database_engine = db_engine
    app.state.processing_service = processing_service
    app.state.config = configured

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        legacy = await client.post("/api/gemini/ephemeral-token", json={})
        capable = await client.post(
            "/api/gemini/ephemeral-token",
            json={"api_version": "v1beta", "supports_non_blocking_tools": True},
        )

    assert legacy.status_code == 200
    legacy_body = legacy.json()
    assert legacy_body["config"]["thinking"]["thinking_level"] is None
    assert "behavior" not in legacy_body["tools"][0]["functionDeclarations"][0]

    assert capable.status_code == 200
    capable_body = capable.json()
    assert capable_body["config"]["thinking"]["thinking_level"] == "LOW"
    assert (
        capable_body["tools"][0]["functionDeclarations"][0]["behavior"]
        == "NON_BLOCKING"
    )

    # When thinking_level is unset, capable clients still receive default blocking tools.
    app.state.config = AppConfig()
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        default_mode = await client.post(
            "/api/gemini/ephemeral-token",
            json={"api_version": "v1beta", "supports_non_blocking_tools": True},
        )
    assert default_mode.status_code == 200
    default_body = default_mode.json()
    assert default_body["config"]["thinking"]["thinking_level"] is None
    assert "behavior" not in default_body["tools"][0]["functionDeclarations"][0]


@pytest.mark.asyncio
async def test_create_live_interaction_endpoint_for_live_1_and_duplex_1(
    monkeypatch: pytest.MonkeyPatch,
    db_engine: AsyncEngine,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-api-key")
    _FakeAioInteractions.create_calls.clear()
    _FakeInteractionAuthTokens.calls.clear()

    fake_google = cast("Any", types.ModuleType("google"))
    fake_google.genai = types.SimpleNamespace(Client=_FakeGenAIClient)
    monkeypatch.setitem(sys.modules, "google", fake_google)

    configured = AppConfig.model_validate({
        "gemini_live_config": {
            "model": "gemini-live-1",
            "api_mode": "interactions",
            "transport": "webrtc",
            "voice": {"name": "Leda", "language_code": "en-AU"},
            "thinking": {"thinking_level": "LOW"},
        }
    })
    processing_service = ProcessingService(
        llm_client=RuleBasedMockLLMClient(
            rules=[],
            default_response=LLMOutput(content="ok", tool_calls=None),
        ),
        tools_provider=VoiceModeStubToolsProvider(),
        service_config=ProcessingServiceConfig(
            prompts={"system_prompt": "You are a voice assistant."},
            timezone=ZoneInfo("UTC"),
            history_compact_at_tokens=100_000,
            history_max_age_hours=1,
            tools_config=ToolsConfig(),
            delegation_security_level=DelegationSecurityLevel.CONFIRM,
            id="voice-profile",
        ),
        context_providers=[],
        server_url="http://testserver",
        app_config=configured,
    )

    app = FastAPI()
    app.include_router(gemini_live_router, prefix="/api")
    app.state.database_engine = db_engine
    app.state.processing_service = processing_service
    app.state.config = configured

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        status_resp = await client.get("/api/gemini/status")
        live_1_resp = await client.post(
            "/api/gemini/live-interaction",
            json={"vad_profile": "car"},
        )
        duplex_resp = await client.post(
            "/api/gemini/live-interaction",
            json={"model": "gemini-live-duplex-1", "vad_profile": "car"},
        )

    assert status_resp.status_code == 200
    status_body = status_resp.json()
    assert status_body["api_mode"] == "interactions"
    assert status_body["transport"] == "webrtc"
    assert status_body["features"]["live_interactions"] is True

    assert live_1_resp.status_code == 200
    live_1_body = live_1_resp.json()
    assert live_1_body["interaction_id"] == "v1_inter_1"
    assert live_1_body["auth_token"] == "auth_tokens/tok-v1_inter_1"
    assert live_1_body["model"] == "gemini-live-1"
    assert live_1_body["is_duplex"] is False
    assert live_1_body["transport"] == "webrtc"

    assert duplex_resp.status_code == 200
    duplex_body = duplex_resp.json()
    assert duplex_body["interaction_id"] == "v1_inter_2"
    assert duplex_body["model"] == "gemini-live-duplex-1"
    assert duplex_body["is_duplex"] is True

    # Verify exact payloads sent to interactions.create
    assert len(_FakeAioInteractions.create_calls) == 2
    live_1_call = _FakeAioInteractions.create_calls[0]
    assert live_1_call["store"] is False
    assert live_1_call["model"] == "gemini-live-1"
    live_1_gen = cast("dict[str, Any]", live_1_call["generation_config"])
    assert live_1_gen["thinking_level"] == "low"
    assert live_1_gen["speech_config"] == [{"voice": "Leda", "language": "en-AU"}]
    assert live_1_gen["audio_config"] == {
        "start_of_speech_sensitivity": "low",
        "prefix_padding_ms": 300,
    }

    duplex_call = _FakeAioInteractions.create_calls[1]
    assert duplex_call["model"] == "gemini-live-duplex-1"
    duplex_gen = cast("dict[str, Any]", duplex_call["generation_config"])
    assert duplex_gen["thinking_level"] == "low"
    assert "audio_config" not in duplex_gen

    # Verify session records were persisted to voice_sessions.
    rec = await Database(db_engine).voice_sessions.get(duplex_body["voice_session_id"])
    assert rec is not None
    assert rec.model == "gemini-live-duplex-1"
