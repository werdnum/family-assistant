"""Authenticated-site runs end to end, from a caller turn to a settled session.

A real caller turn calls ``run_authenticated_site_task``; the delegated run it
starts executes under ``authenticated_browser_profile`` on the task worker,
driving a faked browser-server; the worker's outcome is settled back into the
typed result the caller's own turn reads.

The four tests are the four outcomes that decide what becomes of the browser
session: ``completed`` and ``needs_human`` close it, ``login_required`` never
opens one, and ``approval_pending`` parks it for a resume that has to ask
Keychute about the same login step rather than opening a second request.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from zoneinfo import ZoneInfo

import httpx
import pytest

from family_assistant.config_loader import load_config
from family_assistant.config_models import AppConfig, BrowserHandoffConfig, ToolsConfig
from family_assistant.llm import LLMOutput, ToolCallFunction, ToolCallItem
from family_assistant.processing import ProcessingService, ProcessingServiceConfig
from family_assistant.processing.types import DelegationSecurityLevel
from family_assistant.storage.database import Database
from family_assistant.storage.delegation_runs import delegated_subconversation_id
from family_assistant.tools import authenticated_sites as authenticated_sites_module
from family_assistant.tools import browser_backend as browser_backend_module
from family_assistant.tools import browser_dom as browser_dom_module
from family_assistant.tools.authenticated_sites import run_authenticated_site_task_tool
from family_assistant.tools.browser_backend import (
    AuthenticatedSessionSpec,
    RemoteBrowserBackend,
    authenticated_binding_for,
    release_authenticated_session,
)
from family_assistant.tools.catalog import LOCAL_TOOL_REGISTRATIONS
from family_assistant.tools.infrastructure import (
    LocalToolsProvider,
    PolicyEnforcingToolsProvider,
)
from family_assistant.tools.policy import (
    PolicyEngine,
    ToolPolicyConfig,
    ToolPolicyDecision,
)
from tests.mocks.mock_llm import (
    MatcherArgs,
    RuleBasedMockLLMClient,
    extract_text_from_content,
    last_real_message,
)
from tests.mocks.recording_chat_interface import RecordingChatInterface

if TYPE_CHECKING:
    from collections.abc import Callable

    from sqlalchemy.ext.asyncio import AsyncEngine

    from family_assistant.storage.delegation_runs import AuthenticatedSiteEnvelope
    from family_assistant.task_worker import DelegatedProfileRunPayload, TaskWorker
    from family_assistant.tools.browser_backend import JsonDict
    from family_assistant.tools.types import (
        ConfirmationOutcome,
        ToolArguments,
        ToolExecutionContext,
    )

pytestmark = pytest.mark.asyncio

SERVICE_URL = "http://browser-server.test:8000"
ORIGIN = "https://shop.example.test"
SITE_ID = "testsite"
DISPLAY_NAME = "Test Site"
JAR_ID = "jar_1"
JAR_GENERATION = 7
CREDENTIAL_ALIAS = "testsite"
SESSION_ID = "bs_auth_1"

CALLER_PROFILE_ID = "default_assistant"
WORKER_PROFILE_ID = "authenticated_browser_profile"
TEST_USER = "andrew"
TEST_INTERFACE = "test_interface"
OBJECTIVE = "Check this week's order."
WORKER_REPORT = "Worker report"
_RUNNING_PREFIX = f"{DISPLAY_NAME}: running."


@pytest.fixture(autouse=True)
def _service_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BROWSER_HANDOFF_SERVICE_TOKEN", "test-token")
    monkeypatch.setattr(authenticated_sites_module, "_active_runs", {})
    monkeypatch.setattr(authenticated_sites_module, "_conversation_locks", {})
    monkeypatch.setattr(browser_backend_module, "_authenticated_bindings", {})


@pytest.fixture(autouse=True)
def _no_ucp_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the snapshot path off the network.

    A snapshot that lands on a new origin probes it for a UCP shopping profile
    over real HTTPS, which has nothing to do with what is under test here.
    """

    async def no_profile(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(browser_dom_module, "discover_merchant_ucp_profile", no_profile)


@pytest.fixture(scope="module")
def app_config() -> AppConfig:
    """The shipped configuration with one authenticated site enabled."""
    data = load_config("defaults.yaml").model_dump()
    data["authenticated_sites"] = {
        SITE_ID: {
            "display_name": DISPLAY_NAME,
            "jar_id": JAR_ID,
            "start_url": f"{ORIGIN}/orders",
            "authenticated_origins": [ORIGIN],
            "credential_alias": CREDENTIAL_ALIAS,
            "authorized_users": [TEST_USER],
            "caller_profiles": [CALLER_PROFILE_ID],
            "damage_envelope": "Orders only.",
        }
    }
    data["browser_handoff_config"] = {
        **data["browser_handoff_config"],
        "enabled": True,
        "service_url": SERVICE_URL,
        "auth": {"type": "bearer", "token_env": "BROWSER_HANDOFF_SERVICE_TOKEN"},
    }
    return AppConfig.model_validate(data)


@dataclass
class FakeBrowserServer:
    """browser-server, reduced to the endpoints an authenticated run touches.

    The autofill endpoint is scriptable because the whole approval flow hangs
    off what it answers, and every request is kept so the test can assert on
    what crossed the wire -- which session was closed, and which login step
    each fill named.
    """

    session_read_status: int = 200
    outcome_status: int = 200
    command_status: int = 200
    jar_invalidated: bool = False
    autofill_replies: list[JsonDict] = field(default_factory=list)
    requests: list[tuple[str, str, JsonDict]] = field(default_factory=list)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.MockTransport(self._handle), timeout=5.0
        )

    def paths(self, method: str, path: str) -> list[JsonDict]:
        """Every body sent to one endpoint, in order."""
        return [
            body
            for seen_method, seen_path, body in self.requests
            if seen_method == method and seen_path == path
        ]

    @property
    def sessions_created(self) -> int:
        return len(self.paths("POST", "/v1/sessions"))

    @property
    def sessions_closed(self) -> int:
        return len(self.paths("POST", f"/v1/sessions/{SESSION_ID}/close"))

    @property
    def autofill_step_keys(self) -> list[str]:
        return [
            str(body["step_key"])
            for body in self.paths("POST", f"/v1/sessions/{SESSION_ID}/autofill")
        ]

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = cast("JsonDict", json.loads(request.content) if request.content else {})
        self.requests.append((request.method, path, body))
        if path.endswith("/probe"):
            return httpx.Response(200, json={"jar_id": JAR_ID, "fresh": True})
        if path.startswith("/v1/jars/"):
            return httpx.Response(
                200,
                json={
                    "jar_id": JAR_ID,
                    "generation": JAR_GENERATION,
                    "invalidated_at": (
                        "2026-01-01T00:00:00Z" if self.jar_invalidated else None
                    ),
                },
            )
        if path == "/v1/sessions":
            return httpx.Response(
                200,
                json={
                    "session_id": SESSION_ID,
                    "authenticated_site": True,
                    "confine_origins": [ORIGIN],
                    "jar_generation": JAR_GENERATION,
                    "jar_id": body.get("jar_id"),
                    "credential_alias": CREDENTIAL_ALIAS,
                },
            )
        if path.endswith("/agent-command"):
            return httpx.Response(
                200 if body.get("type") == "navigate" else self.command_status,
                json={"result": _command_result(body)},
            )
        if path.endswith("/autofill/outcome"):
            return httpx.Response(
                self.outcome_status, json={"autofill_bad_password": True}
            )
        if path.endswith("/autofill"):
            reply = (
                self.autofill_replies.pop(0)
                if self.autofill_replies
                else {"status": "filled", "filled": [{"kind": "password"}]}
            )
            return httpx.Response(200, json={**reply, "origin": ORIGIN})
        if path.endswith("/handoff"):
            return httpx.Response(500, json={"detail": "handoff unavailable"})
        if path.endswith("/close"):
            return httpx.Response(200, json={})
        if request.method == "GET":
            if self.session_read_status != 200:
                return httpx.Response(
                    self.session_read_status, json={"detail": "unknown session"}
                )
            return httpx.Response(
                200, json={"session_id": SESSION_ID, "state": "agent_active"}
            )
        return httpx.Response(404, json={"detail": f"no fake route for {path}"})


def _command_result(body: JsonDict) -> JsonDict:
    args = cast("JsonDict", body.get("args") or {})
    if body.get("type") == "navigate":
        return {"url": args.get("url", "")}
    if body.get("type") == "snapshot":
        return {
            "url": f"{ORIGIN}/orders",
            "title": "Your orders",
            "forms": 0,
            "elements": 1,
            "next_ref": int(cast("int", args.get("next_ref", 1))) + 1,
            "roots": [{"ref": "e1", "role": "heading", "name": "Your orders"}],
        }
    return {}


@pytest.fixture
def browser_server(monkeypatch: pytest.MonkeyPatch) -> FakeBrowserServer:
    """Answer every browser-server call from the fake, on the backend's own seam.

    The tool builds its backends itself from configuration, so the injection
    seam ``RemoteBrowserBackend`` already exposes for tests is filled in by
    default here rather than reaching into the tool.
    """
    server = FakeBrowserServer()
    build = RemoteBrowserBackend.__init__

    def with_fake_client(
        backend: RemoteBrowserBackend,
        config: BrowserHandoffConfig,
        conversation_id: str,
        client: httpx.AsyncClient | None = None,
        timezone_id: str | None = None,
        authenticated: AuthenticatedSessionSpec | None = None,
    ) -> None:
        build(
            backend,
            config,
            conversation_id,
            client=client or server.client(),
            timezone_id=timezone_id,
            authenticated=authenticated,
        )

    monkeypatch.setattr(RemoteBrowserBackend, "__init__", with_fake_client)
    return server


@dataclass
class ResumeHandle:
    """The handle the caller's next turn resumes with, once it has one."""

    delegation_id: str | None = None


def _tool_call(name: str, arguments: JsonDict) -> LLMOutput:
    return LLMOutput(
        content=f"Calling {name}.",
        tool_calls=[
            ToolCallItem(
                id=f"call_{uuid.uuid4()}",
                type="function",
                function=ToolCallFunction(name=name, arguments=json.dumps(arguments)),
            )
        ],
    )


def _newest_role(kwargs: MatcherArgs) -> str | None:
    message = last_real_message(kwargs.get("messages", []))
    return message.role if message is not None else None


def _newest_text(kwargs: MatcherArgs) -> str:
    message = last_real_message(kwargs.get("messages", []))
    return extract_text_from_content(message.content) if message is not None else ""


def _caller_llm(resume: ResumeHandle) -> RuleBasedMockLLMClient:
    """A caller that asks for the site task, then reports what it got back.

    A run that is still going when the caller's wait ends comes back as
    ``running`` with a handle, and the tool's own instruction is then to call
    again with it; following that instruction is what a model is told to do.
    Only a run that genuinely outlives the inline window says ``running``: a
    run that finished or parked has settled before its row went terminal, so
    the caller's first result already carries the outcome.
    """

    def ask_for_the_site_task(_kwargs: MatcherArgs) -> LLMOutput:
        arguments: JsonDict = {"site_id": SITE_ID, "objective": OBJECTIVE}
        if resume.delegation_id is not None:
            arguments["resume"] = resume.delegation_id
        return _tool_call("run_authenticated_site_task", arguments)

    def still_running(kwargs: MatcherArgs) -> bool:
        return _newest_role(kwargs) == "tool" and _RUNNING_PREFIX in _newest_text(
            kwargs
        )

    def ask_again(kwargs: MatcherArgs) -> LLMOutput:
        return _tool_call(
            "run_authenticated_site_task",
            {
                "site_id": SITE_ID,
                "objective": OBJECTIVE,
                "resume": _resume_handle(_newest_text(kwargs)),
            },
        )

    return RuleBasedMockLLMClient(
        rules=[
            (still_running, ask_again),
            (
                lambda kwargs: _newest_role(kwargs) == "tool",
                lambda kwargs: LLMOutput(content=_newest_text(kwargs)),
            ),
            (lambda kwargs: _newest_role(kwargs) == "user", ask_for_the_site_task),
        ]
    )


def _worker_llm(tool_name: str, arguments: JsonDict) -> RuleBasedMockLLMClient:
    """A worker that makes one browser call per turn, then reports."""
    return RuleBasedMockLLMClient(
        rules=[
            (
                lambda kwargs: _newest_role(kwargs) == "tool",
                lambda kwargs: LLMOutput(
                    content=f"{WORKER_REPORT}: {_newest_text(kwargs)[:80]}"
                ),
            ),
            (
                lambda kwargs: _newest_role(kwargs) == "user",
                lambda _kwargs: _tool_call(tool_name, arguments),
            ),
        ]
    )


async def _service(
    *, profile_id: str, llm: RuleBasedMockLLMClient, app_config: AppConfig
) -> ProcessingService:
    tools_provider = PolicyEnforcingToolsProvider(
        wrapped_provider=LocalToolsProvider(registrations=LOCAL_TOOL_REGISTRATIONS),
        policy_engine=PolicyEngine.from_policy_config(
            ToolPolicyConfig(default_decision=ToolPolicyDecision.ALLOW, rules=[])
        ),
    )
    await tools_provider.get_tool_definitions()
    return ProcessingService(
        llm_client=llm,
        tools_provider=tools_provider,
        service_config=ProcessingServiceConfig(
            prompts={"system_prompt": "You are a {profile_id} assistant."},
            timezone=ZoneInfo("UTC"),
            history_compact_at_tokens=100_000,
            history_max_age_hours=24,
            tools_config=ToolsConfig(delegate_handoff_after_seconds=60.0),
            delegation_security_level=DelegationSecurityLevel.UNRESTRICTED,
            id=profile_id,
        ),
        context_providers=[],
        server_url="http://test.server",
        app_config=app_config,
        credential_resolvers=None,
        api_backend=None,
    )


async def _no_confirmation_expected(
    interface_type: str,
    conversation_id: str,
    turn_id: str | None,
    tool_name: str,
    call_id: str,
    tool_args: ToolArguments,
    timeout_seconds: float,
    context: ToolExecutionContext,
) -> ConfirmationOutcome:
    raise AssertionError(f"unexpected confirmation request for {tool_name}")


@dataclass
class Harness:
    """A caller profile wired to a worker profile and a running task worker."""

    caller: ProcessingService
    engine: AsyncEngine
    conversation_id: str

    async def ask(self, text: str) -> str:
        result = await self.caller.handle_chat_interaction(
            db_context=Database(engine=self.engine),
            interface_type=TEST_INTERFACE,
            conversation_id=self.conversation_id,
            trigger_content_parts=[{"type": "text", "text": text}],
            trigger_interface_message_id=None,
            user_name=TEST_USER,
            chat_interface=RecordingChatInterface(),
            request_confirmation_callback=_no_confirmation_expected,
        )
        assert result.error_traceback is None, result.error_traceback
        assert result.text_reply is not None
        return result.text_reply


async def _harness(
    *,
    app_config: AppConfig,
    db_engine: AsyncEngine,
    task_worker_manager: Callable[..., tuple[object, object, object]],
    worker_llm: RuleBasedMockLLMClient,
    resume: ResumeHandle,
    conversation_id: str,
) -> Harness:
    caller = await _service(
        profile_id=CALLER_PROFILE_ID,
        llm=_caller_llm(resume),
        app_config=app_config,
    )
    worker = await _service(
        profile_id=WORKER_PROFILE_ID, llm=worker_llm, app_config=app_config
    )
    registry = {CALLER_PROFILE_ID: caller, WORKER_PROFILE_ID: worker}
    caller.processing_services_registry = registry
    worker.processing_services_registry = registry
    task_worker, _, _ = task_worker_manager(caller, RecordingChatInterface())
    _require_binding_before_delegating(cast("TaskWorker", task_worker))
    return Harness(caller=caller, engine=db_engine, conversation_id=conversation_id)


def _resume_handle(reply: str) -> str:
    match = re.search(r"resume='([^']+)'", reply)
    assert match is not None, f"no resume handle offered in: {reply}"
    return match.group(1)


async def _envelope(
    engine: AsyncEngine, delegation_id: str
) -> AuthenticatedSiteEnvelope:
    """The run's typed outcome, read once rather than waited for.

    The session is settled before the run row goes terminal, so a caller that
    has been handed a run's outcome has been handed its envelope too.
    """
    run = await Database(engine=engine).delegation_runs.get_by_delegation_id(
        delegation_id
    )
    assert run is not None
    envelope = run["authenticated_site_json"]
    assert envelope is not None
    return envelope


def _require_binding_before_delegating(worker: TaskWorker) -> None:
    """Fail the run if the worker starts an authenticated task unbound.

    ``_start_bound_delegation`` registers the session binding on commit
    before the task's own enqueue notification, so a worker entering
    ``delegated_profile_run`` for an authenticated site must already find it
    published. Wrapping the handler at the worker boundary observes this
    ordering invariant the same way production does, rather than reaching
    into the repository's enqueue call or a private module dict.
    """
    original_handler = worker.handle_delegated_profile_run

    async def verifying_handler(
        exec_context: ToolExecutionContext, payload: DelegatedProfileRunPayload
    ) -> None:
        run = await exec_context.db_context.delegation_runs.get_by_delegation_id(
            payload["delegation_id"]
        )
        assert run is not None
        envelope = run["authenticated_site_json"]
        if envelope is not None and envelope["status"] == "running":
            binding = authenticated_binding_for(run["subconversation_id"])
            assert binding is not None
            assert binding.delegation_id == run["delegation_id"]
            assert binding.backend.session_id == envelope.get("session_id")
        await original_handler(exec_context, payload)

    worker.register_task_handler("delegated_profile_run", verifying_handler)


async def test_a_completed_run_returns_a_typed_result_and_closes_its_session(
    app_config: AppConfig,
    db_engine: AsyncEngine,
    task_worker_manager: Callable[..., tuple[object, object, object]],
    browser_server: FakeBrowserServer,
) -> None:
    """The ordinary path: the worker looks at the page and the run settles."""
    harness = await _harness(
        app_config=app_config,
        db_engine=db_engine,
        task_worker_manager=task_worker_manager,
        worker_llm=_worker_llm("browser_snapshot", {}),
        resume=ResumeHandle(),
        conversation_id="conv-completed",
    )

    reply = await harness.ask("Please check my order.")

    assert f"{DISPLAY_NAME}: completed." in reply
    assert WORKER_REPORT in reply
    assert browser_server.sessions_created == 1
    assert browser_server.sessions_closed == 1


async def test_a_revoked_jar_reports_login_required_without_opening_a_session(
    app_config: AppConfig,
    db_engine: AsyncEngine,
    task_worker_manager: Callable[..., tuple[object, object, object]],
    browser_server: FakeBrowserServer,
) -> None:
    """A revoked login is a kill switch, so nothing is started on its behalf."""
    browser_server.jar_invalidated = True
    harness = await _harness(
        app_config=app_config,
        db_engine=db_engine,
        task_worker_manager=task_worker_manager,
        worker_llm=_worker_llm("browser_snapshot", {}),
        resume=ResumeHandle(),
        conversation_id="conv-login-required",
    )

    reply = await harness.ask("Please check my order.")

    assert f"{DISPLAY_NAME}: login_required." in reply
    assert browser_server.sessions_created == 0


async def test_a_resumed_run_asks_about_the_same_login_step(
    app_config: AppConfig,
    db_engine: AsyncEngine,
    task_worker_manager: Callable[..., tuple[object, object, object]],
    browser_server: FakeBrowserServer,
) -> None:
    """A pending approval parks the session; the resume reuses its step key.

    Reusing it is what makes the household's decision apply to the fill it was
    asked about: browser-server derives the Keychute idempotency key from the
    session and this step key, so a fresh one would open a second request for a
    step that is already being decided.
    """
    browser_server.autofill_replies = [
        {"status": "approval_pending", "request_id": "req_1"}
    ]
    resume = ResumeHandle()
    harness = await _harness(
        app_config=app_config,
        db_engine=db_engine,
        task_worker_manager=task_worker_manager,
        worker_llm=_worker_llm("browser_autofill", {"kind": "password"}),
        resume=resume,
        conversation_id="conv-approval",
    )

    parked = await harness.ask("Please sign in and check my order.")

    assert f"{DISPLAY_NAME}: approval_pending." in parked
    resume.delegation_id = _resume_handle(parked)
    envelope = await _envelope(db_engine, resume.delegation_id)
    assert envelope["status"] == "approval_pending"
    assert envelope.get("session_id") == SESSION_ID
    assert browser_server.sessions_closed == 0

    resumed = await harness.ask("They approved it, carry on.")

    assert f"{DISPLAY_NAME}: completed." in resumed
    step_keys = browser_server.autofill_step_keys
    assert len(step_keys) == 2
    assert step_keys[0] == step_keys[1]
    assert browser_server.sessions_created == 1
    assert browser_server.sessions_closed == 1


async def test_a_rejected_password_needs_a_human_and_closes_the_session(
    app_config: AppConfig,
    db_engine: AsyncEngine,
    task_worker_manager: Callable[..., tuple[object, object, object]],
    browser_server: FakeBrowserServer,
) -> None:
    """Nobody can correct a stored password from inside the session."""
    harness = await _harness(
        app_config=app_config,
        db_engine=db_engine,
        task_worker_manager=task_worker_manager,
        worker_llm=_worker_llm(
            "browser_report_login_outcome", {"outcome": "bad_password"}
        ),
        resume=ResumeHandle(),
        conversation_id="conv-needs-human",
    )

    reply = await harness.ask("Please sign in and check my order.")

    assert f"{DISPLAY_NAME}: needs_human." in reply
    assert browser_server.sessions_closed == 1


@pytest.mark.parametrize(
    "failure",
    [
        "binding",
        "binding_with_other",
        "gone_404",
        "gone_410",
        "start_gone_404",
        "start_transient_503",
        "transient_503",
        "removed",
    ],
)
async def test_resume_after_losing_the_binding_fails_closed(
    failure: str,
    app_config: AppConfig,
    db_engine: AsyncEngine,
    task_worker_manager: Callable[..., tuple[object, object, object]],
    browser_server: FakeBrowserServer,
) -> None:
    app_config = app_config.model_copy(deep=True)
    configured_sites = dict(app_config.authenticated_sites)
    browser_server.autofill_replies = [
        {"status": "approval_pending", "request_id": "req_1"}
    ]
    resume = ResumeHandle()
    harness = await _harness(
        app_config=app_config,
        db_engine=db_engine,
        task_worker_manager=task_worker_manager,
        worker_llm=_worker_llm("browser_autofill", {"kind": "password"}),
        resume=resume,
        conversation_id="conv-lost-binding",
    )
    parked = await harness.ask("Please sign in and check my order.")
    resume.delegation_id = _resume_handle(parked)
    run = await Database(engine=db_engine).delegation_runs.get_by_delegation_id(
        resume.delegation_id
    )
    assert run is not None
    if failure in {"binding", "binding_with_other"}:
        release_authenticated_session(delegated_subconversation_id(run))
        if failure == "binding_with_other":
            authenticated_sites_module._active_runs[run["conversation_id"]] = (
                "other-run"
            )
    elif failure == "removed":
        app_config.authenticated_sites.clear()
    else:
        browser_server.session_read_status = int(failure.rsplit("_", 1)[1])

    if failure.startswith("start_"):
        prior_id = resume.delegation_id
        resume.delegation_id = None
        await harness.ask("Start a fresh order check.")
        envelope = await _envelope(db_engine, prior_id)
        if failure == "start_transient_503":
            assert envelope["status"] == "approval_pending"
            assert browser_server.sessions_created == 1
        else:
            assert envelope["status"] == "failed"
            assert browser_server.sessions_created == 2
        return

    reply = await harness.ask("They approved it, carry on.")

    if failure == "transient_503":
        envelope = await _envelope(db_engine, resume.delegation_id)
        assert envelope["status"] == "approval_pending"
        assert authenticated_binding_for(run["subconversation_id"]) is not None
        return
    assert (
        "failed" in reply
        or "session for this task is gone" in reply
        or "parked task has been closed" in reply
    )
    assert browser_server.sessions_created == 1
    assert browser_server.sessions_closed == (
        1 if failure in {"binding", "binding_with_other", "removed"} else 0
    )
    assert len(browser_server.autofill_step_keys) == 1
    envelope = await _envelope(db_engine, resume.delegation_id)
    assert envelope["status"] == "failed"
    assert authenticated_binding_for(run["subconversation_id"]) is None
    if failure == "binding_with_other":
        sessions_before = browser_server.sessions_created
        resume.delegation_id = None
        refused = await harness.ask("Start a fresh order check.")
        assert "already running" in refused
        assert browser_server.sessions_created == sessions_before
        return
    app_config.authenticated_sites.update(configured_sites)
    browser_server.session_read_status = 200
    resume.delegation_id = None
    await harness.ask("Start a fresh order check.")
    assert browser_server.sessions_created == 2


@pytest.mark.parametrize(
    "changed",
    ["user_id", "processing_profile_id", "subconversation_id", "withdrawn_completed"],
)
async def test_other_callers_cannot_touch_a_parked_run(
    changed: str,
    app_config: AppConfig,
    db_engine: AsyncEngine,
    task_worker_manager: Callable[..., tuple[object, object, object]],
    browser_server: FakeBrowserServer,
) -> None:
    browser_server.autofill_replies = [
        {"status": "approval_pending", "request_id": "req_1"}
    ]
    resume = ResumeHandle()
    harness = await _harness(
        app_config=app_config,
        db_engine=db_engine,
        task_worker_manager=task_worker_manager,
        worker_llm=_worker_llm("browser_autofill", {"kind": "password"}),
        resume=resume,
        conversation_id="conv-other-caller",
    )
    parked = await harness.ask("Please sign in and check my order.")
    delegation_id = _resume_handle(parked)
    before = await _envelope(db_engine, delegation_id)
    requests_before = len(browser_server.requests)
    context = SimpleNamespace(
        db_context=Database(engine=db_engine),
        conversation_id=harness.conversation_id,
        interface_type=TEST_INTERFACE,
        stored_interface_type=lambda: TEST_INTERFACE,
        user_id=None,
        user_name=TEST_USER,
        processing_profile_id=CALLER_PROFILE_ID,
        subconversation_id=None,
        processing_service=harness.caller,
    )
    if changed == "withdrawn_completed":
        before = {**before, "status": "completed", "session_id": None}
        await context.db_context.delegation_runs.set_authenticated_site_state(
            delegation_id, before
        )
        config = app_config.model_copy(deep=True)
        config.authenticated_sites[SITE_ID].authorized_users = ["another-user"]
        harness.caller.app_config = config
    else:
        setattr(context, changed, "another-caller")
    result = await run_authenticated_site_task_tool(
        cast("ToolExecutionContext", context),
        SITE_ID,
        OBJECTIVE,
        resume=delegation_id,
    )
    if changed == "withdrawn_completed":
        assert "not one of the people configured" in result.get_text()
    else:
        assert "No authenticated site task" in result.get_text()
    assert len(browser_server.requests) == requests_before
    assert await _envelope(db_engine, delegation_id) == before


async def test_caller_prompt_and_discovery_list_only_authorized_sites(
    app_config: AppConfig, db_engine: AsyncEngine
) -> None:
    config = app_config.model_copy(deep=True)
    config.authenticated_sites["private-owner-service"] = config.authenticated_sites[
        SITE_ID
    ].model_copy(
        update={"authorized_users": ["another-user"], "display_name": "Private account"}
    )
    seen: list[str] = []

    def capture(kwargs: MatcherArgs) -> LLMOutput:
        seen.append(str(kwargs["messages"]))
        return LLMOutput(content="Ready")

    caller = await _service(
        profile_id=CALLER_PROFILE_ID,
        app_config=config,
        llm=RuleBasedMockLLMClient(rules=[(lambda _: True, capture)]),
    )
    await Harness(caller, db_engine, "conv-site-catalog").ask("Which site can you use?")
    assert SITE_ID in seen[0]
    assert DISPLAY_NAME in seen[0]
    assert "private-owner-service" not in seen[0]
    assert "Private account" not in seen[0]
    assert not await caller.authenticated_site_catalog_addition(
        user_name="stranger", user_id=None
    )
    context = cast(
        "ToolExecutionContext",
        SimpleNamespace(
            processing_service=caller,
            processing_profile_id=CALLER_PROFILE_ID,
            user_name=TEST_USER,
            user_id=None,
        ),
    )
    unknown = await run_authenticated_site_task_tool(context, "unknown-site", OBJECTIVE)
    assert SITE_ID in unknown.get_text()
    assert "private-owner-service" not in unknown.get_text()


@pytest.mark.parametrize(
    "reason", ["policy_denied", "no_alias", "grant_invalid", "keychute_unavailable"]
)
async def test_terminal_autofill_refusal_cannot_settle_as_completed(
    app_config: AppConfig,
    db_engine: AsyncEngine,
    task_worker_manager: Callable[..., tuple[object, object, object]],
    browser_server: FakeBrowserServer,
    reason: str,
) -> None:
    browser_server.autofill_replies = [{"status": "refused", "reason": reason}]
    harness = await _harness(
        app_config=app_config,
        db_engine=db_engine,
        task_worker_manager=task_worker_manager,
        worker_llm=_worker_llm("browser_autofill", {"kind": "password"}),
        resume=ResumeHandle(),
        conversation_id=f"conv-refused-{reason}",
    )
    reply = await harness.ask("Please sign in and check my order.")
    assert f"{DISPLAY_NAME}: needs_human." in reply
    assert browser_server.sessions_closed == 1


async def test_failed_handoff_cannot_settle_as_completed(
    app_config: AppConfig,
    db_engine: AsyncEngine,
    task_worker_manager: Callable[..., tuple[object, object, object]],
    browser_server: FakeBrowserServer,
) -> None:
    harness = await _harness(
        app_config=app_config,
        db_engine=db_engine,
        task_worker_manager=task_worker_manager,
        worker_llm=_worker_llm("browser_request_handoff", {"reason": "OTP required"}),
        resume=ResumeHandle(),
        conversation_id="conv-failed-handoff",
    )
    reply = await harness.ask("Please check my order.")
    assert f"{DISPLAY_NAME}: needs_human." in reply
    assert browser_server.sessions_closed == 1


async def test_bad_password_report_failure_preserves_observed_rejection(
    app_config: AppConfig,
    db_engine: AsyncEngine,
    task_worker_manager: Callable[..., tuple[object, object, object]],
    browser_server: FakeBrowserServer,
) -> None:
    browser_server.outcome_status = 500
    harness = await _harness(
        app_config=app_config,
        db_engine=db_engine,
        task_worker_manager=task_worker_manager,
        worker_llm=_worker_llm(
            "browser_report_login_outcome", {"outcome": "bad_password"}
        ),
        resume=ResumeHandle(),
        conversation_id="conv-failed-outcome",
    )
    reply = await harness.ask("Please check my order.")
    assert f"{DISPLAY_NAME}: needs_human." in reply
    assert browser_server.sessions_closed == 1


async def test_denied_task_tool_suppresses_site_catalog(app_config: AppConfig) -> None:
    caller = await _service(
        profile_id=CALLER_PROFILE_ID,
        app_config=app_config,
        llm=RuleBasedMockLLMClient(rules=[]),
    )
    caller.tools_provider = PolicyEnforcingToolsProvider(
        wrapped_provider=LocalToolsProvider(registrations=LOCAL_TOOL_REGISTRATIONS),
        policy_engine=PolicyEngine.from_policy_config(
            ToolPolicyConfig(default_decision=ToolPolicyDecision.DENY, rules=[])
        ),
    )
    assert not await caller.authenticated_site_catalog_addition(
        user_name=TEST_USER, user_id=None
    )


async def test_browser_operation_failure_cannot_settle_as_completed(
    app_config: AppConfig,
    db_engine: AsyncEngine,
    task_worker_manager: Callable[..., tuple[object, object, object]],
    browser_server: FakeBrowserServer,
) -> None:
    browser_server.command_status = 500
    harness = await _harness(
        app_config=app_config,
        db_engine=db_engine,
        task_worker_manager=task_worker_manager,
        worker_llm=_worker_llm("browser_snapshot", {}),
        resume=ResumeHandle(),
        conversation_id="conv-failed-operation",
    )
    reply = await harness.ask("Please check my order.")
    assert f"{DISPLAY_NAME}: needs_human." in reply
    assert browser_server.sessions_closed == 1
