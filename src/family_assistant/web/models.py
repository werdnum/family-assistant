from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal, TypedDict

from pydantic import BaseModel, ConfigDict, Field, field_validator

from family_assistant.llm.messages import MessageAttachmentMetadata
from family_assistant.tools.display import ToolCallDisplay

if TYPE_CHECKING:
    from starlette.datastructures import State

    from family_assistant.config_models import AppConfig


class ChatAttachmentRequest(TypedDict, total=False):
    """Attachment data sent from the frontend in chat requests."""

    type: str
    content: str
    mime_type: str
    filename: str
    name: str


class ToolCallFunctionResponse(TypedDict):
    """Function details within a tool call response (OpenAI format)."""

    name: str
    arguments: str


class ToolCallResponseItem(TypedDict):
    """Tool call data included in chat API responses (OpenAI format)."""

    id: str
    type: str
    function: ToolCallFunctionResponse
    display: ToolCallDisplay


# --- Gemini Live Voice API Configuration Models ---
class GeminiLiveVoiceConfig(BaseModel):
    """Voice configuration for Gemini Live."""

    name: str = "Puck"
    language_code: str | None = None


class GeminiLiveSessionConfig(BaseModel):
    """Session limits for Gemini Live."""

    max_duration_minutes: int = 15


class GeminiLiveTranscriptionConfig(BaseModel):
    """Transcription settings for Gemini Live."""

    input_enabled: bool = True
    output_enabled: bool = True
    language_codes: list[str] = Field(default_factory=list)
    custom_vocabulary: list[str] = Field(default_factory=list, max_length=1000)


class GeminiLiveVADConfig(BaseModel):
    """Voice Activity Detection configuration for Gemini Live."""

    automatic: bool = True
    start_of_speech_sensitivity: str = "DEFAULT"
    end_of_speech_sensitivity: str = "DEFAULT"
    prefix_padding_ms: int | None = None
    silence_duration_ms: int | None = None


class GeminiLiveAffectiveDialogConfig(BaseModel):
    """Affective dialog configuration for Gemini Live."""

    enabled: bool = False


class GeminiLiveProactivityConfig(BaseModel):
    """Proactivity configuration for Gemini Live."""

    enabled: bool = False
    proactive_audio: bool = False


class GeminiLiveThinkingConfig(BaseModel):
    """Thinking configuration for Gemini Live."""

    include_thoughts: bool = False
    thinking_level: Literal["LOW", "MEDIUM", "HIGH"] | None = None

    @field_validator("thinking_level", mode="before")
    @classmethod
    def _normalize_thinking_level(cls, value: object) -> object:
        if isinstance(value, str):
            stripped = value.strip()
            return stripped.upper() if stripped else None
        return value


class GeminiLiveGreetingConfig(BaseModel):
    """Configuration for pre-recorded greeting played on call answer."""

    enabled: bool = True
    wav_path: str | None = None


class GeminiLiveToolsConfig(BaseModel):
    """How a Live session reaches the profile's tools."""

    on_demand: bool = True


class GeminiLiveConfig(BaseModel):
    """Full Gemini Live Voice API configuration."""

    model: str = "gemini-4-live"
    tools: GeminiLiveToolsConfig = GeminiLiveToolsConfig()
    voice: GeminiLiveVoiceConfig = GeminiLiveVoiceConfig()
    session: GeminiLiveSessionConfig = GeminiLiveSessionConfig()
    transcription: GeminiLiveTranscriptionConfig = GeminiLiveTranscriptionConfig()
    vad: GeminiLiveVADConfig = GeminiLiveVADConfig()
    car_audio_vad: GeminiLiveVADConfig = GeminiLiveVADConfig(
        start_of_speech_sensitivity="START_SENSITIVITY_LOW", prefix_padding_ms=300
    )
    affective_dialog: GeminiLiveAffectiveDialogConfig = (
        GeminiLiveAffectiveDialogConfig()
    )
    proactivity: GeminiLiveProactivityConfig = GeminiLiveProactivityConfig()
    thinking: GeminiLiveThinkingConfig = GeminiLiveThinkingConfig()
    greeting: GeminiLiveGreetingConfig = GeminiLiveGreetingConfig()

    @classmethod
    # ast-grep-ignore: no-dict-any - Config dict from YAML has dynamic nested structure
    def from_dict(cls, config_dict: dict[str, Any]) -> "GeminiLiveConfig":
        """Create a GeminiLiveConfig from a dictionary (e.g., from config.yaml)."""
        return cls(
            model=config_dict.get("model", cls.model_fields["model"].default),
            tools=GeminiLiveToolsConfig(**config_dict.get("tools", {})),
            voice=GeminiLiveVoiceConfig(**config_dict.get("voice", {})),
            session=GeminiLiveSessionConfig(**config_dict.get("session", {})),
            transcription=GeminiLiveTranscriptionConfig(
                **config_dict.get("transcription", {})
            ),
            vad=GeminiLiveVADConfig(**config_dict.get("vad", {})),
            car_audio_vad=(
                GeminiLiveVADConfig(**config_dict["car_audio_vad"])
                if "car_audio_vad" in config_dict
                else cls.model_fields["car_audio_vad"].default
            ),
            affective_dialog=GeminiLiveAffectiveDialogConfig(
                **config_dict.get("affective_dialog", {})
            ),
            proactivity=GeminiLiveProactivityConfig(
                **config_dict.get("proactivity", {})
            ),
            thinking=GeminiLiveThinkingConfig(**config_dict.get("thinking", {})),
            greeting=GeminiLiveGreetingConfig(**config_dict.get("greeting", {})),
        )

    @classmethod
    def from_app_state(
        cls,
        app_state: "State",
    ) -> "GeminiLiveConfig":
        """Get the Gemini Live configuration from app state.

        This is a convenience method to avoid duplicating config retrieval logic.
        """
        config: AppConfig | None = getattr(app_state, "config", None)
        if config is None:
            return cls.from_dict({})
        # Access gemini_live_config attribute from AppConfig
        gemini_live_config = config.gemini_live_config
        return cls.from_dict(gemini_live_config.model_dump())

    @classmethod
    def from_app_state_with_telephone_overrides(
        cls,
        app_state: "State",
    ) -> "GeminiLiveConfig":
        """Get the Gemini Live configuration with telephone-specific overrides applied.

        This loads the base configuration and then applies any overrides from the
        'telephone_overrides' section. Telephone audio has different characteristics
        (narrowband, potential noise) that may require different VAD settings.
        """
        app_config: AppConfig | None = getattr(app_state, "config", None)
        if app_config is None:
            return cls.from_dict({})

        gemini_live_config = app_config.gemini_live_config
        gemini_live_config_dict = gemini_live_config.model_dump()

        # Start with base config
        base_config = cls.from_dict(gemini_live_config_dict)

        # Apply telephone-specific overrides if present
        overrides = gemini_live_config_dict.get("telephone_overrides", {})
        if overrides:
            # Deep merge VAD overrides
            if "vad" in overrides:
                vad_dict = base_config.vad.model_dump()
                for key, value in overrides["vad"].items():
                    if value is not None:
                        vad_dict[key] = value
                base_config = base_config.model_copy(
                    update={"vad": GeminiLiveVADConfig(**vad_dict)}
                )

            # Add other override sections as needed (voice, session, etc.)
            if "voice" in overrides:
                voice_dict = base_config.voice.model_dump()
                for key, value in overrides["voice"].items():
                    if value is not None:
                        voice_dict[key] = value
                base_config = base_config.model_copy(
                    update={"voice": GeminiLiveVoiceConfig(**voice_dict)}
                )

            if "greeting" in overrides:
                greeting_dict = base_config.greeting.model_dump()
                for key, value in overrides["greeting"].items():
                    if value is not None:
                        greeting_dict[key] = value
                base_config = base_config.model_copy(
                    update={"greeting": GeminiLiveGreetingConfig(**greeting_dict)}
                )

        return base_config


# --- Pydantic model for search results (optional but good practice) ---
class SearchResultItem(BaseModel):
    embedding_id: int
    document_id: int
    title: str | None
    source_type: str
    source_id: str | None = None
    source_uri: str | None = None
    created_at: datetime | None
    embedding_type: str
    embedding_source_content: str | None
    chunk_index: int | None = None
    # ast-grep-ignore: no-dict-any - Document metadata has dynamic structure varying by source type
    doc_metadata: dict[str, Any] | None = None
    distance: float | None = None
    fts_score: float | None = None
    rrf_score: float | None = None

    model_config = ConfigDict(from_attributes=True)


# --- Pydantic model for API response ---
class DocumentUploadResponse(BaseModel):
    message: str
    document_id: int
    task_enqueued: bool


# --- API Token Models ---
class ApiTokenCreateRequest(BaseModel):
    name: str
    expires_at: str | None = (
        None  # ISO 8601 format string, e.g., "YYYY-MM-DDTHH:MM:SSZ"
    )


class ApiTokenCreateResponse(BaseModel):
    id: int
    name: str
    full_token: str  # The full, unhashed token (prefix + secret)
    prefix: str
    user_identifier: str
    created_at: datetime
    expires_at: datetime | None = None
    is_revoked: bool
    last_used_at: datetime | None = None


# --- API Chat Models ---
class ChatPromptRequest(BaseModel):
    prompt: str
    conversation_id: str | None = None
    profile_id: str | None = None  # Added to specify processing profile
    interface_type: str | None = None  # Interface type (e.g., 'web', 'api', 'mobile')
    attachments: list[ChatAttachmentRequest] | None = None
    turn_id: str | None = Field(
        default=None,
        description=(
            "Optional client-supplied UUIDv4 for idempotency. Retrying "
            "/send_message with the same turn_id returns the existing reply "
            "instead of re-driving the LLM."
        ),
    )
    model_tier: str | None = Field(
        default=None,
        description=(
            "Optional model tier to run this request on, from the profile's "
            "model_tiers. Omit to use the profile's default. A tier the profile "
            "does not accept is a 400."
        ),
    )


class VoiceSessionTurn(BaseModel):
    """One spoken line or tool event from a voice session."""

    role: Literal["user", "assistant", "tool_call", "tool"]
    text: str = ""
    timestamp: datetime | None = None
    tool_call_id: str | None = None
    tool_name: str | None = None
    tool_arguments: dict[str, object] | None = None
    interrupted: bool = Field(
        default=False,
        description=(
            "On an assistant line: the user talked over it, so ``text`` is only "
            "what had been spoken when the model was interrupted."
        ),
    )


class VoiceSessionOutcomeReport(BaseModel):
    """What the client saw of how a voice call went, beyond its transcript."""

    gemini_session_id: str | None = Field(
        default=None,
        max_length=255,
        description="The session id Gemini reported in setupComplete.",
    )
    reported_model_version: str | None = Field(
        default=None,
        max_length=255,
        description="The model version Gemini reported, if it reported one.",
    )
    end_reason: str | None = Field(
        default=None,
        max_length=64,
        description=(
            "Why the call ended, e.g. user_ended, server_closed, session_timeout, failed."
        ),
    )
    go_away_time_left: str | None = Field(
        default=None,
        max_length=64,
        description="timeLeft from Gemini's goAway warning, if one arrived.",
    )


class VoiceSessionRequest(BaseModel):
    """Persist a completed voice session in Chat history."""

    conversation_id: str | None = Field(
        default=None,
        description="Client-supplied conversation id. Generated when omitted.",
    )
    turns: list[VoiceSessionTurn]
    client_saved_at: datetime | None = None
    profile_id: str | None = Field(
        default=None,
        description=(
            "The profile the voice session ran under, as returned by "
            "/api/gemini/ephemeral-token. Omit to record the session against the "
            "default profile, which is what an omitted profile resolves to there."
        ),
    )
    voice_session_id: str | None = Field(
        default=None,
        max_length=36,
        description=(
            "The voice_session_id /api/gemini/ephemeral-token issued for this "
            "call. Links the transcript to the call's setup record."
        ),
    )
    outcome: VoiceSessionOutcomeReport | None = None


class VoiceSessionResponse(BaseModel):
    """Result of persisting a voice session."""

    conversation_id: str
    message_count: int


class ChatMessageResponse(BaseModel):
    reply: str  # Back to original field name to minimize disruption
    conversation_id: str
    turn_id: str
    attachments: list[MessageAttachmentMetadata] | None = None  # Add attachments field
    tool_calls: list[ToolCallResponseItem] | None = None
    already_complete: bool = Field(
        default=False,
        description=(
            "True when the reply was served from an existing turn (idempotent "
            "retry) rather than freshly generated."
        ),
    )


# --- App Auth / Token Exchange Models ---
class CodeExchangeRequest(BaseModel):
    code: str
    code_verifier: str


class CodeExchangeResponse(BaseModel):
    api_token: str
    refresh_token: str
    expires_in: int  # seconds


class RefreshTokenRequest(BaseModel):
    refresh_token: str


class OpaqueTokenExchangeRequest(BaseModel):
    """An opaque API token to upgrade to a short-lived signed JWT."""

    token: str


class RefreshTokenResponse(BaseModel):
    api_token: str
    expires_in: int  # seconds


class TokenSessionResponse(BaseModel):
    ok: bool


class WebhookEventPayload(BaseModel):
    """Payload for generic webhook events."""

    model_config = ConfigDict(extra="allow")

    event_type: str | None = Field(
        default=None,
        description="Type/category of the event (e.g., 'alert', 'build'). "
        "Can also be provided via query parameter.",
    )
    source: str | None = Field(
        default=None,
        description="Identifier for the event source (e.g., 'grafana', 'github')",
    )
    title: str | None = Field(default=None, description="Human-readable event title")
    message: str | None = Field(default=None, description="Detailed event message")
    severity: str | None = Field(
        default=None, description="Severity level (e.g., 'info', 'warning', 'critical')"
    )
    # ast-grep-ignore: no-dict-any - Webhook data field intentionally accepts arbitrary structure from external sources
    data: dict[str, Any] | None = Field(
        default=None, description="Additional event-specific data"
    )
