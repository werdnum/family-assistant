"""User interaction tools: structured AskUserQuestion prompts and suggested response chips."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from family_assistant.services.notification_targets import resolve_conversation_user
from family_assistant.services.user_question_service import (
    format_questions_plain_text,
    normalize_questions,
    normalize_suggestions,
    serialize_user_question,
)
from family_assistant.tools.types import ToolDefinition, ToolResult

if TYPE_CHECKING:
    from family_assistant.tools.types import ToolExecutionContext

ASK_USER_QUESTION_TOOL_NAME = "ask_user_question"
SUGGEST_RESPONSES_TOOL_NAME = "suggest_responses"

USER_INTERACTION_TOOLS_DEFINITION: list[ToolDefinition] = [
    {
        "type": "function",
        "function": {
            "name": ASK_USER_QUESTION_TOOL_NAME,
            "description": (
                "Present 1 to 4 structured questions with selectable options to the user and "
                "pause the conversation until they respond. Use this when you need a clear "
                "decision, preferences, disambiguation, or explicit user permission before "
                "taking an action (questions and human answers are recorded in the audit "
                "transcript for tool-call review). Calling this tool ends your current turn "
                "cleanly so the user can answer in chat or directly from a push notification."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {
                        "type": "string",
                        "description": (
                            "Optional short title for the question card and notification "
                            "(e.g. 'Confirm booking details')."
                        ),
                    },
                    "questions": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 4,
                        "description": "List of 1 to 4 structured questions to ask the user.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {
                                    "type": "string",
                                    "description": (
                                        "Optional short stable identifier for this question "
                                        "(defaults to q1, q2, ...)."
                                    ),
                                },
                                "header": {
                                    "type": "string",
                                    "description": (
                                        "Short section label (up to 24 chars, e.g. 'Date', 'Permission')."
                                    ),
                                },
                                "question": {
                                    "type": "string",
                                    "description": "Clear, specific question text shown to the user.",
                                },
                                "options": {
                                    "type": "array",
                                    "minItems": 2,
                                    "maxItems": 4,
                                    "description": (
                                        "2 to 4 concise selectable options. For single-question "
                                        "single-select prompts, up to 3 options also appear as "
                                        "direct action buttons on push notifications."
                                    ),
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "label": {
                                                "type": "string",
                                                "description": "Concise button/chip label (1-80 chars).",
                                            },
                                            "description": {
                                                "type": "string",
                                                "description": (
                                                    "Optional brief explanation of what this option does."
                                                ),
                                            },
                                        },
                                        "required": ["label"],
                                    },
                                },
                                "multi_select": {
                                    "type": "boolean",
                                    "default": False,
                                    "description": (
                                        "Set true if the user may choose more than one option."
                                    ),
                                },
                                "allow_other": {
                                    "type": "boolean",
                                    "default": True,
                                    "description": (
                                        "Whether to allow a free-text 'Other' answer (default true)."
                                    ),
                                },
                            },
                            "required": ["question", "options"],
                        },
                    },
                },
                "required": ["questions"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": SUGGEST_RESPONSES_TOOL_NAME,
            "description": (
                "Attach 1 to 4 concise one-tap suggested follow-up response chips to your "
                "current reply. Use this when ending a normal response where obvious next "
                "steps or short replies would save the user typing (e.g. 'Add to calendar', "
                "'Show more details', 'Yes, do that'). Tapping a chip immediately sends that "
                "text as the user's next message. Do NOT use this instead of ask_user_question "
                "when you need structured choices or explicit permission."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "suggestions": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 4,
                        "description": "1 to 4 short reply strings (up to 80 chars each).",
                        "items": {"type": "string"},
                    },
                },
                "required": ["suggestions"],
            },
        },
    },
]


async def ask_user_question_tool(
    exec_context: ToolExecutionContext,
    questions: list[dict[str, object]],
    title: str | None = None,
) -> ToolResult:
    """Persist a durable AskUserQuestion prompt and signal the loop to await user input."""
    if exec_context.subconversation_id is not None:
        error_msg = (
            "Error: ask_user_question cannot be called from a delegated subconversation. "
            "Return the question in your response to the parent conversation instead."
        )
        return ToolResult(text=error_msg, data={"error": error_msg})

    try:
        normalized_questions = normalize_questions(questions)
    except ValueError as exc:
        error_msg = f"Error: {exc}"
        return ToolResult(text=error_msg, data={"error": str(exc)})

    cleaned_title = (
        title.strip()[:120] if isinstance(title, str) and title.strip() else None
    )

    target_user_id = exec_context.user_id
    if not target_user_id:
        target_user_id = await resolve_conversation_user(
            exec_context.db_context,
            interface_type=exec_context.interface_type,
            conversation_id=exec_context.conversation_id,
        )
    if not target_user_id:
        target_user_id = exec_context.user_name or "default_user"

    request_id = f"q_{uuid.uuid4().hex[:16]}"
    row = await exec_context.db_context.user_questions.create(
        request_id=request_id,
        target_user_id=target_user_id,
        interface_type=exec_context.interface_type,
        conversation_id=exec_context.conversation_id,
        questions=normalized_questions,
        subconversation_id=exec_context.subconversation_id,
        turn_id=exec_context.turn_id,
        tool_call_id=exec_context.tool_call_id,
        processing_profile_id=exec_context.processing_profile_id,
        title=cleaned_title,
    )

    serialized = serialize_user_question(row)
    plain_text = format_questions_plain_text(normalized_questions, title=cleaned_title)
    return ToolResult(
        text=(
            f"Question presented to user (request_id={request_id}). "
            "Waiting for the user's response."
        ),
        data={
            "status": "pending",
            "request_id": request_id,
            "user_question": serialized,
            "plain_text": plain_text,
        },
    )


async def suggest_responses_tool(
    exec_context: ToolExecutionContext,
    suggestions: list[str],
) -> ToolResult:
    """Validate and queue suggested one-tap response chips onto the turn's final reply."""
    del exec_context
    try:
        cleaned = normalize_suggestions(suggestions)
    except ValueError as exc:
        error_msg = f"Error: {exc}"
        return ToolResult(text=error_msg, data={"error": str(exc)})

    return ToolResult(
        text=(
            f"Attached {len(cleaned)} suggested response chip(s) to your reply: "
            + ", ".join(cleaned)
        ),
        data={"status": "ok", "suggestions": cleaned},
    )
