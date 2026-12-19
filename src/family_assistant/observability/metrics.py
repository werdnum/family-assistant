"""Prometheus metrics for LLM spend, tool execution and processing turns.

Spans already record what a single turn did. These metrics record what the
deployment has spent in aggregate -- per processing profile, per model, per
provider -- plus the health of the background task queue, which a sampled,
short-retention trace store cannot answer. See
:doc:`/docs/design/prometheus-metrics`.

Everything here is fed from a small number of chokepoints
(:class:`~family_assistant.llm.utils.call_telemetry.LLMCallTelemetry`, the tool
executor, the streaming loop, the task queue's repository and worker) so that a
provider, tool or task type added later is counted by construction rather than
by remembering to count it.

**Token accounting is normalised here, once.** Providers disagree about what
their own prompt and completion counts include, so the exported buckets are
defined to be disjoint on every provider: ``input_uncached``, ``input_image``,
``cache_read``, ``cache_write`` and ``cache_write_1h`` sum to the full prompt, ``output``,
``output_image`` and ``reasoning`` sum to everything generated, and
``tool_use`` is what the provider spent running its own server-side tools. A dashboard can therefore sum over
``kind`` without knowing which provider served the call.
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Final

from prometheus_client import Counter, Gauge, Histogram

from family_assistant.llm.call_context import (
    CallAttribution,
    current_model_selection,
    current_processing_profile,
    current_service_tier,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from family_assistant.llm.messages import MessageReasoningInfo

logger = logging.getLogger(__name__)

__all__ = [
    "INDEXING_DOCUMENTS",
    "LLM_CACHE_MISSES",
    "LLM_CALLS",
    "LLM_CALL_DURATION",
    "LLM_TIME_TO_FIRST_OUTPUT",
    "LLM_TOKENS",
    "MEMORY_CONVERSATIONS_DUE",
    "MEMORY_REVIEWS",
    "MEMORY_REVIEWS_ENQUEUED",
    "MEMORY_REVIEW_SKIPS",
    "MEMORY_SKIPPED_ROWS",
    "MEMORY_SKIPPED_USER_CHARS",
    "MODEL_ROUTING_DECISIONS",
    "MODEL_ROUTING_LATENCY",
    "TASKS_ENQUEUED",
    "TASKS_PROCESSED",
    "TASKS_QUEUED",
    "TASK_DUE_LATENCY",
    "TASK_DURATION",
    "TOOL_CALLS",
    "TOOL_DURATION",
    "TURNS",
    "TURNS_IN_PROGRESS",
    "TURN_DURATION",
    "UNATTRIBUTED_PROFILE",
    "UNKNOWN_TOOL",
    "UNROUTED_TIER",
    "TurnMetrics",
    "instrumented_llm_request",
    "normalized_token_buckets",
    "record_indexing_documents",
    "record_llm_call",
    "record_memory_conversations_due",
    "record_memory_review_enqueued",
    "record_memory_review_excluded_rows",
    "record_memory_review_outcome",
    "record_memory_review_skip",
    "record_model_routing",
    "record_task_enqueued",
    "record_task_processed",
    "record_task_queue_state",
    "record_tool_call",
]


UNKNOWN_TOOL: Final = "<unknown>"
"""Label for an execution whose tool name matched no registered tool.

The name in that case is free text from an LLM or an API caller rather than a
registry key, and Prometheus keeps every label tuple it has ever seen, so
recording it verbatim would let unbounded series accumulate. Angle brackets
because no real tool name can contain them.
"""

UNATTRIBUTED_PROFILE: Final = "none"
"""Label for an LLM call made outside any processing profile's turn.

Dropping those calls would hide real spend; a rising ``profile="none"`` series
is itself the signal that something is calling a model outside a turn.
"""

UNTIERED_CALL: Final = "none"
"""Label for a call on a profile pinned to an inline model, which has no tier.

Distinct from a tier named ``none`` only by convention; tier names must start
with a letter, so no configured tier can collide with it."""

UNROUTED_TIER: Final = "none"
"""Label for a routing decision that named no tier, which is every failed one.

Counted rather than dropped: the ratio of these to decided ones is the health
of the classifier, and a decision that vanished from the counter would make an
outage look like a quiet period."""

_LLM_LABELS: Final = (
    "profile",
    "tier",
    "provider",
    "model",
    "resolved_model",
    "operation",
    "service_tier",
)

# Provider call latency spans three orders of magnitude: a cached one-liner
# answers in well under a second, a high-effort reasoning turn with tools runs
# for minutes. Linear buckets would put every interesting call in the last one.
_CALL_DURATION_BUCKETS: Final = (
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
    20.0,
    40.0,
    80.0,
    160.0,
    320.0,
    640.0,
)

# Time to first token is a user-perceived latency, so the resolution that
# matters is at the low end, where the difference between "instant" and
# "noticeable" lives.
_TTFO_BUCKETS: Final = (0.1, 0.25, 0.5, 1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 64.0)

_TOOL_DURATION_BUCKETS: Final = (
    0.01,
    0.05,
    0.1,
    0.5,
    1.0,
    5.0,
    10.0,
    30.0,
    60.0,
    300.0,
)

# A turn is one or more provider calls plus every tool in between, so it is
# bounded by max_iterations rather than by any single call.
# A classification is one short call on a cheap model and its whole point is to
# be much faster than the turn it precedes, so the resolution that matters is
# sub-second. The top bucket sits above the shipped 10s timeout, which is where
# a timeout lands.
_ROUTING_LATENCY_BUCKETS: Final = (0.1, 0.25, 0.5, 1.0, 2.0, 4.0, 8.0, 15.0)

_TURN_DURATION_BUCKETS: Final = (
    1.0,
    2.5,
    5.0,
    10.0,
    30.0,
    60.0,
    120.0,
    300.0,
    600.0,
    1800.0,
)


LLM_TOKENS = Counter(
    "family_assistant_llm_tokens",
    "Tokens consumed by LLM calls, in disjoint buckets (see kind).",
    (*_LLM_LABELS, "kind"),
)

LLM_CALLS = Counter(
    "family_assistant_llm_calls",
    "LLM provider calls, by how they ended.",
    (*_LLM_LABELS, "outcome", "error_type"),
)

LLM_CACHE_MISSES = Counter(
    "family_assistant_llm_cache_misses",
    (
        "LLM calls whose prompt diverged from the previous call in the same "
        "conversation, by where the provider says it diverged. Counts the "
        "divergence, not the cost: a call can diverge and still read most of "
        "its prompt from an earlier breakpoint."
    ),
    (*_LLM_LABELS, "reason"),
)

LLM_CALL_DURATION = Histogram(
    "family_assistant_llm_call_duration_seconds",
    "Wall-clock duration of an LLM provider call.",
    (*_LLM_LABELS, "outcome"),
    buckets=_CALL_DURATION_BUCKETS,
)

LLM_TIME_TO_FIRST_OUTPUT = Histogram(
    "family_assistant_llm_time_to_first_output_seconds",
    "Time until the first streamed token. Streamed calls only.",
    _LLM_LABELS,
    buckets=_TTFO_BUCKETS,
)

TOOL_CALLS = Counter(
    "family_assistant_tool_calls",
    (
        "Tool executions, by how the execution ended -- returned, denied, "
        "not_found, cancelled or error. `returned` does not mean the tool did "
        "what was asked: a tool reports an expected failure by returning a "
        "result, which carries no status field to read."
    ),
    ("profile", "tool", "outcome"),
)

TOOL_DURATION = Histogram(
    "family_assistant_tool_duration_seconds",
    "Wall-clock duration of a tool execution.",
    ("profile", "tool"),
    buckets=_TOOL_DURATION_BUCKETS,
)

TURNS = Counter(
    "family_assistant_turns",
    "Processing turns, by how they ended.",
    ("profile", "outcome"),
)

CLAUDE_AGENT_WAKES = Counter(
    "family_assistant_claude_agent_wakes",
    (
        "Delegation wakes on a Claude Agent SDK profile, by whether they "
        "resumed the stored session or why they rebuilt it from history: "
        "resumed, no_session, conversation_moved_on or setup_changed."
    ),
    ("profile", "decision"),
)

TURN_DURATION = Histogram(
    "family_assistant_turn_duration_seconds",
    "Wall-clock duration of a processing turn, tools included.",
    ("profile", "outcome"),
    buckets=_TURN_DURATION_BUCKETS,
)

TURNS_IN_PROGRESS = Gauge(
    "family_assistant_turns_in_progress",
    "Processing turns currently running.",
    ("profile",),
)

CLAUDE_AGENT_SESSIONS = Counter(
    "family_assistant_claude_agent_sessions",
    (
        "Claude Agent SDK sessions, by how they ended: completed, max_turns, "
        "ended_quietly, awaiting_user_question, review_terminated, cancelled, "
        "billing_refused (the "
        "session would have been billed to an API key), auth_failed, "
        "rate_limited or error."
    ),
    ("profile", "outcome"),
)

CLAUDE_AGENT_READY = Gauge(
    "family_assistant_claude_agent_ready",
    (
        "1 when the startup check found Claude Code runnable and set to use the "
        "subscription token rather than an API key, 0 when it did not. It does "
        "not prove the token is valid; a rejected token shows as auth_failed "
        "sessions."
    ),
    ("profile",),
)

CLAUDE_SUBSCRIPTION_UTILIZATION = Gauge(
    "family_assistant_claude_subscription_utilization",
    (
        "Fraction of a Claude subscription rate-limit window used, as Claude "
        "Code last reported it. Reported only when the window's state changes, "
        "so it can lag."
    ),
    ("rate_limit_type",),
)

CLAUDE_SUBSCRIPTION_RATE_LIMIT_STATUS = Gauge(
    "family_assistant_claude_subscription_rate_limit_status",
    (
        "A Claude subscription rate-limit window's state as Claude Code last "
        "reported it: 0 allowed, 1 allowed_warning (approaching the limit), 2 "
        "rejected (limit hit)."
    ),
    ("rate_limit_type",),
)

CLAUDE_SUBSCRIPTION_RESETS_AT = Gauge(
    "family_assistant_claude_subscription_resets_at_seconds",
    "Unix time a Claude subscription rate-limit window resets, as last reported.",
    ("rate_limit_type",),
)

INDEXING_DOCUMENTS = Counter(
    "family_assistant_indexing_documents",
    (
        "Documents an indexing pass resolved, by what it did with them. "
        "`embedded` paid for a provider call; `skipped_unchanged` found the "
        "stored embedding already covered that text under that model. Their "
        "ratio is the health signal: a corpus that is not growing should "
        "settle at almost all `skipped_unchanged`, and a sustained run of "
        "`embedded` means selection has come loose from what is stored."
    ),
    ("source_type", "outcome"),
)

MODEL_ROUTING_DECISIONS = Counter(
    "family_assistant_model_routing_decisions",
    (
        "Auto classifier decisions, by outcome and chosen tier. In shadow mode "
        "`tier` is what Auto would have chosen while the run executed on the "
        "profile's configured tier; in active mode it is what the run used."
    ),
    ("profile", "mode", "outcome", "tier"),
)

MODEL_ROUTING_LATENCY = Histogram(
    "family_assistant_model_routing_latency_seconds",
    (
        "Wall-clock for one Auto classification, timeouts included. This is "
        "latency added in front of every routed turn, so it is the cost side "
        "of the routing decision."
    ),
    ("profile", "outcome"),
    buckets=_ROUTING_LATENCY_BUCKETS,
)


DECISION_FILTER_DECISIONS = Counter(
    "family_assistant_decision_filter_decisions",
    (
        "Decision-model relevance-filter runs over a search surface's "
        "candidates, by outcome and by how the set it keeps compares with "
        "the surface's own scoring (`same`, `narrowed`, `widened`, "
        "`different`; `none` when no answer was returned). In shadow mode "
        "that comparison is the evaluation signal: a surface that is mostly "
        "`same` gains little from going active."
    ),
    ("surface", "mode", "outcome", "change"),
)

DECISION_FILTER_LATENCY = Histogram(
    "family_assistant_decision_filter_latency_seconds",
    (
        "Wall-clock for one decision-model filter run, timeouts included: "
        "latency added to the tool call that asked."
    ),
    ("surface", "outcome"),
    buckets=_ROUTING_LATENCY_BUCKETS,
)

# A task handler runs anything from a single row insert to a multi-minute
# embedding batch, and the interesting question is which types hold a worker
# long enough to delay everything behind them, so the buckets reach past the
# handler timeout rather than crowding around a second.
_TASK_DURATION_BUCKETS: Final = (
    0.1,
    0.5,
    1.0,
    5.0,
    15.0,
    30.0,
    60.0,
    120.0,
    300.0,
    600.0,
)

TASKS_ENQUEUED = Counter(
    "family_assistant_tasks_enqueued",
    "Tasks written to the queue, by type and lane.",
    ("task_type", "priority"),
)

TASKS_PROCESSED = Counter(
    "family_assistant_tasks_processed",
    (
        "Task executions, by how the execution ended -- completed, retried or "
        "failed. A retried execution is counted again when it runs."
    ),
    ("task_type", "priority", "outcome"),
)

TASK_DURATION = Histogram(
    "family_assistant_task_duration_seconds",
    "Wall-clock duration of a task handler execution.",
    ("task_type", "priority"),
    buckets=_TASK_DURATION_BUCKETS,
)

TASKS_QUEUED = Gauge(
    "family_assistant_tasks_queued",
    (
        "Tasks waiting or running, by lane and state -- scheduled, due, "
        "processing, stalled or exhausted. Terminal rows are history, not queue "
        "state, and the processed counter already has them."
    ),
    ("priority", "state"),
)

MEMORY_CONVERSATIONS_DUE = Gauge(
    "family_assistant_memory_conversations_due",
    (
        "Conversations the last memory review sweep found ready to review, by "
        "the clause that made them due -- idle, or the maximum deferral."
    ),
    ("reason",),
)

MEMORY_REVIEWS_ENQUEUED = Counter(
    "family_assistant_memory_reviews_enqueued",
    (
        "Memory reviews written to the queue, by interface and by whether the "
        "sweep enqueued one or found a review of that conversation already in "
        "flight."
    ),
    ("interface_type", "outcome"),
)

MEMORY_REVIEWS = Counter(
    "family_assistant_memory_reviews",
    (
        "Memory reviews that reached a terminal outcome, by which one -- edits "
        "applied, nothing worth remembering, the stretch skipped before the "
        "model call, or the review given up on. A store-revision conflict that "
        "sent a review round again is counted as conflict_retry, which is the "
        "one non-terminal label here."
    ),
    ("outcome",),
)

MEMORY_REVIEW_SKIPS = Counter(
    "family_assistant_memory_review_skips",
    "Stretches not reviewed, by the reason the review task skipped them.",
    ("reason",),
)

MEMORY_SKIPPED_ROWS = Counter(
    "family_assistant_memory_skipped_rows",
    (
        "Message rows in stretches that were skipped rather than reviewed, by "
        "reason. A counter rather than a gauge: the design asks how much is "
        "being lost over time, and a gauge would keep only the last skip."
    ),
    ("reason",),
)

MEMORY_REVIEW_EXCLUDED_ROWS = Counter(
    "family_assistant_memory_review_excluded_rows",
    "Rows omitted from curator transcripts because their own provenance is not reusable.",
)

MEMORY_SKIPPED_USER_CHARS = Counter(
    "family_assistant_memory_skipped_user_chars",
    (
        "Characters a person wrote in stretches that were skipped rather than "
        "reviewed, by reason. This is the number the design's taint-refinement "
        "decision is gated on."
    ),
    ("reason",),
)

TASK_DUE_LATENCY = Gauge(
    "family_assistant_task_due_latency_seconds",
    (
        "Age of the oldest task in a lane that is eligible to run and has not "
        "been claimed. Zero when nothing in the lane is due."
    ),
    ("priority",),
)


# Anthropic reports uncached, cache-read and cache-write as three disjoint
# buckets, so its prompt_tokens is only the uncached remainder. Everyone else
# reports the whole prompt in prompt_tokens with the cache numbers as subsets
# of it. An unrecognised provider is assumed to follow the OpenAI convention,
# which is what an OpenAI-compatible endpoint will do.
# Claude Code reports Anthropic's usage unchanged.
_DISJOINT_PROMPT_PROVIDERS: Final = frozenset({"anthropic", "claude_agent_sdk"})

# Google reports thoughts_token_count alongside a candidates_token_count that
# excludes it; OpenAI and Anthropic fold reasoning/thinking into their output
# count. Again, an unrecognised provider is assumed to follow OpenAI.
_REASONING_OUTSIDE_OUTPUT_PROVIDERS: Final = frozenset({"google"})


def normalized_token_buckets(
    reasoning_info: MessageReasoningInfo | None,
    provider: str,
) -> dict[str, int]:
    """Split a provider's usage report into disjoint, comparable buckets.

    Returns a mapping of ``kind`` to token count holding only the buckets the
    provider actually reported, so an absent key means "not reported" rather
    than zero -- the distinction that separates a provider that does not cache
    from one that cached nothing this call.

    The kinds are disjoint by construction: ``input_uncached + input_image +
    cache_read + cache_write + cache_write_1h`` is the full prompt, ``output + output_image +
    reasoning`` is everything generated, and ``tool_use`` is what the provider
    spent on its own server-side tools -- whichever provider served the call.
    """
    if not reasoning_info:
        return {}

    key = provider.strip().lower()
    buckets: dict[str, int] = {}

    cache_read = reasoning_info.get("cached_prompt_tokens")
    cache_write = reasoning_info.get("cache_write_tokens")
    if cache_read is not None:
        buckets["cache_read"] = max(0, cache_read)
    if cache_write is not None:
        buckets["cache_write"] = max(0, cache_write)
    # One-hour writes are billed at a different multiple from the default
    # lifetime, so they are their own tier, carved out of `cache_write`.
    cache_write_1h = reasoning_info.get("cache_write_1h_tokens")
    if cache_write_1h is not None:
        buckets["cache_write_1h"] = max(0, cache_write_1h)
        buckets["cache_write"] = max(0, (cache_write or 0) - cache_write_1h)

    # Image input is priced above text input wherever a provider reports the
    # split, so it is a tier of its own and comes out of the text bucket
    # rather than being averaged into it. Cached image tokens are the overlap
    # between that split and the cache, and belong to `cache_read` alone --
    # counting them here too would put the same tokens in two buckets and
    # overstate the prompt.
    image_input = reasoning_info.get("image_input_tokens")
    uncached_image = None
    if image_input is not None:
        uncached_image = max(
            0, image_input - (reasoning_info.get("cached_image_tokens") or 0)
        )
        buckets["input_image"] = uncached_image

    prompt = reasoning_info.get("prompt_tokens")
    if prompt is not None:
        uncached = prompt
        if key not in _DISJOINT_PROMPT_PROVIDERS:
            uncached -= (cache_read or 0) + (cache_write or 0)
        uncached -= uncached_image or 0
        buckets["input_uncached"] = max(0, uncached)

    reasoning = reasoning_info.get("reasoning_tokens")
    if reasoning is not None:
        buckets["reasoning"] = max(0, reasoning)

    # Already its own bucket wherever it is reported: what the provider spent
    # running a server-side tool, billed apart from prompt and candidates.
    tool_use = reasoning_info.get("tool_use_tokens")
    if tool_use is not None:
        buckets["tool_use"] = max(0, tool_use)

    # Generated image tokens are priced well above generated text on the models
    # that emit both, so they are their own tier, carved out of the text output
    # exactly as image input is carved out of the text input.
    image_output = reasoning_info.get("image_output_tokens")
    if image_output is not None:
        buckets["output_image"] = max(0, image_output)

    completion = reasoning_info.get("completion_tokens")
    if completion is not None:
        output = completion
        if key not in _REASONING_OUTSIDE_OUTPUT_PROVIDERS:
            output -= reasoning or 0
        output -= image_output or 0
        buckets["output"] = max(0, output)

    return buckets


def current_call_attribution() -> CallAttribution:
    """Everything the call being made right now is attributed to.

    Read here rather than at each call site so a new dimension is picked up
    everywhere at once, and so "no profile" gets its label in one place.
    """
    return CallAttribution(
        profile_id=current_processing_profile() or UNATTRIBUTED_PROFILE,
        model_selection=current_model_selection(),
        service_tier=current_service_tier(),
    )


def record_llm_call(
    *,
    attribution: CallAttribution,
    provider: str,
    model: str,
    resolved_model: str | None,
    operation: str,
    outcome: str,
    error_type: str | None,
    duration_seconds: float,
    time_to_first_output_seconds: float | None,
    reasoning_info: MessageReasoningInfo | None,
) -> None:
    """Count one provider call and the tokens it consumed.

    Never raises: a metrics backend that has somehow got into a bad state must
    not take a user's reply down with it.
    """
    selection = attribution.model_selection
    labels = (
        attribution.profile_id or UNATTRIBUTED_PROFILE,
        (selection.tier if selection else None) or UNTIERED_CALL,
        provider,
        model,
        resolved_model or model,
        operation,
        # What the provider says it served, where it says: a Flex request a
        # provider quietly ran at Standard was billed at Standard.
        (reasoning_info or {}).get("service_tier") or attribution.service_tier,
    )
    try:
        LLM_CALLS.labels(*labels, outcome, error_type or "").inc()
        LLM_CALL_DURATION.labels(*labels, outcome).observe(duration_seconds)
        if time_to_first_output_seconds is not None:
            LLM_TIME_TO_FIRST_OUTPUT.labels(*labels).observe(
                time_to_first_output_seconds
            )
        _record_llm_usage(labels, provider, reasoning_info)
    except Exception:
        logger.debug("Failed to record LLM call metrics", exc_info=True)


def _record_llm_usage(
    labels: tuple[str, ...],
    provider: str,
    reasoning_info: MessageReasoningInfo | None,
) -> None:
    """Count a call's tokens, and the cache divergence its provider diagnosed."""
    for kind, count in normalized_token_buckets(reasoning_info, provider).items():
        LLM_TOKENS.labels(*labels, kind).inc(count)
    if reasoning_info and (reason := reasoning_info.get("cache_miss_reason")):
        LLM_CACHE_MISSES.labels(*labels, reason).inc()


_RATE_LIMIT_STATUS_VALUES: Final = {"allowed": 0, "allowed_warning": 1, "rejected": 2}


def record_claude_agent_session(profile: str, outcome: str) -> None:
    """Count one Claude Agent SDK session by how it ended."""
    try:
        CLAUDE_AGENT_SESSIONS.labels(profile, outcome).inc()
    except Exception:
        logger.debug("Failed to record Claude agent session", exc_info=True)


def record_claude_agent_wake(profile: str, decision: str) -> None:
    """Count one delegation wake by whether it resumed its session."""
    try:
        CLAUDE_AGENT_WAKES.labels(profile, decision).inc()
    except Exception:
        logger.debug("Failed to record Claude agent wake", exc_info=True)


def record_claude_agent_ready(profile: str, *, ready: bool) -> None:
    CLAUDE_AGENT_READY.labels(profile).set(1 if ready else 0)


def record_claude_subscription_rate_limit(
    *,
    rate_limit_type: str | None,
    status: str,
    utilization: float | None,
    resets_at: int | None,
) -> None:
    """Record what Claude Code last said about a subscription window."""
    window = rate_limit_type or "unknown"
    value = _RATE_LIMIT_STATUS_VALUES.get(status)
    if value is not None:
        CLAUDE_SUBSCRIPTION_RATE_LIMIT_STATUS.labels(window).set(value)
    if utilization is not None:
        CLAUDE_SUBSCRIPTION_UTILIZATION.labels(window).set(utilization)
    if resets_at is not None:
        CLAUDE_SUBSCRIPTION_RESETS_AT.labels(window).set(resets_at)


def record_indexing_documents(
    *,
    source_type: str,
    outcome: str,
    count: int,
) -> None:
    """Count documents an indexing pass embedded or skipped. Never raises."""
    if count <= 0:
        return
    try:
        INDEXING_DOCUMENTS.labels(source_type, outcome).inc(count)
    except Exception:
        logger.debug("Failed to record indexing metrics", exc_info=True)


def record_model_routing(
    *,
    profile: str,
    mode: str,
    outcome: str,
    tier: str | None,
    latency_seconds: float,
) -> None:
    """Count one Auto classification. Never raises.

    ``mode`` rides on the counter because shadow and active decisions are not
    comparable: a shadow ``deep`` is a recommendation nothing acted on, an
    active one is spend. A deployment mid-rollout has both, and a series that
    conflated them would show the flip as a change in the model's behaviour.
    """
    try:
        MODEL_ROUTING_DECISIONS.labels(
            profile, mode, outcome, tier or UNROUTED_TIER
        ).inc()
        MODEL_ROUTING_LATENCY.labels(profile, outcome).observe(latency_seconds)
    except Exception:
        logger.debug("Failed to record model routing metrics", exc_info=True)


def record_decision_filter(
    *,
    surface: str,
    mode: str,
    outcome: str,
    change: str,
    latency_seconds: float,
) -> None:
    """Count one decision-model filter run. Never raises."""
    try:
        DECISION_FILTER_DECISIONS.labels(surface, mode, outcome, change).inc()
        DECISION_FILTER_LATENCY.labels(surface, outcome).observe(latency_seconds)
    except Exception:
        logger.debug("Failed to record decision filter metrics", exc_info=True)


def record_tool_call(
    *,
    profile: str,
    tool: str,
    outcome: str,
    duration_seconds: float,
) -> None:
    """Count one tool execution. Never raises.

    ``outcome`` is how the execution ended -- ``returned``, ``denied``,
    ``not_found``, ``cancelled`` or ``error`` -- not whether the tool
    succeeded at its job. Nothing here can tell the difference: a tool reports
    an expected failure by returning a ``ToolResult``, and that type has no
    status field. Calling the returning case ``success`` would let a tool error
    rate read as healthy while real failures flowed through it.
    """
    try:
        TOOL_CALLS.labels(profile, tool, outcome).inc()
        TOOL_DURATION.labels(profile, tool).observe(duration_seconds)
    except Exception:
        logger.debug("Failed to record tool call metrics", exc_info=True)


def record_task_enqueued(task_type: str, priority: str) -> None:
    """Count one task written to the queue. Never raises.

    Recorded where the row is written rather than where the caller decided to
    write it, so a producer added later is counted by construction. This is the
    counter that makes a self-perpetuating chain visible: a type whose enqueue
    rate tracks its completion rate one-for-one while its depth never rises is
    regenerating itself, which no depth metric can show.
    """
    try:
        TASKS_ENQUEUED.labels(task_type, priority).inc()
    except Exception:
        logger.debug("Failed to record task enqueue metrics", exc_info=True)


def record_task_processed(
    *,
    task_type: str,
    priority: str,
    outcome: str,
    duration_seconds: float | None,
) -> None:
    """Count one task execution and how long its handler ran. Never raises.

    ``outcome`` is ``completed``, ``retried`` or ``failed``. ``retried`` is an
    execution that ended in an error the queue will try again, so a task that
    eventually succeeds contributes one ``completed`` and one ``retried`` per
    failed attempt.

    ``duration_seconds`` is ``None`` when no handler ran -- a task the worker
    rejected before dispatch is still a terminal outcome the counter must
    carry, but a zero-length observation would misdescribe the histogram.
    """
    try:
        TASKS_PROCESSED.labels(task_type, priority, outcome).inc()
        if duration_seconds is not None:
            TASK_DURATION.labels(task_type, priority).observe(duration_seconds)
    except Exception:
        logger.debug("Failed to record task processing metrics", exc_info=True)


def record_memory_conversations_due(counts: Mapping[str, int]) -> None:
    """Publish one sweep's view of the review backlog. Never raises.

    Every reason is reported on every sweep, zeroes included, so a series does
    not go stale at its last non-zero value once the backlog clears.
    """
    try:
        for reason, count in counts.items():
            MEMORY_CONVERSATIONS_DUE.labels(reason).set(count)
    except Exception:
        logger.debug("Failed to record memory conversations due metric", exc_info=True)


def record_memory_review_enqueued(*, interface_type: str, outcome: str) -> None:
    """Count one due conversation the sweep acted on. Never raises.

    ``outcome`` separates a review that was enqueued from one that was skipped
    because a review of the same conversation was already in flight, which is
    how a conversation whose reviews never finish shows up as a flat enqueue
    rate against a rising skip rate.
    """
    try:
        MEMORY_REVIEWS_ENQUEUED.labels(interface_type, outcome).inc()
    except Exception:
        logger.debug("Failed to record memory review enqueue metric", exc_info=True)


def record_memory_review_outcome(outcome: str) -> None:
    """Count one review that reached an outcome. Never raises."""
    try:
        MEMORY_REVIEWS.labels(outcome).inc()
    except Exception:
        logger.debug("Failed to record memory review outcome metric", exc_info=True)


def record_memory_review_skip(*, reason: str, rows: int, user_chars: int) -> None:
    """Count one skipped stretch and the volume it took with it. Never raises.

    The three move together because they answer one question -- how much is
    this conservative skip costing -- and recording them apart would let a
    partial failure leave the rows counted and the characters not.
    """
    try:
        MEMORY_REVIEW_SKIPS.labels(reason).inc()
        MEMORY_SKIPPED_ROWS.labels(reason).inc(rows)
        MEMORY_SKIPPED_USER_CHARS.labels(reason).inc(user_chars)
    except Exception:
        logger.debug("Failed to record memory review skip metrics", exc_info=True)


def record_memory_review_excluded_rows(count: int) -> None:
    """Count covered rows omitted from a curator transcript."""
    try:
        MEMORY_REVIEW_EXCLUDED_ROWS.inc(count)
    except Exception:
        logger.debug("Failed to record memory excluded-row metric", exc_info=True)


def record_task_queue_state(
    *,
    priority: str,
    scheduled: int,
    due: int,
    processing: int,
    stalled: int,
    exhausted: int,
    due_latency_seconds: float,
) -> None:
    """Publish one sample of one lane's share of the queue. Never raises.

    Sampled from one place -- the worker pool's health monitor -- rather than by
    every worker on every poll, so the numbers are one consistent reading of the
    queue instead of several interleaved ones. The caller reports every lane on
    every sample and every state within it, zeroes included, so a series does
    not go stale at its last non-zero value when the condition it reports
    clears.
    """
    states = (
        ("scheduled", scheduled),
        ("due", due),
        ("processing", processing),
        ("stalled", stalled),
        ("exhausted", exhausted),
    )
    try:
        for state, count in states:
            TASKS_QUEUED.labels(priority, state).set(count)
        TASK_DUE_LATENCY.labels(priority).set(due_latency_seconds)
    except Exception:
        logger.debug("Failed to record task queue state metrics", exc_info=True)


class TurnMetrics:
    """Counts one processing turn, from construction to :meth:`finish`.

    An object rather than a context manager because its only caller is an
    async generator, where a ``with`` block wrapped around a ``yield`` is the
    shape whose cleanup may not run.

    How many LLM calls a turn took is not a metric of its own: it is
    ``rate(family_assistant_llm_calls_total) /
    rate(family_assistant_turns_total)`` on the same profile, which the two
    counters already answer.
    """

    def __init__(self, profile: str) -> None:
        self._profile = profile
        self._started = time.monotonic()
        self._finished = False
        TURNS_IN_PROGRESS.labels(profile).inc()

    def finish(self, outcome: str) -> None:
        """Record the turn as having ended *outcome*. Idempotent, never raises.

        ``outcome`` is ``success``, ``error`` or ``cancelled``; a browser that
        navigated away is not a failure, and folding it into ``error`` would
        fire an error-rate alert on ordinary use.
        """
        if self._finished:
            return
        self._finished = True
        try:
            TURNS_IN_PROGRESS.labels(self._profile).dec()
            TURNS.labels(self._profile, outcome).inc()
            TURN_DURATION.labels(self._profile, outcome).observe(
                time.monotonic() - self._started
            )
        except Exception:
            logger.debug("Failed to record turn metrics", exc_info=True)


async def instrumented_llm_request[R](
    *,
    provider: str,
    model: str,
    operation: str,
    request: Callable[[], Awaitable[R]],
    usage: Callable[[R], MessageReasoningInfo | None] | None = None,
    error_usage: Callable[[BaseException], MessageReasoningInfo | None] | None = None,
    served_model: Callable[[R], str | None] | None = None,
    error_served_model: Callable[[BaseException], str | None] | None = None,
) -> R:
    """Count one provider request that is not a chat call.

    For the surfaces that reach a provider without going through
    :class:`~family_assistant.llm.utils.call_telemetry.LLMCallTelemetry` --
    image generation and embeddings -- where a span and a diagnostics record
    would say nothing the caller's own logging does not, but the spend is
    real and has to land in the same counters as everything else.

    ``usage`` is optional because not every such surface reports tokens, and
    not every one is billed in them: image models bill per image on some
    providers and per output token on others, so the call counter is the meter
    that holds everywhere and tokens are recorded only where reported.

    ``error_usage`` is the same reader for the failure path, where a provider
    that ran and then failed still reports what it spent -- a video generation
    that reaches a terminal ``failed`` status is billed for the work it did.
    Without it those calls record tokens of zero, which understates exactly the
    runs that got far enough to cost something.

    ``served_model`` reads back the model the provider says it actually used,
    where it says so. Without it the ``resolved_model`` label repeats the
    requested one, which makes provider-side routing and alias resolution
    invisible on exactly the calls where an alias is most common.
    ``error_served_model`` is its failure-path counterpart, so a run that
    failed after the provider named its model is not filed under the alias --
    which would put a model's failures under a different label than its
    successes, and defeat comparing the two.
    """
    started = time.monotonic()
    attribution = current_call_attribution()

    def record(
        outcome: str,
        error_type: str | None,
        response: R | None,
        error: BaseException | None = None,
    ) -> None:
        record_llm_call(
            attribution=attribution,
            provider=provider,
            model=model,
            resolved_model=_request_served_model(response, error),
            operation=operation,
            outcome=outcome,
            error_type=error_type,
            duration_seconds=time.monotonic() - started,
            time_to_first_output_seconds=None,
            reasoning_info=_request_usage(response, error),
        )

    def _request_served_model(
        response: R | None, error: BaseException | None
    ) -> str | None:
        if response is not None and served_model is not None:
            return served_model(response)
        if error is not None and error_served_model is not None:
            return error_served_model(error)
        return None

    def _request_usage(
        response: R | None, error: BaseException | None
    ) -> MessageReasoningInfo | None:
        if response is not None and usage is not None:
            return usage(response)
        if error is not None and error_usage is not None:
            return error_usage(error)
        return None

    try:
        response = await request()
    except Exception as exc:
        record("error", type(exc).__name__, None, exc)
        raise
    except BaseException:
        # Cancellation is not a provider failure, but the request still ran and
        # may still be billed, so it is counted rather than dropped.
        record("cancelled", None, None)
        raise
    record("success", None, response)
    return response
