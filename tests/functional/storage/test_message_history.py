"""Functional tests for message history storage operations."""

import logging
import uuid
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from family_assistant.llm.messages import (
    AssistantMessage,
    SystemMessage,
    ToolMessage,
    UserMessage,
)
from family_assistant.security.taint import (
    InMemoryTurnTaintTracker,
    SensitiveReadScope,
    SourceTrustTier,
    TaintPolicyConfig,
    TaintPolicyMode,
    TaintSource,
    TaintSourceType,
    TurnTaintState,
)
from family_assistant.storage.database import Database, set_engine_history_taint_epoch
from family_assistant.tools.catalog import LOCAL_TOOL_REGISTRATIONS
from family_assistant.tools.infrastructure import (
    LocalToolsProvider,
    PolicyEnforcingToolsProvider,
    TaintTrackingToolsProvider,
)
from family_assistant.tools.policy import (
    PolicyEngine,
    ToolPolicyConfig,
    ToolPolicyDecision,
)
from family_assistant.tools.types import ToolExecutionContext, ToolResult


@pytest.fixture
def db_context(db_engine: AsyncEngine) -> Database:
    """Database handle over the backend-parameterized, migrated test engine."""
    return Database(engine=db_engine, base_delay=0.01)


@pytest.mark.asyncio
async def test_add_message_without_taint_metadata_logs_regression_guard(
    db_context: Database,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Assistant/tool rows persisted without taint metadata trip the write guard."""
    conversation_id = str(uuid.uuid4())
    repo_logger = "family_assistant.storage.repositories.message_history"

    with caplog.at_level(logging.ERROR, logger=repo_logger):
        assistant_id = await db_context.message_history.add_message(
            AssistantMessage(content="no metadata"),
            interface_type="test_guard",
            conversation_id=conversation_id,
            timestamp=datetime.now(UTC),
        )
        tool_id = await db_context.message_history.add_message(
            ToolMessage(tool_call_id="call_1", content="{}", name="some_tool"),
            interface_type="test_guard",
            conversation_id=conversation_id,
            timestamp=datetime.now(UTC),
        )

    assert assistant_id is not None
    assert tool_id is not None
    guard_records = [
        record
        for record in caplog.records
        if "taint_metadata_missing_at_write" in record.getMessage()
    ]
    assert len(guard_records) == 2

    # Rows with metadata (or non-applicable roles) do not trip the guard.
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger=repo_logger):
        classified_id = await db_context.message_history.add_message(
            AssistantMessage(
                content="with metadata",
                taint_metadata=TurnTaintState.empty().to_metadata(),
            ),
            interface_type="test_guard",
            conversation_id=conversation_id,
            timestamp=datetime.now(UTC),
        )
        system_id = await db_context.message_history.add_message(
            SystemMessage(content="system trigger"),
            interface_type="test_guard",
            conversation_id=conversation_id,
            timestamp=datetime.now(UTC),
        )

    assert classified_id is not None
    assert system_id is not None
    assert not any(
        "taint_metadata_missing_at_write" in record.getMessage()
        for record in caplog.records
    )

    classified_row = await db_context.message_history.get_row_by_internal_id(
        classified_id
    )
    assert classified_row is not None
    assert classified_row["taint_metadata_version"] == "runtime_v3"


@pytest.mark.asyncio
async def test_subconversation_taint_carries_the_delegate_turns_sensitive_reads(
    db_context: Database,
) -> None:
    conversation_id = str(uuid.uuid4())
    subconversation_id = str(uuid.uuid4())
    read = SensitiveReadScope(
        kind="documents", qualifier="search_documents", surfaced_ids=frozenset()
    )
    await db_context.message_history.add_message(
        AssistantMessage(
            content="found it",
            taint_metadata=(
                TurnTaintState
                .empty()
                .add_sensitive_read(read, "model_generated")
                .to_metadata()
            ),
        ),
        interface_type="web",
        conversation_id=conversation_id,
        subconversation_id=subconversation_id,
        timestamp=datetime.now(UTC),
    )

    merged_metadata = (
        await db_context.message_history.get_merged_taint_metadata_for_subconversation(
            interface_type="web",
            conversation_id=conversation_id,
            subconversation_id=subconversation_id,
        )
    )

    merged = TurnTaintState.empty().with_sensitive_reads_from(merged_metadata)
    assert [record.scope for record in merged.sensitive_reads] == [read]


@pytest.mark.asyncio
async def test_subconversation_taint_merges_tool_rows_after_assistant(
    db_context: Database,
) -> None:
    conversation_id = str(uuid.uuid4())
    subconversation_id = str(uuid.uuid4())
    await db_context.message_history.add_message(
        AssistantMessage(
            content="calling a tool",
            taint_metadata=TurnTaintState.empty().to_metadata(),
        ),
        interface_type="web",
        conversation_id=conversation_id,
        subconversation_id=subconversation_id,
        timestamp=datetime.now(UTC),
    )
    untrusted_tool_taint = TurnTaintState.empty().add_source(
        TaintSource(
            source_type=TaintSourceType.TOOL_OUTPUT,
            source_id="call_untrusted",
            tier=SourceTrustTier.UNKNOWN_EXTERNAL,
            labels=frozenset(),
            reason="untrusted tool output",
        )
    )
    await db_context.message_history.add_message(
        ToolMessage(
            tool_call_id="call_untrusted",
            content="external result",
            name="external_tool",
            taint_metadata=untrusted_tool_taint.to_metadata(),
        ),
        interface_type="web",
        conversation_id=conversation_id,
        subconversation_id=subconversation_id,
        timestamp=datetime.now(UTC),
    )

    merged_metadata = (
        await db_context.message_history.get_merged_taint_metadata_for_subconversation(
            interface_type="web",
            conversation_id=conversation_id,
            subconversation_id=subconversation_id,
        )
    )

    assert merged_metadata is not None
    assert (
        TurnTaintState.from_metadata(merged_metadata).max_tier
        == SourceTrustTier.UNKNOWN_EXTERNAL
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("external_taint", [False, True])
async def test_script_preparation_error_persists_taint_metadata(
    db_engine: AsyncEngine,
    db_context: Database,
    caplog: pytest.LogCaptureFixture,
    external_taint: bool,
) -> None:
    """Preparation errors persist classified history without write or read alarms."""
    now = datetime.now(UTC)
    set_engine_history_taint_epoch(db_engine, now - timedelta(days=1))
    conversation_id = str(uuid.uuid4())
    state = TurnTaintState.empty()
    if external_taint:
        state = state.add_source(
            TaintSource(
                source_type=TaintSourceType.EMAIL,
                source_id="external-message",
                tier=SourceTrustTier.UNKNOWN_EXTERNAL,
                labels=frozenset(),
                reason="External content already present in the turn.",
            )
        )
    provider = TaintTrackingToolsProvider(
        PolicyEnforcingToolsProvider(
            LocalToolsProvider(
                registrations=[
                    item
                    for item in LOCAL_TOOL_REGISTRATIONS
                    if item.definition["function"]["name"] == "execute_script"
                ]
            ),
            PolicyEngine.from_policy_config(
                ToolPolicyConfig(default_decision=ToolPolicyDecision.ALLOW)
            ),
        ),
        taint_policy=TaintPolicyConfig(mode=TaintPolicyMode.ENFORCE),
    )
    context = ToolExecutionContext(
        interface_type="test",
        conversation_id=conversation_id,
        user_name="Test User",
        turn_id=str(uuid.uuid4()),
        db_context=db_context,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        credential_resolvers=None,
        api_backend=None,
        timezone=ZoneInfo("UTC"),
        taint_tracker=InMemoryTurnTaintTracker(state),
    )

    result = await provider.execute_tool(
        "execute_script", {"script": "def broken("}, context, "script-error"
    )
    assert isinstance(result, ToolResult)
    assert "Syntax error" in result.get_text()
    internal_id = await db_context.message_history.add_message(
        ToolMessage(
            tool_call_id="script-error",
            name="execute_script",
            content=result.get_text(),
            taint_metadata=context.tool_result_taint_metadata.get("script-error"),
        ),
        interface_type="test",
        conversation_id=conversation_id,
        timestamp=now,
    )
    history = await db_context.message_history.get_recent(
        interface_type="test", conversation_id=conversation_id, limit=5
    )

    assert internal_id is not None
    row = await db_context.message_history.get_row_by_internal_id(internal_id)
    assert row is not None
    assert row["taint_metadata_version"] == "runtime_v3"
    assert len(history) == 1
    assert isinstance(history[0], ToolMessage)
    assert history[0].taint_metadata == state.with_authorship_floor().to_metadata()
    assert not any(
        alarm in record.getMessage()
        for record in caplog.records
        for alarm in (
            "taint_metadata_missing_at_write",
            "post_epoch_missing_taint_metadata",
        )
    )


async def _add_review_rejection_card(
    db_context: Database, conversation_id: str
) -> None:
    await db_context.message_history.add_message(
        UserMessage(
            content="Turn on the porch light at dusk",
            taint_metadata=TurnTaintState.empty().to_metadata(),
            authorship_taint_metadata=TurnTaintState.empty().to_metadata(),
        ),
        interface_type="web",
        conversation_id=conversation_id,
        timestamp=datetime(2026, 11, 16, 8, 0, tzinfo=UTC),
        processing_profile_id="default_assistant",
        turn_id="turn-1",
    )
    card_id = await db_context.message_history.add_review_rejection_notice(
        interface_type="web",
        conversation_id=conversation_id,
        notice={
            "stage": "firing",
            "automation_name": "Porch light",
            "reason": "Not aligned with the request.",
            "artifacts": [{"kind": "event", "id": 3, "name": "Porch light"}],
        },
        key="porch-light",
        content="Script review stopped “Porch light” from running.",
        taint_metadata=TurnTaintState.empty().to_metadata(),
        now=datetime(2026, 11, 16, 9, 0, tzinfo=UTC),
    )
    assert card_id is not None


@pytest.mark.asyncio
async def test_review_rejection_card_is_outside_every_profile_history(
    db_context: Database,
) -> None:
    await _add_review_rejection_card(db_context, "web_conv_card")

    history = await db_context.message_history.get_recent(
        interface_type="web",
        conversation_id="web_conv_card",
        processing_profile_id="default_assistant",
        current_time=datetime(2026, 11, 16, 10, 0, tzinfo=UTC),
    )

    assert [message.content for message in history] == [
        "Turn on the porch light at dusk"
    ]


@pytest.mark.asyncio
async def test_review_rejection_card_is_not_a_home_message(
    db_context: Database,
) -> None:
    await _add_review_rejection_card(db_context, "web_conv_card")

    rows = await db_context.message_history.recent_home_messages(
        conversation_id="web_conv_card", limit=10, history_taint_epoch=None
    )

    assert [row.content for row in rows] == ["Turn on the porch light at dusk"]
