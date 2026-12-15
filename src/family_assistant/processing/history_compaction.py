"""Compaction events: what each turn in the history window becomes.

Between events the window only appends. At an event, every completed turn up to
it is decided once -- verbatim, trimmed, masked, compacted, or gone -- and the decision is
recorded, so later requests render those turns identically from stored rows.
See docs/design/history-compaction.md.

This module is pure: the plan and the compacted rendering are functions of
their inputs, so a replay is byte-identical without persisting any text.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from family_assistant.llm.messages import (
    AssistantMessage,
    AttachmentContentPart,
    ErrorMessage,
    ImageUrlContentPart,
    LLMMessage,
    SystemMessage,
    TextContentPart,
    ToolMessage,
    UserMessage,
)
from family_assistant.processing.message_time import with_sent_at
from family_assistant.security.taint import introduced_taint_metadata
from family_assistant.storage.history_compaction import TurnDecision, TurnMode
from family_assistant.tools.metadata import ToolTag

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from family_assistant.llm.messages import ContentPart, MessageWithMetadata
    from family_assistant.llm.tool_call import ToolCallItem

HISTORY_TOOL_NAME = "get_message_history"
# Tools that can look at an image again from its id. Only a delegation passing
# attachment_ids reaches a model that reads media; read_text_attachment decodes
# text and get_attachment_info returns metadata, so neither recovers an image.
MEDIA_TOOL_NAMES = frozenset({"delegate_to_service"})

# A call to a tool with any of these tags, and not READ_ONLY, did something a
# later turn must not do again, so a compacted turn keeps its outcome.
CONSEQUENTIAL_TOOL_TAGS = frozenset({
    ToolTag.STATE_CHANGING,
    ToolTag.STATE_PERSISTING,
    ToolTag.EXTERNAL_COMM,
    ToolTag.DESTRUCTIVE,
    ToolTag.DELEGATION,
    ToolTag.EXECUTABLE_PERSISTENCE,
})
# How much of a consequential call's arguments and result its line keeps.
_ARGUMENTS_CHARS = 200
_OUTCOME_CHARS = 300
# How much of the identifying arguments (paths, ids, titles) a compacted
# turn's line for one read tool keeps.
_IDENTIFIERS_CHARS = 300
_IDENTIFIER_VALUE_CHARS = 120

# A trimmed turn keeps a tool result longer than this as its start and end.
# Tool output is mostly disposable once read, but the newest turns' results are
# what a short follow-up ("let's do it") most often builds on, so only the
# very large ones are cut there.
TRIM_THRESHOLD_CHARS = 20_000
TRIM_HEAD_CHARS = 8_000
TRIM_TAIL_CHARS = 2_000

# Least reduced first. An event only ever moves a turn down this ladder.
_MODE_RANK = {
    TurnMode.VERBATIM: 0,
    TurnMode.TRIMMED: 1,
    TurnMode.MASKED: 2,
    TurnMode.COMPACTED: 3,
}


def is_consequential(tags: Collection[ToolTag]) -> bool:
    """Whether a tool with *tags* changes something outside the conversation."""
    return ToolTag.READ_ONLY not in tags and not CONSEQUENTIAL_TOOL_TAGS.isdisjoint(
        tags
    )


class CompactionReason(StrEnum):
    """Why a compaction event ran. The first that applies is recorded."""

    BUDGET = "budget"
    AGE = "age"
    REFERENCE = "reference"
    IDLE = "idle"
    CONTEXT_LENGTH = "context_length"


VERBATIM = TurnDecision(TurnMode.VERBATIM)


@dataclass(frozen=True, slots=True)
class CompactionCapabilities:
    """Which references a compacted turn may leave for this profile.

    A stub is only useful to a model that can follow it: a tool stub needs
    ``get_message_history``, an image reference a way to look at the image
    again. A turn that would need a reference the profile cannot follow is
    kept verbatim or dropped whole.
    """

    history_tool: bool
    media_tool: bool
    consequential_tools: frozenset[str] = frozenset()
    """Tools whose calls keep one outcome line each when compacted."""


@dataclass(frozen=True, slots=True)
class CompactionCandidate:
    """A turn an event decides on, with what each rendering of it costs.

    ``previous`` is how the turn rendered before the event, or ``None`` for a
    turn that was not in the window (an explicit reference coming back).
    A size is ``None`` when the turn cannot be rendered that way for this
    profile; a rendering no smaller than the one before it is never chosen.
    """

    key: str
    last_activity: datetime
    verbatim_size: int
    compacted_size: int | None
    previous: TurnDecision | None
    explicit: bool = False
    trimmed_size: int | None = None
    masked_size: int | None = None

    def size(self, mode: TurnMode) -> int | None:
        match mode:
            case TurnMode.VERBATIM:
                return self.verbatim_size
            case TurnMode.TRIMMED:
                return self.trimmed_size
            case TurnMode.MASKED:
                return self.masked_size
            case TurnMode.COMPACTED:
                return self.compacted_size


@dataclass(frozen=True, slots=True)
class CompactionPlan:
    """The outcome of an event: kept turns' decisions; absent turns are dropped."""

    decisions: dict[str, TurnDecision]
    changed: bool


def plan_compaction(
    candidates: Sequence[CompactionCandidate],
    *,
    target_chars: int,
    min_turns: int,
    cutoff: datetime,
    boundary_internal_id: int,
    relevant: Collection[str] = (),
) -> CompactionPlan:
    """Decide every candidate turn; ``candidates`` are oldest first.

    The mandatory set always stays: explicit references, and the newest
    ``min_turns`` turns within the age cap. Turns older than the cap leave
    unless they are explicit references. The rest are reduced until the window
    fits ``target_chars``, least relevant and then oldest first, in steps that
    each lose less than the next:

    1. older turns' tool results are masked, keeping every message the user
       and the assistant wrote, tool-call arguments included;
    2. the mandatory turns' very large tool results are trimmed to their start
       and end;
    3. older turns are compacted to request, stubs and answer, and where that
       is not enough, the turns that could not be compacted are dropped whole;
    4. the mandatory turns' tool results are masked, then the mandatory turns
       compacted;
    5. stubs of older turns are dropped.

    A step that the profile cannot follow (a stub needs
    ``get_message_history``) is skipped. Mandatory turns are never dropped, so
    an oversized mandatory set is sent anyway.

    Every verbatim turn after the first turn the event changed loses its bound
    thinking up to ``boundary_internal_id``.
    """
    kept = [c for c in candidates if c.explicit or c.last_activity >= cutoff]
    mandatory_keys = {c.key for c in kept if c.explicit} | {
        c.key for c in (kept[-min_turns:] if min_turns > 0 else [])
    }
    modes = {c.key: TurnMode.VERBATIM for c in kept}
    size = sum(c.verbatim_size for c in kept)

    def current_size(candidate: CompactionCandidate) -> int:
        current = candidate.size(modes[candidate.key])
        assert current is not None
        return current

    def reduce(candidates: Sequence[CompactionCandidate], mode: TurnMode) -> None:
        nonlocal size
        for candidate in candidates:
            if size <= target_chars:
                return
            reduced = candidate.size(mode)
            if (
                candidate.key not in modes
                or reduced is None
                or _MODE_RANK[mode] <= _MODE_RANK[modes[candidate.key]]
                or reduced >= current_size(candidate)
            ):
                continue
            size -= current_size(candidate) - reduced
            modes[candidate.key] = mode

    def drop(candidates: Sequence[CompactionCandidate]) -> None:
        nonlocal size
        for candidate in candidates:
            if size <= target_chars:
                return
            size -= current_size(candidate)
            del modes[candidate.key]

    order = sorted(
        (c for c in kept if c.key not in mandatory_keys),
        key=lambda c: (c.key in relevant, kept.index(c)),
    )
    mandatory = [c for c in kept if c.key in mandatory_keys]

    reduce(order, TurnMode.MASKED)
    reduce(mandatory, TurnMode.TRIMMED)
    reduce(order, TurnMode.COMPACTED)
    drop([c for c in order if c.compacted_size is None])
    # A stub is a few lines, and the way back to the detail, so the mandatory
    # turns are reduced before any stub is dropped.
    reduce(mandatory, TurnMode.MASKED)
    reduce(mandatory, TurnMode.COMPACTED)
    drop([c for c in order if c.key in modes])

    first_changed: int | None = None
    for index, candidate in enumerate(candidates):
        previous_mode = candidate.previous.mode if candidate.previous else None
        if modes.get(candidate.key) != previous_mode:
            first_changed = index
            break
    decisions: dict[str, TurnDecision] = {}
    for index, candidate in enumerate(candidates):
        mode = modes.get(candidate.key)
        if mode is None:
            continue
        # A turn coming back into the window was generated against a prefix
        # that has changed since, and a strip, once made, survives the turn
        # being compacted, so restoring it verbatim later cannot bring back
        # thinking that was already invalid.
        strip_through = (
            candidate.previous.strip_through
            if candidate.previous is not None
            else boundary_internal_id
        )
        if first_changed is not None and index > first_changed:
            strip_through = boundary_internal_id
        decisions[candidate.key] = TurnDecision(mode=mode, strip_through=strip_through)
    return CompactionPlan(decisions=decisions, changed=first_changed is not None)


def without_bound_thinking(message: LLMMessage) -> LLMMessage:
    """*message* without Anthropic thinking blocks, which bind to their prefix.

    Gemini thought signatures and OpenAI response output are left alone: they
    are not bound to the prefix, and Gemini's must not be trimmed inside a turn.
    """
    if not isinstance(message, AssistantMessage):
        return message
    metadata = message.provider_metadata
    if isinstance(metadata, dict) and metadata.get("provider") == "anthropic":
        return message.model_copy(update={"provider_metadata": None})
    return message


def _one_line(text: str | None) -> str:
    return next(
        (line.strip() for line in (text or "").splitlines() if line.strip()), ""
    )


def _clipped(text: str, limit: int) -> str:
    flattened = " ".join(text.split())
    return flattened if len(flattened) <= limit else f"{flattened[: limit - 1]}…"


def _lookup(turn_id: str | None, call_ids: Sequence[str]) -> str:
    """The ``get_message_history`` call that retrieves exactly these rows."""
    if turn_id is not None:
        return f'{HISTORY_TOOL_NAME}(turn_id="{turn_id}")'
    return f"{HISTORY_TOOL_NAME}(tool_call_ids={json.dumps(list(call_ids))})"


def _outcome_line(call: ToolCallItem, result: ToolMessage | None) -> str:
    arguments = call.function.arguments
    arguments_text = _clipped(
        arguments if isinstance(arguments, str) else json.dumps(arguments),
        _ARGUMENTS_CHARS,
    )
    if result is None:
        outcome = "no result was recorded"
    else:
        outcome = _clipped(result.content, _OUTCOME_CHARS) or "(empty result)"
        if result.error_traceback:
            outcome = f"failed: {outcome}"
    return (
        f"[Called {call.function.name} (call {call.id}) with {arguments_text}: "
        f"{outcome}]"
    )


_IDENTIFIER_KEY = re.compile(
    r"(^|_)(path|paths|file|files|filename|id|ids|title|url|uri)$"
)


def _identifiers(calls: Sequence[ToolCallItem]) -> str:
    """The paths, ids, titles and URLs the calls named, clipped.

    What a later turn most often needs of a compacted read -- which file,
    note or attachment it was -- read off the arguments deterministically, so
    a compaction keeps the working state without anything to summarise.
    """
    found: list[str] = []
    for call in calls:
        arguments = call.function.arguments
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments) if arguments else {}
            except json.JSONDecodeError:
                continue
        if not isinstance(arguments, dict):
            continue
        for key, value in arguments.items():
            if not _IDENTIFIER_KEY.search(str(key)):
                continue
            values = value if isinstance(value, list) else [value]
            for item in values:
                if isinstance(item, str | int) and not isinstance(item, bool):
                    entry = f"{key}={_clipped(str(item), _IDENTIFIER_VALUE_CHARS)}"
                    if entry not in found:
                        found.append(entry)
    return _clipped(", ".join(found), _IDENTIFIERS_CHARS) if found else ""


def _attachment_reference(attachment_id: str | None) -> TextContentPart:
    return TextContentPart(
        type="text",
        text=(
            f"[Image attachment {attachment_id}, not shown here; delegating with "
            "its id lets a model look at it again]"
        ),
    )


def _compacted_user_content(
    content: str | list[ContentPart],
) -> str | list[ContentPart]:
    if isinstance(content, str):
        return content
    parts: list[ContentPart] = []
    for part in content:
        if isinstance(part, ImageUrlContentPart | AttachmentContentPart):
            parts.append(_attachment_reference(part.attachment_id))
        else:
            parts.append(part)
    return parts


def _attachment_parts(
    rows: Sequence[MessageWithMetadata],
) -> list[ImageUrlContentPart | AttachmentContentPart]:
    return [
        part
        for row in rows
        if isinstance(row.message, UserMessage)
        and isinstance(row.message.content, list)
        for part in row.message.content
        if isinstance(part, ImageUrlContentPart | AttachmentContentPart)
    ]


def has_tool_calls(rows: Sequence[MessageWithMetadata]) -> bool:
    return any(
        isinstance(row.message, AssistantMessage) and row.message.tool_calls
        for row in rows
    )


def can_reduce_tool_results(
    rows: Sequence[MessageWithMetadata], capabilities: CompactionCapabilities
) -> bool:
    """Whether a trimmed or masked result's stub is one the profile can follow."""
    return capabilities.history_tool or not any(
        isinstance(row.message, ToolMessage) for row in rows
    )


def _result_lookup(message: ToolMessage) -> str:
    return _lookup(None, [message.tool_call_id])


def _reduced_result(
    message: ToolMessage, mode: TurnMode, consequential_tools: Collection[str]
) -> ToolMessage:
    content = message.content or ""
    if message.activated_tools:
        # The result that activated tools carries the instructions for using
        # them, and the activation lasts only as long as this message does.
        return message
    if mode is TurnMode.MASKED:
        if message.name in consequential_tools:
            # The outcome of an action stays, so a later turn sees that it
            # happened, as a compacted turn's outcome line does.
            if len(content) <= _OUTCOME_CHARS:
                return message
            stub = (
                f"{_clipped(content, _OUTCOME_CHARS)}\n[Rest of this "
                f"{message.name} result hidden to save space ({len(content)} "
                f"chars); {_result_lookup(message)} retrieves it]"
            )
        else:
            stub = (
                f"[{message.name} result hidden to save space ({len(content)} "
                f"chars); {_result_lookup(message)} retrieves it]"
            )
        return message.model_copy(update={"content": stub})
    if len(content) <= TRIM_THRESHOLD_CHARS:
        return message
    hidden = len(content) - TRIM_HEAD_CHARS - TRIM_TAIL_CHARS
    return message.model_copy(
        update={
            "content": (
                f"{content[:TRIM_HEAD_CHARS]}\n[... {hidden} chars of this "
                f"{message.name} result hidden to save space; "
                f"{_result_lookup(message)} retrieves the whole result ...]\n"
                f"{content[-TRIM_TAIL_CHARS:]}"
            )
        }
    )


def reduce_tool_results(
    messages: Sequence[LLMMessage],
    mode: TurnMode,
    consequential_tools: Collection[str] = frozenset(),
) -> list[LLMMessage]:
    """A turn's messages with its tool results trimmed or masked.

    Everything the user and the assistant wrote stays, tool-call arguments
    whole: they hold the paths, code and plan a follow-up builds on, and are a
    small share of a tool-heavy turn. Only tool results shrink -- in a
    ``TRIMMED`` turn the ones over ``TRIM_THRESHOLD_CHARS`` keep their start
    and end, in a ``MASKED`` turn each becomes a one-line stub naming the
    ``get_message_history`` lookup that returns it, except that a call to one
    of ``consequential_tools`` keeps the start of its outcome. A result that
    activated tools stays whole, so an activation keeps its instructions. Taint is
    untouched: each result keeps the taint it introduced.

    The results changed, so Anthropic thinking after them is no longer bound
    to its prefix; it is dropped from the whole turn. Other providers' replay
    state carries the model's own output, not the results, and stays.
    """
    if mode not in {TurnMode.TRIMMED, TurnMode.MASKED}:
        raise ValueError(f"Not a tool-result reduction: {mode}")
    return [
        _reduced_result(message, mode, consequential_tools)
        if isinstance(message, ToolMessage)
        else without_bound_thinking(message)
        for message in messages
    ]


def can_compact(
    rows: Sequence[MessageWithMetadata], capabilities: CompactionCapabilities
) -> bool:
    """Whether compacting the turn leaves only references the profile can follow."""
    if has_tool_calls(rows) and not capabilities.history_tool:
        return False
    attachments = _attachment_parts(rows)
    if not attachments:
        return True
    # A reference is only followable with an id to follow it by.
    return capabilities.media_tool and all(
        part.attachment_id is not None for part in attachments
    )


def render_compacted_turn(
    rows: Sequence[MessageWithMetadata],
    timezone: ZoneInfo,
    consequential_tools: Collection[str] = frozenset(),
) -> list[LLMMessage]:
    """A turn reduced to what the user said, stubs, and the final answer.

    The stub opens with the exact ``get_message_history`` lookup that recovers
    the turn's calls and results. Reads are grouped, one line per tool, naming
    the paths, ids, titles and URLs their arguments held. A call
    to one of ``consequential_tools`` keeps a line of its own with its call id,
    arguments and outcome, so a later turn can see the action already happened
    without looking it up. Attachments become references by id; errors are one
    line. Activations do not survive: a tool stays active only while the message
    that activated it, and a skill's instructions with it, is still in history
    (``family_assistant.llm.deferred_tools``). No provider replay state survives,
    so every adapter renders the turn from these messages.

    The answer carries the taint every dropped row introduced, so a compacted
    turn taints the window exactly as long, and as much, as the verbatim turn.
    """
    rendered: list[LLMMessage] = []
    read_calls: dict[str, list[str]] = {}
    consequential_calls: list[ToolCallItem] = []
    calls_by_id: dict[str, ToolCallItem] = {}
    results_by_id: dict[str, ToolMessage] = {}
    answer: str | None = None
    errors: list[str] = []
    started_at = rows[0].timestamp if rows else None
    turn_id = next((row.turn_id for row in rows if row.turn_id is not None), None)
    for row in rows:
        message = row.message
        if isinstance(message, UserMessage):
            rendered.append(
                with_sent_at(
                    message.model_copy(
                        update={"content": _compacted_user_content(message.content)}
                    ),
                    timezone,
                )
            )
        elif isinstance(message, SystemMessage):
            rendered.append(message)
        elif isinstance(message, AssistantMessage):
            for tool_call in message.tool_calls or ():
                calls_by_id[tool_call.id] = tool_call
                if tool_call.function.name in consequential_tools:
                    consequential_calls.append(tool_call)
                else:
                    read_calls.setdefault(tool_call.function.name, []).append(
                        tool_call.id
                    )
            if message.content:
                answer = message.content
        elif isinstance(message, ToolMessage):
            results_by_id[message.tool_call_id] = message
        elif isinstance(message, ErrorMessage):
            errors.append(f"I encountered an error: {_one_line(message.content)}")

    lines: list[str] = []
    if calls_by_id:
        when = (
            f" at {started_at.astimezone(timezone).strftime('%Y-%m-%d %H:%M')}"
            if started_at is not None
            else ""
        )
        lines.append(
            f"[Tool calls{when} compacted; "
            f"{_lookup(turn_id, list(calls_by_id))} retrieves the calls and results]"
        )
    for name, call_ids in read_calls.items():
        count = f" {len(call_ids)} times" if len(call_ids) > 1 else ""
        identifiers = _identifiers([calls_by_id[call_id] for call_id in call_ids])
        lines.append(
            f"[Called {name}{count}"
            + (f" with {identifiers}" if identifiers else "")
            + "]"
        )
    lines.extend(
        _outcome_line(call, results_by_id.get(call.id)) for call in consequential_calls
    )
    lines.extend(errors)
    if answer:
        lines.append(answer)
    if lines:
        rendered.append(
            AssistantMessage(
                content="\n".join(lines),
                taint_metadata=introduced_taint_metadata([
                    row.message
                    for row in rows
                    if not isinstance(row.message, UserMessage)
                ]),
            )
        )
    return rendered
