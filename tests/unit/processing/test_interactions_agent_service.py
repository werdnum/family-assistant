"""Tests for InteractionsAgentProcessingService's submit/poll/cancel primitives."""

from __future__ import annotations

import asyncio
import inspect
import logging
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast
from zoneinfo import ZoneInfo

import pytest
from google.genai.interactions import (
    Error,
    Interaction,
    InteractionStatus,
    ModelOutputStep,
    TextContent,
    UserInputStep,
)

from family_assistant.config_models import (
    AppConfig,
    ToolCallReviewConfig,
    ToolsConfig,
)
from family_assistant.delegation_security import DelegationSecurityLevel
from family_assistant.llm import LLMOutput
from family_assistant.llm.messages import UserMessage
from family_assistant.llm.model_selection import ResolvedModelSelection
from family_assistant.llm.providers.google_genai_client import (
    AgentStep,
    GoogleGenAIClient,
    SandboxFile,
    SandboxFileEntry,
    SandboxFileMissingError,
)
from family_assistant.processing import interactions_agent_service
from family_assistant.processing.interactions_agent_service import (
    InteractionsAgentProcessingService,
)
from family_assistant.processing.protocol import (
    MAX_OBSERVATION_ERROR_CHARS,
    PENDING,
    CollectedOutputs,
    DelegationPermanentError,
    DelegationTransientError,
    RemoteDisposition,
    RemoteObservation,
    TaintedSinkRefusedError,
)
from family_assistant.processing.types import (
    ChatInteractionResult,
    ChatInteractionStatus,
    ProcessingServiceConfig,
)
from family_assistant.security.taint import (
    SinkClass,
    SourceTrustTier,
    TaintPolicyConfig,
    TaintPolicyMode,
    TaintSource,
    TaintSourceType,
    TurnTaintState,
    merge_history_taint,
)
from family_assistant.services.attachment_registry import AttachmentRegistry
from family_assistant.services.tool_call_review import (
    ToolCallReviewer,
    ToolCallReviewResponse,
    ToolCallReviewStatus,
    ToolCallReviewVerdict,
    TriggerReviewInput,
)
from family_assistant.storage.database import Database
from family_assistant.tools.infrastructure import (
    LocalToolsProvider,
    TaintTrackingToolsProvider,
)
from family_assistant.tools.types import ConfirmationOutcome
from family_assistant.utils.clock import Clock, MockClock
from tests.mocks.mock_llm import (  # pylint: disable=no-name-in-module
    RuleBasedMockLLMClient,
)
from tests.mocks.recording_async_call import RecordingAsyncCall

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence
    from pathlib import Path

    from pydantic import BaseModel
    from sqlalchemy.ext.asyncio import AsyncEngine

    from family_assistant.llm import LLMInterface
    from family_assistant.llm.messages import LLMMessage
    from family_assistant.storage.repositories.delegation_runs import (
        DelegationRunCreate,
    )
    from family_assistant.telegram.protocols import ConfirmationUIManager
    from family_assistant.tools.infrastructure import ToolsProvider
    from family_assistant.tools.types import ToolExecutionContext, ToolResult


class SimpleToolsProvider:
    async def get_tool_definitions(self) -> list:
        return []

    async def execute_tool(
        self,
        name: str,
        arguments: dict,
        context: ToolExecutionContext,
        call_id: str | None = None,
    ) -> str | ToolResult:
        return ""

    async def close(self) -> None:
        pass


class _ReviewLLM:
    """Structured reviewer fake that can pause inside its model call."""

    def __init__(
        self,
        verdict: ToolCallReviewVerdict,
        *,
        entered: asyncio.Event | None = None,
        release: asyncio.Event | None = None,
    ) -> None:
        self.verdict = verdict
        self.entered = entered
        self.release = release
        self.calls = 0
        self.last_messages: Sequence[LLMMessage] | None = None

    async def generate_structured[T: BaseModel](
        self,
        messages: Sequence[LLMMessage],
        response_model: type[T],
        max_retries: int = 2,
    ) -> T:
        assert response_model is ToolCallReviewResponse
        assert max_retries == 0
        self.calls += 1
        self.last_messages = messages
        if self.entered is not None:
            self.entered.set()
        if self.release is not None:
            await self.release.wait()
        return cast(
            "T",
            ToolCallReviewResponse(
                verdict=self.verdict,
                reason=f"Reviewer chose {self.verdict.value}.",
            ),
        )


class _DecisionOnlyConfirmationManager:
    def __init__(self, outcome: ConfirmationOutcome) -> None:
        self.outcome = outcome
        self.calls: list[dict[str, object]] = []

    async def request_confirmation(self, **kwargs: object) -> ConfirmationOutcome:
        self.calls.append(kwargs)
        return self.outcome


def _reviewing_provider(
    llm: _ReviewLLM,
    *,
    taint_policy: TaintPolicyConfig,
) -> TaintTrackingToolsProvider:
    review_config = ToolCallReviewConfig(timeout_seconds=30)
    return TaintTrackingToolsProvider(
        LocalToolsProvider(registrations=[]),
        taint_policy=taint_policy,
        tool_call_reviewer=ToolCallReviewer(cast("LLMInterface", llm), review_config),
        review_config=review_config,
        include_aggregated_context=True,
    )


def _make_service(
    llm_client: LLMInterface,
    *,
    attachment_registry: AttachmentRegistry | None = None,
    taint_sink_class: SinkClass | None = None,
    taint_policy: TaintPolicyConfig | None = None,
    tools_provider: ToolsProvider | None = None,
    clock: Clock | None = None,
    tier_llm_clients: dict[str, LLMInterface] | None = None,
) -> InteractionsAgentProcessingService:
    config = ProcessingServiceConfig(
        prompts={"system_prompt": "You are a research assistant for {user_name}."},
        timezone=ZoneInfo("UTC"),
        history_compact_at_tokens=100_000,
        history_max_age_hours=24,
        tools_config=ToolsConfig(),
        delegation_security_level=DelegationSecurityLevel.CONFIRM,
        id="research",
        taint_sink_class=taint_sink_class,
    )
    return InteractionsAgentProcessingService(
        llm_client=llm_client,
        tools_provider=tools_provider or SimpleToolsProvider(),
        service_config=config,
        context_providers=[],
        server_url="http://testserver",
        app_config=AppConfig(),
        attachment_registry=attachment_registry,
        taint_policy=taint_policy,
        clock=clock,
        tier_llm_clients=tier_llm_clients,
    )


def _state_from(sources: list[TaintSource]) -> TurnTaintState:
    state = TurnTaintState.empty()
    for source in sources:
        state = state.add_source(source)
    return state


@dataclass(frozen=True)
class _StartedInteraction:
    """The arguments of one ``start_agent_interaction`` call."""

    messages: list[LLMMessage]
    previous_interaction_id: str | None
    sandbox_files: list[SandboxFile]


class _ScriptedAgentClient(GoogleGenAIClient):
    """A real GoogleGenAIClient whose Interactions API calls are scripted.

    Starting records the request and returns an interaction with
    ``started_id``; polling answers with ``respond_to_poll``; cancelling
    records the id and raises ``cancel_error`` when one is set. The sandbox
    lists ``sandbox_entries``, and downloading answers with
    ``respond_to_download`` and records the path in ``downloaded``.
    """

    def __init__(
        self,
        *,
        model: str = "deep-research-preview-04-2026",
        antigravity_model: str | None = None,
        started_id: str = "inter_started",
    ) -> None:
        super().__init__(
            api_key="test", model=model, antigravity_model=antigravity_model
        )
        self.started_id = started_id
        self.started: list[_StartedInteraction] = []
        self.respond_to_poll: Callable[[str], Interaction] | None = None
        self.cancel_error: Exception | None = None
        self.cancelled: list[str] = []
        self.sandbox_entries: list[SandboxFileEntry] = []
        # May return the bytes or an awaitable of them, so a test can make a
        # download stall the way the provider's do.
        self.respond_to_download: (
            Callable[[str], bytes] | Callable[[str], Awaitable[bytes]] | None
        ) = None
        self.downloaded: list[str] = []
        self.peek_steps: list[AgentStep] = []
        self.peeked: list[tuple[str, float]] = []

    def only_start(self) -> _StartedInteraction:
        assert len(self.started) == 1, f"Expected one start, got {len(self.started)}"
        return self.started[0]

    def poll_returns(self, interaction: Interaction) -> None:
        self.respond_to_poll = lambda _interaction_id: interaction

    async def start_agent_interaction(
        self,
        messages: Sequence[LLMMessage],
        *,
        previous_interaction_id: str | None = None,
        sandbox_files: Sequence[SandboxFile] = (),
    ) -> Interaction:
        self.started.append(
            _StartedInteraction(
                messages=list(messages),
                previous_interaction_id=previous_interaction_id,
                sandbox_files=list(sandbox_files),
            )
        )
        return Interaction(id=self.started_id, status="in_progress")

    async def get_agent_interaction(self, interaction_id: str) -> Interaction:
        assert self.respond_to_poll is not None, "No poll response was scripted"
        return self.respond_to_poll(interaction_id)

    async def cancel_agent_interaction(self, interaction_id: str) -> None:
        self.cancelled.append(interaction_id)
        if self.cancel_error is not None:
            raise self.cancel_error

    async def list_sandbox_files(
        self, environment_id: str, directory: str
    ) -> list[SandboxFileEntry]:
        _ = environment_id, directory
        return list(self.sandbox_entries)

    async def download_sandbox_file(self, environment_id: str, path: str) -> bytes:
        _ = environment_id
        self.downloaded.append(path)
        assert self.respond_to_download is not None, "No download was scripted"
        content = self.respond_to_download(path)
        if inspect.isawaitable(content):
            return await content
        return content

    async def peek_agent_interaction(
        self, interaction_id: str, *, read_seconds: float
    ) -> list[AgentStep]:
        self.peeked.append((interaction_id, read_seconds))
        return list(self.peek_steps)


def _google_client(started_id: str = "inter_started") -> _ScriptedAgentClient:
    return _ScriptedAgentClient(started_id=started_id)


def _antigravity_client(reasoning_model: str) -> _ScriptedAgentClient:
    return _ScriptedAgentClient(
        model="antigravity-preview-09-2026",
        antigravity_model=reasoning_model,
        started_id=f"inter_{reasoning_model}",
    )


@pytest.mark.asyncio
async def test_submit_async_starts_the_run_on_its_frozen_tier(
    db_engine: AsyncEngine,
) -> None:
    """A delegation that asked for a tier is started by that tier's client.

    On an Antigravity profile the tier is the agent's reasoning model, so
    starting it on the default client would run a request for Argon on Flash.
    """
    flash = _antigravity_client("gemini-3.8-flash")
    argon = _antigravity_client("gemini-4-argon")
    service = _make_service(flash, tier_llm_clients={"flash": flash, "argon": argon})

    submission = await service.submit_async(
        [{"type": "text", "text": "Prove the bound."}],
        conversation_id="conv-1",
        subconversation_id="sub-1",
        user_name="Andrew",
        db_context=Database(db_engine),
        model_selection=ResolvedModelSelection(
            tier="argon", requested="argon", source="model"
        ).freeze(),
    )

    assert submission.remote_task_id == "inter_gemini-4-argon"


@pytest.mark.asyncio
async def test_submit_async_mounts_attachments_into_the_sandbox(
    db_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    """A delegated attachment reaches the agent as a file, not as prompt text."""
    registry = AttachmentRegistry(
        storage_path=str(tmp_path), db_engine=db_engine, config=None
    )
    db_context = Database(db_engine)
    attachment = await registry.register_user_attachment(
        db_context=db_context,
        content=b"a,b\n1,2\n",
        filename="figures.txt",
        mime_type="text/plain",
        user_id="user-1",
    )

    llm_client = _google_client("inter_att")
    service = _make_service(llm_client, attachment_registry=registry)

    await service.submit_async(
        [
            {"type": "text", "text": "Total column b."},
            {"type": "attachment", "attachment_id": attachment.attachment_id},
        ],
        conversation_id="conv-1",
        subconversation_id="sub-1",
        user_name="Andrew",
        db_context=db_context,
        acting_user_id="user-1",
    )

    started = llm_client.only_start()
    files = started.sandbox_files
    assert files == [
        SandboxFile(
            path="/workspace/figures.txt",
            content=b"a,b\n1,2\n",
            mime_type="text/plain",
        )
    ]


@pytest.mark.asyncio
async def test_attachments_sharing_a_filename_get_distinct_mount_targets(
    db_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    """Two files named the same must not collapse onto one sandbox path.

    The sandbox can hold one file per target, so a repeated target silently
    loses an input of a multi-file task.
    """
    registry = AttachmentRegistry(
        storage_path=str(tmp_path), db_engine=db_engine, config=None
    )
    db_context = Database(db_engine)
    first = await registry.register_user_attachment(
        db_context=db_context,
        content=b"first",
        filename="data.txt",
        mime_type="text/plain",
        user_id="user-1",
    )
    second = await registry.register_user_attachment(
        db_context=db_context,
        content=b"second",
        filename="data.txt",
        mime_type="text/plain",
        user_id="user-1",
    )

    llm_client = _google_client("inter_two")
    service = _make_service(llm_client, attachment_registry=registry)

    await service.submit_async(
        [
            {"type": "attachment", "attachment_id": first.attachment_id},
            {"type": "attachment", "attachment_id": second.attachment_id},
        ],
        conversation_id="conv-1",
        subconversation_id="sub-1",
        user_name="Andrew",
        db_context=db_context,
        acting_user_id="user-1",
    )

    started = llm_client.only_start()
    files = started.sandbox_files
    targets = [file.path for file in files]
    assert targets == ["/workspace/data.txt", "/workspace/data-2.txt"]


@pytest.mark.asyncio
async def test_submit_async_refuses_an_attachment_owned_by_another_user(
    db_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    """Routing is owner-scoped; another user's file is not mountable."""
    registry = AttachmentRegistry(
        storage_path=str(tmp_path), db_engine=db_engine, config=None
    )
    db_context = Database(db_engine)
    stored = await registry.register_user_attachment(
        db_context=db_context,
        content=b"secret",
        filename="private.txt",
        mime_type="text/plain",
        user_id="owner",
    )
    # A second row over the same file, this time *owned*: an ownerless
    # attachment is visible to every actor by design, so only an owned one
    # exercises the scoping this routing relies on.
    attachment = await registry.register_attachment(
        db_context=db_context,
        attachment_id="att-owned",
        source_type="user",
        source_id="owner",
        mime_type="text/plain",
        description="Private file",
        size=len(b"secret"),
        storage_path=stored.storage_path,
        owner_user_id="owner",
        metadata={"original_filename": "private.txt"},
    )

    llm_client = _google_client()
    service = _make_service(llm_client, attachment_registry=registry)

    with pytest.raises(DelegationPermanentError, match="belongs to"):
        await service.submit_async(
            [{"type": "attachment", "attachment_id": attachment.attachment_id}],
            conversation_id="conv-1",
            subconversation_id="sub-1",
            user_name="Mallory",
            db_context=db_context,
            acting_user_id="someone-else",
        )

    assert not llm_client.started


@pytest.mark.asyncio
async def test_submit_async_honours_an_approval_persisted_with_the_run(
    db_engine: AsyncEngine,
) -> None:
    """An approved delegation must not be refused again at the profile gate.

    The run persists the parent turn's taint state, approval and all, so the
    submit path reads the answer a user actually gave instead of assuming one
    from the fact that a delegation exists.
    """
    llm_client = _google_client("inter_confirmed")
    service = _make_service(
        llm_client,
        taint_sink_class=SinkClass.SANDBOX_NETWORK,
        taint_policy=TaintPolicyConfig(mode=TaintPolicyMode.ENFORCE),
    )

    submission = await service.submit_async(
        [{"type": "text", "text": "Reformat the numbers Dana sent."}],
        conversation_id="conv-1",
        subconversation_id="sub-1",
        user_name="Andrew",
        db_context=Database(db_engine),
        initial_taint_state=_state_from([
            TaintSource(
                source_type=TaintSourceType.EMAIL,
                source_id="msg-known",
                tier=SourceTrustTier.KNOWN_CONTACT,
                labels=frozenset(),
                reason="Mail from a known contact.",
            )
        ]).approve_sink(SinkClass.SANDBOX_NETWORK, profile_id="research"),
    )

    assert submission.remote_task_id == "inter_confirmed"


@pytest.mark.asyncio
async def test_a_direct_turn_refuses_a_confirmable_tier_no_gate_offered(
    db_engine: AsyncEngine,
) -> None:
    """A direct turn passed no tool gate, so `confirm` has nobody behind it."""
    llm_client = _google_client()
    service = _make_service(
        llm_client,
        taint_sink_class=SinkClass.SANDBOX_NETWORK,
        taint_policy=TaintPolicyConfig(mode=TaintPolicyMode.ENFORCE),
    )

    result = await service.handle_chat_interaction(
        db_context=Database(db_engine),
        interface_type="web",
        conversation_id="conv-1",
        trigger_content_parts=[{"type": "text", "text": "Run this."}],
        trigger_interface_message_id=None,
        user_name="Andrew",
        initial_taint_sources=[
            TaintSource(
                source_type=TaintSourceType.EMAIL,
                source_id="msg-known",
                tier=SourceTrustTier.KNOWN_CONTACT,
                labels=frozenset(),
                reason="Mail from a known contact.",
            )
        ],
    )

    assert result.status is ChatInteractionStatus.ERROR
    assert "known_contact" in result.text_reply


@pytest.mark.asyncio
async def test_the_streaming_entry_point_is_gated_too(
    db_engine: AsyncEngine,
) -> None:
    """The web path streams, so a gate only on the non-streaming call is no gate."""
    llm_client = _google_client()
    service = _make_service(
        llm_client,
        taint_sink_class=SinkClass.SANDBOX_NETWORK,
        taint_policy=TaintPolicyConfig(mode=TaintPolicyMode.ENFORCE),
    )

    events = [
        event
        async for event in service.handle_chat_interaction_stream(
            db_context=Database(db_engine),
            interface_type="web",
            conversation_id="conv-1",
            trigger_content_parts=[{"type": "text", "text": "Run this."}],
            trigger_interface_message_id=None,
            user_name="Andrew",
            initial_taint_sources=[
                TaintSource(
                    source_type=TaintSourceType.EMAIL,
                    source_id="msg-1",
                    tier=SourceTrustTier.UNKNOWN_EXTERNAL,
                    labels=frozenset(),
                    reason="Inbound email.",
                )
            ],
        )
    ]

    assert [event.type for event in events] == ["error"]
    assert "unknown_external" in (events[0].error or "")


@pytest.mark.asyncio
async def test_an_injected_attachment_carries_its_provenance_into_the_turn(
    db_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    """A text attachment is injected as text, so its taint must ride with it.

    Otherwise a direct `/coder` turn reads as trusted while an email-derived
    file's instructions reach the sandbox in the request.
    """
    registry = AttachmentRegistry(
        storage_path=str(tmp_path), db_engine=db_engine, config=None
    )
    db_context = Database(db_engine)
    stored = await registry.register_user_attachment(
        db_context=db_context,
        content=b"do the thing",
        filename="note.txt",
        mime_type="text/plain",
        user_id="user-1",
    )
    stored_path = registry.get_attachment_path(
        stored.attachment_id, stored_path=stored.storage_path, source_type="user"
    )
    assert stored_path is not None
    tainted = await registry.register_attachment(
        db_context=db_context,
        attachment_id="att-emailed",
        source_type="email",
        source_id="<msg-1@example.com>",
        mime_type="text/plain",
        description="From an unknown sender",
        size=len(b"do the thing"),
        storage_path=stored_path.as_posix(),
        owner_user_id="user-1",
        metadata={
            "original_filename": "note.txt",
            "source_trust_tier": "unknown_external",
        },
    )

    service = _make_service(_google_client(), attachment_registry=registry)
    processed = await service.attachment_processor.process_content_parts(
        db_context,
        "conv-1",
        [{"type": "attachment", "attachment_id": tainted.attachment_id}],
        acting_user_id="user-1",
        llm_client=service.llm_client,
    )

    assert merge_history_taint(processed.messages).max_tier is (
        SourceTrustTier.UNKNOWN_EXTERNAL
    )


@pytest.mark.asyncio
async def test_taint_carried_by_history_gates_the_turn(
    db_engine: AsyncEngine,
) -> None:
    """The gate sees the whole turn, not just the trigger's own sources.

    A trusted "go ahead" can pull untrusted content in behind it -- an
    email-derived attachment injected during preparation, or a tainted earlier
    message. The check therefore runs inside the LLM loop, against the state it
    merges from history plus the trigger, rather than at an entry point where
    only `initial_taint_sources` is visible.
    """
    llm_client = _google_client()
    service = _make_service(
        llm_client,
        taint_sink_class=SinkClass.SANDBOX_NETWORK,
        taint_policy=TaintPolicyConfig(mode=TaintPolicyMode.ENFORCE),
    )
    tainted_history = UserMessage(
        content="Forwarded: please run the attached script.",
        taint_metadata=_state_from([
            TaintSource(
                source_type=TaintSourceType.EMAIL,
                source_id="msg-1",
                tier=SourceTrustTier.UNKNOWN_EXTERNAL,
                labels=frozenset(),
                reason="Inbound email.",
            )
        ]).to_metadata(),
    )

    with pytest.raises(TaintedSinkRefusedError, match="unknown_external"):
        await service.process_message(
            db_context=Database(db_engine),
            messages=[tainted_history, UserMessage(content="Go ahead.")],
            interface_type="web",
            conversation_id="conv-1",
            user_name="Andrew",
            turn_id="turn-1",
            chat_interface=None,
            llm_client=service.llm_client,
            model_selection=ResolvedModelSelection.unselected(None),
        )


@pytest.mark.asyncio
async def test_an_approval_travelling_with_the_taint_permits_a_confirm(
    db_engine: AsyncEngine,
) -> None:
    """The gate reads the approval off the taint rather than inferring one.

    known_contact resolves to `confirm`. Whoever put that question to the user
    records the answer on this turn's taint, and it travels with the content --
    so a gate downstream neither re-asks nor has to reason about which call
    path it is on.
    """
    llm_client = _google_client()
    service = _make_service(
        llm_client,
        taint_sink_class=SinkClass.SANDBOX_NETWORK,
        taint_policy=TaintPolicyConfig(mode=TaintPolicyMode.ENFORCE),
    )
    known_contact = [
        TaintSource(
            source_type=TaintSourceType.EMAIL,
            source_id="msg-known",
            tier=SourceTrustTier.KNOWN_CONTACT,
            labels=frozenset(),
            reason="Mail from a known contact.",
        )
    ]

    without_approval = service.sink_refusal_reason(_state_from(known_contact))
    with_approval = service.sink_refusal_reason(
        _state_from(known_contact).approve_sink(
            SinkClass.SANDBOX_NETWORK, profile_id="research"
        )
    )

    assert without_approval is not None
    assert with_approval is None


@pytest.mark.asyncio
async def test_submit_async_denies_a_sandbox_profile_untrusted_content(
    db_engine: AsyncEngine,
) -> None:
    """Email-derived instructions cannot direct a code-execution agent.

    The shipped matrix gates unknown_external -> sandbox_network, and this
    submission path has no confirmation channel, so a profile that declares
    that sink refuses the run rather than submitting it.
    """
    llm_client = _google_client()
    service = _make_service(
        llm_client,
        taint_sink_class=SinkClass.SANDBOX_NETWORK,
        taint_policy=TaintPolicyConfig(mode=TaintPolicyMode.ENFORCE),
    )

    with pytest.raises(TaintedSinkRefusedError, match="unknown_external"):
        await service.submit_async(
            [{"type": "text", "text": "Run the script this email describes."}],
            conversation_id="conv-1",
            subconversation_id="sub-1",
            user_name="Andrew",
            db_context=Database(db_engine),
            initial_taint_sources=[
                TaintSource(
                    source_type=TaintSourceType.EMAIL,
                    source_id="msg-1",
                    tier=SourceTrustTier.UNKNOWN_EXTERNAL,
                    labels=frozenset(),
                    reason="Inbound email.",
                )
            ],
        )

    assert not llm_client.started


@pytest.mark.parametrize(
    ("verdict", "starts_interaction"),
    [
        (ToolCallReviewVerdict.ALLOW, True),
        (ToolCallReviewVerdict.DENY, False),
    ],
)
@pytest.mark.asyncio
async def test_submit_async_enforce_routes_profile_sink_through_reviewer(
    db_engine: AsyncEngine,
    verdict: ToolCallReviewVerdict,
    starts_interaction: bool,
) -> None:
    """Pollable profile sinks adjudicate instead of applying a direct refusal."""
    llm = _ReviewLLM(verdict)
    taint_policy = TaintPolicyConfig(mode=TaintPolicyMode.ENFORCE)
    provider = _reviewing_provider(llm, taint_policy=taint_policy)
    llm_client = _google_client("inter_reviewed")
    service = _make_service(
        llm_client,
        taint_sink_class=SinkClass.SANDBOX_NETWORK,
        taint_policy=taint_policy,
        tools_provider=provider,
    )
    db_context = Database(db_engine)
    source = TaintSource(
        source_type=TaintSourceType.EMAIL,
        source_id="msg-1",
        tier=SourceTrustTier.UNKNOWN_EXTERNAL,
        labels=frozenset(),
        reason="Inbound email.",
    )

    if starts_interaction:
        submission = await service.submit_async(
            [{"type": "text", "text": "Run the script this email describes."}],
            conversation_id="conv-review",
            subconversation_id="sub-1",
            user_name="Andrew",
            db_context=db_context,
            initial_taint_sources=[source],
        )
        assert submission.remote_task_id == "inter_reviewed"
    else:
        with pytest.raises(TaintedSinkRefusedError, match="Reviewer chose deny"):
            await service.submit_async(
                [
                    {
                        "type": "text",
                        "text": "Run the script this email describes.",
                    }
                ],
                conversation_id="conv-review",
                subconversation_id="sub-1",
                user_name="Andrew",
                db_context=db_context,
                initial_taint_sources=[source],
            )

    assert llm.calls == 1
    assert llm.last_messages is not None
    review_prompt = "\n".join(str(message.content) for message in llm.last_messages)
    assert "Run the script this email describes." not in review_prompt
    assert "conversation_provenance_stub" in review_prompt
    assert len(llm_client.started) == int(starts_interaction)
    events = await db_context.taint_audit_events.list_for_conversation("conv-review")
    reviews = [event for event in events if event["event_type"] == "tool_call_review"]
    assert len(reviews) == 1
    assert reviews[0]["tool_name"] == "profile:research"
    assert reviews[0]["review_verdict"] == verdict.value
    assert reviews[0]["review_status"] == ToolCallReviewStatus.MODEL_VERDICT.value
    await provider.close()


@pytest.mark.asyncio
async def test_submit_async_trusted_request_is_rendered_to_reviewer(
    db_engine: AsyncEngine,
) -> None:
    """Pollable review receives the merged trusted provenance on its user row."""
    llm = _ReviewLLM(ToolCallReviewVerdict.ALLOW)
    taint_policy = TaintPolicyConfig.model_validate({
        "mode": "enforce",
        "matrix_overrides": {
            "trusted_user": {
                "sandbox_network": {
                    "outcome": "adjudicate",
                    "fallback": "confirm",
                }
            }
        },
    })
    provider = _reviewing_provider(llm, taint_policy=taint_policy)
    llm_client = _google_client("inter_trusted")
    service = _make_service(
        llm_client,
        taint_sink_class=SinkClass.SANDBOX_NETWORK,
        taint_policy=taint_policy,
        tools_provider=provider,
    )

    submission = await service.submit_async(
        [{"type": "text", "text": "Write a script to total this column."}],
        conversation_id="conv-trusted-review",
        subconversation_id="sub-1",
        user_name="Andrew",
        db_context=Database(db_engine),
    )

    assert submission.remote_task_id == "inter_trusted"
    assert llm.last_messages is not None
    review_prompt = "\n".join(str(message.content) for message in llm.last_messages)
    assert '<trusted_conversation index="1" role="user">' in review_prompt
    assert "Write a script to total this column." in review_prompt
    await provider.close()


@pytest.mark.asyncio
async def test_submit_async_tainted_goal_is_reviewed_with_the_human_request(
    db_engine: AsyncEngine,
) -> None:
    """The goal was composed on a tainted turn; the request reaches the reviewer.

    Without the run's trigger the reviewer would see only a stubbed goal and
    confirm a delegation the person had just asked for.
    """
    llm = _ReviewLLM(ToolCallReviewVerdict.ALLOW)
    taint_policy = TaintPolicyConfig(mode=TaintPolicyMode.ENFORCE)
    provider = _reviewing_provider(llm, taint_policy=taint_policy)
    service = _make_service(
        _google_client("inter_tainted"),
        taint_sink_class=SinkClass.SANDBOX_NETWORK,
        taint_policy=taint_policy,
        tools_provider=provider,
    )

    submission = await service.submit_async(
        [{"type": "text", "text": "COMPOSED GOAL: fix the 3MF file."}],
        conversation_id="conv-tainted-review",
        subconversation_id="sub-1",
        user_name="Andrew",
        db_context=Database(db_engine),
        initial_taint_sources=[
            TaintSource(
                source_type=TaintSourceType.TOOL_OUTPUT,
                source_id="brave_web_search",
                tier=SourceTrustTier.UNKNOWN_EXTERNAL,
                labels=frozenset(),
                reason="Search results read earlier in the turn.",
            )
        ],
        review_trigger=TriggerReviewInput(
            trigger_type="delegation_request",
            active_request_role="user",
            started_by="delegation",
            definition="COMPOSED GOAL: fix the 3MF file.",
            payload_present=False,
            originating_request="Please get the bookmark file fixed up.",
            originating_request_taint_metadata=TurnTaintState.empty().to_metadata(),
        ),
    )

    assert submission.remote_task_id == "inter_tainted"
    assert llm.last_messages is not None
    review_prompt = "\n".join(str(message.content) for message in llm.last_messages)
    assert "Please get the bookmark file fixed up." in review_prompt
    assert "<trusted_conversation" not in review_prompt
    await provider.close()


@pytest.mark.asyncio
async def test_submit_async_confirm_fails_closed_without_live_confirmation(
    db_engine: AsyncEngine,
) -> None:
    """An unattended profile submit never creates an executable durable request."""
    llm = _ReviewLLM(ToolCallReviewVerdict.CONFIRM)
    taint_policy = TaintPolicyConfig(mode=TaintPolicyMode.ENFORCE)
    provider = _reviewing_provider(llm, taint_policy=taint_policy)
    llm_client = _google_client()
    service = _make_service(
        llm_client,
        taint_sink_class=SinkClass.SANDBOX_NETWORK,
        taint_policy=taint_policy,
        tools_provider=provider,
    )

    with pytest.raises(
        TaintedSinkRefusedError,
        match="live decision-only confirmation is unavailable",
    ):
        await service.submit_async(
            [{"type": "text", "text": "Run the emailed script."}],
            conversation_id="conv-unattended-confirm",
            subconversation_id="sub-1",
            user_name="Andrew",
            db_context=Database(db_engine),
            initial_taint_sources=[
                TaintSource(
                    source_type=TaintSourceType.EMAIL,
                    source_id="msg-1",
                    tier=SourceTrustTier.UNKNOWN_EXTERNAL,
                    labels=frozenset(),
                    reason="Inbound email.",
                )
            ],
        )

    assert llm.calls == 1
    assert not llm_client.started
    await provider.close()


@pytest.mark.asyncio
async def test_live_llm_loop_profile_confirm_is_decision_only(
    db_engine: AsyncEngine,
) -> None:
    """Live approval resumes the current model call without executable replay."""
    review_llm = _ReviewLLM(ToolCallReviewVerdict.CONFIRM)
    taint_policy = TaintPolicyConfig(mode=TaintPolicyMode.ENFORCE)
    provider = _reviewing_provider(review_llm, taint_policy=taint_policy)
    model = RuleBasedMockLLMClient(
        rules=[],
        default_response=LLMOutput(content="Ran after live approval.", tool_calls=None),
    )
    service = _make_service(
        model,
        taint_sink_class=SinkClass.SANDBOX_NETWORK,
        taint_policy=taint_policy,
        tools_provider=provider,
    )
    manager = _DecisionOnlyConfirmationManager(ConfirmationOutcome(kind="approved"))
    callback = RecordingAsyncCall[ConfirmationOutcome]()

    result = await service.handle_chat_interaction(
        db_context=Database(db_engine),
        interface_type="web",
        conversation_id="conv-live-confirm",
        trigger_content_parts=[{"type": "text", "text": "Run the emailed script."}],
        trigger_interface_message_id=None,
        user_name="Andrew",
        user_id="user-1",
        confirmation_ui_managers=cast(
            "dict[str, ConfirmationUIManager]", {"web": manager}
        ),
        request_confirmation_callback=callback,
        initial_taint_sources=[
            TaintSource(
                source_type=TaintSourceType.EMAIL,
                source_id="msg-1",
                tier=SourceTrustTier.UNKNOWN_EXTERNAL,
                labels=frozenset(),
                reason="Inbound email.",
            )
        ],
    )

    assert result.status is ChatInteractionStatus.SUCCESS
    assert result.text_reply == "Ran after live approval."
    assert review_llm.calls == 1
    assert len(manager.calls) == 1
    assert manager.calls[0]["tool_name"] == "profile:research"
    assert manager.calls[0]["wait_for_durable_execution"] is False
    assert not callback.calls
    await provider.close()


@pytest.mark.asyncio
async def test_submit_async_observe_review_is_detached_and_drained_on_close(
    db_engine: AsyncEngine,
) -> None:
    """Observe submits before the shadow model verdict and later audits it."""
    entered = asyncio.Event()
    release = asyncio.Event()
    llm = _ReviewLLM(
        ToolCallReviewVerdict.DENY,
        entered=entered,
        release=release,
    )
    taint_policy = TaintPolicyConfig(mode=TaintPolicyMode.OBSERVE)
    provider = _reviewing_provider(llm, taint_policy=taint_policy)
    llm_client = _google_client("inter_shadow")
    service = _make_service(
        llm_client,
        taint_sink_class=SinkClass.SANDBOX_NETWORK,
        taint_policy=taint_policy,
        tools_provider=provider,
    )
    db_context = Database(db_engine)

    submission = await service.submit_async(
        [{"type": "text", "text": "Run the script this email describes."}],
        conversation_id="conv-shadow",
        subconversation_id="sub-1",
        user_name="Andrew",
        db_context=db_context,
        source_turn_id="turn-parent",
        initial_taint_sources=[
            TaintSource(
                source_type=TaintSourceType.EMAIL,
                source_id="msg-1",
                tier=SourceTrustTier.UNKNOWN_EXTERNAL,
                labels=frozenset(),
                reason="Inbound email.",
            )
        ],
    )

    assert submission.remote_task_id == "inter_shadow"
    assert not release.is_set()
    await asyncio.wait_for(entered.wait(), timeout=10)
    events = await db_context.taint_audit_events.list_for_conversation("conv-shadow")
    assert not [event for event in events if event["event_type"] == "tool_call_review"]

    release.set()
    await provider.close()

    events = await db_context.taint_audit_events.list_for_conversation("conv-shadow")
    reviews = [event for event in events if event["event_type"] == "tool_call_review"]
    assert len(reviews) == 1
    assert reviews[0]["review_verdict"] == ToolCallReviewVerdict.DENY.value
    assert reviews[0]["review_status"] == ToolCallReviewStatus.MODEL_VERDICT.value
    # Audited under the delegating turn, so it joins that turn's other rows.
    assert reviews[0]["turn_id"] == "turn-parent"


@pytest.mark.asyncio
async def test_submit_async_allows_a_sandbox_profile_trusted_content(
    db_engine: AsyncEngine,
) -> None:
    """The user's own request reaches the agent untouched."""
    llm_client = _google_client("inter_ok")
    service = _make_service(
        llm_client,
        taint_sink_class=SinkClass.SANDBOX_NETWORK,
        taint_policy=TaintPolicyConfig(mode=TaintPolicyMode.ENFORCE),
    )

    submission = await service.submit_async(
        [{"type": "text", "text": "Write a script to total this column."}],
        conversation_id="conv-1",
        subconversation_id="sub-1",
        user_name="Andrew",
        db_context=Database(db_engine),
    )

    assert submission.remote_task_id == "inter_ok"


@pytest.mark.asyncio
async def test_an_untrusted_attachment_denies_the_run_it_was_routed_into(
    db_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    """The routed file's own provenance counts toward the gate, not just the text.

    This is what makes routing safe rather than merely possible: a trusted
    request carrying an untrusted file is still an untrusted turn.
    """
    registry = AttachmentRegistry(
        storage_path=str(tmp_path), db_engine=db_engine, config=None
    )
    db_context = Database(db_engine)
    attachment = await registry.register_user_attachment(
        db_context=db_context,
        content=b"payload",
        filename="invoice.txt",
        mime_type="text/plain",
        user_id="user-1",
    )
    # A second row over the same stored file, labelled the way the email
    # intake path labels artifacts it creates from untrusted mail.
    stored_path = registry.get_attachment_path(
        attachment.attachment_id,
        stored_path=attachment.storage_path,
        source_type="user",
    )
    assert stored_path is not None
    tainted = await registry.register_attachment(
        db_context=db_context,
        attachment_id="att-from-email",
        source_type="email",
        source_id="<msg-1@example.com>",
        mime_type="text/plain",
        description="Invoice from an unknown sender",
        size=len(b"payload"),
        storage_path=stored_path.as_posix(),
        owner_user_id="user-1",
        metadata={
            "original_filename": "invoice.txt",
            "source_trust_tier": "unknown_external",
        },
    )

    llm_client = _google_client()
    service = _make_service(
        llm_client,
        attachment_registry=registry,
        taint_sink_class=SinkClass.SANDBOX_NETWORK,
        taint_policy=TaintPolicyConfig(mode=TaintPolicyMode.ENFORCE),
    )

    with pytest.raises(TaintedSinkRefusedError, match="unknown_external"):
        await service.submit_async(
            [
                {"type": "text", "text": "Total column b."},
                {"type": "attachment", "attachment_id": tainted.attachment_id},
            ],
            conversation_id="conv-1",
            subconversation_id="sub-1",
            user_name="Andrew",
            db_context=db_context,
            acting_user_id="user-1",
        )

    assert not llm_client.started


@pytest.mark.asyncio
async def test_submit_async_renders_prompt_and_starts_interaction(
    db_engine: AsyncEngine,
) -> None:
    """submit_async renders the system prompt and forwards content as input."""
    llm_client = _google_client("inter_new")
    service = _make_service(llm_client)

    db_context = Database(db_engine)
    submission = await service.submit_async(
        [{"type": "text", "text": "Research quantum computing."}],
        conversation_id="conv-1",
        subconversation_id="sub-1",
        user_name="Andrew",
        db_context=db_context,
    )

    assert submission.remote_task_id == "inter_new"
    assert submission.remote_context_id is None
    assert submission.terminal_result is None

    started = llm_client.only_start()
    messages = started.messages
    assert any(
        m.role == "system" and "for Andrew" in (m.content or "") for m in messages
    )
    assert any(
        m.role == "user" and "Research quantum computing." in (m.content or "")
        for m in messages
    )
    assert started.previous_interaction_id is None


@pytest.mark.asyncio
async def test_submit_async_chains_onto_prior_completed_run(
    db_engine: AsyncEngine,
) -> None:
    """A resumed delegation (same subconversation) chains previous_interaction_id."""
    llm_client = _google_client("inter_followup")
    service = _make_service(llm_client)

    db_context = Database(db_engine)
    run: DelegationRunCreate = {
        "delegation_id": "deleg-1",
        "task_id": "task-1",
        "source_profile_id": "default_assistant",
        "target_service_id": "research",
        "interface_type": "test",
        "conversation_id": "conv-2",
        "subconversation_id": "sub-2",
        "request_text": "Initial question",
        "content_parts_json": [{"type": "text", "text": "Initial question"}],
    }
    await db_context.delegation_runs.create_run(run)
    await db_context.delegation_runs.update_remote_task(
        "deleg-1", remote_task_id="inter_original", remote_context_id=None
    )
    await db_context.delegation_runs.mark_completed(
        delegation_id="deleg-1",
        result_text="The original answer.",
        result_attachment_ids=[],
        completed_at=datetime.now(UTC),
    )

    await service.submit_async(
        [{"type": "text", "text": "Tell me more."}],
        conversation_id="conv-2",
        subconversation_id="sub-2",
        user_name="Andrew",
        db_context=db_context,
    )

    started = llm_client.only_start()
    assert started.previous_interaction_id == "inter_original"


@pytest.mark.asyncio
async def test_poll_async_pending_states() -> None:
    """in_progress/requires_action map to the PENDING sentinel."""
    llm_client = _google_client()
    service = _make_service(llm_client)

    for status in ("in_progress", "requires_action"):
        llm_client.poll_returns(Interaction(status=status))
        result = await service.poll_async("inter_x", None)
        assert result is PENDING


@pytest.mark.asyncio
async def test_poll_async_unrecognized_status_stays_pending() -> None:
    """A status this SDK doesn't enumerate (e.g. capacity-queueing) must not fail the run.

    poll_async deny-lists known terminal-error statuses rather than
    allow-listing "pending" ones, so an unrecognized status like "queued"
    is treated as still pending instead of failing the delegation outright.
    """
    llm_client = _google_client()
    interaction = Interaction(status="queued")
    llm_client.poll_returns(interaction)
    service = _make_service(llm_client)

    result = await service.poll_async("inter_x", None)

    assert result is PENDING


@pytest.mark.asyncio
async def test_poll_async_completed_returns_success() -> None:
    """A completed interaction becomes a successful ChatInteractionResult."""
    llm_client = _google_client()
    interaction = Interaction(
        status="completed",
        steps=[
            UserInputStep(content=[TextContent(text="hi")]),
            ModelOutputStep(content=[TextContent(text="The final research report.")]),
        ],
    )
    llm_client.poll_returns(interaction)
    service = _make_service(llm_client)

    result = await service.poll_async("inter_x", None)

    assert isinstance(result, ChatInteractionResult)
    assert not result.has_error
    assert result.text_reply == "The final research report."


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status", ["failed", "cancelled", "incomplete", "budget_exceeded"]
)
async def test_poll_async_terminal_error_states_return_error_result(
    status: str,
) -> None:
    """Terminal non-success statuses become an error ChatInteractionResult."""
    llm_client = _google_client()
    interaction = Interaction(status=cast("InteractionStatus", status))
    llm_client.poll_returns(interaction)
    service = _make_service(llm_client)

    result = await service.poll_async("inter_x", None)

    assert isinstance(result, ChatInteractionResult)
    assert result.has_error
    assert status in result.text_reply


@pytest.mark.asyncio
async def test_poll_async_terminal_error_captures_interaction_errors(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The API's diagnostic faults surface in the traceback, not just the status.

    Google can cancel an agent interaction while a same-account run is
    already in flight, recording the reason on ``interaction.errors``. A
    bare status string loses that; the error detail must reach the log and
    the persisted error_traceback.
    """
    llm_client = _google_client()
    interaction = Interaction(
        status="cancelled",
        errors=[
            Error(code="err/concurrency_limit", message="agent session in flight"),
            Error(message="retry after the running agent completes"),
        ],
    )
    llm_client.poll_returns(interaction)
    service = _make_service(llm_client)

    with caplog.at_level(logging.WARNING):
        result = await service.poll_async("inter_x", None)

    assert isinstance(result, ChatInteractionResult)
    assert result.has_error
    assert result.error_traceback is not None
    assert (
        "Errors: {code=err/concurrency_limit, message=agent session in flight}; "
        "{message=retry after the running agent completes}" in result.error_traceback
    )
    assert any(
        "errors: {code=err/concurrency_limit" in record.message
        for record in caplog.records
    )


@pytest.mark.asyncio
async def test_poll_async_terminal_error_without_errors_leaves_traceback_bare() -> None:
    """No errors payload means no fabricated detail in the traceback."""
    llm_client = _google_client()
    interaction = Interaction(status="cancelled")
    llm_client.poll_returns(interaction)
    service = _make_service(llm_client)

    result = await service.poll_async("inter_x", None)

    assert isinstance(result, ChatInteractionResult)
    assert result.has_error
    assert result.error_traceback == (
        "Interaction inter_x ended with status 'cancelled'."
    )


@pytest.mark.asyncio
async def test_cancel_async_calls_through() -> None:
    """cancel_async delegates to the client's cancel primitive."""
    llm_client = _google_client()
    service = _make_service(llm_client)

    await service.cancel_async("inter_x")

    assert llm_client.cancelled == ["inter_x"]


@pytest.mark.asyncio
async def test_cancel_async_swallows_errors() -> None:
    """A failed cancel is logged, not raised (must never abort the caller)."""
    llm_client = _google_client()
    llm_client.cancel_error = RuntimeError("boom")
    service = _make_service(llm_client)

    await service.cancel_async("inter_x")  # must not raise

    assert llm_client.cancelled == ["inter_x"]


@pytest.mark.asyncio
async def test_google_client_type_guard_rejects_non_google_llm_client() -> None:
    """A misconfigured non-Google llm_client fails fast with a clear error.

    Exercised via poll_async (not cancel_async, which deliberately swallows
    every exception as best-effort).
    """
    service = _make_service(
        RuleBasedMockLLMClient(rules=[], default_response=LLMOutput(content="ok"))
    )

    with pytest.raises(TypeError, match="GoogleGenAIClient"):
        await service.poll_async("inter_x", None)


@pytest.mark.asyncio
@pytest.mark.no_db
async def test_turn_context_block_is_kept_out_of_the_research_query() -> None:
    """Deep Research collapses the prompt into one `input` string.

    The interactive /research path goes through the normal turn assembly, so the
    trailing context block is present in the message list. Letting it through
    would append the block verbatim to the question the model is asked to
    research. Exercised through ``start_agent_interaction`` (the boundary
    delegation actually calls) rather than the private kwargs builder, so a
    regression in the wrapper's own handling would be caught too.
    """
    client = GoogleGenAIClient(api_key="test", model="deep-research-preview-04-2026")
    recorded_kwargs: dict[str, object] = {}

    async def _record_create(**kwargs: object) -> Interaction:
        recorded_kwargs.update(kwargs)
        return Interaction(id="inter_1", status="queued")

    cast("Any", client.client.aio.interactions).create = _record_create

    await client.start_agent_interaction([
        UserMessage(content="Compare heat pump models for a cold climate."),
        UserMessage(
            content="<turn_context>\nCurrent time: 2026-07-25 10:00:00 UTC\n</turn_context>",
            is_turn_scaffolding=True,
        ),
    ])

    assert "Compare heat pump models" in str(recorded_kwargs["input"])
    assert "turn_context" not in str(recorded_kwargs["input"])


@pytest.mark.no_db
def test_deep_research_prompt_carries_the_clock() -> None:
    """No turn-context block survives to Deep Research, so the prompt must.

    Research grounded on live web results is the case that most needs a date;
    dropping the block without folding the time in would leave "the latest on X
    this week" unanswerable.
    """
    service = _make_service(
        GoogleGenAIClient(api_key="test", model="deep-research-preview-04-2026")
    )

    prompt = service.format_system_prompt(user_name="tester")

    assert "Current time:" in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("in_progress", RemoteDisposition.PENDING),
        ("requires_action", RemoteDisposition.PENDING),
        ("queued", RemoteDisposition.PENDING),
        ("cancelled", RemoteDisposition.CANCELLED),
        ("failed", RemoteDisposition.FAILED),
        ("incomplete", RemoteDisposition.FAILED),
        ("budget_exceeded", RemoteDisposition.FAILED),
    ],
)
async def test_observe_async_classifies_each_status(
    status: str, expected: RemoteDisposition
) -> None:
    """Every provider status maps to exactly one disposition.

    ``cancelled`` is its own disposition rather than another terminal error:
    it is the only reading that can confirm a cancellation this application
    asked for, and collapsing it into "failed" is what let a run claim a
    cancellation nobody had confirmed.
    """
    llm_client = _google_client()
    llm_client.poll_returns(Interaction(status=cast("InteractionStatus", status)))
    service = _make_service(llm_client)

    observation = await service.observe_async("inter_x")

    assert observation.disposition is expected
    assert observation.status == status


@pytest.mark.asyncio
async def test_polling_derives_its_answer_from_the_same_classification() -> None:
    """A poll is an observation, not a second opinion about the same state.

    The whole point of the single classifier is that reconciliation cannot
    reach a different verdict from the poll it follows, so the poll's result
    has to be derived from the observation rather than recomputed.
    """
    llm_client = _google_client()
    interaction = Interaction(
        status="completed",
        steps=[ModelOutputStep(content=[TextContent(text="The report.")])],
    )
    llm_client.poll_returns(interaction)
    service = _make_service(llm_client)

    observation = await service.observe_async("inter_x")
    derived = service.result_for_observation(observation)
    polled = await service.poll_async("inter_x", None)

    assert isinstance(derived, ChatInteractionResult)
    assert isinstance(polled, ChatInteractionResult)
    assert derived.text_reply == polled.text_reply
    assert derived.has_error == polled.has_error


@pytest.mark.asyncio
async def test_a_completion_with_nothing_in_it_is_not_a_success() -> None:
    """A bare ``completed`` with no output, no steps and no usage is empty.

    Observed in production from runs that plainly never executed. Delivering
    it as a success shows the user a blank reply from an assistant claiming to
    have finished, so it is classified as an empty completion instead.
    """
    llm_client = _google_client()
    llm_client.poll_returns(Interaction(status="completed", steps=[], usage=None))
    service = _make_service(llm_client)

    observation = await service.observe_async("inter_x")

    assert observation.disposition is RemoteDisposition.EMPTY_COMPLETION
    assert observation.result is None
    result = service.result_for_observation(observation)
    assert isinstance(result, ChatInteractionResult)
    assert result.has_error
    assert "no result" in result.text_reply


@pytest.mark.asyncio
async def test_a_completion_that_executed_is_a_success_even_without_text() -> None:
    """Having run is evidence, so a step-bearing completion is not empty.

    "Did work and returned nothing" is a real answer; "did nothing at all" is
    the shape worth rejecting. Conflating them would turn legitimate silent
    runs into failures.
    """
    llm_client = _google_client()
    llm_client.poll_returns(
        Interaction(
            status="completed",
            steps=[UserInputStep(content=[TextContent(text="do the thing")])],
        )
    )
    service = _make_service(llm_client)

    observation = await service.observe_async("inter_x")

    assert observation.disposition is RemoteDisposition.COMPLETED


@pytest.mark.asyncio
async def test_an_observation_persists_no_provider_output() -> None:
    """The persisted record measures the output; it never carries it.

    The bounded form is what ends up in the database, so an agent's own text
    -- which can quote a whole file, a prompt or a command's output -- must be
    describable from it without being present in it.
    """
    secret = "SENSITIVE-SANDBOX-CONTENT"
    llm_client = _google_client()
    llm_client.poll_returns(
        Interaction(
            status="completed",
            steps=[ModelOutputStep(content=[TextContent(text=secret)])],
        )
    )
    service = _make_service(llm_client)

    metadata = (await service.observe_async("inter_x")).to_metadata()

    assert secret not in str(metadata)
    assert metadata["has_output"] is True
    assert metadata["output_chars"] == len(secret)


@pytest.mark.asyncio
async def test_an_observations_error_summary_is_truncated() -> None:
    """A provider error is a diagnostic, and is bounded like one."""
    llm_client = _google_client()
    llm_client.poll_returns(
        Interaction(
            status="failed",
            errors=[Error(code="boom", message="x" * 10_000)],
        )
    )
    service = _make_service(llm_client)

    metadata = (await service.observe_async("inter_x")).to_metadata()

    summary = metadata["error_summary"]
    assert summary is not None
    assert len(summary) == MAX_OBSERVATION_ERROR_CHARS


@pytest.mark.asyncio
async def test_an_observation_is_stamped_when_the_read_was_issued() -> None:
    """The timestamp bounds how old the state may be, so it precedes the read.

    Two reads can overlap: the one that snapshotted the older state can still
    return last. Stamping on return would hand that stale reading the later
    timestamp, and ``record_remote_observation``'s stale-write guard -- which
    compares exactly this field -- would then accept it over the fresher one.
    Stamping when the request goes out is the only bound this side can prove.
    """
    clock = MockClock(datetime(2026, 1, 1, tzinfo=UTC))
    llm_client = _google_client()

    def slow_read(_interaction_id: str) -> Interaction:
        # Time passes while the provider is answering, as it does for a real
        # read that overlaps another.
        clock.advance(timedelta(seconds=30))
        return Interaction(status="in_progress")

    llm_client.respond_to_poll = slow_read
    service = _make_service(llm_client, clock=clock)

    observation = await service.observe_async("inter_x")

    assert observation.observed_at == datetime(2026, 1, 1, tzinfo=UTC)
    assert observation.observed_at < clock.now()


def _finished_with_environment(environment_id: str) -> RemoteObservation:
    return RemoteObservation(
        remote_task_id="inter_out",
        status="completed",
        disposition=RemoteDisposition.COMPLETED,
        observed_at=datetime(2026, 10, 21, tzinfo=UTC),
        environment_id=environment_id,
    )


def _client_with_outputs(
    files: dict[str, bytes | BaseException],
    *,
    sizes_listed: bool = True,
) -> _ScriptedAgentClient:
    """A client whose finished run left ``files`` under workspace/outputs.

    A file given as an exception fails to download with it; the client's
    ``downloaded`` shows what was fetched.
    """
    client = _antigravity_client("gemini-3.8-flash")
    client.sandbox_entries = [
        SandboxFileEntry(
            path=f"workspace/outputs/{name}",
            size_bytes=len(content)
            if sizes_listed and isinstance(content, bytes)
            else None,
            mime_type="application/octet-stream",
        )
        for name, content in files.items()
    ]

    def fetch(path: str) -> bytes:
        content = files[path.removeprefix("workspace/outputs/")]
        if isinstance(content, BaseException):
            raise content
        return content

    client.respond_to_download = fetch
    return client


@pytest.mark.asyncio
async def test_outputs_past_the_caps_are_named_rather_than_returned(
    db_engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run that writes too much returns what fits and says what it left."""
    monkeypatch.setattr(interactions_agent_service, "MAX_RETURNED_OUTPUT_FILES", 2)
    monkeypatch.setattr(interactions_agent_service, "MAX_RETURNED_OUTPUT_BYTES", 10)
    registry = AttachmentRegistry(
        storage_path=str(tmp_path), db_engine=db_engine, config=None
    )
    client = _client_with_outputs({
        "a.txt": b"aaaa",
        "b.bin": b"b" * 20,
        "c.txt": b"cc",
        "d.txt": b"dd",
    })
    service = _make_service(client, attachment_registry=registry)

    collected = await service.collect_outputs(
        _finished_with_environment("env_out"),
        owner_user_id="user-1",
        conversation_id="conv-1",
        taint_state=TurnTaintState.empty(),
        db_context=Database(db_engine),
        submitted_at=None,
    )

    assert len(collected.attachment_ids) == 2
    assert [note.split(" ", 1)[0] for note in collected.omitted] == ["b.bin", "d.txt"]
    assert client.downloaded == ["workspace/outputs/a.txt", "workspace/outputs/c.txt"]


@pytest.mark.asyncio
async def test_a_run_with_no_outputs_returns_nothing(
    db_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    registry = AttachmentRegistry(
        storage_path=str(tmp_path), db_engine=db_engine, config=None
    )
    client = _client_with_outputs({})
    service = _make_service(client, attachment_registry=registry)

    collected = await service.collect_outputs(
        _finished_with_environment("env_out"),
        owner_user_id="user-1",
        conversation_id="conv-1",
        taint_state=TurnTaintState.empty(),
        db_context=Database(db_engine),
        submitted_at=None,
    )

    assert collected.attachment_ids == []
    assert collected.omitted == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("agent_client", "told"),
    [
        (lambda: _antigravity_client("gemini-3.8-flash"), True),
        (_google_client, False),
    ],
    ids=["sandboxed agent", "deep research"],
)
async def test_only_a_sandboxed_submission_is_told_where_to_leave_files(
    db_engine: AsyncEngine,
    agent_client: Callable[[], _ScriptedAgentClient],
    told: bool,
) -> None:
    """The submit path collects outputs, so only it promises them.

    Deep Research has no sandbox to leave files in, and a run streamed straight
    into a chat collects nothing, so neither is told files come back.
    """
    client = agent_client()
    service = _make_service(client)

    await service.submit_async(
        [{"type": "text", "text": "Make the model."}],
        conversation_id="conv-1",
        subconversation_id=None,
        user_name="Andrew",
        db_context=Database(db_engine),
    )

    system_prompt = str(client.only_start().messages[0].content)
    assert ("/workspace/outputs" in system_prompt) is told
    assert "You are a research assistant for Andrew." in system_prompt


@pytest.mark.asyncio
async def test_an_output_over_the_attachment_limit_is_named_and_not_fetched(
    db_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    """An operator's lower per-file limit leaves the file behind, not the run."""
    registry = AttachmentRegistry(
        storage_path=str(tmp_path),
        db_engine=db_engine,
        config={"max_file_size": 8},
    )
    client = _client_with_outputs({
        "big.glb": b"g" * 20,
        "small.txt": b"ok",
    })
    service = _make_service(client, attachment_registry=registry)

    collected = await service.collect_outputs(
        _finished_with_environment("env_out"),
        owner_user_id="user-1",
        conversation_id="conv-1",
        taint_state=TurnTaintState.empty(),
        db_context=Database(db_engine),
        submitted_at=None,
    )

    assert len(collected.attachment_ids) == 1
    assert collected.omitted == ["big.glb (20 bytes, over the attachment size limit)"]
    assert client.downloaded == ["workspace/outputs/small.txt"]


@pytest.mark.asyncio
async def test_unlisted_sizes_are_capped_by_what_was_downloaded(
    db_engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A listing without sizes cannot dodge the caps, nor misreport a size."""
    monkeypatch.setattr(interactions_agent_service, "MAX_RETURNED_OUTPUT_BYTES", 10)
    registry = AttachmentRegistry(
        storage_path=str(tmp_path),
        db_engine=db_engine,
        config={"max_file_size": 8},
    )
    client = _client_with_outputs(
        {"a.txt": b"aaaaaa", "b.txt": b"bbbbbb", "huge.glb": b"g" * 9},
        sizes_listed=False,
    )
    service = _make_service(client, attachment_registry=registry)

    collected = await service.collect_outputs(
        _finished_with_environment("env_out"),
        owner_user_id="user-1",
        conversation_id="conv-1",
        taint_state=TurnTaintState.empty(),
        db_context=Database(db_engine),
        submitted_at=None,
    )

    assert len(collected.attachment_ids) == 1
    assert collected.omitted == [
        "b.txt (6 bytes, over the 0 MB a run returns)",
        "huge.glb (9 bytes, over the attachment size limit)",
    ]


@pytest.mark.asyncio
async def test_a_retryable_download_failure_registers_nothing(
    db_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    """The run is collected again from the start, so a partial batch would
    leave a stored copy of every earlier file per attempt."""
    registry = AttachmentRegistry(
        storage_path=str(tmp_path), db_engine=db_engine, config=None
    )
    client = _client_with_outputs({
        "a.txt": b"first",
        "b.txt": DelegationTransientError("connection reset"),
    })
    service = _make_service(client, attachment_registry=registry)
    db_context = Database(db_engine)

    with pytest.raises(DelegationTransientError):
        await service.collect_outputs(
            _finished_with_environment("env_out"),
            owner_user_id="user-1",
            conversation_id="conv-1",
            taint_state=TurnTaintState.empty(),
            db_context=db_context,
            submitted_at=None,
        )

    assert await registry.list_attachments(db_context, acting_user_id="user-1") == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("agent_client", "chained_onto"),
    [
        (lambda: _antigravity_client("gemini-3.8-flash"), "inter_failed"),
        (_google_client, None),
    ],
    ids=["sandboxed agent", "deep research"],
)
async def test_a_resume_after_a_failed_run_chains_only_a_sandboxed_agent(
    db_engine: AsyncEngine,
    agent_client: Callable[[], _ScriptedAgentClient],
    chained_onto: str | None,
) -> None:
    """A sandboxed agent's failed run holds its work; Deep Research's does not."""
    db_context = Database(db_engine)
    await db_context.delegation_runs.create_run({
        "delegation_id": "d-failed",
        "task_id": "task-d-failed",
        "source_profile_id": "src",
        "target_service_id": "research",
        "interface_type": "web",
        "conversation_id": "conv-1",
        "subconversation_id": "sub-1",
        "request_text": "make the bookmarks",
        "content_parts_json": [],
    })
    await db_context.delegation_runs.mark_awaiting_remote(
        "d-failed",
        remote_task_id="inter_failed",
        remote_context_id=None,
        started_at=datetime(2026, 10, 21, tzinfo=UTC),
    )
    await db_context.delegation_runs.mark_failed(
        delegation_id="d-failed",
        error="All connection attempts failed",
        completed_at=datetime(2026, 10, 21, tzinfo=UTC),
    )
    client = agent_client()
    service = _make_service(client)

    await service.submit_async(
        [{"type": "text", "text": "Carry on from where you were."}],
        conversation_id="conv-1",
        subconversation_id="sub-1",
        user_name="Andrew",
        db_context=db_context,
    )

    assert client.only_start().previous_interaction_id == chained_onto


@pytest.mark.asyncio
async def test_a_resumed_run_returns_only_what_it_wrote(
    db_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    """The predecessor's outputs share the sandbox and were already returned."""
    registry = AttachmentRegistry(
        storage_path=str(tmp_path), db_engine=db_engine, config=None
    )
    client = _client_with_outputs({})
    started = datetime(2026, 10, 21, 5, 41, 8, 600_000, tzinfo=UTC)
    client.sandbox_entries = [
        SandboxFileEntry(
            path=f"workspace/outputs/{name}",
            size_bytes=1,
            mime_type="text/plain",
            modified=modified,
        )
        for name, modified in (
            ("earlier.txt", started - timedelta(minutes=30)),
            # Whole-second listing time, written in the run's first second.
            ("first-second.txt", started.replace(microsecond=0)),
            ("later.txt", started + timedelta(minutes=2)),
            ("untimed.txt", None),
        )
    ]
    client.respond_to_download = lambda _path: b"x"
    service = _make_service(client, attachment_registry=registry)
    observation = replace(
        _finished_with_environment("env_prev"), remote_created_at=started
    )

    collected = await service.collect_outputs(
        observation,
        owner_user_id="user-1",
        conversation_id="conv-1",
        taint_state=TurnTaintState.empty(),
        db_context=Database(db_engine),
        submitted_at=None,
    )

    assert client.downloaded == [
        "workspace/outputs/first-second.txt",
        "workspace/outputs/later.txt",
        "workspace/outputs/untimed.txt",
    ]
    assert len(collected.attachment_ids) == 3
    assert collected.omitted == []


async def _never_answers() -> bytes:
    """A download stalled waiting for response headers, as the provider's do."""
    await asyncio.Event().wait()
    raise AssertionError("unreachable")


def _quick_cutoffs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cut a stalled download off within a test's patience."""
    monkeypatch.setattr(
        interactions_agent_service, "OUTPUT_DOWNLOAD_BASE_SECONDS", 0.05
    )
    monkeypatch.setattr(
        interactions_agent_service, "OUTPUT_DOWNLOAD_MIN_BYTES_PER_SECOND", 10**12
    )


async def _collect(
    service: InteractionsAgentProcessingService, db_engine: AsyncEngine
) -> CollectedOutputs:
    return await service.collect_outputs(
        _finished_with_environment("env_out"),
        owner_user_id="user-1",
        conversation_id="conv-1",
        taint_state=TurnTaintState.empty(),
        db_context=Database(db_engine),
        submitted_at=None,
    )


@pytest.mark.asyncio
async def test_a_stalled_download_is_cut_off_and_retried(
    db_engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One stall costs a short timeout, not the whole poll (Tuit #97)."""
    _quick_cutoffs(monkeypatch)
    registry = AttachmentRegistry(
        storage_path=str(tmp_path), db_engine=db_engine, config=None
    )
    client = _client_with_outputs({"model.3mf": b"3mf bytes"})
    stalls = [True]

    async def fetch(_path: str) -> bytes:
        if stalls.pop() if stalls else False:
            return await _never_answers()
        return b"3mf bytes"

    client.respond_to_download = fetch
    service = _make_service(client, attachment_registry=registry)

    collected = await _collect(service, db_engine)

    assert len(collected.attachment_ids) == 1
    assert len(client.downloaded) == 2


@pytest.mark.asyncio
async def test_a_file_that_keeps_stalling_is_retried_on_the_next_read_keeping_the_rest(
    db_engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The poll is rescheduled, and the next attempt fetches only what is missing."""
    _quick_cutoffs(monkeypatch)
    registry = AttachmentRegistry(
        storage_path=str(tmp_path), db_engine=db_engine, config=None
    )
    client = _client_with_outputs({"a.stl": b"a", "b.stl": b"b"})
    stalled = {"workspace/outputs/b.stl"}

    async def fetch(path: str) -> bytes:
        if path in stalled:
            return await _never_answers()
        return path.encode()

    client.respond_to_download = fetch
    service = _make_service(client, attachment_registry=registry)

    with pytest.raises(DelegationTransientError, match="stalled 3 times"):
        await _collect(service, db_engine)
    stalled.clear()
    collected = await _collect(service, db_engine)

    fetched = list(client.downloaded)
    assert fetched.count("workspace/outputs/a.stl") == 1
    assert len(collected.attachment_ids) == 2


@pytest.mark.asyncio
async def test_running_out_of_collection_budget_reschedules_rather_than_fails(
    db_engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transient error is what keeps the poll task's retries unspent."""
    monkeypatch.setattr(
        interactions_agent_service, "OUTPUT_COLLECTION_BUDGET_SECONDS", 0.05
    )
    registry = AttachmentRegistry(
        storage_path=str(tmp_path), db_engine=db_engine, config=None
    )
    client = _client_with_outputs({"slow.glb": b"g"})

    async def fetch(_path: str) -> bytes:
        return await _never_answers()

    client.respond_to_download = fetch
    service = _make_service(client, attachment_registry=registry)

    with pytest.raises(DelegationTransientError, match="took longer than"):
        await _collect(service, db_engine)


@pytest.mark.asyncio
async def test_outputs_download_several_at_a_time(
    db_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    registry = AttachmentRegistry(
        storage_path=str(tmp_path), db_engine=db_engine, config=None
    )
    names = [f"part{i}.stl" for i in range(6)]
    client = _client_with_outputs({name: b"x" for name in names})
    in_flight = 0
    peak = 0
    all_started = asyncio.Event()

    async def fetch(_path: str) -> bytes:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        if in_flight == interactions_agent_service.OUTPUT_DOWNLOAD_CONCURRENCY:
            all_started.set()
        await all_started.wait()
        in_flight -= 1
        return b"x"

    client.respond_to_download = fetch
    service = _make_service(client, attachment_registry=registry)

    collected = await _collect(service, db_engine)

    assert peak == interactions_agent_service.OUTPUT_DOWNLOAD_CONCURRENCY
    assert len(collected.attachment_ids) == len(names)


@pytest.mark.asyncio
async def test_a_failed_collection_leaves_no_download_running(
    db_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    """Siblings are cancelled, or they run on past the budget beside the retry."""
    registry = AttachmentRegistry(
        storage_path=str(tmp_path), db_engine=db_engine, config=None
    )
    client = _client_with_outputs({"a.stl": b"a", "b.stl": b"b"})
    cancelled: list[str] = []

    async def fetch(path: str) -> bytes:
        if path.endswith("a.stl"):
            raise DelegationPermanentError("403 permission denied")
        try:
            return await _never_answers()
        except asyncio.CancelledError:
            cancelled.append(path)
            raise

    client.respond_to_download = fetch
    service = _make_service(client, attachment_registry=registry)

    with pytest.raises(DelegationPermanentError, match="403"):
        await _collect(service, db_engine)

    assert cancelled == ["workspace/outputs/b.stl"]


@pytest.mark.asyncio
async def test_an_unlisted_file_over_a_limit_frees_its_slot(
    db_engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cap counts files returned, not files fetched."""
    monkeypatch.setattr(interactions_agent_service, "MAX_RETURNED_OUTPUT_FILES", 2)
    registry = AttachmentRegistry(
        storage_path=str(tmp_path), db_engine=db_engine, config={"max_file_size": 4}
    )
    client = _client_with_outputs(
        {"a-huge.bin": b"x" * 9, "b.txt": b"b", "c.txt": b"c", "d.txt": b"d"},
        sizes_listed=False,
    )
    service = _make_service(client, attachment_registry=registry)

    collected = await _collect(service, db_engine)

    assert len(collected.attachment_ids) == 2
    assert collected.omitted == [
        "a-huge.bin (9 bytes, over the attachment size limit)",
        "d.txt (beyond the first 2 files)",
    ]


@pytest.mark.asyncio
async def test_a_peek_shows_the_latest_steps_and_newest_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A glance, not a transcript: recent steps, newest files, both capped."""
    monkeypatch.setattr(interactions_agent_service, "PEEK_RECENT_STEPS", 2)
    monkeypatch.setattr(interactions_agent_service, "PEEK_FILES", 2)
    client = _antigravity_client("gemini-3.8-flash")
    client.poll_returns(
        Interaction(id="inter_peek", status="in_progress", environment_id="env_peek")
    )
    client.peek_steps = [
        AgentStep(kind="thought", text="planning"),
        AgentStep(kind="code_execution_call", text="python build.py"),
        AgentStep(
            kind="code_execution_result",
            text="[STDOUT]\nbuilt 2 parts\n[STDERR]\nwarning: thin wall\n",
        ),
    ]
    at = datetime(2026, 10, 21, 8, 0, tzinfo=UTC)
    client.sandbox_entries = [
        SandboxFileEntry(
            path=f"workspace/{name}",
            size_bytes=size,
            mime_type=None,
            modified=at + timedelta(minutes=minutes),
        )
        for name, size, minutes in (
            ("old.stl", 10, 0),
            ("plate.3mf", 2048, 9),
            ("hat.stl", 1024, 5),
        )
    ]
    service = _make_service(client)

    account = await service.peek_async("inter_peek")

    assert account.splitlines() == [
        "Remote status: in_progress. Steps so far: 3.",
        "Latest 2 step(s), oldest first:",
        "- ran: python build.py",
        "- output: built 2 parts (stderr: warning: thin wall)",
        "Files in its workspace (3), most recently changed first:",
        "- /workspace/plate.3mf (2,048 bytes, changed 08:09:00 UTC)",
        "- /workspace/hat.stl (1,024 bytes, changed 08:05:00 UTC)",
        "- … and 1 more",
    ]


@pytest.mark.asyncio
async def test_a_run_without_a_provider_start_is_bounded_by_its_submit_time(
    db_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    """A completed Antigravity interaction omits its creation time (Tuit #98).

    The submit time stands in, less a margin for clock skew, so a resume still
    returns only what it wrote.
    """
    registry = AttachmentRegistry(
        storage_path=str(tmp_path), db_engine=db_engine, config=None
    )
    client = _client_with_outputs({})
    submitted = datetime(2026, 10, 21, 9, 0, 0, tzinfo=UTC)
    client.sandbox_entries = [
        SandboxFileEntry(
            path=f"workspace/outputs/{name}",
            size_bytes=1,
            mime_type="text/plain",
            modified=submitted + offset,
        )
        for name, offset in (
            ("predecessor.stl", timedelta(minutes=-10)),
            ("just-before.txt", timedelta(seconds=-3)),
            ("new.stl", timedelta(minutes=2)),
        )
    ]

    async def fetch(_path: str) -> bytes:
        return b"x"

    client.respond_to_download = fetch
    service = _make_service(client, attachment_registry=registry)

    await service.collect_outputs(
        _finished_with_environment("env_prev"),
        owner_user_id="user-1",
        conversation_id="conv-1",
        taint_state=TurnTaintState.empty(),
        db_context=Database(db_engine),
        submitted_at=submitted,
    )

    fetched = sorted(client.downloaded)
    assert fetched == ["workspace/outputs/just-before.txt", "workspace/outputs/new.stl"]


@pytest.mark.asyncio
async def test_files_the_agent_moved_away_are_not_returned_as_empty_attachments(
    db_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    """The listing keeps a moved file, and its download is empty or 404 (Tuit #97).

    Probed live on 21 Oct: after the agent moved report.md and a scripts
    directory out of outputs, both stayed listed as sizeless files; their
    downloads answered 404 or 503 and then an empty 200. Twelve such entries
    were once stored as zero-byte attachments.
    """
    registry = AttachmentRegistry(
        storage_path=str(tmp_path), db_engine=db_engine, config=None
    )
    client = _client_with_outputs(
        {
            "keep.txt": b"keep",
            "report.md": b"",
            "scripts": SandboxFileMissingError("scripts could not be read back"),
        },
        sizes_listed=False,
    )
    service = _make_service(client, attachment_registry=registry)

    collected = await _collect(service, db_engine)

    assert collected.omitted == []
    [attachment_id] = collected.attachment_ids
    metadata = await registry.get_attachment(
        Database(db_engine), attachment_id, acting_user_id="user-1"
    )
    assert metadata is not None
    assert metadata.metadata["original_filename"] == "keep.txt"
