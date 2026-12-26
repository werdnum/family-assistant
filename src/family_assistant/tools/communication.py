"""Communication and messaging tools.

This module contains tools for sending messages to users and retrieving
conversation history.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlsplit

from family_assistant.interfaces import ChatDeliveryError
from family_assistant.llm.messages import AssistantMessage, MessageReasoningInfo
from family_assistant.scripting.apis.attachments import ScriptAttachment
from family_assistant.security.taint import (
    TurnTaintState,
    merge_taint_state_into_tracker,
)
from family_assistant.services.notifier import MESSAGE_CATEGORY, NotificationMetadata
from family_assistant.storage.vector_search import (
    MetadataFilter,
    VectorSearchQuery,
    query_vector_store,
)
from family_assistant.tools.types import ToolResult
from family_assistant.web.web_chat_interface import WebChatInterface

if TYPE_CHECKING:
    from family_assistant.embeddings import EmbeddingGenerator
    from family_assistant.storage.repositories.message_history import (
        MessageHistoryQuery,
        MessageHistorySummary,
    )
    from family_assistant.storage.types import MessageHistoryRow
    from family_assistant.tools.types import ToolDefinition, ToolExecutionContext

logger = logging.getLogger(__name__)

# How much of each row's content one get_message_history call returns, so
# recovering one detail does not put a whole large row back into the prompt.
# An exact lookup reads rows the model already chose; a search or listing
# returns a snippet per row, because the model usually needs one or two of the
# hits and then reads those by message_ids.
DEFAULT_HISTORY_CONTENT_CHARS = 4_000
DEFAULT_HISTORY_SNIPPET_CHARS = 300
MAX_HISTORY_CONTENT_CHARS = 20_000
# query_history's own cap on rows per call.
MAX_HISTORY_RESULTS = 100


# Tool Definitions
COMMUNICATION_TOOLS_DEFINITION: list[ToolDefinition] = [
    {
        "type": "function",
        "function": {
            "name": "send_to_my_chat",
            "description": (
                "During native voice, save useful text in this user's Chat conversation and "
                "notify their devices. Use when the speaker asks for a link, address, checklist "
                "or other information on their phone. Choose open_url for an HTTPS link whose "
                "notification should open the link directly; otherwise choose open_conversation. "
                "The recipient and conversation come from the authenticated voice session."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {
                        "type": "string",
                        "description": "Short notification title.",
                    },
                    "content": {
                        "type": "string",
                        "description": "Text to keep in Chat.",
                    },
                    "action_kind": {
                        "type": "string",
                        "enum": ["open_url", "open_conversation"],
                    },
                    "action_url": {
                        "type": "string",
                        "description": "HTTPS URL for open_url; omit for open_conversation.",
                    },
                },
                "required": ["title", "content", "action_kind"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_message_history",
            "description": (
                "Structured and semantic lookup against past conversation history. Use structured mode for exact filters like dates, roles, tools, attachments, or errors; semantic mode for fuzzy recall; and hybrid mode when both are useful. "
                "When you already know a turn_id, tool_call_ids or message_ids (an earlier turn's compacted note names them), pass them to read exactly those rows, oldest first, instead of searching. "
                "Returns compact message summaries (each with a stable message_id, turn_id, timestamp, role, content, and optional neighboring context), or an empty list when nothing matches. "
                f"A search or listing returns a snippet of each row (the first {DEFAULT_HISTORY_SNIPPET_CHARS} characters of content and of each tool call's arguments); read the rows you need in full by passing their message_ids, which return up to {DEFAULT_HISTORY_CONTENT_CHARS} characters each. "
                "Each content and tool-call arguments string is cut to max_content_chars starting at content_offset; a cut one reports content_length or arguments_length, and one without them is complete, so read further with a larger content_offset. A result too large to keep inline was saved as an attachment, which read_text_attachment can page through or grep. "
                "Semantic recall lags the conversation by a couple of minutes because a turn is indexed once it has finished, so use structured mode to look up something said in the last few exchanges."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Optional natural language or keyword text to search for.",
                    },
                    "search_mode": {
                        "type": "string",
                        "enum": ["structured", "semantic", "hybrid"],
                        "description": "Use structured for exact filters, semantic for fuzzy recall, or hybrid for both.",
                        "default": "structured",
                    },
                    "conversation_id": {
                        "type": "string",
                        "description": "Optional conversation filter. Narrows results to one conversation.",
                    },
                    "turn_id": {
                        "type": "string",
                        "description": "Optional exact lookup: every row of this turn.",
                    },
                    "tool_call_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional exact lookup: the calls with these ids and their results.",
                    },
                    "message_ids": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "description": "Optional exact lookup: the rows with these message_ids.",
                    },
                    "after_message_id": {
                        "type": "integer",
                        "description": "Optional: continue an exact lookup after this message_id. A lookup that filled its limit returns next_after_message_id to pass here.",
                    },
                    "scope": {
                        "type": "string",
                        "enum": [
                            "same_user",
                            "current_conversation",
                            "all_accessible",
                        ],
                        "description": "Search scope. Defaults to same_user when user identity is available. all_accessible is denied unless policy enables it.",
                        "default": "same_user",
                    },
                    "roles": {
                        "type": "array",
                        "items": {
                            "type": "string",
                            "enum": ["user", "assistant", "tool", "system", "error"],
                        },
                        "description": "Optional role filters.",
                    },
                    "tool_names": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional tool names to find in tool responses or assistant tool calls.",
                    },
                    "start_time": {
                        "type": "string",
                        "description": "Optional inclusive ISO datetime lower bound.",
                    },
                    "end_time": {
                        "type": "string",
                        "description": "Optional inclusive ISO datetime upper bound.",
                    },
                    "has_attachments": {
                        "type": "boolean",
                        "description": "Optional filter for messages with or without attachments.",
                    },
                    "has_error": {
                        "type": "boolean",
                        "description": "Optional filter for error messages or tool/message rows with tracebacks.",
                    },
                    "processing_profile_id": {
                        "type": "string",
                        "description": "Optional processing profile filter. Omit to search every profile, which is usually what you want; name a profile only to narrow results to it.",
                    },
                    "subconversation_id": {
                        "type": "string",
                        "description": "Optional subconversation filter. Omit to search the main conversation plus the subconversation you are running in, if any; exact lookups by id omit it to find the rows wherever they are. Use '*' to include every subconversation (delegated runs, browser sessions).",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Optional maximum number of results. Default is 20, maximum is 100.",
                        "default": 20,
                    },
                    "include_context": {
                        "type": "integer",
                        "description": "Optional number of neighboring messages per side to include for each result. Default is 0, maximum is 10.",
                        "default": 0,
                    },
                    "content_offset": {
                        "type": "integer",
                        "description": "Optional character offset to start each row's content at, for reading further into a long row. Default is 0.",
                        "default": 0,
                    },
                    "max_content_chars": {
                        "type": "integer",
                        "description": f"Optional maximum characters of content and of each tool call's arguments per row. Default is {DEFAULT_HISTORY_CONTENT_CHARS} for a lookup by turn_id, tool_call_ids or message_ids and {DEFAULT_HISTORY_SNIPPET_CHARS} for a search or listing; maximum is {MAX_HISTORY_CONTENT_CHARS}.",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_message_to_user",
            "description": (
                "Sends a textual message to another known user, for when you are asked to message a specific person (e.g., 'Tell Alice...'). "
                "Your final response already reaches the current user, so reminders and replies to them go in that response, not through this tool. "
                "The target is the recipient's Chat ID, listed in the 'Known users' section of your household context. "
                "Optionally, you can include attachments with the message.\n\n"
                "The target must be an existing conversation that an authorized user has already used to talk to the assistant; invented or guessed IDs are rejected.\n\n"
                "Returns: A string indicating the result. "
                "On success, returns 'Message sent successfully to user with Chat ID [chat_id].'. "
                "If message is sent but history recording fails, returns 'Message sent to user with Chat ID [chat_id], but failed to record in history.'. "
                "On error, returns 'Error: Could not send message to Chat ID [chat_id]. Details: [error details]', 'Error: Chat interface not available.',"
                " 'Error: Chat ID [chat_id] is not a known conversation with an authorized user of this assistant.',"
                " or 'Error: Cannot use send_message_to_user tool to send a message to the user you are already replying to. The user will receive your final response directly in this conversation.'."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "target_chat_id": {
                        "type": "string",
                        "description": "The conversation ID of the recipient. For Telegram conversations, this is the numeric Chat ID. For web conversations, this is a UUID. The ID must be from a known conversation provided in the system context, and must belong to an authorized user who has already talked to the assistant.",
                    },
                    "message_content": {
                        "type": "string",
                        "description": "The content of the message to send to the user.",
                    },
                    "attachment_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional list of attachment UUIDs to send along with the message. These must be accessible in the current conversation.",
                    },
                },
                "required": ["target_chat_id", "message_content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_attachment_info",
            "description": (
                "Retrieve metadata information about a specific attachment by its UUID. "
                "This includes details like file size, MIME type, description, source, and creation time.\n\n"
                "Returns: A JSON string containing attachment metadata including attachment_id, mime_type, "
                "description, size, source_type, source_id, conversation_id, created_at, and any additional metadata. "
                "On error, returns 'Error: [error details]'."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "attachment_id": {
                        "type": "string",
                        "description": "The UUID of the attachment to retrieve information about.",
                    },
                },
                "required": ["attachment_id"],
            },
        },
    },
]


# Tool Implementations
async def get_message_history_tool(
    exec_context: ToolExecutionContext,
    embedding_generator: EmbeddingGenerator | None = None,
    query: str | None = None,
    search_mode: Literal["structured", "semantic", "hybrid"] = "structured",
    conversation_id: str | None = None,
    scope: Literal["same_user", "current_conversation", "all_accessible"] = "same_user",
    roles: list[str] | None = None,
    tool_names: list[str] | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
    has_attachments: bool | None = None,
    has_error: bool | None = None,
    processing_profile_id: str | None = None,
    subconversation_id: str | None = None,
    limit: int = 20,
    include_context: int = 0,
    turn_id: str | None = None,
    tool_call_ids: list[str] | None = None,
    message_ids: list[int] | None = None,
    after_message_id: int | None = None,
    content_offset: int = 0,
    max_content_chars: int | None = None,
) -> ToolResult:
    """
    Query persisted message history with structured filters and optional semantic search.

    Args:
        exec_context: The execution context containing chat_id and db_context.
        embedding_generator: Optional embedding generator for semantic/hybrid search.
        query: Natural language or keyword query.
        search_mode: structured, semantic, or hybrid.
        conversation_id: Optional conversation filter.
        scope: Access scope.
        roles: Optional role filters.
        tool_names: Optional tool name filters.
        start_time: Optional inclusive ISO datetime lower bound.
        end_time: Optional inclusive ISO datetime upper bound.
        has_attachments: Optional attachment presence filter.
        has_error: Optional error presence filter.
        processing_profile_id: Optional profile filter; defaults to every profile.
        subconversation_id: Optional subconversation filter; defaults to the main
            conversation plus the caller's own subconversation, and to every
            subconversation for an exact lookup.
        limit: Maximum number of results.
        include_context: Number of neighboring messages per side to include.
        turn_id: Optional exact lookup of one turn's rows.
        tool_call_ids: Optional exact lookup of calls and their results.
        message_ids: Optional exact lookup of rows by message id.
        after_message_id: Continue an exact lookup after this message id.
        content_offset: Character offset each row's content starts at.
        max_content_chars: Maximum characters of content returned per row;
            defaults to a snippet for searches and listings, and to a fuller
            read for exact lookups.

    Returns:
        Structured tool result containing compact message history results.
    """
    from family_assistant.storage.repositories.message_history import (  # noqa: PLC0415
        MessageHistoryAccessDeniedError,
        MessageHistoryQuery,
    )

    effective_embedding_generator = (
        embedding_generator or exec_context.embedding_generator
    )
    is_exact_lookup = bool(turn_id or tool_call_ids or message_ids)
    # The profile and subconversation filters are relevance defaults, not access
    # control (the user and conversation scope is), so the defaults favour
    # finding the row: every profile, and for an exact lookup, whichever
    # subconversation the named rows were written in.
    effective_profile_id = (
        "*" if processing_profile_id is None else processing_profile_id
    )
    subconversation_includes_main = False
    if subconversation_id is not None:
        effective_subconversation_id = subconversation_id
    elif is_exact_lookup:
        effective_subconversation_id = "*"
    else:
        effective_subconversation_id = exec_context.subconversation_id
        subconversation_includes_main = effective_subconversation_id is not None
    try:
        history_query = MessageHistoryQuery(
            query=query,
            search_mode=search_mode,
            conversation_id=conversation_id,
            scope=scope,
            roles=tuple(roles or ()),
            tool_names=tuple(tool_names or ()),
            start_time=_parse_optional_datetime(start_time, "start_time"),
            end_time=_parse_optional_datetime(end_time, "end_time"),
            has_attachments=has_attachments,
            has_error=has_error,
            processing_profile_id=effective_profile_id,
            subconversation_id=effective_subconversation_id,
            subconversation_includes_main=subconversation_includes_main,
            limit=limit,
            include_context=include_context,
            message_ids=tuple(message_ids or ()),
            turn_ids=(turn_id,) if turn_id else (),
            tool_call_ids=tuple(tool_call_ids or ()),
            after_message_id=after_message_id,
            interface_type=exec_context.stored_interface_type(),
            current_conversation_id=exec_context.conversation_id,
            current_user_id=exec_context.user_id,
        )
        rows = await _execute_message_history_query(
            exec_context=exec_context,
            embedding_generator=effective_embedding_generator,
            history_query=history_query,
        )
        returned_rows = await _collect_returned_history_rows(
            exec_context=exec_context,
            rows=rows,
            include_context=include_context,
            history_query=history_query,
        )
        _merge_message_history_taint(exec_context, returned_rows)
        return ToolResult(
            data=await _history_response(
                exec_context,
                history_query,
                rows,
                content_offset=content_offset,
                max_content_chars=max_content_chars,
            )
        )
    except MessageHistoryAccessDeniedError as exc:
        return ToolResult(
            data={
                "error": "access_denied",
                "message": str(exc),
                "results": [],
            }
        )
    except ValueError as exc:
        return ToolResult(
            data={
                "error": "invalid_request",
                "message": str(exc),
                "results": [],
            }
        )
    except Exception as exc:
        logger.exception("Error executing get_message_history_tool: %s", exc)
        return ToolResult(
            data={
                "error": "query_failed",
                "message": f"Failed to retrieve message history. {exc}",
                "results": [],
            }
        )


async def _history_response(
    exec_context: ToolExecutionContext,
    history_query: MessageHistoryQuery,
    rows: list[MessageHistoryRow],
    *,
    content_offset: int,
    max_content_chars: int | None,
) -> dict[str, object]:
    if max_content_chars is None:
        max_content_chars = (
            DEFAULT_HISTORY_CONTENT_CHARS
            if history_query.is_exact_lookup
            else DEFAULT_HISTORY_SNIPPET_CHARS
        )
    data: dict[str, object] = {
        "search_mode": history_query.search_mode,
        "scope": history_query.scope,
        "query": history_query.query,
        "result_count": len(rows),
        "results": _bound_history_content(
            await exec_context.db_context.message_history.hydrate_history_results(
                rows,
                include_context=history_query.include_context,
                access_query=history_query,
            ),
            offset=max(content_offset, 0),
            limit=min(max(max_content_chars, 1), MAX_HISTORY_CONTENT_CHARS),
        ),
    }
    if (
        history_query.is_exact_lookup
        and history_query.search_mode == "structured"
        and len(rows) >= min(max(history_query.limit, 1), MAX_HISTORY_RESULTS)
    ):
        data["next_after_message_id"] = rows[-1]["internal_id"]
    return data


def _bound_history_content(
    results: list[MessageHistorySummary], *, offset: int, limit: int
) -> list[MessageHistorySummary]:
    """Each result's content and tool-call arguments cut to ``limit`` characters
    from ``offset``.

    A row that was cut reports its full ``content_length``, and a call its full
    ``arguments_length``, so the model can read on with a larger offset.
    """
    for result in results:
        content = result["content"]
        if content is not None and (offset > 0 or len(content) > limit):
            result["content"] = content[offset : offset + limit]
            result["content_offset"] = offset
            result["content_length"] = len(content)
        for tool_call in result["tool_calls"]:
            arguments = tool_call["arguments"]
            text = arguments if isinstance(arguments, str) else json.dumps(arguments)
            if offset > 0 or len(text) > limit:
                tool_call["arguments"] = text[offset : offset + limit]
                tool_call["arguments_length"] = len(text)
        if "context" in result:
            _bound_history_content(result["context"], offset=offset, limit=limit)
    return results


async def _execute_message_history_query(
    *,
    exec_context: ToolExecutionContext,
    embedding_generator: EmbeddingGenerator | None,
    history_query: MessageHistoryQuery,
) -> list[MessageHistoryRow]:
    if history_query.search_mode == "structured":
        return await exec_context.db_context.message_history.query_history(
            history_query
        )
    if not history_query.query:
        raise ValueError("query is required for semantic or hybrid message search.")
    semantic_rows = await _semantic_message_history_rows(
        exec_context=exec_context,
        embedding_generator=embedding_generator,
        history_query=history_query,
    )
    if history_query.search_mode == "semantic":
        return semantic_rows

    structured_rows = await exec_context.db_context.message_history.query_history(
        history_query
    )
    rows_by_id = {row["internal_id"]: row for row in semantic_rows}
    for row in structured_rows:
        rows_by_id.setdefault(row["internal_id"], row)
    return list(rows_by_id.values())[: max(min(history_query.limit, 100), 1)]


async def _collect_returned_history_rows(
    *,
    exec_context: ToolExecutionContext,
    rows: list[MessageHistoryRow],
    include_context: int,
    history_query: MessageHistoryQuery,
) -> list[MessageHistoryRow]:
    bounded_context = min(max(include_context, 0), 3)
    if not bounded_context:
        return rows
    returned: list[MessageHistoryRow] = []
    seen_internal_ids: set[int] = set()
    for row in rows:
        context_rows = (
            await exec_context.db_context.message_history.get_context_around_message(
                row,
                per_side=bounded_context,
                access_query=history_query,
            )
        )
        for context_row in context_rows:
            internal_id = context_row["internal_id"]
            if internal_id in seen_internal_ids:
                continue
            seen_internal_ids.add(internal_id)
            returned.append(context_row)
    return returned


def _merge_message_history_taint(
    exec_context: ToolExecutionContext,
    rows: list[MessageHistoryRow],
) -> None:
    if exec_context.taint_tracker is None:
        return
    for row in rows:
        taint_metadata = row.get("taint_metadata")
        if taint_metadata is None:
            continue
        row_state = TurnTaintState.from_metadata(taint_metadata, from_history=True)
        merge_taint_state_into_tracker(
            exec_context.taint_tracker,
            row_state,
            from_history=True,
        )


async def _semantic_message_history_rows(
    *,
    exec_context: ToolExecutionContext,
    embedding_generator: EmbeddingGenerator | None,
    history_query: MessageHistoryQuery,
) -> list[MessageHistoryRow]:
    if embedding_generator is None:
        raise ValueError("Semantic message-history search requires embeddings.")
    embedding_result = await embedding_generator.generate_embeddings([
        history_query.query or ""
    ])
    if not embedding_result.embeddings:
        raise ValueError("Failed to generate embedding for message-history query.")

    source_ids = (
        await exec_context.db_context.message_history.get_index_source_ids_for_query(
            history_query,
            limit=_semantic_search_source_prefilter_limit(),
        )
    )
    if not source_ids:
        return []

    search_query = VectorSearchQuery(
        search_type="hybrid",
        semantic_query=history_query.query,
        keywords=history_query.query,
        embedding_model=embedding_result.model_name,
        source_types=["message_history"],
        source_ids=source_ids,
        embedding_types=["message_turn"],
        metadata_filters=_message_history_metadata_filters(history_query),
        limit=max(min(history_query.limit, 100), 1),
        read_policy=exec_context.note_read_policy(),
    )
    search_results = await query_vector_store(
        db_context=exec_context.db_context,
        query=search_query,
        query_embedding=embedding_result.embeddings[0],
    )
    turn_ids: list[str] = []
    internal_ids: list[int] = []
    for result in search_results:
        source_id = result.get("source_id")
        if not isinstance(source_id, str):
            continue
        if source_id.startswith("message_turn:"):
            turn_ids.append(source_id.removeprefix("message_turn:"))
        elif source_id.startswith("message_row:"):
            try:
                internal_ids.append(int(source_id.removeprefix("message_row:")))
            except ValueError:
                continue

    return await exec_context.db_context.message_history.get_rows_by_search_references(
        turn_ids=tuple(turn_ids),
        internal_ids=tuple(internal_ids),
        access_query=history_query,
    )


def _semantic_search_source_prefilter_limit() -> int:
    return 5000


def _message_history_metadata_filters(
    history_query: MessageHistoryQuery,
) -> list[MetadataFilter]:
    filters: list[MetadataFilter] = []
    if history_query.scope == "current_conversation":
        conversation_id = history_query.current_conversation_id
        if conversation_id:
            filters.append(MetadataFilter(key="conversation_id", value=conversation_id))
    elif history_query.scope == "same_user":
        conversation_id = history_query.conversation_id
        if conversation_id:
            filters.append(MetadataFilter(key="conversation_id", value=conversation_id))

    if history_query.interface_filter:
        filters.append(
            MetadataFilter(key="interface_type", value=history_query.interface_filter)
        )
    if (
        history_query.processing_profile_id is not None
        and history_query.processing_profile_id != "*"
    ):
        filters.append(
            MetadataFilter(
                key="processing_profile_id",
                value=history_query.processing_profile_id,
            )
        )
    if (
        history_query.subconversation_id is not None
        and history_query.subconversation_id != "*"
        and not history_query.subconversation_includes_main
    ):
        filters.append(
            MetadataFilter(
                key="subconversation_id",
                value=history_query.subconversation_id,
            )
        )
    return filters


def _parse_optional_datetime(value: str | None, field_name: str) -> datetime | None:
    if value is None:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{field_name} must be an ISO datetime.") from exc


class UnknownMessageTargetError(ValueError):
    """Raised when a ``send_message_to_user`` target is not a known conversation."""


async def resolve_send_message_target(
    exec_context: ToolExecutionContext,
    target_chat_id: str,
) -> str:
    """Resolve the interface type of a validated ``send_message_to_user`` target.

    A conversation is a legitimate target only if an authorized user has already
    talked to the assistant in it: every interface refuses to persist user
    messages from identities it cannot authorize, so a conversation carrying a
    user message is one the bot is allowed to reply into. Without this check the
    model can name any conversation identifier it likes -- an arbitrary Telegram
    chat ID, or a UUID belonging to nobody -- which turns the tool into an
    exfiltration channel for injected instructions.

    Returns:
        The interface type the target conversation belongs to.

    Raises:
        UnknownMessageTargetError: If the target is not a conversation an
            authorized user has talked to the assistant in.
    """
    message_history = exec_context.db_context.message_history
    target_interface_type = await message_history.get_interface_type_for_conversation(
        target_chat_id
    )
    owner_ids = (
        await message_history.get_conversation_owner_ids(target_chat_id)
        if target_interface_type is not None
        else set()
    )
    if target_interface_type is None or not owner_ids:
        logger.warning(
            "Rejected send_message_to_user to unknown conversation %s "
            "(interface_type=%s, owners=%d)",
            target_chat_id,
            target_interface_type,
            len(owner_ids),
        )
        raise UnknownMessageTargetError(
            f"Error: Chat ID {target_chat_id} is not a known conversation with an "
            "authorized user of this assistant. Only use IDs from the 'Known users' "
            "section of your household context, and only for users who have "
            "already messaged the assistant."
        )
    return target_interface_type


async def send_to_my_chat_tool(
    exec_context: ToolExecutionContext,
    title: str,
    content: str,
    action_kind: Literal["open_url", "open_conversation"],
    action_url: str | None = None,
) -> ToolResult:
    """Persist a voice handoff in the authenticated speaker's web conversation."""
    if exec_context.interface_type != "voice" or exec_context.user_id is None:
        return ToolResult(text="Error: A native voice conversation is required.")
    if not title.strip() or not content.strip():
        return ToolResult(text="Error: A title and content are required.")
    if action_kind == "open_url":
        if action_url is None:
            return ToolResult(text="Error: open_url requires an HTTPS URL.")
        try:
            parsed = urlsplit(action_url)
            hostname = parsed.hostname
        except ValueError:
            return ToolResult(text="Error: The action URL is malformed.")
        if (
            len(action_url) > 2048
            or parsed.scheme != "https"
            or not hostname
            or parsed.username is not None
            or parsed.password is not None
            or any(character.isspace() or character in "<>" for character in action_url)
        ):
            return ToolResult(
                text="Error: The action URL must be an HTTPS URL with a host."
            )
    elif action_kind == "open_conversation":
        if action_url is not None:
            return ToolResult(
                text="Error: open_conversation does not accept an action URL."
            )
    else:
        return ToolResult(text="Error: Unknown handoff action.")

    chat_interface = (exec_context.chat_interfaces or {}).get("web")
    if not isinstance(chat_interface, WebChatInterface):
        return ToolResult(text="Error: Web Chat is unavailable for this voice handoff.")
    conversation_id = exec_context.conversation_id
    owners = await exec_context.db_context.message_history.get_conversation_owner_ids(
        conversation_id
    )
    if owners != {exec_context.user_id}:
        return ToolResult(
            text="Error: Voice conversation ownership could not be verified."
        )

    message = f"**{title.strip()}**\n\n{content.strip()}"
    if action_url is not None:
        message += f"\n\n<{action_url}>"
    metadata = NotificationMetadata(
        category=MESSAGE_CATEGORY,
        conversation_id=conversation_id,
        action_kind=action_kind,
        action_url=action_url,
    )
    taint_metadata = (
        exec_context.taint_tracker.snapshot().to_metadata()
        if exec_context.taint_tracker is not None
        else TurnTaintState.empty().to_metadata()
    )
    await chat_interface.send_message(
        conversation_id=conversation_id,
        text=message,
        on_behalf_of_user_id=exec_context.user_id,
        taint_metadata=taint_metadata,
        notification_title=title.strip()[:100],
        notification_metadata=metadata,
        processing_profile_id=exec_context.processing_profile_id,
    )
    return ToolResult(
        text=(
            "Saved to your voice conversation in Chat and requested a device notification. "
            "Notification delivery is not confirmed."
        )
    )


async def send_message_to_user_tool(
    exec_context: ToolExecutionContext,
    target_chat_id: str,
    message_content: str,
    attachment_ids: list[str] | None = None,
) -> str:
    """
    Sends a message to another user via their chat interface.

    This tool works across different interfaces (Telegram, Web, etc.) by detecting
    the interface type from message history and routing to the appropriate ChatInterface.

    Args:
        exec_context: The execution context.
        target_chat_id: The conversation ID of the recipient (Chat ID for Telegram, UUID for Web).
        message_content: The text of the message to send.
        attachment_ids: Optional list of attachment UUIDs to send with the message.

    Returns:
        A string indicating success or failure.
    """

    # Convert target_chat_id to string for consistent database queries
    # (JSON deserialization may pass integers for Telegram chat IDs)
    target_chat_id = str(target_chat_id)

    db_context = exec_context.db_context
    # The turn_id from the exec_context is the ID of the turn that *requested* this tool call.
    # This is useful for linking the sent message back to the originating interaction.
    requesting_turn_id = exec_context.turn_id

    # Validate that the user is not trying to send a message to themselves
    current_conversation_id = exec_context.conversation_id
    if target_chat_id == current_conversation_id:
        logger.warning(
            f"Attempt to send message to self: target_chat_id={target_chat_id}, current_conversation_id={current_conversation_id}"
        )
        return (
            "Error: Cannot use send_message_to_user tool to send a message to the user you are "
            "already replying to. The user will receive your final response directly in this conversation."
        )

    # Detect the interface type for the target conversation, rejecting any
    # conversation that no authorized user has ever talked to the bot in.
    try:
        target_interface_type = await resolve_send_message_target(
            exec_context, target_chat_id
        )
    except UnknownMessageTargetError as exc:
        return str(exc)

    # Get the appropriate ChatInterface for this interface type
    # Try chat_interfaces dict first (new way), fall back to single chat_interface (old way)
    if exec_context.chat_interfaces:
        chat_interface = exec_context.chat_interfaces.get(target_interface_type)
        if not chat_interface:
            logger.error(
                f"No ChatInterface available for interface type {target_interface_type}"
            )
            return f"Error: Chat interface not available for {target_interface_type}."
    else:
        # Fallback to single chat_interface for backward compatibility
        chat_interface = exec_context.chat_interface
        if not chat_interface:
            logger.error(
                "ChatInterface not available in ToolExecutionContext for send_message_to_user_tool."
            )
            return "Error: Chat interface not available."

    # Validate attachment IDs if provided
    validated_attachment_ids: list[str] | None = None
    if attachment_ids:
        validated_attachment_ids = []
        if exec_context.attachment_registry:
            attachment_registry = exec_context.attachment_registry

            async def validate_attachment(
                attachment_id: ScriptAttachment | str,
            ) -> str | None:
                actual_attachment_id = (
                    attachment_id.get_id()
                    if isinstance(attachment_id, ScriptAttachment)
                    else attachment_id
                )
                attachment = await attachment_registry.get_attachment(
                    exec_context.db_context,
                    actual_attachment_id,
                    acting_user_id=exec_context.user_id,
                )
                if not attachment:
                    logger.warning(f"Attachment {actual_attachment_id} not found")
                    return None
                return actual_attachment_id

            for attachment_id in attachment_ids:
                try:
                    actual_attachment_id = await validate_attachment(attachment_id)
                except Exception as e:
                    logger.error(f"Error validating attachment {attachment_id}: {e}")
                    continue
                if actual_attachment_id is not None:
                    validated_attachment_ids.append(actual_attachment_id)
        else:
            logger.warning(
                "AttachmentRegistry not available - cannot validate attachment IDs"
            )
            # Still proceed but without attachments
            validated_attachment_ids = None

    # The recorded message is authored by the LLM within the requesting turn, so
    # it carries that turn's taint state. A context without a tracker (should
    # not happen for LLM-driven calls) falls back to an explicit empty state
    # rather than omitting metadata.
    message_taint_metadata = (
        exec_context.taint_tracker.snapshot().to_metadata()
        if exec_context.taint_tracker is not None
        else TurnTaintState.empty().to_metadata()
    )

    async def send_and_record() -> str:
        try:
            sent_message_id_str = await chat_interface.send_message(
                conversation_id=str(target_chat_id),  # Pass as string
                text=message_content,
                attachment_ids=validated_attachment_ids,
                on_behalf_of_user_id=exec_context.user_id,
                taint_metadata=message_taint_metadata,
                # parse_mode can be added if needed, default is plain text
            )
        except ChatDeliveryError as delivery_error:
            logger.error(
                f"Failed to send message to chat_id {target_chat_id} via "
                f"ChatInterface: {delivery_error}"
            )
            return (
                f"Error: Could not send message to Chat ID {target_chat_id} "
                f"({delivery_error})."
            )

        attachment_msg = ""
        if validated_attachment_ids:
            attachment_msg = f" with {len(validated_attachment_ids)} attachment(s)"

        omission_msg = ""
        requested_count = len(attachment_ids or [])
        omitted_count = requested_count - len(validated_attachment_ids or [])
        if omitted_count:
            omission_msg = (
                f" The message text was delivered, but {omitted_count} of "
                f"{requested_count} requested attachment(s) could not be included. "
                "Do not resend the text."
            )

        logger.info(
            f"Message sent to chat_id {target_chat_id}{attachment_msg}. Interface Message ID: {sent_message_id_str}"
        )

        # Record the sent message in history for the target user's chat
        # Note: WebChatInterface already saves to history (to trigger SSE notifications),
        # but TelegramChatInterface does not, so we only save for non-web interfaces
        if target_interface_type != "web":
            try:
                await db_context.message_history.add_message(
                    AssistantMessage(
                        content=message_content,
                        taint_metadata=message_taint_metadata,
                    ),
                    interface_type=target_interface_type,  # Use detected interface type
                    conversation_id=target_chat_id,  # History is for the target user's conversation
                    interface_message_id=sent_message_id_str,
                    turn_id=requesting_turn_id,  # Link to the turn that initiated this action
                    timestamp=datetime.now(UTC),
                    reasoning_info=MessageReasoningInfo(
                        source_turn_id=requesting_turn_id,
                        tool_name="send_message_to_user",
                    ),
                    processing_profile_id=getattr(
                        exec_context, "processing_profile_id", None
                    ),
                )
            except Exception as db_err:
                logger.exception(
                    f"Message sent to chat_id {target_chat_id}, but failed to record in history: {db_err}"
                )
                # Still return success for sending, but note the history failure.
                return f"Message sent to user with Chat ID {target_chat_id}{attachment_msg}, but failed to record in history.{omission_msg}"

        return f"Message sent successfully to user with Chat ID {target_chat_id}{attachment_msg}.{omission_msg}"

    try:
        return await send_and_record()
    except Exception as e:
        logger.exception(f"Failed to send message to chat_id {target_chat_id}: {e}")
        return (
            f"Error: Could not send message to Chat ID {target_chat_id}. Details: {e}"
        )


async def get_attachment_info_tool(
    exec_context: ToolExecutionContext,
    attachment_id: str,
) -> str:
    """
    Retrieve metadata information about a specific attachment.

    Args:
        exec_context: The execution context.
        attachment_id: The UUID of the attachment to retrieve information about.

    Returns:
        A JSON string containing attachment metadata or an error message.
    """
    logger.info(f"Executing get_attachment_info_tool for attachment {attachment_id}")

    db_context = exec_context.db_context

    if not exec_context.attachment_registry:
        logger.error("AttachmentRegistry not available in ToolExecutionContext")
        return "Error: Attachment registry not available."

    try:
        attachment_registry = exec_context.attachment_registry

        # Retrieve attachment metadata
        attachment = await attachment_registry.get_attachment(
            db_context, attachment_id, acting_user_id=exec_context.user_id
        )

        if not attachment:
            logger.warning(f"Attachment {attachment_id} not found")
            return f"Error: Attachment with ID {attachment_id} not found."

        # Convert to dictionary and return as JSON string
        metadata_dict = attachment.to_dict()

        return json.dumps(metadata_dict, indent=2)

    except Exception as e:
        logger.exception(f"Error retrieving attachment info for {attachment_id}: {e}")
        return f"Error: Failed to retrieve attachment information. {e}"
