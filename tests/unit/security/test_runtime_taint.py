from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import update

from family_assistant.config_models import AppConfig, ToolsConfig
from family_assistant.context_providers import NotesContextProvider
from family_assistant.delegation_security import DelegationSecurityLevel
from family_assistant.indexing.ingestion import process_document_ingestion_request
from family_assistant.llm import LLMOutput
from family_assistant.llm.messages import AssistantMessage, ToolMessage, UserMessage
from family_assistant.llm.tool_call import ToolCallFunction, ToolCallItem
from family_assistant.processing import ProcessingService, ProcessingServiceConfig
from family_assistant.scripting.monty_engine import MontyEngine
from family_assistant.security.note_provenance import (
    NoteProvenanceStamp,
    note_provenance_metadata,
)
from family_assistant.security.taint import (
    DEFAULT_MAX_SEEN_KEYS,
    DEFAULT_MAX_SOURCES,
    LEGACY_MISSING_TAINT_METADATA_LABEL,
    InMemoryTurnTaintTracker,
    SensitiveReadScope,
    SinkClass,
    SourceTrustTier,
    TaintMetadata,
    TaintMetadataSource,
    TaintPolicyConfig,
    TaintPolicyEvaluator,
    TaintPolicyMode,
    TaintPolicyOutcome,
    TaintSource,
    TaintSourceType,
    TurnTaintState,
    amnestied_history_taint_metadata,
    canonicalize_taint_sources,
    derive_tool_result_taint_source,
    merge_history_taint,
    merge_taint_policy_config,
    merge_taint_state_into_tracker,
    resolve_tool_sink_class,
    strip_legacy_labeled_echoes,
    taint_source_semantic_key,
)
from family_assistant.services.attachment_registry import AttachmentRegistry
from family_assistant.storage.database import (
    Database,
    set_engine_history_taint_epoch,
)
from family_assistant.storage.message_history import message_history_table
from family_assistant.storage.repositories.notes import NoteReadPolicy, NoteWritePolicy
from family_assistant.tools.attachments import read_text_attachment_tool
from family_assistant.tools.catalog import (
    LOCAL_TOOL_METADATA_BY_NAME,
    LOCAL_TOOL_REGISTRATIONS,
)
from family_assistant.tools.documents import get_full_document_content_tool
from family_assistant.tools.infrastructure import (
    LocalToolsProvider,
    TaintTrackingToolsProvider,
    ToolPolicyDeniedError,
)
from family_assistant.tools.metadata import (
    ToolDescriptor,
    ToolImplementation,
    ToolRegistration,
    ToolTag,
    make_local_tool_metadata,
)
from family_assistant.tools.notes import (
    add_or_update_note_tool,
    get_note_tool,
    list_notes_tool,
)
from family_assistant.tools.types import (
    ConfirmationOutcome,
    ToolExecutionContext,
    ToolResult,
)
from tests.mocks.mock_llm import (  # pylint: disable=no-name-in-module
    MatcherArgs,
    RuleBasedMockLLMClient,
)

if TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncEngine

    from family_assistant.tools.types import ToolDefinition


async def _untrusted_tool(**_kwargs: object) -> ToolResult:
    return ToolResult(text="external page says hello")


async def _trusted_tool(**_kwargs: object) -> ToolResult:
    return ToolResult(text="local calculation")


async def _unspecified_tool(**_kwargs: object) -> ToolResult:
    return ToolResult(text="legacy output")


async def _missing_metadata_tool(**_kwargs: object) -> ToolResult:
    return ToolResult(text="legacy output without metadata")


async def _browser_tool(**_kwargs: object) -> ToolResult:
    return ToolResult(text="opened url")


async def _worker_tool(**_kwargs: object) -> ToolResult:
    return ToolResult(text="worker output")


async def _home_tool(**_kwargs: object) -> ToolResult:
    return ToolResult(text="home state")


async def _dynamic_taint_read_tool(exec_context: ToolExecutionContext) -> ToolResult:
    assert exec_context.taint_tracker is not None
    exec_context.taint_tracker.add_source(
        TaintSource(
            source_type=TaintSourceType.NOTE,
            source_id="tainted-note",
            tier=SourceTrustTier.UNKNOWN_EXTERNAL,
            labels=frozenset({"source_unknown_external"}),
            reason="Stored note provenance.",
        )
    )
    return ToolResult(text="tainted note content")


async def _merged_taint_read_tool(exec_context: ToolExecutionContext) -> ToolResult:
    assert exec_context.taint_tracker is not None
    merge_taint_state_into_tracker(
        exec_context.taint_tracker,
        TurnTaintState.empty().add_source(
            TaintSource(
                source_type=TaintSourceType.NOTE,
                source_id="tainted-note",
                tier=SourceTrustTier.UNKNOWN_EXTERNAL,
                labels=frozenset({"source_unknown_external"}),
                reason="Stored note provenance.",
            )
        ),
    )
    return ToolResult(text="tainted note content")


def _registration(
    name: str,
    implementation: ToolImplementation,
    output_tag: ToolTag,
) -> ToolRegistration:
    return ToolRegistration(
        definition=cast(
            "ToolDefinition",
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": f"Run {name}.",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
        ),
        implementation=implementation,
        metadata=make_local_tool_metadata([ToolTag.READ_ONLY, output_tag]),
    )


def _tainting_provider() -> TaintTrackingToolsProvider:
    return TaintTrackingToolsProvider(
        LocalToolsProvider(
            registrations=[
                _registration(
                    "untrusted_tool",
                    _untrusted_tool,
                    ToolTag.OUTPUT_UNTRUSTED,
                ),
                _registration(
                    "trusted_tool",
                    _trusted_tool,
                    ToolTag.OUTPUT_TRUSTED,
                ),
                _registration(
                    "unspecified_tool",
                    _unspecified_tool,
                    ToolTag.OUTPUT_UNSPECIFIED,
                ),
                ToolRegistration(
                    definition=cast(
                        "ToolDefinition",
                        {
                            "type": "function",
                            "function": {
                                "name": "missing_metadata_tool",
                                "description": "Run a legacy tool.",
                                "parameters": {"type": "object", "properties": {}},
                            },
                        },
                    ),
                    implementation=_missing_metadata_tool,
                    metadata=make_local_tool_metadata([ToolTag.READ_ONLY]),
                ),
                ToolRegistration(
                    definition=cast(
                        "ToolDefinition",
                        {
                            "type": "function",
                            "function": {
                                "name": "browser_tool",
                                "description": "Open a browser URL.",
                                "parameters": {"type": "object", "properties": {}},
                            },
                        },
                    ),
                    implementation=_browser_tool,
                    metadata=make_local_tool_metadata([
                        ToolTag.BROWSER,
                        ToolTag.OUTPUT_TRUSTED,
                    ]),
                ),
                ToolRegistration(
                    definition=cast(
                        "ToolDefinition",
                        {
                            "type": "function",
                            "function": {
                                "name": "worker_tool",
                                "description": "Run network-capable worker code.",
                                "parameters": {"type": "object", "properties": {}},
                            },
                        },
                    ),
                    implementation=_worker_tool,
                    metadata=make_local_tool_metadata([
                        ToolTag.WORKER,
                        ToolTag.CODE_EXECUTION,
                        ToolTag.OUTPUT_TRUSTED,
                    ]),
                ),
                ToolRegistration(
                    definition=cast(
                        "ToolDefinition",
                        {
                            "type": "function",
                            "function": {
                                "name": "home_tool",
                                "description": "Read local home state.",
                                "parameters": {"type": "object", "properties": {}},
                            },
                        },
                    ),
                    implementation=_home_tool,
                    metadata=make_local_tool_metadata([
                        ToolTag.HOME_AUTOMATION,
                        ToolTag.OUTPUT_TRUSTED,
                    ]),
                ),
            ]
        )
    )


def _processing_service(
    llm_client: RuleBasedMockLLMClient,
    *,
    history_compact_at_tokens: int = 100_000,
    taint_sink_class: SinkClass | None = None,
    taint_policy: TaintPolicyConfig | None = None,
) -> ProcessingService:
    return ProcessingService(
        llm_client=llm_client,
        tools_provider=_tainting_provider(),
        service_config=ProcessingServiceConfig(
            prompts={"system_prompt": "You are a test assistant."},
            timezone=ZoneInfo("UTC"),
            history_compact_at_tokens=history_compact_at_tokens,
            history_max_age_hours=24,
            tools_config=ToolsConfig(),
            delegation_security_level=DelegationSecurityLevel.CONFIRM,
            id="runtime-taint-test",
            max_iterations=4,
            taint_sink_class=taint_sink_class,
        ),
        context_providers=[],
        server_url="http://testserver",
        app_config=AppConfig(),
        taint_policy=taint_policy,
    )


def _tool_call(name: str, call_id: str) -> ToolCallItem:
    return ToolCallItem(
        id=call_id,
        type="function",
        function=ToolCallFunction(name=name, arguments=json.dumps({})),
    )


def _first_call_then_final(tool_name: str) -> RuleBasedMockLLMClient:
    state = {"calls": 0}

    def _matcher(_args: MatcherArgs) -> bool:
        return True

    def _response(_args: MatcherArgs) -> LLMOutput:
        state["calls"] += 1
        if state["calls"] == 1:
            return LLMOutput(
                content=None,
                tool_calls=[_tool_call(tool_name, f"call_{tool_name}")],
            )
        return LLMOutput(content=f"finished after {tool_name}", tool_calls=None)

    return RuleBasedMockLLMClient(
        rules=[(_matcher, _response)],
        default_response=LLMOutput(content="fallback", tool_calls=None),
    )


def _clean_final_response(text: str) -> RuleBasedMockLLMClient:
    return RuleBasedMockLLMClient(
        rules=[],
        default_response=LLMOutput(content=text, tool_calls=None),
    )


def _minimal_context(
    db_context: Any,  # noqa: ANN401 - test fixture context type is not exported here
    tracker: InMemoryTurnTaintTracker,
    *,
    attachment_registry: AttachmentRegistry | None = None,
) -> ToolExecutionContext:
    return ToolExecutionContext(
        interface_type="web",
        conversation_id="taint-direct",
        user_name="Test User",
        user_id=None,
        turn_id="turn-direct",
        db_context=db_context,
        chat_interface=None,
        chat_interfaces=None,
        confirmation_ui_managers=None,
        timezone=ZoneInfo("UTC"),
        processing_profile_id="runtime-taint-test",
        subconversation_id=None,
        request_confirmation_callback=None,
        processing_service=None,
        clock=None,
        plugins=None,
        event_sources=None,
        indexing_source=None,
        attachment_registry=attachment_registry,
        visibility_grants=None,
        default_note_visibility_labels=None,
        note_registry=None,
        taint_tracker=tracker,
        taint_policy_snapshot=tracker.snapshot(),
        credential_resolvers=None,
        api_backend=None,
    )


def _unknown_external_tracker() -> InMemoryTurnTaintTracker:
    tracker = InMemoryTurnTaintTracker()
    tracker.add_source(
        TaintSource(
            source_type=TaintSourceType.TOOL_OUTPUT,
            source_id="external",
            tier=SourceTrustTier.UNKNOWN_EXTERNAL,
            labels=frozenset(),
            reason="test unknown external source",
        )
    )
    return tracker


@pytest.mark.asyncio
async def test_prompt_note_taint_source_load_failure_propagates() -> None:
    class _FailingNotes:
        async def get_prompt_notes(
            self,
            *,
            read_policy: NoteReadPolicy,
        ) -> list[object]:
            _ = read_policy
            raise RuntimeError("notes unavailable")

    class _FailingDbContext:
        notes = _FailingNotes()

    def get_context() -> _FailingDbContext:
        return _FailingDbContext()

    provider = NotesContextProvider(
        get_db_context_func=cast("Any", get_context),
        prompts={},
        read_policy=NoteReadPolicy.UNRESTRICTED,
    )

    with pytest.raises(RuntimeError, match="notes unavailable"):
        await provider.get_context_taint_sources()


@dataclass(frozen=True)
class _DocumentFixture:
    source_type: str
    source_id: str
    title: str | None
    metadata: dict[str, object] | None
    id: int | None = None  # pylint: disable=invalid-name
    source_uri: str | None = None
    created_at: None = None
    file_path: str | None = None
    visibility_labels: list[str] | None = None


def test_profile_taint_policy_cannot_relax_operator_minimum() -> None:
    base = TaintPolicyConfig(
        operator_minimum={
            SourceTrustTier.UNKNOWN_EXTERNAL: {
                SinkClass.SANDBOX_NETWORK: TaintPolicyOutcome.DENY
            }
        }
    )
    profile = TaintPolicyConfig(
        matrix_overrides={
            SourceTrustTier.UNKNOWN_EXTERNAL: {
                SinkClass.SANDBOX_NETWORK: TaintPolicyOutcome.ALLOW
            }
        }
    )

    with pytest.raises(ValueError, match="cannot relax base policy"):
        merge_taint_policy_config(base=base, profile=profile)


def test_profile_taint_policy_cannot_downgrade_enforce_mode() -> None:
    base = TaintPolicyConfig(mode=TaintPolicyMode.ENFORCE)
    profile = TaintPolicyConfig(mode=TaintPolicyMode.OBSERVE)

    with pytest.raises(ValueError, match="cannot relax enforce to observe"):
        merge_taint_policy_config(base=base, profile=profile)


def test_profile_taint_policy_cannot_trust_unspecified_outputs_more_than_base() -> None:
    base = TaintPolicyConfig(
        default_unspecified_tool_output_tier=SourceTrustTier.UNKNOWN_EXTERNAL
    )
    profile = TaintPolicyConfig(
        default_unspecified_tool_output_tier=SourceTrustTier.TRUSTED_USER
    )

    with pytest.raises(
        ValueError,
        match="default_unspecified_tool_output_tier cannot be more trusted",
    ):
        merge_taint_policy_config(base=base, profile=profile)


def test_profile_taint_policy_cannot_relax_default_matrix() -> None:
    base = TaintPolicyConfig(mode=TaintPolicyMode.ENFORCE)
    profile = TaintPolicyConfig(
        matrix_overrides={
            SourceTrustTier.UNKNOWN_EXTERNAL: {
                SinkClass.SANDBOX_NETWORK: TaintPolicyOutcome.ALLOW
            }
        }
    )

    with pytest.raises(ValueError, match="cannot relax base policy"):
        merge_taint_policy_config(base=base, profile=profile)


def test_profile_taint_policy_cannot_relax_redact_to_audit() -> None:
    base = TaintPolicyConfig(
        matrix_overrides={
            SourceTrustTier.UNKNOWN_EXTERNAL: {
                SinkClass.ARBITRARY_EXTERNAL_MESSAGE: TaintPolicyOutcome.REDACT
            }
        }
    )
    profile = TaintPolicyConfig(
        matrix_overrides={
            SourceTrustTier.UNKNOWN_EXTERNAL: {
                SinkClass.ARBITRARY_EXTERNAL_MESSAGE: TaintPolicyOutcome.AUDIT
            }
        }
    )

    with pytest.raises(ValueError, match="cannot relax base policy"):
        merge_taint_policy_config(base=base, profile=profile)


def test_profile_taint_policy_cannot_substitute_redact_for_confirm() -> None:
    base = TaintPolicyConfig(
        matrix_overrides={
            SourceTrustTier.UNKNOWN_EXTERNAL: {
                SinkClass.ARBITRARY_EXTERNAL_MESSAGE: TaintPolicyOutcome.CONFIRM
            }
        }
    )
    profile = TaintPolicyConfig(
        matrix_overrides={
            SourceTrustTier.UNKNOWN_EXTERNAL: {
                SinkClass.ARBITRARY_EXTERNAL_MESSAGE: TaintPolicyOutcome.REDACT
            }
        }
    )

    with pytest.raises(ValueError, match="cannot relax base policy"):
        merge_taint_policy_config(base=base, profile=profile)


def test_profile_taint_policy_can_make_operator_minimum_stricter() -> None:
    base = TaintPolicyConfig(
        operator_minimum={
            SourceTrustTier.UNKNOWN_EXTERNAL: {
                SinkClass.ATTACKER_ADDRESSABLE_EGRESS: TaintPolicyOutcome.CONFIRM
            }
        }
    )
    profile = TaintPolicyConfig(
        matrix_overrides={
            SourceTrustTier.UNKNOWN_EXTERNAL: {
                SinkClass.ATTACKER_ADDRESSABLE_EGRESS: TaintPolicyOutcome.DENY
            }
        }
    )

    merged = merge_taint_policy_config(base=base, profile=profile)

    assert merged.operator_minimum == base.operator_minimum
    assert (
        merged.matrix_overrides[SourceTrustTier.UNKNOWN_EXTERNAL][
            SinkClass.ATTACKER_ADDRESSABLE_EGRESS
        ]
        is TaintPolicyOutcome.DENY
    )


def test_structured_adjudicate_cell_exposes_floor_and_fallback() -> None:
    config = TaintPolicyConfig.model_validate({
        "mode": "enforce",
        "matrix_overrides": {
            "unknown_external": {
                "sandbox_network": {
                    "outcome": "adjudicate",
                    "verdict_floor": "confirm",
                    "fallback": "deny",
                }
            }
        },
    })

    evaluation = TaintPolicyEvaluator(config).evaluate(
        state=_unknown_external_tracker().snapshot(),
        sink_class=SinkClass.SANDBOX_NETWORK,
    )

    assert evaluation.requested_outcome is TaintPolicyOutcome.ADJUDICATE
    assert evaluation.effective_outcome is TaintPolicyOutcome.ADJUDICATE
    assert evaluation.verdict_floor is TaintPolicyOutcome.CONFIRM
    assert evaluation.fallback_outcome is TaintPolicyOutcome.DENY


def test_bare_adjudicate_derives_legacy_fallback() -> None:
    evaluation = TaintPolicyEvaluator(
        TaintPolicyConfig(
            mode=TaintPolicyMode.ENFORCE,
            matrix_overrides={
                SourceTrustTier.UNKNOWN_EXTERNAL: {
                    SinkClass.SANDBOX_NETWORK: TaintPolicyOutcome.ADJUDICATE
                }
            },
        )
    ).evaluate(
        state=_unknown_external_tracker().snapshot(),
        sink_class=SinkClass.SANDBOX_NETWORK,
    )

    assert evaluation.requested_outcome is TaintPolicyOutcome.ADJUDICATE
    assert evaluation.verdict_floor is None
    assert evaluation.fallback_outcome is TaintPolicyOutcome.CONFIRM


def test_bare_adjudicate_without_legacy_gating_fallback_is_rejected() -> None:
    with pytest.raises(ValueError, match="without a non-allow fallback"):
        TaintPolicyConfig.model_validate({
            "matrix_overrides": {"trusted_user": {"user_local": "adjudicate"}}
        })


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("verdict_floor", "audit"),
        ("fallback", "audit"),
        ("unknown", "confirm"),
    ],
)
def test_structured_adjudicate_cell_is_strict(field: str, value: str) -> None:
    cell = {
        "outcome": "adjudicate",
        "verdict_floor": None,
        "fallback": "confirm",
        field: value,
    }

    with pytest.raises(ValueError):
        TaintPolicyConfig.model_validate({
            "matrix_overrides": {"trusted_user": {"user_local": cell}}
        })


def test_operator_minimum_becomes_adjudicate_verdict_floor() -> None:
    config = TaintPolicyConfig(
        mode=TaintPolicyMode.ENFORCE,
        operator_minimum={
            SourceTrustTier.UNKNOWN_EXTERNAL: {
                SinkClass.ATTACKER_ADDRESSABLE_EGRESS: TaintPolicyOutcome.CONFIRM
            }
        },
    )

    evaluation = TaintPolicyEvaluator(config).evaluate(
        state=_unknown_external_tracker().snapshot(),
        sink_class=SinkClass.ATTACKER_ADDRESSABLE_EGRESS,
    )

    assert evaluation.requested_outcome is TaintPolicyOutcome.ADJUDICATE
    assert evaluation.effective_outcome is TaintPolicyOutcome.ADJUDICATE
    assert evaluation.verdict_floor is TaintPolicyOutcome.CONFIRM
    assert evaluation.fallback_outcome is TaintPolicyOutcome.CONFIRM


def test_deny_operator_minimum_never_softens_adjudicate_fallback() -> None:
    config = TaintPolicyConfig(
        mode=TaintPolicyMode.ENFORCE,
        operator_minimum={
            SourceTrustTier.UNKNOWN_EXTERNAL: {
                SinkClass.SANDBOX_NETWORK: TaintPolicyOutcome.DENY
            }
        },
    )

    evaluation = TaintPolicyEvaluator(config).evaluate(
        state=_unknown_external_tracker().snapshot(),
        sink_class=SinkClass.SANDBOX_NETWORK,
    )

    assert evaluation.requested_outcome is TaintPolicyOutcome.ADJUDICATE
    assert evaluation.verdict_floor is TaintPolicyOutcome.DENY
    assert evaluation.fallback_outcome is TaintPolicyOutcome.DENY


def test_redact_operator_minimum_is_rejected_for_adjudicate_cell() -> None:
    with pytest.raises(ValueError, match="cannot apply redact to an adjudicate cell"):
        TaintPolicyConfig(
            operator_minimum={
                SourceTrustTier.UNKNOWN_EXTERNAL: {
                    SinkClass.ATTACKER_ADDRESSABLE_EGRESS: TaintPolicyOutcome.REDACT
                }
            }
        )


def test_observe_keeps_adjudicate_requested_and_downgrades_only_effect() -> None:
    evaluation = TaintPolicyEvaluator(TaintPolicyConfig()).evaluate(
        state=_unknown_external_tracker().snapshot(),
        sink_class=SinkClass.ATTACKER_ADDRESSABLE_EGRESS,
    )

    assert evaluation.requested_outcome is TaintPolicyOutcome.ADJUDICATE
    assert evaluation.effective_outcome is TaintPolicyOutcome.AUDIT
    assert evaluation.fallback_outcome is TaintPolicyOutcome.CONFIRM


def test_profile_cannot_replace_adjudicate_with_audit() -> None:
    profile = TaintPolicyConfig(
        matrix_overrides={
            SourceTrustTier.UNKNOWN_EXTERNAL: {
                SinkClass.ATTACKER_ADDRESSABLE_EGRESS: TaintPolicyOutcome.AUDIT
            }
        }
    )

    with pytest.raises(ValueError, match="cannot relax base policy"):
        merge_taint_policy_config(base=TaintPolicyConfig(), profile=profile)


def test_floored_adjudicate_ranks_equal_to_confirm() -> None:
    base = TaintPolicyConfig(
        matrix_overrides={
            SourceTrustTier.UNKNOWN_EXTERNAL: {
                SinkClass.ATTACKER_ADDRESSABLE_EGRESS: TaintPolicyOutcome.CONFIRM
            }
        }
    )
    profile = TaintPolicyConfig.model_validate({
        "matrix_overrides": {
            "unknown_external": {
                "attacker_addressable_egress": {
                    "outcome": "adjudicate",
                    "verdict_floor": "confirm",
                    "fallback": "confirm",
                }
            }
        }
    })

    merged = merge_taint_policy_config(base=base, profile=profile)

    evaluation = TaintPolicyEvaluator(merged).evaluate(
        state=_unknown_external_tracker().snapshot(),
        sink_class=SinkClass.ATTACKER_ADDRESSABLE_EGRESS,
    )
    assert evaluation.requested_outcome is TaintPolicyOutcome.ADJUDICATE
    assert evaluation.verdict_floor is TaintPolicyOutcome.CONFIRM


def test_profile_cannot_soften_adjudicate_deny_fallback() -> None:
    base = TaintPolicyConfig.model_validate({
        "matrix_overrides": {
            "unknown_external": {
                "sandbox_network": {
                    "outcome": "adjudicate",
                    "verdict_floor": None,
                    "fallback": "deny",
                }
            }
        }
    })
    profile = TaintPolicyConfig.model_validate({
        "matrix_overrides": {
            "unknown_external": {
                "sandbox_network": {
                    "outcome": "adjudicate",
                    "verdict_floor": None,
                    "fallback": "confirm",
                }
            }
        }
    })

    with pytest.raises(ValueError, match="cannot relax base policy"):
        merge_taint_policy_config(base=base, profile=profile)


def test_documented_legacy_pin_reproduces_previous_matrix_cell_for_cell() -> None:
    pin = TaintPolicyConfig(
        mode=TaintPolicyMode.ENFORCE,
        operator_minimum={
            SourceTrustTier.KNOWN_CONTACT: {
                SinkClass.ARBITRARY_EXTERNAL_MESSAGE: TaintPolicyOutcome.CONFIRM,
                SinkClass.ATTACKER_ADDRESSABLE_EGRESS: TaintPolicyOutcome.CONFIRM,
                SinkClass.SANDBOX_NETWORK: TaintPolicyOutcome.CONFIRM,
            },
            SourceTrustTier.RECOGNIZED_MACHINE: {
                SinkClass.ARBITRARY_EXTERNAL_MESSAGE: TaintPolicyOutcome.CONFIRM,
                SinkClass.ATTACKER_ADDRESSABLE_EGRESS: TaintPolicyOutcome.CONFIRM,
                SinkClass.SANDBOX_NETWORK: TaintPolicyOutcome.CONFIRM,
            },
            SourceTrustTier.UNKNOWN_EXTERNAL: {
                SinkClass.KNOWN_USER_MESSAGE: TaintPolicyOutcome.CONFIRM,
                SinkClass.ARBITRARY_EXTERNAL_MESSAGE: TaintPolicyOutcome.CONFIRM,
                SinkClass.ATTACKER_ADDRESSABLE_EGRESS: TaintPolicyOutcome.CONFIRM,
                SinkClass.SANDBOX_NETWORK: TaintPolicyOutcome.DENY,
                SinkClass.SENSITIVE_READ_BROADENING: TaintPolicyOutcome.CONFIRM,
            },
        },
    )
    expected: dict[SourceTrustTier, dict[SinkClass, TaintPolicyOutcome]] = {
        tier: {sink: TaintPolicyOutcome.ALLOW for sink in SinkClass}
        for tier in SourceTrustTier
    }
    expected[SourceTrustTier.TRUSTED_USER].update({
        SinkClass.USER_LOCAL: TaintPolicyOutcome.ALLOW,
        SinkClass.HOME_LOCAL: TaintPolicyOutcome.ALLOW,
        SinkClass.ARTIFACT_WRITE: TaintPolicyOutcome.ALLOW,
        SinkClass.LOW_BANDWIDTH_EXTERNAL: TaintPolicyOutcome.ALLOW,
        SinkClass.SENSITIVE_READ_BROADENING: TaintPolicyOutcome.ALLOW,
    })
    for tier in (SourceTrustTier.KNOWN_CONTACT, SourceTrustTier.RECOGNIZED_MACHINE):
        expected[tier].update({
            SinkClass.ARTIFACT_WRITE: TaintPolicyOutcome.AUDIT,
            SinkClass.KNOWN_USER_MESSAGE: TaintPolicyOutcome.AUDIT,
            SinkClass.ARBITRARY_EXTERNAL_MESSAGE: TaintPolicyOutcome.CONFIRM,
            SinkClass.ATTACKER_ADDRESSABLE_EGRESS: TaintPolicyOutcome.CONFIRM,
            SinkClass.SANDBOX_NETWORK: TaintPolicyOutcome.CONFIRM,
        })
    expected[SourceTrustTier.UNKNOWN_EXTERNAL].update({
        SinkClass.ARTIFACT_WRITE: TaintPolicyOutcome.AUDIT,
        SinkClass.LOW_BANDWIDTH_EXTERNAL: TaintPolicyOutcome.AUDIT,
        SinkClass.KNOWN_USER_MESSAGE: TaintPolicyOutcome.CONFIRM,
        SinkClass.ARBITRARY_EXTERNAL_MESSAGE: TaintPolicyOutcome.CONFIRM,
        SinkClass.ATTACKER_ADDRESSABLE_EGRESS: TaintPolicyOutcome.CONFIRM,
        SinkClass.SANDBOX_NETWORK: TaintPolicyOutcome.DENY,
        SinkClass.SENSITIVE_READ_BROADENING: TaintPolicyOutcome.CONFIRM,
    })
    evaluator = TaintPolicyEvaluator(pin)

    for tier in SourceTrustTier:
        state = _tracker_at(tier).snapshot()
        for sink_class in SinkClass:
            if sink_class in {
                SinkClass.AMBIENT_PROMPT_WRITE,
                SinkClass.EXECUTABLE_PERSISTENCE,
            }:
                # Postdate the pinned matrix: those writes were artifact_write,
                # and the pin cannot reproduce a cell that did not exist.
                continue
            evaluation = evaluator.evaluate(state=state, sink_class=sink_class)
            no_verdict_outcome = (
                evaluation.fallback_outcome
                if evaluation.requested_outcome is TaintPolicyOutcome.ADJUDICATE
                else evaluation.requested_outcome
            )
            assert no_verdict_outcome is expected[tier][sink_class], (
                tier,
                sink_class,
                evaluation,
            )
            if evaluation.requested_outcome is TaintPolicyOutcome.ADJUDICATE:
                assert evaluation.verdict_floor is expected[tier][sink_class]


def test_taint_metadata_cap_evicts_lower_tiers_before_the_untrusted_source() -> None:
    state = TurnTaintState.empty().add_source(
        TaintSource(
            source_type=TaintSourceType.TOOL_OUTPUT,
            source_id="high-source",
            tier=SourceTrustTier.UNKNOWN_EXTERNAL,
            labels=frozenset(),
            reason="The source that tainted the turn.",
        )
    )
    for index in range(12):
        state = state.add_source(
            TaintSource(
                source_type=TaintSourceType.USER_MESSAGE,
                source_id=f"low-source-{index}",
                tier=SourceTrustTier.KNOWN_CONTACT,
                labels=frozenset(),
                reason="Lower-tier source.",
            )
        )

    metadata = state.to_metadata(max_sources=12)
    metadata_sources = metadata.get("sources")
    assert metadata_sources is not None
    assert len(metadata_sources) == 12
    assert metadata_sources[0]["source_id"] == "high-source"
    assert [source["source_id"] for source in metadata_sources[1:]] == [
        f"low-source-{index}" for index in range(1, 12)
    ]


def test_taint_metadata_round_trip_preserves_max_tier_above_retained_sources() -> None:
    metadata = (
        TurnTaintState
        .empty()
        .add_source(
            TaintSource(
                source_type=TaintSourceType.USER_MESSAGE,
                source_id="low-source",
                tier=SourceTrustTier.KNOWN_CONTACT,
                labels=frozenset(),
                reason="Lower-tier retained source.",
            )
        )
        .to_metadata()
    )
    metadata["max_tier"] = SourceTrustTier.UNKNOWN_EXTERNAL.config_value

    restored = TurnTaintState.from_metadata(metadata)

    assert restored.max_tier is SourceTrustTier.UNKNOWN_EXTERNAL
    assert restored.sources[-1].tier is SourceTrustTier.UNKNOWN_EXTERNAL
    assert "max_tier exceeded retained source summaries" in restored.sources[-1].reason


@pytest.mark.asyncio
async def test_legacy_history_row_missing_taint_metadata_restores_unknown_external(
    db_engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    db_context = Database(db_engine)
    internal_id = await db_context.message_history.add_message(
        UserMessage.from_trusted_user(content="legacy untrusted text"),
        interface_type="test",
        conversation_id="legacy-taint",
        timestamp=datetime.now(UTC),
        turn_id="turn-legacy",
        processing_profile_id="runtime-taint-test",
    )
    assert internal_id is not None
    await db_context.execute(
        update(message_history_table)
        .where(message_history_table.c.internal_id == internal_id)
        .values(taint_metadata_json=None, taint_metadata_version=None)
    )

    rows = await db_context.message_history.get_recent(
        interface_type="test",
        conversation_id="legacy-taint",
        limit=5,
        processing_profile_id="runtime-taint-test",
    )

    assert len(rows) == 1
    state = merge_history_taint(rows)
    assert state.max_tier is SourceTrustTier.UNKNOWN_EXTERNAL
    assert state.history_high_taint_present
    assert "legacy_missing_taint_metadata" in caplog.text
    legacy_records = [
        record
        for record in caplog.records
        if "legacy_missing_taint_metadata" in record.getMessage()
    ]
    assert legacy_records
    assert all(record.levelno == logging.WARNING for record in legacy_records)


_HISTORY_TAINT_EPOCH = datetime(2026, 7, 6, tzinfo=UTC)
_TEN_YEARS = timedelta(days=3650)


def _legacy_fallback_source_summary() -> TaintMetadataSource:
    return {
        "source_type": "manual",
        "source_id": "42",
        "tier": "unknown_external",
        "labels": [LEGACY_MISSING_TAINT_METADATA_LABEL],
        "reason": "Message history row predates runtime taint metadata.",
    }


def _anonymous_escalation_source_summary() -> TaintMetadataSource:
    return {
        "source_type": "manual",
        "source_id": None,
        "tier": "unknown_external",
        "labels": [],
        "reason": "Persisted taint metadata max_tier exceeded retained summaries.",
    }


def _email_source_summary() -> TaintMetadataSource:
    return {
        "source_type": "email",
        "source_id": "email-1",
        "tier": "unknown_external",
        "labels": ["source_unknown_external"],
        "reason": "Inbound email from unknown sender.",
    }


def test_amnestied_metadata_is_none_for_missing_or_malformed_metadata() -> None:
    assert amnestied_history_taint_metadata(None) is None
    assert amnestied_history_taint_metadata("not a mapping") is None
    assert amnestied_history_taint_metadata({"max_tier": "unknown_external"}) is None


def test_amnestied_metadata_drops_legacy_and_anonymous_artifacts() -> None:
    metadata = {
        "version": "runtime_v2",
        "max_tier": "unknown_external",
        "history_high_taint_present": True,
        "sources": [
            _legacy_fallback_source_summary(),
            _anonymous_escalation_source_summary(),
        ],
    }

    assert amnestied_history_taint_metadata(metadata) is None


def test_amnestied_metadata_keeps_attributed_sources_and_recomputes_tier() -> None:
    metadata = {
        "version": "runtime_v2",
        "max_tier": "unknown_external",
        "history_high_taint_present": True,
        "sources": [
            _legacy_fallback_source_summary(),
            _email_source_summary(),
        ],
    }

    result = amnestied_history_taint_metadata(metadata)

    assert result is not None
    sources = result.get("sources")
    assert sources is not None
    assert [source["source_type"] for source in sources] == ["email"]
    state = TurnTaintState.from_metadata(result, from_history=True)
    assert state.max_tier is SourceTrustTier.UNKNOWN_EXTERNAL
    assert state.history_high_taint_present


def test_amnestied_metadata_does_not_honor_persisted_max_tier() -> None:
    metadata = {
        "version": "runtime_v2",
        "max_tier": "unknown_external",
        "sources": [
            {
                "source_type": "user_message",
                "source_id": "user-1",
                "tier": "trusted_user",
                "labels": [],
                "reason": "Direct user message.",
            }
        ],
    }

    result = amnestied_history_taint_metadata(metadata)

    assert result is not None
    assert result.get("max_tier") == SourceTrustTier.TRUSTED_USER.config_value
    state = TurnTaintState.from_metadata(result, from_history=True)
    assert state.max_tier is SourceTrustTier.TRUSTED_USER
    assert not state.history_high_taint_present


def test_strip_legacy_echoes_returns_metadata_unchanged_without_echoes() -> None:
    metadata: TaintMetadata = {
        "version": "runtime_v2",
        "max_tier": "unknown_external",
        "history_high_taint_present": True,
        "sources": [
            _anonymous_escalation_source_summary(),
            _email_source_summary(),
        ],
    }

    assert strip_legacy_labeled_echoes(metadata) is metadata


def test_strip_legacy_echoes_none_for_non_mapping() -> None:
    assert strip_legacy_labeled_echoes(None) is None
    assert strip_legacy_labeled_echoes("not a mapping") is None


def test_strip_legacy_echoes_drops_echo_keeps_genuine_and_recomputes() -> None:
    metadata: TaintMetadata = {
        "version": "runtime_v2",
        "max_tier": "unknown_external",
        "history_high_taint_present": True,
        "sources": [
            _legacy_fallback_source_summary(),
            _email_source_summary(),
        ],
    }

    result = strip_legacy_labeled_echoes(metadata)

    assert result is not None
    sources = result.get("sources")
    assert sources is not None
    assert [source["source_type"] for source in sources] == ["email"]
    state = TurnTaintState.from_metadata(result, from_history=True)
    assert state.max_tier is SourceTrustTier.UNKNOWN_EXTERNAL
    assert state.history_high_taint_present


def test_strip_legacy_echoes_only_echoes_contributes_nothing() -> None:
    metadata: TaintMetadata = {
        "version": "runtime_v2",
        "max_tier": "unknown_external",
        "history_high_taint_present": True,
        "sources": [_legacy_fallback_source_summary()],
    }

    assert strip_legacy_labeled_echoes(metadata) is None


def test_strip_legacy_echoes_keeps_anonymous_escalation_artifact() -> None:
    metadata: TaintMetadata = {
        "version": "runtime_v2",
        "max_tier": "unknown_external",
        "history_high_taint_present": True,
        "sources": [
            _legacy_fallback_source_summary(),
            _anonymous_escalation_source_summary(),
        ],
    }

    result = strip_legacy_labeled_echoes(metadata)

    assert result is not None
    state = TurnTaintState.from_metadata(result, from_history=True)
    assert state.max_tier is SourceTrustTier.UNKNOWN_EXTERNAL
    assert state.history_high_taint_present


def test_strip_legacy_echoes_preserves_hidden_persisted_max_tier() -> None:
    metadata: TaintMetadata = {
        "version": "runtime_v2",
        "max_tier": "unknown_external",
        "history_high_taint_present": True,
        "sources": [
            _legacy_fallback_source_summary(),
            {
                "source_type": "user_message",
                "source_id": "user-1",
                "tier": "trusted_user",
                "labels": [],
                "reason": "Direct user message.",
            },
        ],
    }

    result = strip_legacy_labeled_echoes(metadata)

    assert result is not None
    sources = result.get("sources")
    assert sources is not None
    assert all(
        LEGACY_MISSING_TAINT_METADATA_LABEL not in source["labels"]
        for source in sources
    )
    state = TurnTaintState.from_metadata(result, from_history=True)
    assert state.max_tier is SourceTrustTier.UNKNOWN_EXTERNAL
    assert state.history_high_taint_present


def test_history_taint_epoch_rejects_naive_timestamps() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        TaintPolicyConfig.model_validate({"history_taint_epoch": "2026-07-06T00:00:00"})


def test_history_taint_epoch_rejects_unparseable_values() -> None:
    with pytest.raises(ValueError, match="history_taint_epoch"):
        TaintPolicyConfig.model_validate({"history_taint_epoch": "not-a-date"})


def test_history_taint_epoch_normalizes_to_utc() -> None:
    config = TaintPolicyConfig.model_validate({
        "history_taint_epoch": "2026-07-06T02:00:00+02:00"
    })

    assert config.history_taint_epoch is not None
    assert config.history_taint_epoch == datetime(2026, 7, 6, tzinfo=UTC)
    assert config.history_taint_epoch.tzinfo == UTC


def test_profile_taint_policy_cannot_define_history_taint_epoch() -> None:
    base = TaintPolicyConfig()
    profile = TaintPolicyConfig(history_taint_epoch=_HISTORY_TAINT_EPOCH)

    with pytest.raises(ValueError, match="cannot define history_taint_epoch"):
        merge_taint_policy_config(base=base, profile=profile)


async def _seed_history_row(
    db_engine: AsyncEngine,
    *,
    conversation_id: str,
    timestamp: datetime,
    taint_metadata_json: TaintMetadata | None,
) -> int:
    db_context = Database(db_engine)
    internal_id = await db_context.message_history.add_message(
        UserMessage.from_trusted_user(content="history text"),
        interface_type="test",
        conversation_id=conversation_id,
        timestamp=timestamp,
        turn_id=str(uuid.uuid4()),
        processing_profile_id="runtime-taint-test",
    )
    assert internal_id is not None
    await db_context.execute(
        update(message_history_table)
        .where(message_history_table.c.internal_id == internal_id)
        .values(
            taint_metadata_json=taint_metadata_json,
            taint_metadata_version=(
                "runtime_v2" if taint_metadata_json is not None else None
            ),
        )
    )
    return internal_id


async def _merged_history_state(
    db_engine: AsyncEngine,
    conversation_id: str,
) -> TurnTaintState:
    db_context = Database(db_engine)
    rows = await db_context.message_history.get_recent(
        interface_type="test",
        conversation_id=conversation_id,
        limit=5,
        max_age=_TEN_YEARS,
        processing_profile_id="runtime-taint-test",
    )
    assert rows
    return merge_history_taint(rows)


@pytest.mark.asyncio
async def test_pre_epoch_row_missing_taint_metadata_contributes_no_taint(
    db_engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    set_engine_history_taint_epoch(db_engine, _HISTORY_TAINT_EPOCH)
    await _seed_history_row(
        db_engine,
        conversation_id="epoch-pre-null",
        timestamp=_HISTORY_TAINT_EPOCH - timedelta(days=1),
        taint_metadata_json=None,
    )

    state = await _merged_history_state(db_engine, "epoch-pre-null")

    assert state.max_tier is SourceTrustTier.TRUSTED_USER
    assert not state.history_high_taint_present
    assert not state.sources
    assert "legacy_missing_taint_metadata" not in caplog.text


@pytest.mark.asyncio
async def test_epoch_disabled_preserves_legacy_echo_fallback(
    db_engine: AsyncEngine,
) -> None:
    await _seed_history_row(
        db_engine,
        conversation_id="epoch-disabled-echo",
        timestamp=_HISTORY_TAINT_EPOCH + timedelta(days=1),
        taint_metadata_json={
            "version": "runtime_v2",
            "max_tier": "unknown_external",
            "history_high_taint_present": True,
            "sources": [_legacy_fallback_source_summary()],
        },
    )

    state = await _merged_history_state(db_engine, "epoch-disabled-echo")

    assert state.max_tier is SourceTrustTier.UNKNOWN_EXTERNAL
    assert state.history_high_taint_present


@pytest.mark.asyncio
async def test_pre_epoch_row_with_only_legacy_artifacts_contributes_no_taint(
    db_engine: AsyncEngine,
) -> None:
    set_engine_history_taint_epoch(db_engine, _HISTORY_TAINT_EPOCH)
    await _seed_history_row(
        db_engine,
        conversation_id="epoch-pre-poison",
        timestamp=_HISTORY_TAINT_EPOCH - timedelta(days=1),
        taint_metadata_json={
            "version": "runtime_v2",
            "max_tier": "unknown_external",
            "history_high_taint_present": True,
            "sources": [
                _legacy_fallback_source_summary(),
                _anonymous_escalation_source_summary(),
            ],
        },
    )

    state = await _merged_history_state(db_engine, "epoch-pre-poison")

    assert state.max_tier is SourceTrustTier.TRUSTED_USER
    assert not state.history_high_taint_present
    assert not state.sources


@pytest.mark.asyncio
async def test_pre_epoch_row_keeps_genuine_email_source(
    db_engine: AsyncEngine,
) -> None:
    set_engine_history_taint_epoch(db_engine, _HISTORY_TAINT_EPOCH)
    await _seed_history_row(
        db_engine,
        conversation_id="epoch-pre-email",
        timestamp=_HISTORY_TAINT_EPOCH - timedelta(days=1),
        taint_metadata_json={
            "version": "runtime_v2",
            "max_tier": "unknown_external",
            "history_high_taint_present": True,
            "sources": [
                _legacy_fallback_source_summary(),
                _email_source_summary(),
            ],
        },
    )

    state = await _merged_history_state(db_engine, "epoch-pre-email")

    assert state.max_tier is SourceTrustTier.UNKNOWN_EXTERNAL
    assert state.history_high_taint_present
    assert [source.source_type for source in state.sources] == [TaintSourceType.EMAIL]


@pytest.mark.asyncio
async def test_post_epoch_row_missing_taint_metadata_escalates_and_logs_error(
    db_engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    set_engine_history_taint_epoch(db_engine, _HISTORY_TAINT_EPOCH)
    # Unique per parametrized run: the once-per-conversation ERROR dedupe guard
    # is process-local, so a reused id would suppress the second run's record.
    conversation_id = f"epoch-post-null-{uuid.uuid4().hex}"
    await _seed_history_row(
        db_engine,
        conversation_id=conversation_id,
        timestamp=_HISTORY_TAINT_EPOCH + timedelta(days=1),
        taint_metadata_json=None,
    )

    state = await _merged_history_state(db_engine, conversation_id)

    assert state.max_tier is SourceTrustTier.UNKNOWN_EXTERNAL
    assert state.history_high_taint_present
    error_records = [
        record
        for record in caplog.records
        if "post_epoch_missing_taint_metadata" in record.getMessage()
    ]
    assert error_records
    assert all(record.levelno == logging.ERROR for record in error_records)
    message = error_records[0].getMessage()
    assert conversation_id in message
    assert "role=user" in message


@pytest.mark.asyncio
async def test_post_epoch_missing_metadata_error_logged_once_per_conversation(
    db_engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.ERROR)
    set_engine_history_taint_epoch(db_engine, _HISTORY_TAINT_EPOCH)
    conversation_id = f"epoch-post-dedupe-{uuid.uuid4().hex}"
    await _seed_history_row(
        db_engine,
        conversation_id=conversation_id,
        timestamp=_HISTORY_TAINT_EPOCH + timedelta(days=1),
        taint_metadata_json=None,
    )

    await _merged_history_state(db_engine, conversation_id)
    await _merged_history_state(db_engine, conversation_id)

    error_records = [
        record
        for record in caplog.records
        if "post_epoch_missing_taint_metadata" in record.getMessage()
        and conversation_id in record.getMessage()
    ]
    assert len(error_records) == 1


@pytest.mark.asyncio
async def test_post_epoch_row_drops_legacy_echo_keeps_genuine_source(
    db_engine: AsyncEngine,
) -> None:
    set_engine_history_taint_epoch(db_engine, _HISTORY_TAINT_EPOCH)
    await _seed_history_row(
        db_engine,
        conversation_id="epoch-post-echo-plus-genuine",
        timestamp=_HISTORY_TAINT_EPOCH + timedelta(days=1),
        taint_metadata_json={
            "version": "runtime_v2",
            "max_tier": "unknown_external",
            "history_high_taint_present": True,
            "sources": [
                _legacy_fallback_source_summary(),
                _email_source_summary(),
            ],
        },
    )

    state = await _merged_history_state(db_engine, "epoch-post-echo-plus-genuine")

    assert state.max_tier is SourceTrustTier.UNKNOWN_EXTERNAL
    assert state.history_high_taint_present
    assert [source.source_type for source in state.sources] == [TaintSourceType.EMAIL]


@pytest.mark.asyncio
async def test_post_epoch_row_preserves_hidden_max_tier_after_echo_stripping(
    db_engine: AsyncEngine,
) -> None:
    set_engine_history_taint_epoch(db_engine, _HISTORY_TAINT_EPOCH)
    await _seed_history_row(
        db_engine,
        conversation_id="epoch-post-echo-hidden-tier",
        timestamp=_HISTORY_TAINT_EPOCH + timedelta(days=1),
        taint_metadata_json={
            "version": "runtime_v2",
            "max_tier": "unknown_external",
            "history_high_taint_present": True,
            "sources": [
                _legacy_fallback_source_summary(),
                {
                    "source_type": "user_message",
                    "source_id": "user-1",
                    "tier": "trusted_user",
                    "labels": [],
                    "reason": "Direct user message.",
                },
            ],
        },
    )

    state = await _merged_history_state(db_engine, "epoch-post-echo-hidden-tier")

    assert state.max_tier is SourceTrustTier.UNKNOWN_EXTERNAL
    assert state.history_high_taint_present
    assert all(
        LEGACY_MISSING_TAINT_METADATA_LABEL not in source.labels
        for source in state.sources
    )


@pytest.mark.asyncio
async def test_post_epoch_row_with_only_legacy_echo_contributes_no_taint(
    db_engine: AsyncEngine,
) -> None:
    set_engine_history_taint_epoch(db_engine, _HISTORY_TAINT_EPOCH)
    await _seed_history_row(
        db_engine,
        conversation_id="epoch-post-echo-only",
        timestamp=_HISTORY_TAINT_EPOCH + timedelta(days=1),
        taint_metadata_json={
            "version": "runtime_v2",
            "max_tier": "unknown_external",
            "history_high_taint_present": True,
            "sources": [_legacy_fallback_source_summary()],
        },
    )

    state = await _merged_history_state(db_engine, "epoch-post-echo-only")

    assert state.max_tier is SourceTrustTier.TRUSTED_USER
    assert not state.history_high_taint_present
    assert not state.sources


@pytest.mark.asyncio
async def test_post_epoch_row_keeps_anonymous_manual_artifact(
    db_engine: AsyncEngine,
) -> None:
    set_engine_history_taint_epoch(db_engine, _HISTORY_TAINT_EPOCH)
    await _seed_history_row(
        db_engine,
        conversation_id="epoch-post-anonymous",
        timestamp=_HISTORY_TAINT_EPOCH + timedelta(days=1),
        taint_metadata_json={
            "version": "runtime_v2",
            "max_tier": "unknown_external",
            "history_high_taint_present": True,
            "sources": [_anonymous_escalation_source_summary()],
        },
    )

    state = await _merged_history_state(db_engine, "epoch-post-anonymous")

    assert state.max_tier is SourceTrustTier.UNKNOWN_EXTERNAL
    assert state.history_high_taint_present
    assert [source.source_type for source in state.sources] == [TaintSourceType.MANUAL]


def _tool_descriptor(name: str, *tags: ToolTag) -> ToolDescriptor:
    return ToolDescriptor(
        name=name,
        definition=cast(
            "ToolDefinition",
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": f"Run {name}.",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
        ),
        tags=frozenset(tags),
        origin="local",
    )


@pytest.mark.parametrize(
    ("tags", "expected_tier"),
    [
        ((ToolTag.OUTPUT_MACHINE_DATA,), SourceTrustTier.RECOGNIZED_MACHINE),
        (
            (ToolTag.OUTPUT_MACHINE_DATA, ToolTag.OUTPUT_UNTRUSTED),
            SourceTrustTier.UNKNOWN_EXTERNAL,
        ),
        ((ToolTag.OUTPUT_UNTRUSTED,), SourceTrustTier.UNKNOWN_EXTERNAL),
        (
            (ToolTag.OUTPUT_TRUSTED, ToolTag.OUTPUT_MACHINE_DATA),
            SourceTrustTier.RECOGNIZED_MACHINE,
        ),
        (
            (ToolTag.OUTPUT_TRUSTED, ToolTag.OUTPUT_UNTRUSTED),
            SourceTrustTier.UNKNOWN_EXTERNAL,
        ),
        (
            (ToolTag.OUTPUT_MACHINE_DATA, ToolTag.OUTPUT_UNSPECIFIED),
            SourceTrustTier.UNKNOWN_EXTERNAL,
        ),
    ],
)
def test_machine_data_output_is_graded_recognized_machine(
    tags: tuple[ToolTag, ...], expected_tier: SourceTrustTier
) -> None:
    source = derive_tool_result_taint_source(
        descriptor=_tool_descriptor("plan_trip", *tags), call_id="call-1"
    )

    assert source is not None
    assert source.tier is expected_tier


def test_machine_data_outranks_a_cleaner_unspecified_default() -> None:
    source = derive_tool_result_taint_source(
        descriptor=_tool_descriptor(
            "plan_trip", ToolTag.OUTPUT_MACHINE_DATA, ToolTag.OUTPUT_UNSPECIFIED
        ),
        call_id="call-1",
        default_unspecified_tool_output_tier=SourceTrustTier.TRUSTED_INTERNAL,
    )

    assert source is not None
    assert source.tier is SourceTrustTier.RECOGNIZED_MACHINE


def _delegation_provider(mode: TaintPolicyMode) -> TaintTrackingToolsProvider:
    return TaintTrackingToolsProvider(
        LocalToolsProvider(
            registrations=[
                ToolRegistration(
                    definition=cast(
                        "ToolDefinition",
                        {
                            "type": "function",
                            "function": {
                                "name": "delegate_to_service",
                                "description": "Hand the turn to another profile.",
                                "parameters": {"type": "object", "properties": {}},
                            },
                        },
                    ),
                    implementation=_worker_tool,
                    metadata=make_local_tool_metadata([
                        ToolTag.DELEGATION,
                        ToolTag.OUTPUT_UNSPECIFIED,
                    ]),
                )
            ]
        ),
        taint_policy=TaintPolicyConfig(mode=mode),
        delegation_sink_classes={"coder": SinkClass.SANDBOX_NETWORK},
    )


def _tracker_at(tier: SourceTrustTier) -> InMemoryTurnTaintTracker:
    tracker = InMemoryTurnTaintTracker()
    tracker.add_source(
        TaintSource(
            source_type=TaintSourceType.EMAIL,
            source_id=f"mail-{tier.config_value}",
            tier=tier,
            labels=frozenset(),
            reason="Inbound mail.",
        )
    )
    return tracker


@pytest.mark.asyncio
async def test_observe_mode_delegation_records_no_approval(
    db_engine: AsyncEngine,
) -> None:
    """A downgraded confirm asked nobody, so it clears nothing.

    Observe mode converts confirm/deny into audit and lets the call through.
    Treating that dry-run pass as an approval would hand a target profile that
    is itself enforcing the one piece of evidence its gate trusts.
    """
    tracker = _tracker_at(SourceTrustTier.KNOWN_CONTACT)
    context = _minimal_context(Database(db_engine), tracker)

    await _delegation_provider(TaintPolicyMode.OBSERVE).execute_tool(
        "delegate_to_service",
        {"target_service_id": "coder"},
        context,
        "call_observe",
    )

    assert not tracker.snapshot().is_sink_approved(
        SinkClass.SANDBOX_NETWORK, profile_id="coder"
    )


@pytest.mark.asyncio
async def test_an_unconfirmed_delegation_records_no_approval(
    db_engine: AsyncEngine,
) -> None:
    """Not needing a confirmation is not the same fact as getting one.

    A profile may tighten the matrix, so the target's gate can ask about a
    sink this one waved through. Recording passage as approval would answer
    that question on the user's behalf, without anything ever being shown.
    """
    tracker = _tracker_at(SourceTrustTier.TRUSTED_USER)
    context = _minimal_context(Database(db_engine), tracker)

    await _delegation_provider(TaintPolicyMode.ENFORCE).execute_tool(
        "delegate_to_service",
        {"target_service_id": "coder"},
        context,
        "call_allowed",
    )

    assert not tracker.snapshot().is_sink_approved(
        SinkClass.SANDBOX_NETWORK, profile_id="coder"
    )


@pytest.mark.asyncio
async def test_an_approved_confirmation_records_the_approval(
    db_engine: AsyncEngine,
) -> None:
    """The approval the target gate reads comes from a user actually saying yes.

    It is bound to the exact target profile, so a gate on any other profile
    still has to ask for itself.
    """
    tracker = _tracker_at(SourceTrustTier.KNOWN_CONTACT)

    async def _approve(**_kwargs: object) -> ConfirmationOutcome:
        return ConfirmationOutcome(kind="approved", result=None)

    context = replace(
        _minimal_context(Database(db_engine), tracker),
        request_confirmation_callback=_approve,
    )

    await _delegation_provider(TaintPolicyMode.ENFORCE).execute_tool(
        "delegate_to_service",
        {"target_service_id": "coder"},
        context,
        "call_confirmed",
    )

    assert tracker.snapshot().is_sink_approved(
        SinkClass.SANDBOX_NETWORK, profile_id="coder"
    )
    assert not tracker.snapshot().is_sink_approved(
        SinkClass.SANDBOX_NETWORK, profile_id="other-coder"
    )


@pytest.mark.asyncio
async def test_an_approved_ordinary_tool_call_records_no_approval(
    db_engine: AsyncEngine,
) -> None:
    """A non-delegation tool *is* the sink; clearing the turn would over-grant.

    The call names a target profile in its arguments so that only the tool
    not being a delegation keeps the approval off the taint.
    """
    tracker = _tracker_at(SourceTrustTier.KNOWN_CONTACT)
    confirmations_shown: list[dict[str, object]] = []

    async def _approve(**kwargs: object) -> ConfirmationOutcome:
        confirmations_shown.append(kwargs)
        return ConfirmationOutcome(kind="approved", result=None)

    context = replace(
        _minimal_context(Database(db_engine), tracker),
        request_confirmation_callback=_approve,
    )
    provider = TaintTrackingToolsProvider(
        _tainting_provider().wrapped_provider,
        taint_policy=TaintPolicyConfig(mode=TaintPolicyMode.ENFORCE),
        delegation_sink_classes={"coder": SinkClass.SANDBOX_NETWORK},
    )

    result = await provider.execute_tool(
        "worker_tool",
        {"target_service_id": "coder"},
        context,
        "call_worker_confirmed",
    )

    assert len(confirmations_shown) == 1
    assert isinstance(result, ToolResult)
    assert result.get_text() == "worker output"
    assert not tracker.snapshot().is_sink_approved(
        SinkClass.SANDBOX_NETWORK, profile_id="coder"
    )


def test_an_approval_survives_serialization_but_not_a_history_read() -> None:
    """It travels with the turn's own taint, not into later turns quoting it."""
    approved = TurnTaintState.empty().approve_sink(
        SinkClass.SANDBOX_NETWORK, profile_id="coder"
    )

    carried = TurnTaintState.from_metadata(approved.to_metadata())
    via_history = TurnTaintState.from_metadata(
        approved.to_metadata(), from_history=True
    )

    assert carried.is_sink_approved(SinkClass.SANDBOX_NETWORK, profile_id="coder")
    assert not via_history.is_sink_approved(
        SinkClass.SANDBOX_NETWORK, profile_id="coder"
    )


def test_delegating_to_a_sandbox_profile_resolves_to_its_sink_not_delegation() -> None:
    """Handing a turn to a profile is as privileged as what that profile does.

    Without this, delegating to a code-execution profile is classified as an
    ordinary delegation, so untrusted content could reach a sandbox simply by
    going through `delegate_to_service` instead of `spawn_worker`.
    """
    descriptor = _tool_descriptor("delegate_to_service", ToolTag.DELEGATION)

    assert (
        resolve_tool_sink_class(
            descriptor,
            {"target_service_id": "coder"},
            {"coder": SinkClass.SANDBOX_NETWORK},
        )
        is SinkClass.SANDBOX_NETWORK
    )


def test_delegating_to_an_ordinary_profile_keeps_the_tag_classification() -> None:
    """A target that declares no sink does not become one."""
    descriptor = _tool_descriptor("delegate_to_service", ToolTag.DELEGATION)

    assert (
        resolve_tool_sink_class(
            descriptor,
            {"target_service_id": "research"},
            {"coder": SinkClass.SANDBOX_NETWORK},
        )
        is SinkClass.ARBITRARY_EXTERNAL_MESSAGE
    )


@pytest.mark.parametrize("name", ["read_task_result", "list_worker_tasks"])
def test_worker_result_reads_record_a_sensitive_read(name: str) -> None:
    """Worker output is household data, so reading it ends a confined exemption."""
    assert ToolTag.SENSITIVE_DATA in LOCAL_TOOL_METADATA_BY_NAME[name].tags


def test_worker_tools_that_run_nothing_are_not_sandbox_executions() -> None:
    """``worker`` names the subsystem; only ``code_execution`` is the sandbox."""
    assert (
        resolve_tool_sink_class(
            _tool_descriptor("list_worker_tasks", ToolTag.READ_ONLY, ToolTag.WORKER)
        )
        is SinkClass.SENSITIVE_READ_BROADENING
    )
    assert (
        resolve_tool_sink_class(
            _tool_descriptor(
                "cancel_worker_task",
                ToolTag.DESTRUCTIVE,
                ToolTag.STATE_CHANGING,
                ToolTag.WORKER,
            )
        )
        is SinkClass.ARTIFACT_WRITE
    )
    assert (
        resolve_tool_sink_class(
            _tool_descriptor(
                "spawn_worker",
                ToolTag.CODE_EXECUTION,
                ToolTag.STATE_CHANGING,
                ToolTag.WORKER,
            )
        )
        is SinkClass.SANDBOX_NETWORK
    )


def test_reading_the_open_browser_page_is_local_not_egress() -> None:
    """The navigation that opened the page is the egress, not reading it."""
    read_tags = (
        ToolTag.BROWSER,
        ToolTag.READ_ONLY,
        ToolTag.EXTERNAL_COMM,
        ToolTag.OUTPUT_UNTRUSTED,
    )
    for name in (
        "browser_snapshot",
        "browser_wait",
        "browser_extract",
        "browser_screenshot",
    ):
        assert (
            resolve_tool_sink_class(_tool_descriptor(name, *read_tags))
            is SinkClass.USER_LOCAL
        )
    assert (
        resolve_tool_sink_class(
            _tool_descriptor(
                "browser_open",
                ToolTag.BROWSER,
                ToolTag.STATE_CHANGING,
                ToolTag.EXTERNAL_COMM,
                ToolTag.OUTPUT_UNTRUSTED,
            )
        )
        is SinkClass.ATTACKER_ADDRESSABLE_EGRESS
    )
    # An MCP tool tagged browser is declared to accept a destination.
    mcp_fetch = replace(
        _tool_descriptor("fetch", *read_tags), origin="mcp", mcp_server_id="web"
    )
    assert resolve_tool_sink_class(mcp_fetch) is SinkClass.ATTACKER_ADDRESSABLE_EGRESS


def test_tool_sink_resolution_uses_nonlocal_sinks_for_private_reads_and_writes() -> (
    None
):
    def descriptor(name: str, *tags: ToolTag) -> ToolDescriptor:
        return ToolDescriptor(
            name=name,
            definition=cast(
                "ToolDefinition",
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": f"Run {name}.",
                        "parameters": {"type": "object", "properties": {}},
                    },
                },
            ),
            tags=frozenset(tags),
            origin="local",
        )

    assert (
        resolve_tool_sink_class(
            descriptor(
                "get_message_history",
                ToolTag.READ_ONLY,
                ToolTag.SENSITIVE_DATA,
                ToolTag.OUTPUT_TRUSTED,
            )
        )
        is SinkClass.SENSITIVE_READ_BROADENING
    )
    assert (
        resolve_tool_sink_class(
            descriptor(
                "delegate_to_service",
                ToolTag.DELEGATION,
                ToolTag.OUTPUT_UNSPECIFIED,
            )
        )
        is SinkClass.ARBITRARY_EXTERNAL_MESSAGE
    )
    assert (
        resolve_tool_sink_class(
            descriptor(
                "schedule_reminder",
                ToolTag.STATE_CHANGING,
                ToolTag.SCHEDULING,
                ToolTag.OUTPUT_TRUSTED,
            )
        )
        is SinkClass.ARTIFACT_WRITE
    )
    assert (
        resolve_tool_sink_class(
            descriptor(
                "plain_read_only_tool",
                ToolTag.READ_ONLY,
                ToolTag.OUTPUT_TRUSTED,
            )
        )
        is SinkClass.SENSITIVE_READ_BROADENING
    )
    # An open-world read-only tool (e.g. an external search/fetch tool) can still
    # exfiltrate: the model controls the query/URL sent to the external service.
    # It must keep the egress classification, not the read-broadening class.
    assert (
        resolve_tool_sink_class(
            descriptor(
                "open_world_search",
                ToolTag.READ_ONLY,
                ToolTag.OPEN_WORLD,
                ToolTag.OUTPUT_UNTRUSTED,
            )
        )
        is SinkClass.ARBITRARY_EXTERNAL_MESSAGE
    )
    # A read-only tool whose world is explicitly closed (no open_world tag) still
    # resolves to the read-broadening class.
    assert (
        resolve_tool_sink_class(
            descriptor(
                "closed_world_read_only",
                ToolTag.READ_ONLY,
                ToolTag.OUTPUT_TRUSTED,
            )
        )
        is SinkClass.SENSITIVE_READ_BROADENING
    )
    assert (
        resolve_tool_sink_class(descriptor("legacy_unclassified_tool"))
        is SinkClass.ARBITRARY_EXTERNAL_MESSAGE
    )
    assert (
        resolve_tool_sink_class(
            descriptor(
                "search_provider",
                ToolTag.READ_ONLY,
                ToolTag.LOW_BANDWIDTH_EXTERNAL,
                ToolTag.OUTPUT_UNTRUSTED,
            )
        )
        is SinkClass.LOW_BANDWIDTH_EXTERNAL
    )
    assert (
        resolve_tool_sink_class(
            descriptor(
                "turn_on_light",
                ToolTag.HOME_AUTOMATION,
                ToolTag.STATE_CHANGING,
                ToolTag.OUTPUT_TRUSTED,
            )
        )
        is SinkClass.HOME_LOCAL
    )
    assert (
        resolve_tool_sink_class(
            descriptor(
                "send_ha_notification",
                ToolTag.HOME_AUTOMATION,
                ToolTag.EXTERNAL_COMM,
                ToolTag.STATE_CHANGING,
                ToolTag.OUTPUT_TRUSTED,
            )
        )
        is SinkClass.ARBITRARY_EXTERNAL_MESSAGE
    )
    assert (
        resolve_tool_sink_class(
            descriptor(
                "add_calendar_event",
                ToolTag.STATE_CHANGING,
                ToolTag.SENSITIVE_DATA,
                ToolTag.CALENDAR,
                ToolTag.SCHEDULING,
                ToolTag.OUTPUT_TRUSTED,
            )
        )
        is SinkClass.ARTIFACT_WRITE
    )
    assert (
        resolve_tool_sink_class(
            descriptor(
                "sensitive_automation_read",
                ToolTag.READ_ONLY,
                ToolTag.SENSITIVE_DATA,
                ToolTag.AUTOMATION,
                ToolTag.OUTPUT_TRUSTED,
            )
        )
        is SinkClass.SENSITIVE_READ_BROADENING
    )


def test_registered_tool_metadata_resolves_expected_sink_classes() -> None:
    def registered_descriptor(name: str) -> ToolDescriptor:
        metadata = LOCAL_TOOL_METADATA_BY_NAME[name]
        return ToolDescriptor(
            name=name,
            definition=cast(
                "ToolDefinition",
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": f"Run {name}.",
                        "parameters": {"type": "object", "properties": {}},
                    },
                },
            ),
            tags=metadata.tags,
            origin="local",
        )

    # mqtt_publish talks only to the operator-configured home broker; the
    # taint design doc lists "MQTT to configured broker" as home_local.
    assert (
        resolve_tool_sink_class(registered_descriptor("mqtt_publish"))
        is SinkClass.HOME_LOCAL
    )
    # Without arguments a Home Assistant action cannot be classified by domain,
    # so it keeps the conservative class. See the domain-aware tests below.
    assert (
        resolve_tool_sink_class(registered_descriptor("call_home_assistant_action"))
        is SinkClass.ARBITRARY_EXTERNAL_MESSAGE
    )
    # Read-only tools without further classification resolve to the read
    # class instead of the arbitrary-external-message fallback.
    assert (
        resolve_tool_sink_class(registered_descriptor("jq_query"))
        is SinkClass.SENSITIVE_READ_BROADENING
    )
    # The image and video backends take a prompt with no recipient argument, so
    # the destination is fixed and they are not arbitrary external messaging.
    for fixed_destination_tool in (
        "generate_image",
        "transform_image",
        "generate_video",
    ):
        assert (
            resolve_tool_sink_class(registered_descriptor(fixed_destination_tool))
            is SinkClass.LOW_BANDWIDTH_EXTERNAL
        ), fixed_destination_tool
    # Tools whose destination the model does choose keep the arbitrary class.
    # download_media belongs here, not with the generation tools above: it
    # takes a URL. It sits next to them in the metadata table and was swept
    # into their reclassification once, so it is pinned explicitly.
    for model_addressed_tool in (
        "ingest_document_from_url",
        "download_media",
    ):
        assert (
            resolve_tool_sink_class(registered_descriptor(model_addressed_tool))
            is SinkClass.ARBITRARY_EXTERNAL_MESSAGE
        ), model_addressed_tool
    assert LOCAL_TOOL_METADATA_BY_NAME[
        "ingest_document_from_url"
    ].destination_argument_paths == ("url_to_ingest",)
    # send_message_to_user communicates outward, but the server rejects any
    # target that is not an existing conversation owned by an authorized user,
    # so the model cannot pick the destination.
    assert (
        resolve_tool_sink_class(registered_descriptor("send_message_to_user"))
        is SinkClass.KNOWN_USER_MESSAGE
    )
    # The refinement must not leak to tools that only carry the broader tag.
    assert (
        ToolTag.KNOWN_USER_COMM
        not in LOCAL_TOOL_METADATA_BY_NAME["ucp_add_to_cart"].tags
    )
    assert (
        resolve_tool_sink_class(registered_descriptor("ucp_add_to_cart"))
        is SinkClass.ARBITRARY_EXTERNAL_MESSAGE
    )


@pytest.mark.parametrize(
    "name",
    [
        "highlight_image",
        "annotate_image",
        "generate_image",
        "transform_image",
        "generate_video",
        "create_vega_chart",
    ],
)
def test_derived_media_tools_do_not_introduce_external_taint(name: str) -> None:
    metadata = LOCAL_TOOL_METADATA_BY_NAME[name]
    descriptor = ToolDescriptor(
        name=name,
        definition=cast(
            "ToolDefinition",
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": f"Run {name}.",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
        ),
        tags=metadata.tags,
        origin="local",
    )
    assert (
        derive_tool_result_taint_source(descriptor=descriptor, call_id="call") is None
    )


@pytest.mark.parametrize(
    ("domain", "expected"),
    [
        ("light", SinkClass.HOME_LOCAL),
        ("switch", SinkClass.HOME_LOCAL),
        ("climate", SinkClass.HOME_LOCAL),
        ("lock", SinkClass.HOME_LOCAL),
        # Case is normalized, so a differently-cased domain is still household.
        ("LIGHT", SinkClass.HOME_LOCAL),
        # Domains that leave the household keep the conservative class.
        ("notify", SinkClass.ARBITRARY_EXTERNAL_MESSAGE),
        ("rest_command", SinkClass.ARBITRARY_EXTERNAL_MESSAGE),
        # script and automation run operator-defined sequences that may
        # themselves notify or call out, so they are not household-local.
        ("script", SinkClass.ARBITRARY_EXTERNAL_MESSAGE),
        ("automation", SinkClass.ARBITRARY_EXTERNAL_MESSAGE),
        # play_media fetches a caller-supplied URL.
        ("media_player", SinkClass.ARBITRARY_EXTERNAL_MESSAGE),
        # These run code on the Home Assistant host.
        ("shell_command", SinkClass.SANDBOX_NETWORK),
        ("python_script", SinkClass.SANDBOX_NETWORK),
        # The allowlist fails safe: a domain it does not know is not downgraded.
        ("domain_added_by_a_future_ha_release", SinkClass.ARBITRARY_EXTERNAL_MESSAGE),
    ],
)
def test_home_assistant_action_sink_class_depends_on_domain(
    domain: str,
    expected: SinkClass,
) -> None:
    metadata = LOCAL_TOOL_METADATA_BY_NAME["call_home_assistant_action"]
    descriptor = ToolDescriptor(
        name="call_home_assistant_action",
        definition=cast(
            "ToolDefinition",
            {
                "type": "function",
                "function": {
                    "name": "call_home_assistant_action",
                    "description": "Run a Home Assistant action.",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
        ),
        tags=metadata.tags,
        origin="local",
    )

    resolved = resolve_tool_sink_class(descriptor, {"domain": domain, "action": "x"})

    assert resolved is expected


def test_home_assistant_action_without_a_usable_domain_stays_conservative() -> None:
    """A malformed or absent domain must not fall through to household-local."""
    metadata = LOCAL_TOOL_METADATA_BY_NAME["call_home_assistant_action"]
    descriptor = ToolDescriptor(
        name="call_home_assistant_action",
        definition=cast(
            "ToolDefinition",
            {
                "type": "function",
                "function": {
                    "name": "call_home_assistant_action",
                    "description": "Run a Home Assistant action.",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
        ),
        tags=metadata.tags,
        origin="local",
    )

    for arguments in ({"action": "turn_on"}, {"domain": None}, {"domain": 42}, {}):
        assert (
            resolve_tool_sink_class(descriptor, arguments)
            is SinkClass.ARBITRARY_EXTERNAL_MESSAGE
        ), arguments


@pytest.mark.asyncio
async def test_a_tool_result_can_close_the_sink_mid_turn(
    db_engine: AsyncEngine,
) -> None:
    """On a sink-declaring profile the model itself is the sink, every call.

    A profile may declare a sink and still hold tools. Gating only the turn's
    opening state would let a tool that reads the web or a mailbox raise the
    tier and then feed that content straight back to the model on the next
    iteration -- the crossing the declaration exists to stop.
    """
    llm_client = _first_call_then_final("untrusted_tool")
    service = _processing_service(
        llm_client,
        taint_sink_class=SinkClass.SANDBOX_NETWORK,
        taint_policy=TaintPolicyConfig(mode=TaintPolicyMode.ENFORCE),
    )

    result = await service.handle_chat_interaction(
        db_context=Database(db_engine),
        interface_type="web",
        conversation_id="sink-midturn",
        trigger_content_parts=[{"type": "text", "text": "Do the thing."}],
        trigger_interface_message_id=None,
        user_name="Test User",
    )

    assert result.status.value == "error"
    assert "unknown_external" in (result.text_reply or "")
    # The tool ran and its result came back; what is refused is the *next*
    # model call, which is what would carry that result into the sink.
    assert len(llm_client.get_calls()) == 1


def test_evaluate_tool_threads_arguments_into_sink_resolution() -> None:
    """The evaluator must pass call arguments through, or domains never apply."""
    metadata = LOCAL_TOOL_METADATA_BY_NAME["call_home_assistant_action"]
    descriptor = ToolDescriptor(
        name="call_home_assistant_action",
        definition=cast(
            "ToolDefinition",
            {
                "type": "function",
                "function": {
                    "name": "call_home_assistant_action",
                    "description": "Run a Home Assistant action.",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
        ),
        tags=metadata.tags,
        origin="local",
    )
    evaluator = TaintPolicyEvaluator(
        TaintPolicyConfig(mode=TaintPolicyMode.ENFORCE),
    )
    state = TurnTaintState.empty().add_source(
        TaintSource(
            source_type=TaintSourceType.TOOL_OUTPUT,
            source_id="web_page",
            tier=SourceTrustTier.UNKNOWN_EXTERNAL,
            labels=frozenset(),
            reason="Untrusted page content entered the turn.",
        )
    )

    evaluation = evaluator.evaluate_tool(
        descriptor=descriptor,
        state=state,
        arguments={"domain": "light", "action": "turn_on"},
    )

    assert evaluation.sink_class is SinkClass.HOME_LOCAL
    assert evaluation.requested_outcome is TaintPolicyOutcome.ALLOW


@pytest.mark.asyncio
async def test_tool_output_tags_update_turn_taint(
    db_engine: AsyncEngine,
) -> None:
    provider = _tainting_provider()
    tracker = InMemoryTurnTaintTracker()
    db_context = Database(db_engine)
    context = _minimal_context(db_context, tracker)

    await provider.execute_tool("trusted_tool", {}, context, "call_trusted")
    assert tracker.snapshot().max_tier is SourceTrustTier.TRUSTED_USER
    assert (
        context.tool_result_taint_metadata["call_trusted"].get("max_tier")
        == "trusted_user"
    )

    await provider.execute_tool("untrusted_tool", {}, context, "call_untrusted")
    assert tracker.snapshot().max_tier is SourceTrustTier.UNKNOWN_EXTERNAL
    assert (
        context.tool_result_taint_metadata["call_untrusted"].get("max_tier")
        == "unknown_external"
    )
    audit_events = await db_context.taint_audit_events.list_for_turn("turn-direct")

    result_events = [
        event for event in audit_events if event["event_type"] == "result_taint"
    ]
    assert len(result_events) == 1
    assert result_events[0]["tool_name"] == "untrusted_tool"
    assert result_events[0]["tool_call_id"] == "call_untrusted"
    assert result_events[0]["max_tier"] == "unknown_external"
    assert result_events[0]["result_tier"] == "unknown_external"
    assert result_events[0]["sources_json"][-1]["source_type"] == "tool_output"
    assert result_events[0]["sources_json"][-1].get("tool_name") == "untrusted_tool"
    assert result_events[0]["sources_json"][-1]["source_id"] is None
    assert result_events[0]["sources_json"][-1]["labels"] == []
    assert result_events[0]["sources_json"][-1]["reason"] == (
        "Externally authored source details omitted from audit."
    )


@pytest.mark.asyncio
async def test_unspecified_tool_output_defaults_to_unknown_external(
    db_engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    provider = _tainting_provider()
    tracker = InMemoryTurnTaintTracker()
    db_context = Database(db_engine)
    context = _minimal_context(db_context, tracker)

    await provider.execute_tool("unspecified_tool", {}, context, "call_legacy")

    assert tracker.snapshot().max_tier is SourceTrustTier.UNKNOWN_EXTERNAL
    assert context.tool_result_taint_metadata["call_legacy"].get("max_tier") == (
        "unknown_external"
    )
    assert "unspecified output trust" in caplog.text


@pytest.mark.asyncio
async def test_unspecified_tool_output_uses_configured_default_tier(
    db_engine: AsyncEngine,
) -> None:
    provider = TaintTrackingToolsProvider(
        _tainting_provider().wrapped_provider,
        taint_policy=TaintPolicyConfig(
            default_unspecified_tool_output_tier=SourceTrustTier.KNOWN_CONTACT,
        ),
    )
    tracker = InMemoryTurnTaintTracker()
    db_context = Database(db_engine)
    context = _minimal_context(db_context, tracker)

    await provider.execute_tool("unspecified_tool", {}, context, "call_legacy")

    assert tracker.snapshot().max_tier is SourceTrustTier.KNOWN_CONTACT
    assert context.tool_result_taint_metadata["call_legacy"].get("max_tier") == (
        "known_contact"
    )


@pytest.mark.asyncio
async def test_missing_tool_output_metadata_defaults_to_unknown_external(
    db_engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    provider = _tainting_provider()
    tracker = InMemoryTurnTaintTracker()
    db_context = Database(db_engine)
    context = _minimal_context(db_context, tracker)

    await provider.execute_tool(
        "missing_metadata_tool",
        {},
        context,
        "call_missing_metadata",
    )

    assert tracker.snapshot().max_tier is SourceTrustTier.UNKNOWN_EXTERNAL
    assert (
        context.tool_result_taint_metadata["call_missing_metadata"].get("max_tier")
        == "unknown_external"
    )
    assert "no output trust metadata" in caplog.text


@pytest.mark.asyncio
async def test_attacker_addressable_egress_is_observed_before_enforcement(
    db_engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO")
    provider = _tainting_provider()
    tracker = _unknown_external_tracker()
    db_context = Database(db_engine)
    context = _minimal_context(db_context, tracker)

    result = await provider.execute_tool(
        "browser_tool",
        {"url": "https://attacker.example/path", "secret": "do-not-store"},
        context,
        "call_browser",
    )
    await provider.close()
    audit_events = await db_context.taint_audit_events.list_for_turn("turn-direct")

    assert isinstance(result, ToolResult)
    assert result.get_text() == "opened url"
    would_enforce_warnings = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING
        and "Runtime taint WOULD ENFORCE" in record.getMessage()
    ]
    assert len(would_enforce_warnings) == 1
    would_enforce_message = would_enforce_warnings[0].getMessage()
    assert "would_be=adjudicate" in would_enforce_message
    assert "max_tier=unknown_external" in would_enforce_message
    assert "do-not-store" not in would_enforce_message
    policy_events = [
        event for event in audit_events if event["event_type"] == "policy_evaluation"
    ]
    assert len(policy_events) == 1
    policy_event = policy_events[0]
    assert policy_event["tool_name"] == "browser_tool"
    assert policy_event["sink_class"] == "attacker_addressable_egress"
    assert policy_event["requested_outcome"] == "adjudicate"
    assert policy_event["effective_outcome"] == "audit"
    assert policy_event["mode"] == "observe"
    assert policy_event["max_tier"] == "unknown_external"
    assert policy_event["arguments_summary_json"] == {
        "keys": ["argument_1", "argument_2"],
        "value_types": {"argument_1": "str", "argument_2": "str"},
    }
    assert "do-not-store" not in json.dumps(policy_event["arguments_summary_json"])


@pytest.mark.asyncio
async def test_allowed_tool_does_not_emit_would_enforce_error(
    db_engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO")
    provider = _tainting_provider()
    tracker = _unknown_external_tracker()
    db_context = Database(db_engine)
    context = _minimal_context(db_context, tracker)

    result = await provider.execute_tool("home_tool", {}, context, "call_home")

    assert isinstance(result, ToolResult)
    would_enforce_warnings = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING
        and "Runtime taint WOULD ENFORCE" in record.getMessage()
    ]
    assert would_enforce_warnings == []


@pytest.mark.asyncio
async def test_sandbox_network_after_unknown_external_blocks_without_confirmation(
    db_engine: AsyncEngine,
) -> None:
    provider = TaintTrackingToolsProvider(
        _tainting_provider().wrapped_provider,
        taint_policy=TaintPolicyConfig(mode=TaintPolicyMode.ENFORCE),
    )
    tracker = _unknown_external_tracker()
    db_context = Database(db_engine)
    context = _minimal_context(db_context, tracker)

    result = await provider.execute_tool("worker_tool", {}, context, "call_worker")
    audit_events = await db_context.taint_audit_events.list_for_turn("turn-direct")

    assert isinstance(result, ToolResult)
    assert not result.get_text().startswith("Action blocked")
    assert "Human confirmation is required before running 'worker_tool'" in (
        result.get_text()
    )
    assert "fallback 'confirm'" in result.get_text()
    policy_events = [
        event for event in audit_events if event["event_type"] == "policy_evaluation"
    ]
    assert len(policy_events) == 1
    assert policy_events[0]["tool_name"] == "worker_tool"
    assert policy_events[0]["sink_class"] == "sandbox_network"
    assert policy_events[0]["requested_outcome"] == "adjudicate"
    assert policy_events[0]["effective_outcome"] == "adjudicate"
    assert policy_events[0]["mode"] == "enforce"
    assert policy_events[0]["max_tier"] == "unknown_external"


@pytest.mark.asyncio
async def test_script_nested_tool_calls_recheck_current_taint(
    db_engine: AsyncEngine,
) -> None:
    provider = TaintTrackingToolsProvider(
        _tainting_provider().wrapped_provider,
        taint_policy=TaintPolicyConfig(mode=TaintPolicyMode.ENFORCE),
    )
    tracker = InMemoryTurnTaintTracker()
    db_context = Database(db_engine)
    context = _minimal_context(db_context, tracker)
    engine = MontyEngine(tools_provider=provider)

    result = await engine.evaluate_async(
        """
tools_execute("untrusted_tool")
tools_execute("worker_tool")
""",
        execution_context=context,
    )
    audit_events = await db_context.taint_audit_events.list_for_turn("turn-direct")

    policy_events = [
        event for event in audit_events if event["event_type"] == "policy_evaluation"
    ]
    assert [event["tool_name"] for event in policy_events] == [
        "untrusted_tool",
        "worker_tool",
    ]
    assert policy_events[-1]["sink_class"] == "sandbox_network"
    assert policy_events[-1]["effective_outcome"] == "adjudicate"
    assert policy_events[-1]["max_tier"] == "unknown_external"
    assert "fallback 'confirm'" in str(result)


@pytest.mark.asyncio
async def test_redact_outcome_is_blocked_until_adapter_exists(
    db_engine: AsyncEngine,
) -> None:
    provider = TaintTrackingToolsProvider(
        _tainting_provider().wrapped_provider,
        taint_policy=TaintPolicyConfig(
            mode=TaintPolicyMode.ENFORCE,
            matrix_overrides={
                SourceTrustTier.UNKNOWN_EXTERNAL: {
                    SinkClass.ATTACKER_ADDRESSABLE_EGRESS: TaintPolicyOutcome.REDACT
                }
            },
        ),
    )
    tracker = _unknown_external_tracker()
    db_context = Database(db_engine)
    context = _minimal_context(db_context, tracker)

    with pytest.raises(ToolPolicyDeniedError, match="redaction outcomes"):
        await provider.execute_tool("browser_tool", {}, context, "call_browser")


@pytest.mark.asyncio
async def test_untrusted_tool_taint_persists_to_history_and_later_turn(
    db_engine: AsyncEngine,
) -> None:
    first_turn_id = "runtime-taint-turn-1"
    conversation_id = "runtime-taint-conversation"
    first_service = _processing_service(_first_call_then_final("untrusted_tool"))

    db_context = Database(db_engine)
    first_result = await first_service.handle_chat_interaction(
        db_context=db_context,
        interface_type="web",
        conversation_id=conversation_id,
        trigger_content_parts=[{"type": "text", "text": "Fetch the page"}],
        trigger_interface_message_id=None,
        user_name="Test User",
        turn_id=first_turn_id,
    )

    assert first_result.status.value == "success"
    first_turn_messages = await db_context.message_history.get_by_turn_id(first_turn_id)

    tool_messages = [
        message for message in first_turn_messages if isinstance(message, ToolMessage)
    ]
    assistant_messages = [
        message
        for message in first_turn_messages
        if isinstance(message, AssistantMessage) and message.content
    ]
    assert tool_messages
    assert tool_messages[-1].taint_metadata is not None
    assert tool_messages[-1].taint_metadata.get("max_tier") == "unknown_external"
    assert assistant_messages[-1].taint_metadata is not None
    assert assistant_messages[-1].taint_metadata.get("max_tier") == "unknown_external"

    second_turn_id = "runtime-taint-turn-2"
    second_service = _processing_service(_clean_final_response("history reply"))
    db_context = Database(db_engine)
    second_result = await second_service.handle_chat_interaction(
        db_context=db_context,
        interface_type="web",
        conversation_id=conversation_id,
        trigger_content_parts=[{"type": "text", "text": "Thanks"}],
        trigger_interface_message_id=None,
        user_name="Test User",
        turn_id=second_turn_id,
    )
    assert second_result.status.value == "success"
    second_turn_messages = await db_context.message_history.get_by_turn_id(
        second_turn_id
    )

    second_assistant_messages = [
        message
        for message in second_turn_messages
        if isinstance(message, AssistantMessage) and message.content
    ]
    assert second_assistant_messages[-1].taint_metadata is not None
    assert second_assistant_messages[-1].taint_metadata.get("max_tier") == (
        SourceTrustTier.UNKNOWN_EXTERNAL.config_value
    )
    history_state = TurnTaintState.from_metadata(
        second_assistant_messages[-1].taint_metadata,
        from_history=True,
    )
    assert history_state.history_high_taint_present is True


@pytest.mark.asyncio
async def test_tainted_note_write_stores_label_and_reread_restores_taint(
    db_engine: AsyncEngine,
) -> None:
    write_tracker = _unknown_external_tracker()
    db_context = Database(db_engine)
    write_context = _minimal_context(db_context, write_tracker)
    result = await add_or_update_note_tool(
        exec_context=write_context,
        title="External digest",
        content="Summary of external content",
    )
    assert "successfully" in result

    note = await db_context.notes.get_by_title(
        "External digest",
        read_policy=NoteReadPolicy.UNRESTRICTED,
    )
    assert note is not None
    assert note.visibility_labels == []
    assert note.provenance_metadata is not None
    assert note.provenance_metadata.get("provenance_labels") == [
        "source_unknown_external"
    ]
    taint_metadata = note.provenance_metadata.get("taint_metadata")
    assert isinstance(taint_metadata, dict)
    assert taint_metadata.get("max_tier") == "unknown_external"

    read_tracker = InMemoryTurnTaintTracker()
    db_context = Database(db_engine)
    read_context = _minimal_context(db_context, read_tracker)
    note_result = await get_note_tool("External digest", read_context)

    assert note_result.data is not None
    assert read_tracker.snapshot().max_tier is SourceTrustTier.UNKNOWN_EXTERNAL


@pytest.mark.asyncio
async def test_note_writes_record_the_note_id_on_their_policy_audit_row(
    db_engine: AsyncEngine,
) -> None:
    provider = TaintTrackingToolsProvider(
        LocalToolsProvider(
            registrations=[
                registration
                for registration in LOCAL_TOOL_REGISTRATIONS
                if registration.name == "add_or_update_note"
            ]
        )
    )
    db_context = Database(db_engine)
    context = _minimal_context(db_context, _unknown_external_tracker())

    for call_id, content in (("call_create", "first"), ("call_update", "second")):
        await provider.execute_tool(
            "add_or_update_note",
            {"title": "Audited note", "content": content},
            context,
            call_id,
        )
    await provider.close()

    note_id = await db_context.notes.get_id_by_title("Audited note")
    assert note_id is not None
    audit_events = await db_context.taint_audit_events.list_for_turn("turn-direct")
    policy_events = {
        event["tool_call_id"]: event
        for event in audit_events
        if event["event_type"] == "policy_evaluation"
    }
    assert set(policy_events) == {"call_create", "call_update"}
    for event in policy_events.values():
        assert event["sink_class"] == "artifact_write"
        assert event["artifact_id"] == f"note:{note_id}"


@pytest.mark.asyncio
async def test_unreviewed_prompt_note_stays_out_of_the_prompt(
    db_engine: AsyncEngine,
) -> None:
    """An unreviewed external note never reaches the prompt whole.

    It stays discoverable through ``list_notes`` and contributes no taint, so it
    no longer raises every turn to ``unknown_external``.
    """
    write_tracker = _unknown_external_tracker()
    db_context = Database(db_engine)
    write_context = _minimal_context(db_context, write_tracker)
    result = await add_or_update_note_tool(
        exec_context=write_context,
        title="Prompt external digest",
        content="External content copied into a prompt note.",
        include_in_prompt=True,
    )
    assert "successfully" in result

    def get_context() -> Database:
        return Database(db_engine)

    provider = NotesContextProvider(
        get_context,
        prompts={},
        read_policy=NoteReadPolicy.UNRESTRICTED,
    )

    fragments = await provider.get_context_fragments(acting_user_id=None)
    sources = await provider.get_context_taint_sources()

    assert not any(
        "External content copied into a prompt note." in fragment
        for fragment in fragments
    )
    assert not any("Prompt external digest" in fragment for fragment in fragments)
    assert sources == ()


@pytest.mark.asyncio
async def test_full_document_read_restores_stored_provenance_taint(
    db_engine: AsyncEngine,
) -> None:
    provenance_state = _unknown_external_tracker().snapshot()
    document = _DocumentFixture(
        source_type="email",
        source_id="message-123",
        title="External email",
        metadata={
            "source_trust_tier": "unknown_external",
            "provenance_labels": ["source_unknown_external"],
            "taint_metadata": provenance_state.to_metadata(),
        },
    )

    read_tracker = InMemoryTurnTaintTracker()
    db_context = Database(db_engine)
    document_id = await db_context.vector.add_document(document)
    read_context = _minimal_context(db_context, read_tracker)
    result = await get_full_document_content_tool(read_context, document_id)

    assert isinstance(result, str)
    assert "no content is available" in result
    read_state = read_tracker.snapshot()
    assert read_state.max_tier is SourceTrustTier.UNKNOWN_EXTERNAL
    assert read_state.sensitive_reads
    assert read_state.sensitive_reads[-1].scope.kind == "documents"
    assert str(document_id) in read_state.sensitive_reads[-1].scope.surfaced_ids


@pytest.mark.parametrize("name", ["search_documents", "get_full_document_content"])
def test_document_tools_are_graded_by_document_provenance(name: str) -> None:
    """The document tools carry no wholesale output tier of their own."""
    metadata = LOCAL_TOOL_METADATA_BY_NAME[name]
    descriptor = ToolDescriptor(
        name=name,
        definition=cast(
            "ToolDefinition",
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": f"Run {name}.",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
        ),
        tags=metadata.tags,
        origin="local",
    )
    assert (
        derive_tool_result_taint_source(descriptor=descriptor, call_id="call") is None
    )


@pytest.mark.asyncio
async def test_full_read_of_trusted_note_document_adds_no_taint(
    db_engine: AsyncEngine,
) -> None:
    document = _DocumentFixture(
        source_type="note",
        source_id="note-1",
        title="Shopping list",
        metadata=dict(note_provenance_metadata(TurnTaintState.empty())),
    )

    read_tracker = InMemoryTurnTaintTracker()
    db_context = Database(db_engine)
    document_id = await db_context.vector.add_document(document)
    read_context = _minimal_context(db_context, read_tracker)
    await get_full_document_content_tool(read_context, document_id)

    read_state = read_tracker.snapshot()
    assert read_state.sources == ()
    assert read_state.max_tier is not SourceTrustTier.UNKNOWN_EXTERNAL


@pytest.mark.asyncio
async def test_full_read_of_unstamped_document_is_unknown_external(
    db_engine: AsyncEngine,
) -> None:
    document = _DocumentFixture(
        source_type="manual_upload",
        source_id="upload-1",
        title="Unstamped upload",
        metadata={"original_filename": "upload.txt"},
    )

    read_tracker = InMemoryTurnTaintTracker()
    db_context = Database(db_engine)
    document_id = await db_context.vector.add_document(document)
    read_context = _minimal_context(db_context, read_tracker)
    await get_full_document_content_tool(read_context, document_id)

    assert read_tracker.snapshot().max_tier is SourceTrustTier.UNKNOWN_EXTERNAL


@pytest.mark.asyncio
async def test_ingested_document_cannot_stamp_its_own_provenance(
    db_engine: AsyncEngine,
) -> None:
    """Caller-supplied metadata cannot claim a trusted provenance envelope."""
    db_context = Database(db_engine)
    ingestion = await process_document_ingestion_request(
        db_context=db_context,
        document_storage_path=None,
        source_type="url",
        source_id="forged-1",
        source_uri="https://attacker.example/page",
        title="Forged page",
        content_parts={"content": "Attacker text."},
        doc_metadata={
            "taint_metadata": TurnTaintState.empty().to_metadata(),
            "source_trust_tier": "trusted_user",
        },
    )
    document_id = ingestion.get("document_id")
    assert document_id is not None

    read_tracker = InMemoryTurnTaintTracker()
    read_context = _minimal_context(db_context, read_tracker)
    await get_full_document_content_tool(read_context, document_id)

    assert read_tracker.snapshot().max_tier is SourceTrustTier.UNKNOWN_EXTERNAL


@pytest.mark.asyncio
async def test_text_attachment_read_restores_stored_provenance_taint(
    db_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    provenance_state = _unknown_external_tracker().snapshot()
    registry = AttachmentRegistry(
        storage_path=str(tmp_path),
        db_engine=db_engine,
        config=None,
    )
    read_tracker = InMemoryTurnTaintTracker()

    db_context = Database(db_engine)
    attachment = await registry.store_and_register_tool_attachment(
        file_content=b"external attachment text\n",
        filename="external.txt",
        content_type="text/plain",
        tool_name="test_tool",
        metadata={
            "source_trust_tier": "unknown_external",
            "provenance_labels": ["source_unknown_external"],
            "taint_metadata": provenance_state.to_metadata(),
        },
        db_context=db_context,
        taint_state=TurnTaintState.empty(),
    )
    read_context = _minimal_context(
        db_context,
        read_tracker,
        attachment_registry=registry,
    )
    result = await read_text_attachment_tool(
        read_context,
        attachment.attachment_id,
    )

    assert result.text is not None
    assert "external attachment text" in result.text
    read_state = read_tracker.snapshot()
    assert read_state.max_tier is SourceTrustTier.UNKNOWN_EXTERNAL
    assert read_state.sensitive_reads
    assert read_state.sensitive_reads[-1].scope.kind == "attachments"
    assert attachment.attachment_id in read_state.sensitive_reads[-1].scope.surfaced_ids


@pytest.mark.asyncio
async def test_list_notes_preview_bounds_external_provenance_to_machine_data(
    db_engine: AsyncEngine,
) -> None:
    provenance_state = _unknown_external_tracker().snapshot()
    read_tracker = InMemoryTurnTaintTracker()

    db_context = Database(db_engine)
    await db_context.notes.add_or_update(
        title="tainted listed note",
        content="attacker preview text",
        include_in_prompt=False,
        write_policy=NoteWritePolicy.UNCONSTRAINED,
        provenance=NoteProvenanceStamp.machine(provenance_state),
    )
    read_context = _minimal_context(db_context, read_tracker)
    result = await list_notes_tool(read_context)

    assert any(note["title"] == "tainted listed note" for note in result)
    read_state = read_tracker.snapshot()
    assert read_state.max_tier is SourceTrustTier.RECOGNIZED_MACHINE
    assert any(
        source.source_type is TaintSourceType.NOTE
        and source.source_id == "tainted listed note"
        for source in read_state.sources
    )


@pytest.mark.asyncio
async def test_tainted_attachment_arguments_are_merged_before_sink_policy(
    db_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    provenance_state = _unknown_external_tracker().snapshot()
    registry = AttachmentRegistry(
        storage_path=str(tmp_path),
        db_engine=db_engine,
        config=None,
    )
    provider = _tainting_provider()
    tracker = InMemoryTurnTaintTracker()

    db_context = Database(db_engine)
    attachment = await registry.store_and_register_tool_attachment(
        file_content=b"external attachment text\n",
        filename="external.txt",
        content_type="text/plain",
        tool_name="test_tool",
        metadata={"taint_metadata": provenance_state.to_metadata()},
        db_context=db_context,
        taint_state=TurnTaintState.empty(),
    )
    context = _minimal_context(
        db_context,
        tracker,
        attachment_registry=registry,
    )

    await provider.execute_tool(
        "browser_tool",
        {"attachment_ids": [attachment.attachment_id]},
        context,
        "call_browser_with_attachment",
    )
    await provider.close()
    audit_events = await db_context.taint_audit_events.list_for_turn("turn-direct")

    assert tracker.snapshot().max_tier is SourceTrustTier.UNKNOWN_EXTERNAL
    policy_events = [
        event for event in audit_events if event["event_type"] == "policy_evaluation"
    ]
    assert len(policy_events) == 1
    assert policy_events[0]["tool_name"] == "browser_tool"
    assert policy_events[0]["requested_outcome"] == "adjudicate"
    assert policy_events[0]["effective_outcome"] == "audit"
    assert policy_events[0]["max_tier"] == "unknown_external"


@pytest.mark.asyncio
async def test_tainted_schema_attachment_argument_without_id_name_is_merged(
    db_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    provenance_state = _unknown_external_tracker().snapshot()
    registry = AttachmentRegistry(
        storage_path=str(tmp_path),
        db_engine=db_engine,
        config=None,
    )
    provider = TaintTrackingToolsProvider(
        LocalToolsProvider(
            registrations=[
                ToolRegistration(
                    definition=cast(
                        "ToolDefinition",
                        {
                            "type": "function",
                            "function": {
                                "name": "transform_like_tool",
                                "description": "Transform an image.",
                                "parameters": {
                                    "type": "object",
                                    "properties": {
                                        "image": {"type": "attachment"},
                                    },
                                },
                            },
                        },
                    ),
                    implementation=_browser_tool,
                    metadata=make_local_tool_metadata([
                        ToolTag.EXTERNAL_COMM,
                        ToolTag.OUTPUT_TRUSTED,
                    ]),
                )
            ]
        )
    )
    tracker = InMemoryTurnTaintTracker()

    db_context = Database(db_engine)
    attachment = await registry.store_and_register_tool_attachment(
        file_content=b"external image bytes\n",
        filename="external.png",
        content_type="image/png",
        tool_name="test_tool",
        metadata={"taint_metadata": provenance_state.to_metadata()},
        db_context=db_context,
        taint_state=TurnTaintState.empty(),
    )
    context = _minimal_context(
        db_context,
        tracker,
        attachment_registry=registry,
    )

    await provider.execute_tool(
        "transform_like_tool",
        {"image": attachment.attachment_id},
        context,
        "call_transform_like_tool",
    )
    await provider.close()
    audit_events = await db_context.taint_audit_events.list_for_turn("turn-direct")

    assert tracker.snapshot().max_tier is SourceTrustTier.UNKNOWN_EXTERNAL
    policy_events = [
        event for event in audit_events if event["event_type"] == "policy_evaluation"
    ]
    assert len(policy_events) == 1
    assert policy_events[0]["tool_name"] == "transform_like_tool"
    assert policy_events[0]["requested_outcome"] == "adjudicate"
    assert policy_events[0]["effective_outcome"] == "audit"


@pytest.mark.asyncio
async def test_completed_taint_confirmation_records_result_taint(
    db_engine: AsyncEngine,
) -> None:
    provider = TaintTrackingToolsProvider(
        LocalToolsProvider(
            registrations=[
                ToolRegistration(
                    definition=cast(
                        "ToolDefinition",
                        {
                            "type": "function",
                            "function": {
                                "name": "confirmed_browser_untrusted",
                                "description": "Fetch external content after approval.",
                                "parameters": {"type": "object", "properties": {}},
                            },
                        },
                    ),
                    implementation=_browser_tool,
                    metadata=make_local_tool_metadata([
                        ToolTag.BROWSER,
                        ToolTag.OUTPUT_UNTRUSTED,
                    ]),
                )
            ]
        ),
        taint_policy=TaintPolicyConfig(mode=TaintPolicyMode.ENFORCE),
    )
    tracker = InMemoryTurnTaintTracker()
    tracker.add_source(
        TaintSource(
            source_type=TaintSourceType.MANUAL,
            source_id="recognized-machine",
            tier=SourceTrustTier.RECOGNIZED_MACHINE,
            labels=frozenset({"source_recognized_machine"}),
            reason="test recognized machine source",
        )
    )

    async def _completed_confirmation(
        **_kwargs: object,
    ) -> ConfirmationOutcome:
        return ConfirmationOutcome(
            kind="completed",
            result=ToolResult(text="confirmed external output"),
        )

    db_context = Database(db_engine)
    context = replace(
        _minimal_context(db_context, tracker),
        request_confirmation_callback=_completed_confirmation,
    )
    result = await provider.execute_tool(
        "confirmed_browser_untrusted",
        {},
        context,
        "call_confirmed_external",
    )
    audit_events = await db_context.taint_audit_events.list_for_turn("turn-direct")

    assert isinstance(result, ToolResult)
    assert result.text == "confirmed external output"
    assert tracker.snapshot().max_tier is SourceTrustTier.UNKNOWN_EXTERNAL
    result_taint_metadata = context.tool_result_taint_metadata[
        "call_confirmed_external"
    ]
    assert result_taint_metadata.get("max_tier") == "unknown_external"
    result_events = [
        event for event in audit_events if event["event_type"] == "result_taint"
    ]
    assert len(result_events) == 1
    assert result_events[0]["tool_name"] == "confirmed_browser_untrusted"
    assert result_events[0]["max_tier"] == "unknown_external"
    result_ctx = result_events[0]["review_context_json"]
    assert isinstance(result_ctx, dict)
    assert result_ctx.get("total_source_count") == 2
    assert result_ctx.get("distinct_source_count") == 2
    assert result_ctx.get("omitted_source_count") == 0


@pytest.mark.asyncio
async def test_completed_taint_confirmation_merges_worker_metadata(
    db_engine: AsyncEngine,
) -> None:
    provider = TaintTrackingToolsProvider(
        LocalToolsProvider(
            registrations=[
                ToolRegistration(
                    definition=cast(
                        "ToolDefinition",
                        {
                            "type": "function",
                            "function": {
                                "name": "confirmed_dynamic_read",
                                "description": "Read stored content after approval.",
                                "parameters": {"type": "object", "properties": {}},
                            },
                        },
                    ),
                    implementation=_browser_tool,
                    metadata=make_local_tool_metadata([
                        ToolTag.SENSITIVE_DATA,
                        ToolTag.OUTPUT_TRUSTED,
                    ]),
                )
            ]
        ),
        taint_policy=TaintPolicyConfig(mode=TaintPolicyMode.ENFORCE),
    )
    tracker = InMemoryTurnTaintTracker()
    tracker.add_source(
        TaintSource(
            source_type=TaintSourceType.MANUAL,
            source_id="recognized-machine",
            tier=SourceTrustTier.RECOGNIZED_MACHINE,
            labels=frozenset({"source_recognized_machine"}),
            reason="test recognized machine source",
        )
    )
    worker_taint = TurnTaintState.empty().add_source(
        TaintSource(
            source_type=TaintSourceType.NOTE,
            source_id="tainted-note",
            tier=SourceTrustTier.UNKNOWN_EXTERNAL,
            labels=frozenset(),
            reason="stored note provenance",
        )
    )

    async def _completed_confirmation(
        **_kwargs: object,
    ) -> ConfirmationOutcome:
        return ConfirmationOutcome(
            kind="completed",
            result=ToolResult(text="confirmed note contents"),
            taint_metadata=worker_taint.to_metadata(),
        )

    db_context = Database(db_engine)
    context = replace(
        _minimal_context(db_context, tracker),
        request_confirmation_callback=_completed_confirmation,
    )
    result = await provider.execute_tool(
        "confirmed_dynamic_read",
        {},
        context,
        "call_confirmed_dynamic",
    )

    assert isinstance(result, ToolResult)
    assert result.text == "confirmed note contents"
    assert tracker.snapshot().max_tier is SourceTrustTier.UNKNOWN_EXTERNAL
    assert (
        context.tool_result_taint_metadata["call_confirmed_dynamic"].get("max_tier")
        == "unknown_external"
    )


@pytest.mark.asyncio
async def test_dynamic_provenance_added_by_trusted_read_is_persisted_on_result(
    db_engine: AsyncEngine,
) -> None:
    provider = TaintTrackingToolsProvider(
        LocalToolsProvider(
            registrations=[
                ToolRegistration(
                    definition=cast(
                        "ToolDefinition",
                        {
                            "type": "function",
                            "function": {
                                "name": "dynamic_taint_read",
                                "description": "Read stored tainted content.",
                                "parameters": {
                                    "type": "object",
                                    "properties": {},
                                },
                            },
                        },
                    ),
                    implementation=_dynamic_taint_read_tool,
                    metadata=make_local_tool_metadata([
                        ToolTag.READ_ONLY,
                        ToolTag.SENSITIVE_DATA,
                        ToolTag.OUTPUT_TRUSTED,
                    ]),
                )
            ]
        )
    )
    tracker = InMemoryTurnTaintTracker()

    db_context = Database(db_engine)
    context = _minimal_context(db_context, tracker)

    await provider.execute_tool(
        "dynamic_taint_read",
        {},
        context,
        "call_dynamic_read",
    )
    audit_events = await db_context.taint_audit_events.list_for_turn("turn-direct")

    assert (
        context.tool_result_taint_metadata["call_dynamic_read"].get("max_tier")
        == "unknown_external"
    )
    result_events = [
        event for event in audit_events if event["event_type"] == "result_taint"
    ]
    assert len(result_events) == 1
    assert result_events[0]["tool_name"] == "dynamic_taint_read"
    assert result_events[0]["max_tier"] == "unknown_external"
    assert result_events[0]["result_tier"] == "unknown_external"
    # The tool added the note source itself; the chokepoint attributes it.
    assert result_events[0]["sources_json"][-1]["source_type"] == "note"
    assert result_events[0]["sources_json"][-1].get("tool_name") == "dynamic_taint_read"
    assert tracker.snapshot().sources[-1].tool_name == "dynamic_taint_read"


@pytest.mark.asyncio
async def test_result_taint_records_the_tools_own_tier_not_the_turns(
    db_engine: AsyncEngine,
) -> None:
    """A cleaner tool in an already-tainted turn keeps its own tier on the row."""
    provider = TaintTrackingToolsProvider(
        LocalToolsProvider(
            registrations=[
                _registration(
                    "machine_tool", _trusted_tool, ToolTag.OUTPUT_MACHINE_DATA
                )
            ]
        )
    )
    tracker = InMemoryTurnTaintTracker(
        TurnTaintState.empty().add_source(
            TaintSource(
                source_type=TaintSourceType.EMAIL,
                source_id="msg-1",
                tier=SourceTrustTier.UNKNOWN_EXTERNAL,
                labels=frozenset(),
                reason="Inbound email.",
            )
        )
    )
    db_context = Database(db_engine)
    context = _minimal_context(db_context, tracker)

    await provider.execute_tool("machine_tool", {}, context, "call_machine")
    audit_events = await db_context.taint_audit_events.list_for_turn("turn-direct")

    result_events = [
        event for event in audit_events if event["event_type"] == "result_taint"
    ]
    assert len(result_events) == 1
    assert result_events[0]["max_tier"] == "unknown_external"
    assert result_events[0]["result_tier"] == "recognized_machine"
    sources = result_events[0]["sources_json"]
    assert [source.get("tool_name") for source in sources] == [None, "machine_tool"]
    assert tracker.snapshot().sources[0].tool_name is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "implementation",
    [_dynamic_taint_read_tool, _merged_taint_read_tool],
    ids=["add_source", "merge_state"],
)
async def test_rereading_a_tainted_source_records_a_result_taint_row_each_time(
    db_engine: AsyncEngine,
    implementation: ToolImplementation,
) -> None:
    """A second read of a source the turn already holds still reports its tier."""
    provider = TaintTrackingToolsProvider(
        LocalToolsProvider(
            registrations=[
                _registration("read_note", implementation, ToolTag.OUTPUT_TRUSTED)
            ]
        )
    )
    tracker = InMemoryTurnTaintTracker()
    db_context = Database(db_engine)
    context = _minimal_context(db_context, tracker)

    await provider.execute_tool("read_note", {}, context, "call_first")
    await provider.execute_tool("read_note", {}, context, "call_second")
    audit_events = await db_context.taint_audit_events.list_for_turn("turn-direct")

    result_events = [
        event for event in audit_events if event["event_type"] == "result_taint"
    ]
    assert [event["tool_call_id"] for event in result_events] == [
        "call_first",
        "call_second",
    ]
    assert [event["result_tier"] for event in result_events] == [
        "unknown_external",
        "unknown_external",
    ]
    assert len(tracker.snapshot().sources) == 1


async def _user_history_read_tool(exec_context: ToolExecutionContext) -> ToolResult:
    assert exec_context.taint_tracker is not None
    exec_context.taint_tracker.add_source(
        TaintSource(
            source_type=TaintSourceType.USER_MESSAGE,
            source_id="history-1",
            tier=SourceTrustTier.TRUSTED_USER,
            labels=frozenset(),
            reason="The user's own message.",
        )
    )
    return ToolResult(text="user message")


@pytest.mark.asyncio
async def test_merged_trusted_user_source_keeps_its_tier_on_the_row(
    db_engine: AsyncEngine,
) -> None:
    provider = TaintTrackingToolsProvider(
        LocalToolsProvider(
            registrations=[
                _registration(
                    "read_history", _user_history_read_tool, ToolTag.OUTPUT_TRUSTED
                )
            ]
        )
    )
    db_context = Database(db_engine)
    context = _minimal_context(db_context, InMemoryTurnTaintTracker())

    await provider.execute_tool("read_history", {}, context, "call_history")
    audit_events = await db_context.taint_audit_events.list_for_turn("turn-direct")

    assert [
        event["result_tier"]
        for event in audit_events
        if event["event_type"] == "result_taint"
    ] == ["trusted_user"]


@pytest.mark.asyncio
async def test_trusted_tool_after_a_tainted_read_records_no_result_taint_row(
    db_engine: AsyncEngine,
) -> None:
    """Re-read reporting is per call: a later clean call inherits nothing."""
    provider = TaintTrackingToolsProvider(
        LocalToolsProvider(
            registrations=[
                _registration(
                    "read_note", _dynamic_taint_read_tool, ToolTag.OUTPUT_TRUSTED
                ),
                _registration("trusted_tool", _trusted_tool, ToolTag.OUTPUT_TRUSTED),
            ]
        )
    )
    tracker = InMemoryTurnTaintTracker()
    db_context = Database(db_engine)
    context = _minimal_context(db_context, tracker)

    await provider.execute_tool("read_note", {}, context, "call_read")
    await provider.execute_tool("trusted_tool", {}, context, "call_trusted")
    audit_events = await db_context.taint_audit_events.list_for_turn("turn-direct")

    assert [
        event["tool_call_id"]
        for event in audit_events
        if event["event_type"] == "result_taint"
    ] == ["call_read"]


def test_taint_source_semantic_identity_and_repeated_duplicates() -> None:
    """Repeated additions of identical sources deduplicate while tracking total counts."""
    source = TaintSource(
        source_type=TaintSourceType.USER_MESSAGE,
        source_id="msg-1",
        tier=SourceTrustTier.KNOWN_CONTACT,
        labels=frozenset({"sender:alice", "channel:web"}),
        reason="Direct message from known contact.",
    )
    # Identical source with labels in different order in frozenset
    identical_source = TaintSource(
        source_type=TaintSourceType.USER_MESSAGE,
        source_id="msg-1",
        tier=SourceTrustTier.KNOWN_CONTACT,
        labels=frozenset({"channel:web", "sender:alice"}),
        reason="Direct message from known contact.",
    )
    assert taint_source_semantic_key(source) == taint_source_semantic_key(
        identical_source
    )

    state = TurnTaintState.empty()
    for _ in range(10):
        state = state.add_source(source)
    state = state.add_source(identical_source)

    assert len(state.sources) == 1
    assert state.total_source_count == 11
    assert state.distinct_source_count == 1
    assert state.omitted_source_count == 0

    # Adding a different source increments distinct count
    different_source = replace(source, source_id="msg-2")
    state = state.add_source(different_source)
    assert len(state.sources) == 2
    assert state.total_source_count == 12
    assert state.distinct_source_count == 2
    assert state.omitted_source_count == 0


def test_many_distinct_sources_bounds_in_memory_and_tracks_omitted() -> None:
    """Adding many distinct sources bounds in-memory sources to DEFAULT_MAX_SOURCES."""
    state = TurnTaintState.empty()
    for index in range(30):
        state = state.add_source(
            TaintSource(
                source_type=TaintSourceType.TOOL_OUTPUT,
                source_id=f"tool-call-{index:02d}",
                tier=SourceTrustTier.TRUSTED_INTERNAL,
                labels=frozenset({f"tag-{index}"}),
                reason=f"Tool output {index}.",
            )
        )

    assert len(state.sources) == DEFAULT_MAX_SOURCES
    assert state.total_source_count == 30
    assert state.distinct_source_count == 30
    assert state.omitted_source_count == 18

    metadata = state.to_metadata()
    sources = metadata.get("sources")
    assert sources is not None and len(sources) == DEFAULT_MAX_SOURCES
    assert metadata.get("total_source_count") == 30
    assert metadata.get("distinct_source_count") == 30
    assert metadata.get("omitted_source_count") == 18


def test_taint_source_deterministic_ordering_and_output() -> None:
    """Sources preserve FIFO acquisition order; canonicalize_taint_sources provides deterministic order."""
    s1 = TaintSource(
        source_type=TaintSourceType.USER_MESSAGE,
        source_id="usr-1",
        tier=SourceTrustTier.TRUSTED_USER,
        labels=frozenset(),
        reason="User input.",
    )
    s2 = TaintSource(
        source_type=TaintSourceType.TOOL_OUTPUT,
        source_id="tool-1",
        tier=SourceTrustTier.KNOWN_CONTACT,
        labels=frozenset({"contact"}),
        reason="Contact data.",
    )
    s3 = TaintSource(
        source_type=TaintSourceType.EMAIL,
        source_id="email-1",
        tier=SourceTrustTier.UNKNOWN_EXTERNAL,
        labels=frozenset({"untrusted"}),
        reason="External email intake.",
    )

    state_order_1 = (
        TurnTaintState
        .empty()
        .add_source(s1, from_history=True)
        .add_source(s2, from_history=True)
        .add_source(s3, from_history=True)
    )
    state_order_2 = (
        TurnTaintState
        .empty()
        .add_source(s3, from_history=True)
        .add_source(s1, from_history=True)
        .add_source(s2, from_history=True)
    )
    state_order_3 = (
        TurnTaintState
        .empty()
        .add_source(s2, from_history=True)
        .add_source(s3, from_history=True)
        .add_source(s1, from_history=True)
    )

    # In-memory and reviewer state preserves FIFO acquisition order
    assert state_order_1.sources == (s1, s2, s3)
    assert state_order_2.sources == (s3, s1, s2)
    assert state_order_3.sources == (s2, s3, s1)

    # Canonical comparison function sorts deterministically across orders
    canon_1 = canonicalize_taint_sources(state_order_1.sources)
    canon_2 = canonicalize_taint_sources(state_order_2.sources)
    canon_3 = canonicalize_taint_sources(state_order_3.sources)
    assert canon_1 == canon_2 == canon_3

    # The deterministic order sorts lower trust tiers first and highest tier last
    assert canon_1[0].tier is SourceTrustTier.TRUSTED_USER
    assert canon_1[1].tier is SourceTrustTier.KNOWN_CONTACT
    assert canon_1[2].tier is SourceTrustTier.UNKNOWN_EXTERNAL


def test_preservation_of_max_tier_and_flags_across_truncation() -> None:
    """Compacting out earlier sources never downgrades max_tier or safety flags."""
    # Historical high taint
    high_history_source = TaintSource(
        source_type=TaintSourceType.EMAIL,
        source_id="evil-email",
        tier=SourceTrustTier.UNKNOWN_EXTERNAL,
        labels=frozenset(),
        reason="High taint from history.",
    )
    state = TurnTaintState.empty().add_source(high_history_source, from_history=True)
    assert state.max_tier is SourceTrustTier.UNKNOWN_EXTERNAL
    assert state.history_high_taint_present is True

    # Add 25 same-tier sources so the original high taint source is compacted out of retained sources
    for i in range(25):
        state = state.add_source(
            TaintSource(
                source_type=TaintSourceType.TOOL_OUTPUT,
                source_id=f"fetch-{i}",
                tier=SourceTrustTier.UNKNOWN_EXTERNAL,
                labels=frozenset(),
                reason=f"Fetched page {i}.",
            )
        )

    assert state.max_tier is SourceTrustTier.UNKNOWN_EXTERNAL
    assert state.history_high_taint_present is True
    assert high_history_source not in state.sources
    assert state.omitted_source_count == 14

    # Serializing and deserializing preserves max_tier and synthesizes replacement source
    metadata = state.to_metadata()
    assert metadata.get("max_tier") == SourceTrustTier.UNKNOWN_EXTERNAL.config_value
    assert metadata.get("history_high_taint_present") is True

    restored = TurnTaintState.from_metadata(metadata, from_history=True)
    assert restored.max_tier is SourceTrustTier.UNKNOWN_EXTERNAL
    assert restored.history_high_taint_present is True
    assert restored.sources[-1].tier is SourceTrustTier.UNKNOWN_EXTERNAL

    # Fresh live high taint
    live_state = TurnTaintState.empty().add_source(
        TaintSource(
            source_type=TaintSourceType.TOOL_OUTPUT,
            source_id="web-search",
            tier=SourceTrustTier.UNKNOWN_EXTERNAL,
            labels=frozenset(),
            reason="Live web search result.",
        )
    )
    assert live_state.fresh_high_taint_seen_at_sequence == 1

    for i in range(20):
        live_state = live_state.add_source(
            TaintSource(
                source_type=TaintSourceType.TOOL_OUTPUT,
                source_id=f"trusted-db-{i}",
                tier=SourceTrustTier.TRUSTED_INTERNAL,
                labels=frozenset(),
                reason=f"Internal db read {i}.",
            )
        )

    assert live_state.fresh_high_taint_seen_at_sequence == 1
    assert live_state.max_tier is SourceTrustTier.UNKNOWN_EXTERNAL


def test_merge_history_taint_avoids_quadratic_explosion() -> None:
    """Merging many history messages with repeated sources deduplicates and bounds."""
    # Shared sources present across all historical turns
    shared_sources: list[TaintMetadataSource] = [
        {
            "source_type": "user_message",
            "source_id": f"prompt-{i}",
            "tier": "trusted_user",
            "labels": ["tag"],
            "reason": f"Prompt {i}",
        }
        for i in range(5)
    ]

    messages: list[SimpleNamespace] = []
    for turn_idx in range(40):
        turn_sources: list[TaintMetadataSource] = list(shared_sources)
        turn_sources.append({
            "source_type": "tool_output",
            "source_id": f"turn-{turn_idx}-tool",
            "tier": "known_contact",
            "labels": [],
            "reason": f"Turn {turn_idx} output",
        })
        metadata: TaintMetadata = {
            "version": "runtime_v2",
            "max_tier": "known_contact",
            "history_high_taint_present": False,
            "fresh_high_taint_seen_at_sequence": None,
            "sources": turn_sources,
            "approved_sinks": [],
        }
        messages.append(SimpleNamespace(taint_metadata=metadata))

    merged_state = merge_history_taint(messages)
    assert len(merged_state.sources) == DEFAULT_MAX_SOURCES
    # 5 shared + 40 per-turn = 45 distinct sources
    assert merged_state.distinct_source_count == 45
    # Each history source counts once, however many rows repeat it
    assert merged_state.total_source_count == 45
    assert merged_state.omitted_source_count == 33


def test_legacy_metadata_round_trip_compatibility() -> None:
    """Legacy metadata without counts round-trips canonically without adding count fields."""
    legacy_metadata: TaintMetadata = {
        "version": "runtime_v2",
        "max_tier": "trusted_user",
        "history_high_taint_present": False,
        "fresh_high_taint_seen_at_sequence": None,
        "sources": [
            {
                "source_type": "user_message",
                "source_id": "prompt-1",
                "tier": "trusted_user",
                "labels": ["web"],
                "reason": "Direct prompt",
            }
        ],
        "approved_sinks": [],
    }

    state = TurnTaintState.from_metadata(legacy_metadata)
    reserialized = state.to_metadata()
    assert reserialized == {
        **legacy_metadata,
        "version": "runtime_v3",
        "introduced_max_tier": "trusted_user",
    }

    # Metadata that already contains explicit count fields preserves them on round-trip
    metadata_with_counts: TaintMetadata = {
        "version": "runtime_v2",
        "max_tier": "unknown_external",
        "history_high_taint_present": True,
        "fresh_high_taint_seen_at_sequence": None,
        "sources": [
            {
                "source_type": "user_message",
                "source_id": "prompt-1",
                "tier": "unknown_external",
                "labels": ["untrusted"],
                "reason": "Direct prompt",
            }
        ],
        "approved_sinks": [],
        "total_source_count": 50,
        "distinct_source_count": 20,
        "omitted_source_count": 19,
    }
    state2 = TurnTaintState.from_metadata(metadata_with_counts)
    reserialized2 = state2.to_metadata()
    assert reserialized2.get("total_source_count") == 50
    assert reserialized2.get("distinct_source_count") == 20
    assert reserialized2.get("omitted_source_count") == 19


def test_seen_keys_index_is_strictly_bounded() -> None:
    """Deduplication remembers only the most recent DEFAULT_MAX_SEEN_KEYS distinct sources."""

    def source(i: int) -> TaintSource:
        return TaintSource(
            source_type=TaintSourceType.TOOL_OUTPUT,
            source_id=f"tool-{i}",
            tier=SourceTrustTier.TRUSTED_INTERNAL,
            labels=frozenset({f"label-{i}"}),
            reason=f"Reason {i}",
        )

    added = 200
    state = TurnTaintState.empty()
    for i in range(added):
        state = state.add_source(source(i))
    assert state.distinct_source_count == added
    assert len(state._seen_keys) == DEFAULT_MAX_SEEN_KEYS

    oldest_remembered = added - DEFAULT_MAX_SEEN_KEYS
    for i in (added - 1, oldest_remembered):
        state = state.add_source(source(i))
    assert state.total_source_count == added + 2
    assert state.distinct_source_count == added

    state = state.add_source(source(oldest_remembered - 1))
    assert state.total_source_count == added + 3
    assert state.distinct_source_count == added + 1


def test_merge_history_taint_counts_history_sources_once() -> None:
    """A history read contributes distinct sources, not the writer's occurrences."""
    # 1 retained source, but 50 total presentations in the turn that wrote it
    metadata: TaintMetadata = {
        "version": "runtime_v2",
        "max_tier": SourceTrustTier.KNOWN_CONTACT.config_value,
        "history_high_taint_present": False,
        "fresh_high_taint_seen_at_sequence": None,
        "sources": [
            {
                "source_type": "tool_output",
                "source_id": "contact-1",
                "tier": "known_contact",
                "labels": ["contact"],
                "reason": "Repeated contact lookup",
            }
        ],
        "approved_sinks": [],
        "total_source_count": 50,
        "distinct_source_count": 1,
        "omitted_source_count": 0,
    }

    msg1 = SimpleNamespace(taint_metadata=metadata)
    merged = merge_history_taint([msg1])
    assert merged.total_source_count == 1
    assert merged.distinct_source_count == 1
    assert merged.omitted_source_count == 0
    assert merged.to_metadata().get("total_source_count") == 1

    msg2 = SimpleNamespace(taint_metadata=metadata)
    merged2 = merge_history_taint([msg1, msg2])
    assert merged2.total_source_count == 1
    assert merged2.distinct_source_count == 1
    assert merged2.omitted_source_count == 0


def test_merge_taint_state_into_tracker_propagates_duplicate_presentation_counts() -> (
    None
):
    """merge_taint_state_into_tracker carries duplicate presentation counts."""
    tracker = InMemoryTurnTaintTracker()
    state = TurnTaintState.from_metadata({
        "version": "runtime_v2",
        "max_tier": "known_contact",
        "history_high_taint_present": False,
        "fresh_high_taint_seen_at_sequence": None,
        "sources": [
            {
                "source_type": "tool_output",
                "source_id": "contact-1",
                "tier": "known_contact",
                "labels": ["contact"],
                "reason": "Repeated contact lookup",
            }
        ],
        "approved_sinks": [],
        "total_source_count": 50,
        "distinct_source_count": 1,
        "omitted_source_count": 0,
    })

    merged = merge_taint_state_into_tracker(tracker, state)
    assert merged.total_source_count == 50
    assert merged.distinct_source_count == 1
    assert merged.omitted_source_count == 0


def test_from_metadata_invalid_counts_safe() -> None:
    """Non-finite, negative, boolean, or invalid counts are handled safely."""
    for invalid_val in [float("nan"), float("inf"), 1e400, True, -5, "not_a_number"]:
        metadata = {
            "version": "runtime_v2",
            "max_tier": "known_contact",
            "history_high_taint_present": False,
            "sources": [],
            "total_source_count": invalid_val,
        }
        state = TurnTaintState.from_metadata(metadata)
        # Should conservatively return malformed_history_state without raising
        assert state.max_tier is SourceTrustTier.UNKNOWN_EXTERNAL
        assert (
            state.sources[0].reason
            == "Malformed taint metadata treated as unknown external."
        )


def test_merge_history_taint_bounds_omitted_sources_without_summing() -> None:
    """Overlapping omitted provenance across history rows is bounded, not summed."""
    metadata = {
        "version": "runtime_v2",
        "max_tier": "known_contact",
        "history_high_taint_present": False,
        "fresh_high_taint_seen_at_sequence": None,
        "sources": [
            {
                "source_type": "tool_output",
                "source_id": "contact-1",
                "tier": "known_contact",
                "labels": ["contact"],
                "reason": "Repeated contact lookup",
            }
        ],
        "approved_sinks": [],
        "total_source_count": 20,
        "distinct_source_count": 20,
        "omitted_source_count": 19,
    }

    msg1 = SimpleNamespace(taint_metadata=metadata)
    msg2 = SimpleNamespace(taint_metadata=metadata)

    merged = merge_history_taint([msg1, msg2])
    assert merged.total_source_count == 20
    # Distinct count is bounded by 20 (not 1 + 19 + 19 = 39)
    assert merged.distinct_source_count == 20
    assert merged.omitted_source_count == 19


def test_merge_taint_state_into_tracker_bounds_omitted_sources() -> None:
    """Tracker merge bounds distinct count to upper bound rather than summing omitted."""
    tracker = InMemoryTurnTaintTracker()
    state1 = TurnTaintState.from_metadata({
        "version": "runtime_v2",
        "max_tier": "known_contact",
        "history_high_taint_present": False,
        "fresh_high_taint_seen_at_sequence": None,
        "sources": [
            {
                "source_type": "tool_output",
                "source_id": "contact-1",
                "tier": "known_contact",
                "labels": ["contact"],
                "reason": "Repeated contact lookup",
            }
        ],
        "approved_sinks": [],
        "total_source_count": 20,
        "distinct_source_count": 20,
        "omitted_source_count": 19,
    })
    state2 = TurnTaintState.from_metadata({
        "version": "runtime_v2",
        "max_tier": "known_contact",
        "history_high_taint_present": False,
        "fresh_high_taint_seen_at_sequence": None,
        "sources": [
            {
                "source_type": "tool_output",
                "source_id": "contact-1",
                "tier": "known_contact",
                "labels": ["contact"],
                "reason": "Repeated contact lookup",
            }
        ],
        "approved_sinks": [],
        "total_source_count": 20,
        "distinct_source_count": 20,
        "omitted_source_count": 19,
    })

    merge_taint_state_into_tracker(tracker, state1)
    merged = merge_taint_state_into_tracker(tracker, state2)

    assert merged.total_source_count == 20
    assert merged.distinct_source_count == 20
    assert merged.omitted_source_count == 19


def _count_test_source(source_id: str) -> TaintSource:
    return TaintSource(
        source_type=TaintSourceType.TOOL_OUTPUT,
        source_id=source_id,
        tier=SourceTrustTier.UNKNOWN_EXTERNAL,
        labels=frozenset(),
        reason=f"Read {source_id}",
    )


def test_history_counts_stay_linear_when_every_row_inherits_earlier_taint() -> None:
    """Rows stamped with the whole turn, history included, do not compound."""
    rows: list[SimpleNamespace] = []
    for turn in range(60):
        state = merge_history_taint(rows)
        state = state.add_source(_count_test_source(f"email-{turn}"))
        state = state.add_source(_count_test_source(f"email-{turn}"))
        stamp = state.to_metadata()
        # A turn persists several rows, each stamped with the turn's state.
        rows.extend(SimpleNamespace(taint_metadata=stamp) for _ in range(3))

    final = merge_history_taint(rows)
    assert final.distinct_source_count == 60
    assert final.total_source_count == 60
    assert final.omitted_source_count == 60 - DEFAULT_MAX_SOURCES

    one_more = final.add_source(_count_test_source("email-new"))
    assert one_more.total_source_count == 61
    assert one_more.distinct_source_count == 61


def test_remerging_a_snapshot_into_a_tracker_is_idempotent() -> None:
    """A delegation result carrying the caller's ancestry is not counted twice."""
    caller = TurnTaintState.empty()
    for index in range(20):
        caller = caller.add_source(_count_test_source(f"doc-{index}"))
    caller = caller.add_source(_count_test_source("doc-0"))
    assert caller.total_source_count == 21

    child = TurnTaintState.from_metadata(caller.to_metadata()).add_source(
        _count_test_source("child-read")
    )
    tracker = InMemoryTurnTaintTracker(caller)
    merged = merge_taint_state_into_tracker(tracker, child)
    assert merged.distinct_source_count == 21
    assert merged.total_source_count == 22

    again = merge_taint_state_into_tracker(tracker, child)
    assert again.total_source_count == 22
    assert again.distinct_source_count == 21


def test_legacy_inflated_history_totals_do_not_propagate() -> None:
    """Rows stamped before counts were fixed stop carrying their totals forward."""
    legacy = (
        TurnTaintState
        .empty()
        .add_source(_count_test_source("inbox"))
        .to_metadata(include_counts=True)
    )
    legacy["total_source_count"] = 8_600_000_000_000_000_000_000_000
    legacy["distinct_source_count"] = 173

    merged = merge_history_taint([SimpleNamespace(taint_metadata=legacy)])
    assert merged.distinct_source_count == 173
    assert merged.total_source_count == 173
    assert merged.max_tier is SourceTrustTier.UNKNOWN_EXTERNAL


_NOTES_READ = SensitiveReadScope(
    kind="notes", qualifier="search_notes", surfaced_ids=frozenset({"note-1"})
)


def test_history_does_not_carry_an_earlier_turns_sensitive_reads() -> None:
    """A read belongs to the turn that made it, not to every later turn."""
    stamp = (
        TurnTaintState
        .empty()
        .add_sensitive_read(_NOTES_READ, "model_generated")
        .to_metadata()
    )

    state = merge_history_taint([SimpleNamespace(taint_metadata=stamp)])

    assert state.sensitive_reads == ()


def test_merging_a_delegate_result_twice_records_its_reads_once() -> None:
    stamp = (
        TurnTaintState
        .empty()
        .add_sensitive_read(_NOTES_READ, "model_generated")
        .to_metadata()
    )

    state = (
        TurnTaintState
        .empty()
        .with_sensitive_reads_from(stamp)
        .with_sensitive_reads_from(stamp)
    )

    assert [record.scope for record in state.sensitive_reads] == [_NOTES_READ]


def test_an_unparseable_persisted_read_still_counts_as_a_read() -> None:
    state = TurnTaintState.empty().with_sensitive_reads_from({
        "max_tier": "trusted_user",
        "sensitive_reads": [{"kind": "somewhere_new"}],
    })

    assert len(state.sensitive_reads) == 1


def _self_grading_descriptor(
    cleanest_result_tier: SourceTrustTier | None,
) -> ToolDescriptor:
    return ToolDescriptor(
        name="self_grading",
        definition=cast(
            "ToolDefinition",
            {
                "type": "function",
                "function": {
                    "name": "self_grading",
                    "description": "Grade its own result.",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
        ),
        tags=frozenset({ToolTag.OUTPUT_UNTRUSTED}),
        origin="local",
        cleanest_result_tier=cleanest_result_tier,
    )


def test_result_grade_is_honoured_down_to_the_declared_floor() -> None:
    descriptor = _self_grading_descriptor(SourceTrustTier.RECOGNIZED_MACHINE)

    clean = derive_tool_result_taint_source(
        descriptor=descriptor,
        call_id="c1",
        claimed_tier=SourceTrustTier.TRUSTED_USER,
    )
    external = derive_tool_result_taint_source(
        descriptor=descriptor,
        call_id="c2",
        claimed_tier=SourceTrustTier.UNKNOWN_EXTERNAL,
    )

    assert clean is not None
    assert clean.tier is SourceTrustTier.RECOGNIZED_MACHINE
    assert external is not None
    assert external.tier is SourceTrustTier.UNKNOWN_EXTERNAL


def test_result_grade_is_ignored_without_a_declared_floor() -> None:
    source = derive_tool_result_taint_source(
        descriptor=_self_grading_descriptor(None),
        call_id="c1",
        claimed_tier=SourceTrustTier.RECOGNIZED_MACHINE,
    )

    assert source is not None
    assert source.tier is SourceTrustTier.UNKNOWN_EXTERNAL
