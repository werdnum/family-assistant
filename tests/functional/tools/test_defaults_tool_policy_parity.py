from __future__ import annotations

import importlib
import importlib.util
import inspect
from pathlib import Path
from typing import cast

import yaml

from family_assistant import context_providers
from family_assistant.assistant import (
    _build_profile_policy_engine,  # noqa: PLC2701 - smallest helper that applies global_tools_policy injection to a profile
)
from family_assistant.config_loader import (
    load_prompts_yaml,
    resolve_all_service_profiles,
)
from family_assistant.config_models import (
    CONTEXT_PROVIDER_NAMES,
    DefaultProfileSettings,
    ServiceProfile,
)
from family_assistant.context_providers import (
    ContextProvider,
    TaintedContextProvider,
)
from family_assistant.plugins.registry import PLUGINS
from family_assistant.security.taint import (
    SinkClass,
    SourceTrustTier,
    TurnTaintState,
    derive_tool_result_taint_source,
    resolve_tool_sink_class,
)
from family_assistant.services.tool_call_review import (
    ToolCallReviewConstraints,
    ToolCallReviewInput,
    ToolCallReviewVerdict,
    assemble_tool_call_review_messages,
)
from family_assistant.tools.catalog import LOCAL_TOOL_DESCRIPTORS
from family_assistant.tools.metadata import ToolDescriptor, ToolTag
from family_assistant.tools.policy import (
    PolicyEngine,
    ToolPolicyConfig,
    ToolPolicyDecision,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULTS_PATH = REPO_ROOT / "defaults.yaml"
PROMPTS_PATH = REPO_ROOT / "prompts.yaml"
MCP_SERVER_IDS = (
    "time",
    "brave",
    "homeassistant",
    "google-maps",
    "scrape",
    "browser",
    "github-repos",
    "github-issues",
    "github-pull-requests",
)

CONFINED_NON_SENSITIVE_READ_ALLOWLIST = {
    # Static documentation shipped with the application, not acting-user data.
    "get_user_documentation_content": "packaged application documentation",
    # A public forecast for a location the model names.
    "get_weather_forecast": "public weather forecast",
    # Reads of the browser page already open. Ordinary browsing is untrusted but
    # not private; a credential-protected session records its own sensitive read
    # when the backend is resolved (get_browser_backend).
    "browser_snapshot": "current browser page",
    "browser_wait": "current browser page",
    "browser_extract": "current browser page",
    "browser_scroll": "current browser page",
    "scroll": "current browser page",
    "wait": "current browser page",
    "browser_screenshot": "current browser page",
    "take_screenshot": "current browser page",
    "browser_list_downloads": "current browser session downloads",
    "browser_get_download": "current browser session downloads",
    # UI presentation tools that only format model-authored questions or
    # follow-up suggestions for the acting user; they read no private data.
    "ask_user_question": "presents structured questions to the acting user",
    "suggest_responses": "attaches suggested reply chips to the current reply",
}


def _load_defaults_yaml() -> dict[str, object]:
    loaded = yaml.safe_load(DEFAULTS_PATH.read_text())
    assert isinstance(loaded, dict)
    return loaded


def _load_resolved_profiles() -> tuple[DefaultProfileSettings, list[ServiceProfile]]:
    config_data = _load_defaults_yaml()
    config_data.setdefault("default_service_profile_id", "default_assistant")
    default_profile_settings = config_data["default_profile_settings"]
    assert isinstance(default_profile_settings, dict)
    processing_config = default_profile_settings["processing_config"]
    assert isinstance(processing_config, dict)
    default_prompts, service_profile_prompts = load_prompts_yaml(str(PROMPTS_PATH))
    if default_prompts:
        processing_config["prompts"] = default_prompts
    config_data["service_profiles"] = resolve_all_service_profiles(
        config_data, service_profile_prompts
    )
    default_settings = DefaultProfileSettings.model_validate(default_profile_settings)
    profiles = [
        ServiceProfile.model_validate(profile)
        for profile in config_data["service_profiles"]
    ]
    return default_settings, profiles


def _make_mcp_descriptor(server_id: str) -> ToolDescriptor:
    tool_name = f"{server_id.replace('-', '_')}_tool"
    return ToolDescriptor(
        name=tool_name,
        definition={
            "type": "function",
            "function": {
                "name": tool_name,
                "description": f"Tool from {server_id}",
                "parameters": {"type": "object", "properties": {}},
            },
        },
        tags=frozenset(),
        origin="mcp",
        mcp_server_id=server_id,
    )


def test_shipped_profiles_define_effective_tool_policy() -> None:
    """Every shipped profile carries a policy, and none is a dead deny-all engine.

    ``tools_policy`` being present is a schema optional field, so it is worth
    asserting directly. Beyond that, the meaningful invariant is that the
    policy actually reaches some tools: every profile except the ones that are
    deliberately tool-less (``media_analyst``, ``coder``, and the managed deep
    research agents ``research``/``research_max``) must advertise at least one
    descriptor as something other than an outright deny.
    """
    default_settings, profiles = _load_resolved_profiles()
    descriptors = [*LOCAL_TOOL_DESCRIPTORS]
    descriptors.extend(_make_mcp_descriptor(server_id) for server_id in MCP_SERVER_IDS)

    profile_map: dict[str, DefaultProfileSettings | ServiceProfile] = {
        "default_profile_settings": default_settings,
        **{profile.id: profile for profile in profiles},
    }
    deliberately_tool_less = {"media_analyst", "coder", "research", "research_max"}

    for profile_id, profile in profile_map.items():
        assert profile.tools_policy is not None, profile_id
        engine = PolicyEngine.from_policy_config(profile.tools_policy)

        advertised_decisions = {
            engine.evaluate_for_advertisement(descriptor, can_confirm=False).decision
            for descriptor in descriptors
        }
        executable_decisions = {
            engine.evaluate_for_execution(descriptor, can_confirm=False).decision
            for descriptor in descriptors
        }

        if profile_id in deliberately_tool_less:
            assert advertised_decisions == {ToolPolicyDecision.DENY}, profile_id
            assert executable_decisions == {ToolPolicyDecision.DENY}, profile_id
        else:
            assert advertised_decisions - {ToolPolicyDecision.DENY}, profile_id


def test_worker_keeps_household_tools_and_approvals_without_github() -> None:
    _, profiles = _load_resolved_profiles()
    worker = next(profile for profile in profiles if profile.id == "worker")
    engine = _build_profile_policy_engine(
        worker.id,
        worker.tools_policy,
        worker.operator_tools_policy,
        _load_global_tools_policy(),
        worker.excluded_global_tools,
        memory_read=worker.processing_config.memory_read,
    )
    local = {tool.name: tool for tool in LOCAL_TOOL_DESCRIPTORS}
    assert (
        engine.evaluate(local["search_calendar_events"]).decision
        is ToolPolicyDecision.ALLOW
    )
    assert (
        engine.evaluate(local["delete_calendar_event"]).decision
        is ToolPolicyDecision.CONFIRM
    )
    for server_id in ("github-repos", "github-issues", "github-pull-requests"):
        result = engine.evaluate_for_execution(
            _make_mcp_descriptor(server_id), can_confirm=True
        )
        assert result.decision is ToolPolicyDecision.DENY, server_id


def test_confined_profile_private_read_inventory_is_sensitive_tagged() -> None:
    """Audit every reachable read in every shipped confined profile."""
    _, profiles = _load_resolved_profiles()
    global_policy = _load_global_tools_policy()
    seen_allowlist_entries: set[str] = set()

    for profile in profiles:
        if profile.processing_config.include_aggregated_context:
            continue
        engine = _build_profile_policy_engine(
            profile.id,
            profile.tools_policy,
            None,
            global_policy,
            profile.excluded_global_tools,
        )
        for descriptor in LOCAL_TOOL_DESCRIPTORS:
            if ToolTag.READ_ONLY not in descriptor.tags:
                continue
            decision = engine.evaluate_for_advertisement(
                descriptor,
                can_confirm=True,
            ).decision
            if decision is ToolPolicyDecision.DENY:
                continue
            if ToolTag.SENSITIVE_DATA in descriptor.tags:
                continue
            assert descriptor.name in CONFINED_NON_SENSITIVE_READ_ALLOWLIST, (
                f"{profile.id}: reachable read-only tool {descriptor.name!r} must "
                "be tagged sensitive_data or explicitly justified in "
                "CONFINED_NON_SENSITIVE_READ_ALLOWLIST"
            )
            seen_allowlist_entries.add(descriptor.name)

    assert seen_allowlist_entries == set(CONFINED_NON_SENSITIVE_READ_ALLOWLIST)


def test_ucp_tools_are_default_on_demand_and_not_confirm_gated() -> None:
    default_settings, profiles = _load_resolved_profiles()
    shopping_tool_names = {
        "ucp_add_to_cart",
        "ucp_get_cart",
        "ucp_transfer_checkout_to_human",
    }
    descriptors = {
        descriptor.name: descriptor
        for descriptor in LOCAL_TOOL_DESCRIPTORS
        if descriptor.name in shopping_tool_names
    }
    assert set(descriptors) == shopping_tool_names
    cart_descriptor = descriptors["ucp_get_cart"]
    assert ToolTag.SENSITIVE_DATA in cart_descriptor.tags
    assert (
        resolve_tool_sink_class(cart_descriptor) is SinkClass.ARBITRARY_EXTERNAL_MESSAGE
    )

    default_engine = PolicyEngine.from_policy_config(default_settings.tools_policy)
    assert shopping_tool_names <= set(
        default_settings.tools_config.on_demand_local_tools
    )
    profile_by_id = {profile.id: profile for profile in profiles}
    assert "shopping_profile" not in profile_by_id
    browser_profile = profile_by_id["browser_profile"]
    browser_engine = PolicyEngine.from_policy_config(browser_profile.tools_policy)
    complex_tasks_profile = profile_by_id["complex_tasks"]
    complex_tasks_engine = PolicyEngine.from_policy_config(
        complex_tasks_profile.tools_policy
    )
    assert shopping_tool_names <= set(
        complex_tasks_profile.tools_config.on_demand_local_tools
    )

    for descriptor in descriptors.values():
        assert (
            default_engine.evaluate_for_advertisement(
                descriptor,
                can_confirm=True,
            ).decision
            == ToolPolicyDecision.ALLOW
        )
        assert (
            browser_engine.evaluate_for_advertisement(
                descriptor,
                can_confirm=False,
            ).decision
            == ToolPolicyDecision.ALLOW
        )
        assert (
            default_engine.evaluate_for_advertisement(
                descriptor,
                can_confirm=False,
            ).decision
            == ToolPolicyDecision.ALLOW
        )
        assert (
            complex_tasks_engine.evaluate_for_advertisement(
                descriptor,
                can_confirm=False,
            ).decision
            == ToolPolicyDecision.ALLOW
        )


def _load_global_tools_policy() -> ToolPolicyConfig:
    defaults_data = _load_defaults_yaml()
    global_policy = defaults_data["global_tools_policy"]
    assert isinstance(global_policy, dict)
    return ToolPolicyConfig.model_validate(global_policy)


def _local_descriptor(name: str) -> ToolDescriptor:
    for descriptor in LOCAL_TOOL_DESCRIPTORS:
        if descriptor.name == name:
            return descriptor
    raise AssertionError(f"{name} descriptor not found")


def test_large_result_tools_available_in_every_profile() -> None:
    """read_text_attachment and jq_query must be reachable from every profile.

    Large tool results are auto-converted to attachments and the assistant is
    told to read them back with these tools, so they have to survive even a
    deny-by-default profile that never mentions them. The shipped
    global_tools_policy injects them into every profile's engine.
    """
    default_settings, profiles = _load_resolved_profiles()
    global_policy = _load_global_tools_policy()
    read_text = _local_descriptor("read_text_attachment")
    jq = _local_descriptor("jq_query")

    profile_map: dict[str, DefaultProfileSettings | ServiceProfile] = {
        "default_profile_settings": default_settings,
        **{profile.id: profile for profile in profiles},
    }

    for profile_id, profile in profile_map.items():
        engine = _build_profile_policy_engine(
            profile_id,
            profile.tools_policy,
            None,
            global_policy,
        )
        for descriptor in (read_text, jq):
            assert (
                engine.evaluate_for_execution(
                    descriptor,
                    can_confirm=False,
                ).decision
                is ToolPolicyDecision.ALLOW
            ), f"{descriptor.name} not allowed in {profile_id}"


def _delegate_descriptor() -> ToolDescriptor:
    for descriptor in LOCAL_TOOL_DESCRIPTORS:
        if descriptor.name == "delegate_to_service":
            return descriptor
    raise AssertionError("delegate_to_service descriptor not found")


def test_delegation_to_engineer_is_review_gated_not_blocked() -> None:
    default_settings, profiles = _load_resolved_profiles()
    profile_by_id = {profile.id: profile for profile in profiles}
    delegate = _delegate_descriptor()

    # Every profile that can delegate to the engineer must route it through a
    # review gate (never an unconditional allow or confirm). browser_profile is
    # a clean room whose outbound delegations are pinned to non-household
    # targets, so it denies engineer outright like the other confined browser
    # profiles; telephone replaces tools_policy wholesale and keeps its gate;
    # default_assistant and complex_tasks inherit default_profile_settings.
    source_engines = {
        "default_profile_settings": PolicyEngine.from_policy_config(
            default_settings.tools_policy
        ),
        "complex_tasks": PolicyEngine.from_policy_config(
            profile_by_id["complex_tasks"].tools_policy
        ),
        "worker": PolicyEngine.from_policy_config(profile_by_id["worker"].tools_policy),
        "telephone": PolicyEngine.from_policy_config(
            profile_by_id["telephone"].tools_policy
        ),
    }

    for source_id, engine in source_engines.items():
        to_engineer = engine.evaluate_for_execution(
            delegate,
            arguments={"target_service_id": "engineer"},
            can_confirm=True,
        )
        assert to_engineer.decision is ToolPolicyDecision.REVIEW, source_id

    browser_engine = PolicyEngine.from_policy_config(
        profile_by_id["browser_profile"].tools_policy
    )
    for allowed_target in (
        "browser_visual_profile",
        "credential_browser_profile",
        "browser_profile",
        "coder",
        "research",
        "research_max",
    ):
        decision = browser_engine.evaluate_for_execution(
            delegate,
            arguments={"target_service_id": allowed_target},
            can_confirm=True,
        )
        assert decision.decision is ToolPolicyDecision.ALLOW, allowed_target
    for denied_target in (
        "default_assistant",
        "complex_tasks",
        "engineer",
        "reminder",
    ):
        decision = browser_engine.evaluate_for_execution(
            delegate,
            arguments={"target_service_id": denied_target},
            can_confirm=True,
        )
        assert decision.decision is ToolPolicyDecision.DENY, denied_target

    # Profiles that block specific internal targets outright keep blocking them.
    for source_id, engine in source_engines.items():
        to_reminder = engine.evaluate_for_execution(
            delegate,
            arguments={"target_service_id": "reminder"},
            can_confirm=True,
        )
        assert to_reminder.decision is ToolPolicyDecision.DENY, source_id


def test_engineer_delegation_out_is_review_gated() -> None:
    _, profiles = _load_resolved_profiles()
    engineer = {profile.id: profile for profile in profiles}["engineer"]
    engine = PolicyEngine.from_policy_config(engineer.tools_policy)
    delegate = _delegate_descriptor()

    outbound = engine.evaluate_for_execution(
        delegate,
        arguments={"target_service_id": "default_assistant"},
        can_confirm=True,
    )
    assert outbound.decision is ToolPolicyDecision.REVIEW

    # The engineer must not reach internal/external-caller profiles that the
    # ordinary delegating policies deny outright, even with confirmation.
    for blocked_target in ("reminder", "event_handler", "telephone_external"):
        outbound_blocked = engine.evaluate_for_execution(
            delegate,
            arguments={"target_service_id": blocked_target},
            can_confirm=True,
        )
        assert outbound_blocked.decision is ToolPolicyDecision.DENY, blocked_target


def test_engineer_side_effects_and_reads_policy() -> None:
    """The engineer uses judged review for workers/delegation, confirm for issues, and allow for MCP reconnect/cancel."""
    _, profiles = _load_resolved_profiles()
    engineer = {profile.id: profile for profile in profiles}["engineer"]
    engine = PolicyEngine.from_policy_config(engineer.tools_policy)

    # spawn_worker is review-gated
    spawn = _local_descriptor("spawn_worker")
    assert (
        engine.evaluate_for_execution(spawn, can_confirm=True).decision
        is ToolPolicyDecision.REVIEW
    )

    # create_github_issue requires confirmation
    issue_desc = _local_descriptor("create_github_issue")
    attended = engine.evaluate_for_execution(issue_desc, can_confirm=True)
    assert attended.decision is ToolPolicyDecision.CONFIRM
    unattended = engine.evaluate_for_execution(issue_desc, can_confirm=False)
    assert unattended.decision is ToolPolicyDecision.DENY

    # Self-scheduled callbacks (how the engineer waits across a restart) are
    # review-gated like its other side effects
    callback = _local_descriptor("schedule_future_callback")
    assert (
        engine.evaluate_for_execution(callback, can_confirm=False).decision
        is ToolPolicyDecision.REVIEW
    )

    # reconnect_mcp_server and cancel_worker_task are allowed outright
    for allowed_name in ("reconnect_mcp_server", "cancel_worker_task"):
        descriptor = _local_descriptor(allowed_name)
        assert (
            engine.evaluate_for_execution(descriptor, can_confirm=False).decision
            is ToolPolicyDecision.ALLOW
        ), allowed_name

    # Diagnostic reads and introspection are allowed outright
    for allowed_name in (
        "read_task_result",
        "list_worker_tasks",
        "resolve_tool_policy",
        "read_source_file",
        "query_database",
        "read_error_logs",
    ):
        descriptor = _local_descriptor(allowed_name)
        decision = engine.evaluate_for_execution(descriptor, can_confirm=False).decision
        assert decision is ToolPolicyDecision.ALLOW, allowed_name


def test_engineer_review_guidance_reaches_reviewer_prompt() -> None:
    """Configured engineer guidance is included when assembling a reviewer prompt."""
    engineer = _engineer_profile()
    guidance = engineer.processing_config.review_guidance
    assert guidance
    assert "This profile investigates the application" in guidance
    assert "never household content" in guidance

    spawn_worker = _local_descriptor("spawn_worker")
    review_input = ToolCallReviewInput(
        messages=(),
        descriptor=spawn_worker,
        arguments={},
        sink_class=resolve_tool_sink_class(spawn_worker),
        taint_state=TurnTaintState.empty(),
        policy_contexts=(),
        profile_guidance=guidance,
    )
    constraints = ToolCallReviewConstraints(fallback_verdict=ToolCallReviewVerdict.DENY)

    messages = assemble_tool_call_review_messages(review_input, constraints)
    rendered = "\n".join(str(message.content) for message in messages)
    assert "This profile investigates the application" in rendered
    assert "never household content" in rendered


# Every tool the engineer can reach whose result is still rendered to the
# tool-call reviewer as trusted conversation, with the reason it may be. A
# result qualifies only if its content is deployment-authored (source,
# configuration, packaged documentation, runtime facts, statistics) or is
# restored with per-item provenance on read. Anything else must carry
# OUTPUT_UNTRUSTED so the turn's taint snapshot stubs it on the way to the
# judge. See docs/design/judge-gated-engineer-side-effects.md.
ENGINEER_TRUSTED_OUTPUT_ALLOWLIST = {
    "read_source_file": "application source, authored by the deployment",
    "search_source_code": "matches from application source",
    "get_user_documentation_content": "documentation packaged with the app",
    "get_resolved_config": "the deployment's own configuration, redacted",
    "get_profile_config": "one profile's configuration, redacted",
    "get_system_info": "interpreter, platform and dialect facts",
    "finish_thread": "a fixed confirmation the tool writes; it reads nothing",
    # The MCP-registry diagnostics report on servers the operator configured
    # and has therefore already approved: the names and descriptions those
    # servers publish sit on the trusted side of the same boundary as the rest
    # of the deployment's configuration, and their tool definitions are already
    # injected into every profile that reaches them, on every turn. If that
    # approval is ever withdrawn, the fix is admission control on MCP tool
    # definitions -- one chokepoint at the prompt -- not taint on the
    # diagnostics that echo them back.
    "get_mcp_server_status": "connection state for operator-configured servers",
    "reconnect_mcp_server": "the same operator-configured server status payload",
    "get_profile_tool_inventory": "size accounting over configured tool sources",
    "resolve_tool_policy": "a policy decision and the rule that produced it",
    "get_automation_stats": "execution counts, timestamps and statuses only",
    "get_note": "merges the note's stored provenance onto the turn on read",
    "list_notes": "merges each listed note's stored provenance on read",
    "query_recent_events": "grades each returned event by its source on read",
    "read_text_attachment": "merges the attachment's stored provenance on read",
    "search_documents": (
        "merges each result's stored provenance; unstamped ones as unknown_external"
    ),
    "get_full_document_content": (
        "merges the document's stored provenance; unstamped as unknown_external"
    ),
    "jq_query": "merges the queried attachment's stored provenance on read",
    "delegate_to_service": "merges the delegated turn's own taint on return",
    "get_delegation_status": "merges the run's own result or request taint on read",
    "list_delegations": "merges each listed run's result or request taint on read",
    "create_github_issue": (
        "issue number and URL, plus the title the call itself supplied"
    ),
    "cancel_worker_task": "task id and lifecycle status, never task content",
    "create_automation": (
        "automation id and next run, plus the name the call itself supplied"
    ),
    "update_automation": "automation id and a success flag",
    "schedule_future_callback": "a fixed acknowledgement echoing the requested time",
    "report_technical_problem": "a fixed acknowledgement of the recorded report",
    "ask_user_question": (
        "a fixed acknowledgement of the recorded question; reads no external data"
    ),
    "suggest_responses": (
        "a fixed acknowledgement echoing the model's own suggested chip labels; reads no external data"
    ),
    "execute_script": (
        "each tool, attachment and API the script reaches adds its own taint"
    ),
    # The one exception, held open deliberately: get_message_history is granted
    # far beyond the engineer (the default baseline, email_intake, telephone,
    # complex_tasks), so a blanket retag would taint the default assistant's
    # turn whenever it reads its own history. Its rows already carry stored
    # taint metadata, so the correct treatment is the per-row OUTPUT_DYNAMIC
    # mode designed in docs/design/risk-adjudicated-taint-enforcement.md (M4),
    # which does not exist yet. Recorded as an accepted residual in
    # docs/design/judge-gated-engineer-side-effects.md rather than closed by a
    # tag that would break other profiles.
    "get_message_history": "pending per-row provenance (OUTPUT_DYNAMIC)",
}


def _engineer_profile() -> ServiceProfile:
    _, profiles = _load_resolved_profiles()
    return {profile.id: profile for profile in profiles}["engineer"]


def _engineer_reachable_descriptors() -> list[ToolDescriptor]:
    engineer = _engineer_profile()
    engine = _build_profile_policy_engine(
        engineer.id,
        engineer.tools_policy,
        None,
        _load_global_tools_policy(),
        engineer.excluded_global_tools,
    )
    return [
        descriptor
        for descriptor in LOCAL_TOOL_DESCRIPTORS
        if engine.evaluate_for_advertisement(descriptor, can_confirm=True).decision
        is not ToolPolicyDecision.DENY
    ]


def test_engineer_trusted_reads_are_deployment_authored() -> None:
    """No engineer tool launders external content into the trusted tier.

    ``derive_tool_result_taint_source`` records no source at all for an
    ``output_trusted`` tool, so its result stays at the turn's snapshot tier
    and renders to the tool-call reviewer inside ``<trusted_conversation>``.
    For a profile whose reads return whatever anyone ever emailed, messaged or
    browsed through the assistant, that hands the judge the attacker's text as
    the household's. Enumerating the retags would decay as tools are added, so
    the invariant is enforced over the profile's *effective* inventory: a tool
    that becomes reachable from the engineer has to be classified here before
    it can ship.
    """
    trusted = {
        descriptor.name
        for descriptor in _engineer_reachable_descriptors()
        if ToolTag.OUTPUT_TRUSTED in descriptor.tags
    }

    unclassified = sorted(trusted - set(ENGINEER_TRUSTED_OUTPUT_ALLOWLIST))
    assert not unclassified, (
        "engineer-reachable tools tagged output_trusted must either return "
        "deployment-authored content (or restore per-item provenance on read) "
        "and be justified in ENGINEER_TRUSTED_OUTPUT_ALLOWLIST, or be retagged "
        f"OUTPUT_UNTRUSTED: {unclassified}"
    )

    stale = sorted(set(ENGINEER_TRUSTED_OUTPUT_ALLOWLIST) - trusted)
    assert not stale, (
        "ENGINEER_TRUSTED_OUTPUT_ALLOWLIST entries no longer reachable from the "
        f"engineer as output_trusted; drop them: {stale}"
    )


def test_engineer_reads_that_return_external_content_are_untrusted() -> None:
    """Pin the reads the design names, so a retag cannot be quietly undone.

    Asserted through ``derive_tool_result_taint_source`` rather than on the tag
    alone, because the tag matters only insofar as it makes the read record an
    ``unknown_external`` source on the turn -- which is what stubs every later
    row on the way to the reviewer.
    """
    descriptors = {
        descriptor.name: descriptor for descriptor in _engineer_reachable_descriptors()
    }
    for name in (
        "query_database",
        "read_error_logs",
        "get_llm_request_history",
        "list_worker_tasks",
        "list_pending_callbacks",
        "list_automations",
        "get_automation",
    ):
        descriptor = descriptors[name]
        assert ToolTag.OUTPUT_UNTRUSTED in descriptor.tags, name
        source = derive_tool_result_taint_source(descriptor=descriptor, call_id=None)
        assert source is not None, name
        assert source.tier is SourceTrustTier.UNKNOWN_EXTERNAL, name


def _context_provider_classes() -> dict[str, type[ContextProvider]]:
    """Map every shipped provider's ``name`` to its class.

    Discovered from the core module and each plugin's ``context`` module rather
    than listed, so a provider added later is covered by the engineer's
    invariant instead of silently escaping it.
    """
    modules = [context_providers]
    for plugin in PLUGINS:
        module_name = f"family_assistant.plugins.{plugin.id}.context"
        if importlib.util.find_spec(module_name) is not None:
            modules.append(importlib.import_module(module_name))
    discovered: dict[str, type[ContextProvider]] = {}
    classes = [
        (source, cls)
        for source in modules
        for _, cls in inspect.getmembers(source, inspect.isclass)
    ]
    for module, member in classes:
        if member.__module__ != module.__name__:
            continue
        # ContextProvider is a plain Protocol, so issubclass is unavailable;
        # match its shape instead -- a literal `name` property plus the
        # fragment method. Protocol declarations themselves are skipped.
        if getattr(member, "_is_protocol", False):
            continue
        if not callable(getattr(member, "get_context_fragments", None)):
            continue
        name_attr = inspect.getattr_static(member, "name", None)
        if not isinstance(name_attr, property) or name_attr.fget is None:
            continue
        discovered[cast("str", name_attr.fget(member))] = cast(
            "type[ContextProvider]", member
        )
    assert set(discovered) == CONTEXT_PROVIDER_NAMES
    return discovered


def test_engineer_admits_only_tainted_context_providers() -> None:
    """Ambient context reaching the engineer must declare its provenance.

    The engineer has ``include_aggregated_context: true``, so every provider it
    does not exclude contributes text to the same prompt the reviewer later
    judges. A provider that does not implement ``TaintedContextProvider``
    contributes externally sourced text with no provenance at all -- an emailed
    invitation's description, an entity state an integration wrote -- which
    then renders as the household's own words. The assertion is on the
    invariant rather than on the exclusion list, so a new provider fails here
    instead of joining the engineer's prompt silently.
    """
    engineer = _engineer_profile()
    assert engineer.processing_config.include_aggregated_context
    excluded = set(engineer.processing_config.excluded_context_providers)
    provider_classes = _context_provider_classes()

    undeclared = sorted(
        name
        for name, provider_cls in provider_classes.items()
        if name not in excluded and not issubclass(provider_cls, TaintedContextProvider)
    )
    assert not undeclared, (
        "context providers admitted by the engineer must implement "
        "TaintedContextProvider (or be listed in excluded_context_providers): "
        f"{undeclared}"
    )


def test_dom_browser_profiles_expose_coordinate_and_overlay_tools() -> None:
    """DOM browser profiles expose coordinate and overlay-dismissal tools with expected taint."""
    _, profiles = _load_resolved_profiles()
    profile_by_id = {profile.id: profile for profile in profiles}
    descriptors_by_name = {d.name: d for d in LOCAL_TOOL_DESCRIPTORS}

    coordinate_and_overlay = (
        "browser_click_at",
        "browser_hover_at",
        "browser_scroll",
        "browser_hover",
        "browser_press_key",
    )
    for profile_id in (
        "browser_profile",
        "credential_browser_profile",
        "authenticated_browser_profile",
    ):
        engine = PolicyEngine.from_policy_config(profile_by_id[profile_id].tools_policy)
        for tool_name in coordinate_and_overlay:
            descriptor = descriptors_by_name[tool_name]
            assert (
                engine.evaluate_for_execution(descriptor, can_confirm=True).decision
                is ToolPolicyDecision.ALLOW
            ), (profile_id, tool_name)

    for tool_name in (
        "browser_click_at",
        "browser_hover_at",
        "browser_hover",
        "browser_press_key",
    ):
        assert (
            resolve_tool_sink_class(descriptors_by_name[tool_name])
            is SinkClass.ATTACKER_ADDRESSABLE_EGRESS
        ), tool_name
    assert (
        resolve_tool_sink_class(descriptors_by_name["browser_scroll"])
        is SinkClass.USER_LOCAL
    )
