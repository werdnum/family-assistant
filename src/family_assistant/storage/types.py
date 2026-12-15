"""Type definitions for storage layer return types."""

from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal, NotRequired, TypedDict

if TYPE_CHECKING:
    from family_assistant.llm.google_types import GeminiProviderMetadata
    from family_assistant.llm.messages import (
        MessageAttachmentMetadata,
        MessageReasoningInfo,
        ProviderMetadataDict,
    )
    from family_assistant.llm.tool_call import ToolCallItem
    from family_assistant.security.taint import TaintMetadata

MatchConditions = dict[str, str | int | float | bool]


class ActionConfig(TypedDict, total=False):
    """Action config for wake_llm or script action types.

    Fields are all optional since different action types use different subsets.
    """

    # wake_llm fields
    context: str
    include_event_data: bool
    # Where the action's wakes land: "home", "source" (also what an absent key
    # means) or "new" (wake_llm only); see family_assistant.actions.
    conversation: str
    # script fields (inline)
    script_code: str
    # script fields (stored script reference)
    script_name: str
    # ast-grep-ignore: no-dict-any - arbitrary user-defined parameters for stored scripts
    parameters: dict[str, Any]
    timeout: int
    task_name: str


class EventConditionEvaluatorConfig(TypedDict, total=False):
    """Config dict passed to EventConditionEvaluator and EventConditionValidator."""

    script_execution_timeout_ms: int
    script_size_limit_bytes: int


class EventListenerDict(TypedDict):
    """Type definition for event listener records returned from repository."""

    id: int
    name: str
    description: str | None
    source_id: str  # EventSourceType value
    match_conditions: MatchConditions
    action_type: str  # EventActionType value
    action_config: ActionConfig | None
    condition_script: str | None
    conversation_id: str
    interface_type: str  # InterfaceType value
    one_time: bool
    enabled: bool
    processing_profile_id: str | None
    created_by_user_id: str | None
    created_at: datetime
    daily_executions: int
    daily_reset_at: datetime | None
    last_execution_at: datetime | None
    # ast-grep-ignore: no-dict-any - the stored definition record is JSON as written
    definition_record: dict[str, Any] | None


class ScheduleAutomationDict(TypedDict):
    """Type definition for schedule automation records returned from repository."""

    id: int
    name: str
    description: str | None
    conversation_id: str
    interface_type: str  # InterfaceType value
    recurrence_rule: str
    next_scheduled_at: datetime | None
    recurrence_anchor: datetime
    action_type: str  # EventActionType value
    action_config: ActionConfig
    enabled: bool
    processing_profile_id: str | None
    created_by_user_id: str | None
    created_at: datetime
    last_execution_at: datetime | None
    execution_count: int
    # ast-grep-ignore: no-dict-any - the stored definition record is JSON as written
    definition_record: dict[str, Any] | None


class RecentEventDict(TypedDict):
    """Type definition for recent event records returned from repository."""

    id: int
    event_id: str
    source_id: str  # EventSourceType value
    # ast-grep-ignore: no-dict-any - event_data contains arbitrary JSON from external sources (Home Assistant, webhooks) with no fixed schema
    event_data: dict[str, Any]
    triggered_listener_ids: list[int] | None
    timestamp: datetime
    created_at: datetime


class TaskDict(TypedDict):
    """Type definition for task records returned from repository."""

    id: int
    task_id: str
    task_type: str
    # ast-grep-ignore: no-dict-any - payload is unstructured JSON from multiple task types
    payload: dict[str, Any] | None
    scheduled_at: datetime | None
    created_at: datetime
    status: str
    locked_by: str | None
    locked_at: datetime | None
    error: str | None
    retry_count: int
    max_retries: int
    recurrence_rule: str | None
    original_task_id: str | None
    priority: int


class ErrorLogRow(TypedDict):
    """Type definition for error log records returned from repository."""

    id: int
    timestamp: datetime
    logger_name: str
    level: str
    message: str
    exception_type: str | None
    exception_message: str | None
    traceback: str | None
    module: str | None
    function_name: str | None
    # ast-grep-ignore: no-dict-any - extra_data is freeform JSON metadata from logging context
    extra_data: dict[str, Any] | None


class TaintAuditSourceSummary(TypedDict):
    """Compact taint source summary persisted in audit rows."""

    source_type: str
    # Absent on rows written before sources carried the introducing tool.
    tool_name: NotRequired[str | None]
    source_id: str | None
    tier: str
    labels: list[str]
    reason: str


class TaintAuditArgumentsSummary(TypedDict):
    """Audit-safe summary of tool argument shape."""

    keys: list[str]
    value_types: dict[str, str]


class TaintAuditReviewContext(TypedDict, total=False):
    """Audit-safe summary of the policy contexts delegated to a reviewer."""

    parent_script_review_id: str | None
    script_authorization: str
    delegating_contexts: list[str]
    allowed_verdicts: list[str]
    enforce_available_verdicts: list[str]
    fallback_verdict: str
    used_fallback: bool
    destination_echo: bool | None
    watched_tools: list[str]
    total_source_count: int
    distinct_source_count: int
    omitted_source_count: int
    browser_scope: str
    is_resume: bool
    has_attachments: bool
    reviewer_revision: str
    human_decision_count: int
    human_question_answer_count: int


class TaintAuditEventRow(TypedDict):
    """Type definition for durable runtime taint audit events."""

    event_id: str
    created_at: datetime
    event_type: str
    conversation_id: str
    turn_id: str | None
    processing_profile_id: str | None
    subconversation_id: str | None
    tool_name: str
    tool_call_id: str | None
    sink_class: str | None
    max_tier: str
    result_tier: str | None
    previous_tier: str | None
    sources_json: list[TaintAuditSourceSummary]
    requested_outcome: str | None
    effective_outcome: str | None
    mode: str | None
    review_verdict: str | None
    review_status: str | None
    review_latency_ms: float | None
    review_context_json: TaintAuditReviewContext | None
    reason: str
    arguments_summary_json: TaintAuditArgumentsSummary | None
    artifact_id: str | None


class ListenerExecutionStatsDict(TypedDict):
    """Type definition for listener execution statistics."""

    total_executions: int
    daily_executions: int
    daily_limit: int
    last_execution_at: datetime | None
    recent_events: list[RecentEventDict]


class ScheduleExecutionStatsDict(TypedDict):
    """Type definition for schedule automation execution statistics."""

    total_executions: int
    last_execution_at: datetime | None
    next_scheduled_at: datetime | None
    # ast-grep-ignore: no-dict-any - recent task execution rows have dynamic fields from worker_tasks table
    recent_executions: list[dict[str, Any]]


class ReviewRejectedArtifactDict(TypedDict):
    """One artifact a review-rejection card links to, keyed as artifact review keys it."""

    kind: str
    id: int
    name: str


ReviewRejectionStage = Literal["admission", "firing"]
"""Which review refused: the one judging a definition as it was saved, or as it fired."""


class ReviewRejectionNoticeDict(TypedDict):
    """What a review-rejection card shows: which automation, why, and what to review."""

    stage: ReviewRejectionStage
    automation_name: str
    reason: str
    artifacts: list[ReviewRejectedArtifactDict]


class MessageHistoryRow(TypedDict):
    """Type definition for deserialized message history records.

    Represents a message after JSON fields have been deserialized by
    _process_message_row / _process_message_row_as_dict.
    """

    internal_id: int
    interface_type: str
    conversation_id: str
    interface_message_id: str | None
    turn_id: str | None
    thread_root_id: int | None
    timestamp: datetime
    role: str
    content: str | None
    tool_calls: "list[ToolCallItem] | None"
    reasoning_info: "MessageReasoningInfo | None"
    tool_call_id: str | None
    error_traceback: str | None
    processing_profile_id: str | None
    subconversation_id: str | None
    user_id: str | None
    attachments: "list[MessageAttachmentMetadata] | None"
    tool_name: str | None
    provider_metadata: "ProviderMetadataDict | GeminiProviderMetadata | None"
    taint_metadata_json: "TaintMetadata | None"
    taint_metadata_version: str | None
    taint_metadata: "TaintMetadata | None"
    is_internal: bool
    # The thread a Home row echoes, when it is a finished thread's echo.
    echoed_from_conversation_id: str | None
    # The thread a Home row's turn was moved into, when it marks a move.
    moved_to_conversation_id: str | None
    # The thread the user started, when a Home row marks one.
    started_thread_conversation_id: str | None
    # What a review-rejection card names, when the row is one.
    review_rejection: ReviewRejectionNoticeDict | None
    review_rejection_key: str | None
    suggested_responses: NotRequired[list[str] | None]
    user_question_id: NotRequired[str | None]
    # The cursor of the transaction that last wrote the row (see
    # storage/sync_tracking.py). Absent on rows built outside a query.
    sync_cursor: NotRequired[int]


class ConversationSummaryRow(TypedDict):
    """Type definition for conversation summary records from get_conversation_summaries."""

    conversation_id: str
    last_message: str
    summary: str | None
    last_timestamp: datetime
    message_count: int
    interface_type: str
    match_excerpt: str | None
