"""
Pydantic models for LLM messages.

This module defines typed message classes that replace the previous dict[str, Any] approach.
Each message type has a specific structure enforced by Pydantic validation.

The message types mirror the common structure used by LLM providers (OpenAI, Google, Anthropic)
while adding type safety and runtime validation.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import (
    datetime,  # noqa: TC003  # Pydantic needs runtime import for field validation
)
from typing import Any, Literal, NotRequired, Required, TypedDict

from pydantic import BaseModel, ConfigDict, Field, field_validator

from family_assistant.llm.google_types import GeminiProviderMetadata
from family_assistant.security.taint import (
    TaintMetadata,
    TurnTaintState,
    floor_machine_authored_metadata,
)
from family_assistant.tools.types import (  # noqa: TC001  # Pydantic needs runtime import for field validation
    ToolAttachment,
    ToolResult,
)

from .content_parts import (
    AttachmentContentPartDict,
    ContentPartDict,
    FileContentPartDict,
    ImageUrlContentPartDict,
    TextContentPartDict,
    attachment_content,
    image_url_content,
    text_content,
)
from .tool_call import (
    ToolCallItem,  # noqa: TC001  # Pydantic needs runtime import for field validation
)


class ProviderMetadataDict(TypedDict, total=False):
    """Serialized provider metadata structure."""

    provider: Required[str]
    thought_signature: NotRequired[str]


class ToolAttachmentMetadata(TypedDict, total=False):
    """Serialized attachment metadata stored with tool messages."""

    type: Required[str]
    mime_type: Required[str | None]
    description: Required[str | None]
    attachment_id: Required[str | None]
    url: NotRequired[str | None]
    content_url: NotRequired[str | None]
    size: NotRequired[int | None]


class MessageAttachmentMetadata(TypedDict, total=False):
    """Attachment metadata stored alongside messages in the history table.

    Covers tool result attachments, user upload references, and attachment references.
    All fields except `type` are optional to support different attachment sources.
    """

    type: Required[str]
    attachment_id: str | None
    mime_type: str | None
    description: str | None
    url: str | None
    content_url: str | None
    size: int | None
    filename: str | None


class MessageReasoningInfo(TypedDict, total=False):
    """Per-call metadata stored alongside a message.

    Despite the name, this is what is known about the LLM call that produced
    the message: token usage, how long it took and which model served it, or
    provenance when a message was sent on behalf of another turn.

    Prompt-cache accounting differs by provider, so ``prompt_tokens`` is not a
    common denominator for a cache hit rate:

    - Anthropic reports uncached, cache-read, and cache-write tokens as three
      disjoint buckets. ``prompt_tokens`` holds only the uncached remainder, so
      the full prompt is
      ``prompt_tokens + cached_prompt_tokens + cache_write_tokens``.
    - OpenAI and Google report the full prompt in ``prompt_tokens``, with
      ``cached_prompt_tokens`` as a subset of it rather than an extra bucket.
      OpenAI's Responses API also reports ``cache_write_tokens``, likewise a
      subset; Chat Completions and Google do not report one at all.

    Compute a hit rate against the reconstructed prompt total rather than
    against ``prompt_tokens`` directly.
    """

    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    reasoning_tokens: int
    cached_prompt_tokens: int
    cache_write_tokens: int
    cache_write_1h_tokens: int
    """The part of ``cache_write_tokens`` written with a one-hour lifetime,
    where the provider reports the split. Anthropic bills these at twice the
    input price against 1.25x for the default five minutes, so the two cannot
    share a price."""
    service_tier: str
    """The price class the provider says it served the request at
    (``standard``, ``flex``, ``priority``...), where it reports one: OpenAI
    in the response, Gemini as the usage metadata's traffic type."""
    cache_miss_reason: str
    """Where this request's prompt diverged from the previous request in the
    conversation, as the provider diagnosed it (Anthropic: ``system_changed``,
    ``tools_changed``, ``messages_changed``, ``model_changed``, or a reason no
    comparison was made). Absent when the provider found no divergence or was
    not asked."""
    cache_missed_input_tokens: int
    """The provider's estimate of the prompt tokens after that divergence --
    how much cacheable prefix the change cost."""
    tool_use_tokens: int
    """Tokens the provider spent running a server-side tool on its own -- code
    execution, search grounding. Reported by Gemini apart from the prompt and
    the candidates, so it is a bucket of its own rather than a subset."""
    image_input_tokens: int
    """Prompt tokens that were image rather than text, where the provider
    reports the split. A subset of ``prompt_tokens``, broken out because the
    two are priced differently -- OpenAI's image models bill image input above
    text input, so an aggregate cannot be costed from one price."""
    image_output_tokens: int
    """Generated tokens that were image rather than text, where the provider
    reports the split. A subset of ``completion_tokens``, and priced well above
    text output on the models that emit both, so the two cannot share a
    price."""
    cached_image_tokens: int
    """Image prompt tokens that were served from the cache, where the provider
    reports the split. The overlap between ``cached_prompt_tokens`` and
    ``image_input_tokens``, recorded so the exported buckets can stay disjoint
    rather than counting these tokens under both."""
    source_turn_id: str | None
    tool_name: str
    thought_summaries: list[dict[str, str | int]]

    # How the call went, as against what it consumed. Stamped by
    # LLMCallTelemetry so that the row persisted for a reply says not only what
    # it cost but how long it took and which model actually served it.
    duration_ms: float
    """Wall-clock for the provider call behind this message."""
    time_to_first_output_ms: float
    """Until the first streamed token. Absent on a non-streamed call, where it
    could only equal the duration."""
    resolved_model: str
    """The model the provider reported serving, which an alias or provider-side
    routing can make different from the one configured."""
    finish_reason: str
    """Why the provider stopped."""
    provider: str
    """Which provider served it."""
    request_id: str
    """Joins this message to its diagnostics ring-buffer record and to the
    ``llm.request.id`` span attribute."""
    response_id: str
    """The provider's own id for the response -- OpenRouter's ``gen-...``
    generation id, Anthropic's message id. What the call is found by in the
    provider's logs and billing."""
    model_tier: str
    """The model tier this call ran at. Absent on a profile pinned to an inline
    model, which has no tier to name."""
    model_tier_source: str
    """Who chose that tier: ``user``, ``model``, ``auto``, ``experiment``, or
    ``default`` for the profile's own. What was resolved and who asked for it are separate
    questions -- the same models can be reached by either."""
    model_tier_requested: str
    """The tier that was actually asked for, where one was. Absent when nobody
    asked, which is what distinguishes a default from a selection that happened
    to name the default."""
    model_tier_routing_outcome: str
    """How the Auto classifier's call went: ``decided``, ``timeout``,
    ``invalid`` or ``error``. Absent on a run that was not routed, which is
    every run on a profile that selects its tier explicitly. Recorded apart
    from the resolved tier so a classifier outage is visible rather than
    reading as a run of confident decisions."""
    model_tier_would_choose: str
    """The tier Auto would have used, on a shadow-mode run that executed at the
    profile's configured tier anyway. This is the evaluation record: comparing
    it against what the run actually did is how Auto is judged before it is
    trusted to decide."""
    model_tier_probabilities: dict[str, float]
    """The Auto classifier's probability for each tier, on a routed run whose
    classifier gives one (Jev). What a confidence threshold is tuned on."""
    model_tier_classifier_model: str
    """Which model made the routing decision on this row. Recorded here and not
    only on the trace span because the evaluation dataset is this column and
    traces expire: a decision whose classifier is unidentifiable cannot be
    re-judged after the classifier has been changed."""
    experiment_id: str
    """The live experiment that assigned this row's tier, when
    ``model_tier_source`` is ``experiment``."""
    experiment_arm: str
    """The experiment arm this row ran on: the tier the experiment chose."""


# Providers that report cache reads and writes as buckets apart from
# ``prompt_tokens`` (see MessageReasoningInfo): Anthropic's API, and Claude
# Code, which reports Anthropic's usage.
_DISJOINT_CACHE_BUCKET_PROVIDERS = frozenset({"anthropic", "claude_agent_sdk"})


def full_prompt_tokens(info: MessageReasoningInfo) -> int | None:
    """The whole prompt a call sent, in the provider's tokens, if it said."""
    if "prompt_tokens" not in info:
        return None
    prompt = info["prompt_tokens"]
    if info.get("provider") in _DISJOINT_CACHE_BUCKET_PROVIDERS:
        return (
            prompt
            + info.get("cached_prompt_tokens", 0)
            + info.get("cache_write_tokens", 0)
        )
    return prompt


# Re-export content part types and helpers for backward compatibility
__all__ = [
    "AttachmentContentPartDict",
    "ContentPartDict",
    "FileContentPartDict",
    "ImageUrlContentPartDict",
    "TextContentPartDict",
    "attachment_content",
    "image_url_content",
    "text_content",
]

# ===== Content Parts =====


class TextContentPart(BaseModel):
    """Text content in a multimodal message."""

    type: Literal["text"]
    text: str

    model_config = ConfigDict(extra="forbid")


class ImageUrlContentPart(BaseModel):
    """Image URL content in a multimodal message."""

    type: Literal["image_url"]
    # ast-grep-ignore: no-dict-any - OpenAI API compatibility
    image_url: dict[str, str]  # {"url": str}
    # The attachment this part was resolved from, where it came from one. The
    # bytes are inlined as a data URI above, which loses the identity a provider
    # needs to say anything useful about a file it cannot read -- naming the
    # attachment is what lets the model hand it to a model that can. Optional
    # because parts also arrive from callers with no attachment behind them, and
    # because history persisted before this field must still load.
    attachment_id: str | None = None

    model_config = ConfigDict(extra="forbid")


class AttachmentContentPart(BaseModel):
    """
    Attachment reference in a message (internal only, converted before LLM).

    This is used for messages with file attachments that need to be processed
    before being sent to the LLM (e.g., converted to inline data or text).
    """

    type: Literal["attachment"]
    attachment_id: str

    model_config = ConfigDict(extra="forbid")


class FileContentPart(BaseModel):
    """
    File placeholder in a message (mock/testing only).

    This is used by mock LLM implementations to represent file references
    that would normally be handled by real LLM clients.
    """

    type: Literal["file_placeholder"]
    # ast-grep-ignore: no-dict-any - Dynamic file reference structure
    file_reference: dict[str, Any]

    model_config = ConfigDict(extra="forbid")


ContentPart = (
    TextContentPart | ImageUrlContentPart | AttachmentContentPart | FileContentPart
)


# ===== Message Types =====


class UserMessage(BaseModel):
    """Message from the user to the LLM."""

    role: Literal["user"] = "user"
    content: str | list[ContentPart]
    taint_metadata: TaintMetadata | None = None
    authorship_taint_metadata: TaintMetadata | None = Field(default=None, exclude=True)
    """The trigger's own provenance when this message is persisted as a user row."""

    @classmethod
    def from_trusted_user(cls, *, content: str | list[ContentPart]) -> UserMessage:
        """Build a message explicitly attributed to an authenticated household member."""
        return cls(
            content=content,
            authorship_taint_metadata=TurnTaintState.empty().to_metadata(),
        )

    # Optional: For provider-specific pre-converted format (e.g., Google GenAI)
    # Excluded from serialization as it's only used during provider conversion
    parts: list[Any] | None = Field(default=None, exclude=True)

    sent_at: datetime | None = Field(default=None, exclude=True)
    """When the stored row was written, for messages read back from history.

    History formatting renders it into the message the model sees, which is how
    the model knows the time: the newest message's stamp is the current time, and
    every stamp is reproduced identically on later turns because it comes from
    the row rather than from the clock. None for messages that were never
    persisted.
    """

    is_turn_scaffolding: bool = Field(default=False, exclude=True)
    """Whether this message is machinery for the current request, not conversation content.

    Set on synthetic user messages the system appends to steer a single request,
    such as the final-iteration instruction.
    Code that reasons about what the *user* said has to skip them: scanning back
    for "the original user query" would otherwise match the scaffolding, empty-input
    validation would never fire, and turn-based context pruning would count each as
    a turn.

    ``exclude`` keeps the flag out of serialized forms, since it is per-request
    state with no meaning in a stored row. It is not what keeps these messages out
    of the database -- ``MessageHistoryRepository.add_message`` reads fields off
    the model rather than serializing it. What keeps them out is that the loop
    never yields them as messages to save.
    """

    model_config = ConfigDict(extra="forbid")


def is_turn_scaffolding(message: LLMMessage) -> bool:
    """Whether *message* is machinery for the current request, not conversation content.

    True for the synthetic user messages the system appends to steer a single
    request, such as the final-iteration instruction.
    Code that reasons about what the user actually said, that splits the history
    into turns, or that validates the user's input has to skip them.

    Lives here rather than beside its callers so the provider layer can reach it:
    ``processing`` imports ``llm``, not the other way round.
    """
    return isinstance(message, UserMessage) and message.is_turn_scaffolding


class AssistantMessage(BaseModel):
    """Message from the LLM assistant.

    This is a pure application-layer type - tool_calls must be properly typed ToolCallItem objects.
    Deserialization from database dicts happens explicitly in the repository layer.
    """

    role: Literal["assistant"] = "assistant"
    content: str | None = None
    tool_calls: list[ToolCallItem] | None = None
    # ast-grep-ignore: no-dict-any - Accepts both dicts (for serialization) and provider metadata objects (e.g., GeminiProviderMetadata)
    provider_metadata: Any | None = None
    taint_metadata: TaintMetadata | None = None
    # What the call that produced *this* message cost and how it went. Carried
    # on the message because a turn is not one call: a tool loop makes one of
    # these per iteration, and attributing the last call's numbers to all of
    # them undercounts every turn that used tools.
    reasoning_info: MessageReasoningInfo | None = Field(default=None, exclude=True)
    # Set on the row that closes a turn the model ended with end_turn_quietly.
    # It is a note for history, never a reply, so it is persisted as internal
    # and not delivered. It is not serialized: is_internal on the saved row
    # carries the same fact, and reading the row back restores it.
    ended_quietly: bool = Field(default=False, exclude=True)
    # Suggested 1-tap follow-up response chips attached via suggest_responses.
    suggested_responses: list[str] | None = Field(default=None, exclude=True)
    # Durable user_questions.id for a terminal row emitted by ask_user_question.
    user_question_id: str | None = Field(default=None, exclude=True)

    model_config = ConfigDict(extra="forbid")

    @field_validator("taint_metadata", mode="after")
    @classmethod
    def _floor_machine_authorship(
        cls,
        taint_metadata: TaintMetadata | None,
    ) -> TaintMetadata | None:
        """Stamp this row at least ``trusted_internal``: no human typed it.

        Applied here rather than at each construction site so that every path
        that builds one of these rows -- the streaming loop, tool execution,
        the task worker, a provider round-trip -- gets the authorship floor by
        construction. Without it a model-composed row in a clean turn would
        stamp ``trusted_user`` and read back as the human's own words.
        """
        return floor_machine_authored_metadata(taint_metadata)

    @field_validator("tool_calls", mode="after")
    @classmethod
    def check_has_content_or_tool_calls(
        cls,
        tool_calls: list[ToolCallItem] | None,
        info: Any,  # noqa: ANN401
    ) -> list[ToolCallItem] | None:
        """Ensure assistant message has either content or tool_calls."""
        content = info.data.get("content")
        has_content = isinstance(content, str) and content.strip()
        if not has_content and tool_calls is None:
            raise ValueError("Assistant message must have content or tool_calls")
        return tool_calls


class ToolMessage(BaseModel):
    """
    Message representing a tool execution result.

    This is sent back to the LLM after a tool is executed.
    """

    role: Literal["tool"] = "tool"
    tool_call_id: str
    content: str
    name: str  # Function name
    error_traceback: str | None = None
    # Provider-specific metadata (e.g., Gemini thought signatures)
    provider_metadata: GeminiProviderMetadata | ProviderMetadataDict | None = None
    taint_metadata: TaintMetadata | None = None

    # IMPORTANT: Preserve the original ToolResult for better tracking and debugging
    # This field is excluded from serialization and used internally
    tool_result: ToolResult | None = Field(default=None, exclude=True)

    # Transient field for provider processing (e.g., attachment injection)
    # Excluded from serialization as it's only used during provider conversion
    transient_attachments: list[ToolAttachment] | None = Field(
        default=None, exclude=True, alias="_attachments"
    )

    # Attachment metadata for database storage (serialized)
    attachments: list[ToolAttachmentMetadata] | None = None

    activated_tools: list[str] | None = Field(default=None, exclude=True)
    """On-demand tools this result made usable for the rest of the conversation.

    Set on an ``activate_tools`` result, or on a skill load whose frontmatter
    activates tools, and persisted with the row. Whether a deferred tool is
    usable on a request is read off the messages it carries
    (``family_assistant.llm.deferred_tools``), so an activation lasts as long
    as the message that made it stays in the history.
    """

    @field_validator("taint_metadata", mode="after")
    @classmethod
    def _floor_machine_authorship(
        cls,
        taint_metadata: TaintMetadata | None,
    ) -> TaintMetadata | None:
        """Stamp this row at least ``trusted_internal``: no human typed it.

        Applied here rather than at each construction site so that every path
        that builds one of these rows -- the streaming loop, tool execution,
        the task worker, a provider round-trip -- gets the authorship floor by
        construction. Without it a model-composed row in a clean turn would
        stamp ``trusted_user`` and read back as the human's own words.
        """
        return floor_machine_authored_metadata(taint_metadata)

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class SystemMessage(BaseModel):
    """System prompt message."""

    role: Literal["system"] = "system"
    content: str
    stable_prefix_len: int | None = None
    """Length of the leading run of ``content`` that is stable across requests.

    ``content[:stable_prefix_len]`` is byte-identical on every request in a
    conversation; the remainder carries per-turn material such as the current
    time and aggregated context. Providers that support explicit prompt-cache
    breakpoints split ``content`` here and mark the first part cacheable. The
    text sent to the model is unchanged either way -- only the block boundary
    differs.

    ``None`` means the producer did not identify a boundary, in which case
    ``content`` is sent unsplit and uncached.
    """

    model_config = ConfigDict(extra="forbid")


class ErrorMessage(BaseModel):
    """
    Error message (database-only).

    Used to record errors in conversation history.
    """

    role: Literal["error"] = "error"
    content: str
    error_traceback: str | None = None

    model_config = ConfigDict(extra="forbid")


# ===== Union Type =====

LLMMessage = UserMessage | AssistantMessage | ToolMessage | SystemMessage | ErrorMessage


# ===== Message with Metadata =====


@dataclass
class MessageWithMetadata:
    """
    Container for LLMMessage with database metadata.

    Used when processing needs access to both the typed message content
    and database-specific fields like internal_id and interface_message_id.
    """

    message: LLMMessage
    internal_id: str
    interface_message_id: str | None
    timestamp: datetime
    conversation_id: str
    interface_type: str
    user_id: str | None = None
    turn_id: str | None = None
    thread_root_id: int | None = None

    def __post_init__(self) -> None:
        """Validate that message is a proper LLMMessage type."""
        if not isinstance(
            self.message,
            (UserMessage, AssistantMessage, ToolMessage, SystemMessage, ErrorMessage),
        ):
            raise TypeError(f"message must be LLMMessage, got {type(self.message)}")


# ===== Utility Functions =====


# Helper to serialize typed tool calls into JSON-safe dicts
def _serialize_tool_call_item(tool_call: ToolCallItem) -> dict[str, object]:
    """Serialize a ToolCallItem into a JSON-safe dict."""
    # Ensure arguments is a JSON string
    args = tool_call.function.arguments
    if not isinstance(args, str):
        args = json.dumps(args)

    provider_metadata = None
    if tool_call.provider_metadata is not None:
        provider_metadata = (
            tool_call.provider_metadata.to_dict()
            if hasattr(tool_call.provider_metadata, "to_dict")
            else tool_call.provider_metadata
        )

    tc_dict = {
        "id": tool_call.id,
        "type": tool_call.type,
        "function": {
            "name": tool_call.function.name,
            "arguments": args,
        },
    }

    if provider_metadata is not None:
        tc_dict["provider_metadata"] = provider_metadata

    return tc_dict


def message_to_json_dict(
    msg: LLMMessage,
    *,
    include_taint_metadata: bool = False,
) -> dict[str, object]:
    """
    Convert a message to a fully serialized dictionary suitable for JSON encoding.

    This recursively serializes all nested objects including ToolCallItem objects,
    making the result safe for json.dumps().
    """
    if isinstance(msg, UserMessage):
        user_message_dict: dict[str, object] = {
            "role": "user",
            "content": [
                part.model_dump(mode="json", exclude_none=True) for part in msg.content
            ]
            if isinstance(msg.content, list)
            else msg.content,
        }
        if include_taint_metadata and msg.taint_metadata is not None:
            user_message_dict["taint_metadata"] = msg.taint_metadata
        return user_message_dict

    if isinstance(msg, AssistantMessage):
        tool_calls = (
            [_serialize_tool_call_item(tc) for tc in msg.tool_calls]
            if msg.tool_calls
            else None
        )

        provider_metadata = msg.provider_metadata
        if isinstance(provider_metadata, dict):
            pass
        elif isinstance(provider_metadata, GeminiProviderMetadata):
            provider_metadata = provider_metadata.to_dict()

        message_dict: dict[str, object | None] = {
            "role": "assistant",
            "content": msg.content,
            "tool_calls": tool_calls,
        }
        if provider_metadata is not None:
            message_dict["provider_metadata"] = provider_metadata
        if include_taint_metadata and msg.taint_metadata is not None:
            message_dict["taint_metadata"] = msg.taint_metadata
        return message_dict

    if isinstance(msg, ToolMessage):
        provider_metadata = msg.provider_metadata
        if isinstance(provider_metadata, dict):
            pass
        elif isinstance(provider_metadata, GeminiProviderMetadata):
            provider_metadata = provider_metadata.to_dict()

        tool_message_dict: dict[str, object | None] = {
            "role": "tool",
            "tool_call_id": msg.tool_call_id,
            "content": msg.content,
            "name": msg.name,
            "error_traceback": msg.error_traceback,
        }
        if provider_metadata is not None:
            tool_message_dict["provider_metadata"] = provider_metadata
        if include_taint_metadata and msg.taint_metadata is not None:
            tool_message_dict["taint_metadata"] = msg.taint_metadata
        return tool_message_dict

    if isinstance(msg, SystemMessage):
        return {
            "role": "system",
            "content": msg.content,
        }

    if isinstance(msg, ErrorMessage):
        return {
            "role": "error",
            "content": msg.content,
            "error_traceback": msg.error_traceback,
        }

    # If we ever hit this, the caller is providing an unsupported type.
    raise TypeError(f"Unsupported message type for serialization: {type(msg)}")


# Backwards-compatible alias for callers still expecting message_to_dict
def message_to_dict(
    msg: LLMMessage,
    *,
    include_taint_metadata: bool = False,
) -> dict[str, object]:
    """
    Serialize a typed LLMMessage to a JSON-safe dict.

    This intentionally accepts only typed message objects to keep APIs strict;
    callers must perform deserialization before invoking this helper.
    """
    return message_to_json_dict(msg, include_taint_metadata=include_taint_metadata)


# ast-grep-ignore: no-dict-any - Generic deserialization function
def dict_to_message(data: dict[str, Any]) -> LLMMessage:
    """
    Convert a dictionary to a typed message.

    This function examines the 'role' field and constructs the appropriate
    message type. It validates the structure and raises ValidationError if invalid.

    Args:
        data: Dictionary with message data (must have 'role' field)

    Returns:
        Appropriate LLMMessage subclass

    Raises:
        KeyError: If 'role' field is missing
        ValidationError: If message structure is invalid
    """
    role = data["role"]

    if role == "user":
        return UserMessage(**data)
    elif role == "assistant":
        return AssistantMessage(**data)
    elif role == "tool":
        return ToolMessage(**data)
    elif role == "system":
        return SystemMessage(**data)
    elif role == "error":
        return ErrorMessage(**data)
    else:
        raise ValueError(f"Unknown message role: {role}")


# ast-grep-ignore: no-dict-any - Conversion function for ToolResult
def tool_result_to_llm_message(
    result: ToolResult,
    tool_call_id: str,
    function_name: str,
    provider_metadata: GeminiProviderMetadata | ProviderMetadataDict | None = None,
    taint_metadata: TaintMetadata | None = None,
) -> ToolMessage:
    """
    Convert a ToolResult to a ToolMessage for LLM consumption.

    This includes the _attachments field for provider handling.

    Args:
        result: The ToolResult to convert
        tool_call_id: The tool call ID
        function_name: The function name
        provider_metadata: Provider-specific metadata (e.g., Gemini thought signature)
        taint_metadata: Runtime taint metadata for this tool result.

    Returns:
        ToolMessage with attachments for provider processing
    """
    # Prepare attachment metadata for database storage
    attachments_metadata: list[ToolAttachmentMetadata] | None = None
    if result.attachments:
        attachments_metadata = []
        for att in result.attachments:
            attachments_metadata.append({
                "type": "tool_result",
                "mime_type": att.mime_type,
                "description": att.description,
                "attachment_id": att.attachment_id,  # Include ID for references
            })

    serialized_provider_metadata: (
        GeminiProviderMetadata | ProviderMetadataDict | None
    ) = None
    if isinstance(provider_metadata, (GeminiProviderMetadata, dict)):
        serialized_provider_metadata = provider_metadata

    return ToolMessage(
        tool_call_id=tool_call_id,
        content=result.get_text(),  # Use fallback mechanism
        name=function_name,
        provider_metadata=serialized_provider_metadata,
        taint_metadata=taint_metadata,
        tool_result=result,  # Preserve original ToolResult for debugging
        _attachments=result.attachments,  # Pass attachments to provider (using alias)
        attachments=attachments_metadata,  # Store metadata in database
    )
