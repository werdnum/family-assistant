"""Storage for what each native voice call was set up with and how it ended.

A voice call runs directly between the client and Gemini Live, so the server
sees only the ephemeral token it issued, the tool calls the client relays and
the transcript saved afterwards. One row per issued token records the setup the
server handed out, under an id the client attaches to its telemetry, tool calls
and transcript, so a call can be investigated from one place. The full system
instruction is kept only briefly (see ``VoiceSessionsRepository``); its hash
stays. See docs/design/voice-session-diagnostics.md.
"""

from sqlalchemy import JSON, Column, DateTime, String, Table, Text
from sqlalchemy.dialects import postgresql

from family_assistant.storage.base import metadata

_JSON = JSON().with_variant(postgresql.JSONB(astext_type=Text()), "postgresql")

voice_sessions_table = Table(
    "voice_sessions",
    metadata,
    Column("id", String(36), primary_key=True),
    Column("user_id", String(255), nullable=False, index=True),
    Column("profile_id", String(255), nullable=False),
    Column("model", String(255), nullable=False),
    # The GeminiLiveConfig the client was given: generation, VAD and
    # transcription settings.
    Column("live_config", _JSON, nullable=False),
    Column("tool_names", _JSON, nullable=False),
    # The "Session started at" value the instruction carries, verbatim; null
    # when the instruction fell back to the generic prompt, which has none.
    Column("session_time_line", String(255), nullable=True),
    Column("timezone", String(64), nullable=False),
    Column("system_instruction_sha256", String(64), nullable=False),
    Column("system_instruction", Text, nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False, index=True),
    # Filled from the first tool call or the transcript save, whichever comes
    # first. The transcript is stored under this conversation.
    Column("conversation_id", String(255), nullable=True, index=True),
    # Reported by the client when it saves the transcript.
    Column("gemini_session_id", String(255), nullable=True),
    Column("reported_model_version", String(255), nullable=True),
    Column("end_reason", String(64), nullable=True),
    Column("go_away_time_left", String(64), nullable=True),
    Column("interrupted_turns", _JSON, nullable=True),
    Column("ended_at", DateTime(timezone=True), nullable=True),
)
