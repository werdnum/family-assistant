"""Unit tests for scripts/merge_provider_model_refresh.py."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from types import ModuleType

SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "scripts"
HEAD_SHA = "0dacf2637ff1da4fd86e9245248f46f0329c8e22"
REPO = "werdnum/family-assistant"


def _load_module(name: str, filename: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS_DIR / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def merger() -> ModuleType:
    return _load_module(
        "merge_provider_model_refresh", "merge_provider_model_refresh.py"
    )


@pytest.fixture(scope="module")
def refresher() -> ModuleType:
    return _load_module(
        "refresh_provider_model_skills_check", "refresh-provider-model-skills.py"
    )


def _make_snapshot(
    merger: ModuleType,
    *,
    pr_overrides: dict[str, object] | None = None,
    files: list[dict[str, str]] | None = None,
    reviews: list[dict[str, object]] | None = None,
    rules: list[dict[str, object]] | None = None,
    statuses: list[dict[str, object]] | None = None,
    check_runs: list[dict[str, object]] | None = None,
    workflow_runs: list[dict[str, object]] | None = None,
) -> object:
    pr: dict[str, object] = {
        "number": 1983,
        "state": "open",
        "draft": False,
        "mergeable": True,
        "base_ref": "main",
        "base_repo": REPO,
        "head_ref": merger.EXPECTED_BRANCH,
        "head_repo": REPO,
        "head_sha": HEAD_SHA,
        "labels": [],
    }
    if pr_overrides:
        pr.update(pr_overrides)

    return merger.Snapshot(
        pr=pr,
        files=files
        if files is not None
        else [
            {
                "filename": ".agents/skills/openai-api-dev/references/current-models.md",
                "status": "modified",
            },
            {
                "filename": ".agents/skills/anthropic-api-dev/references/current-models.md",
                "status": "modified",
            },
        ],
        reviews=reviews if reviews is not None else [],
        rules=rules
        if rules is not None
        else [
            {"type": "pull_request", "required_contexts": []},
            {"type": "required_status_checks", "required_contexts": ["alembic-heads"]},
            {"type": "required_status_checks", "required_contexts": ["all-tests"]},
        ],
        statuses=statuses
        if statuses is not None
        else [
            {
                "id": 100,
                "context": "alembic-heads",
                "state": "success",
                "created_at": "2026-12-28T07:24:19Z",
                "creator": "github-actions[bot]",
            }
        ],
        check_runs=check_runs
        if check_runs is not None
        else [
            {
                "id": 200,
                "name": "all-tests",
                "status": "completed",
                "conclusion": "success",
                "app_slug": "github-actions",
            },
            {
                "id": 201,
                "name": "test-ios",
                "status": "completed",
                "conclusion": "skipped",
                "app_slug": "github-actions",
            },
            {
                "id": 202,
                "name": "CodeQL",
                "status": "completed",
                "conclusion": "success",
                "app_slug": "github-advanced-security",
            },
        ],
        workflow_runs=workflow_runs
        if workflow_runs is not None
        else [
            {
                "path": ".github/workflows/ci-with-devcontainer.yml",
                "event": "pull_request",
                "head_sha": HEAD_SHA,
                "run_number": 10,
                "run_attempt": 1,
                "status": "completed",
                "conclusion": "success",
            },
            {
                "path": "dynamic/github-code-scanning/codeql",
                "event": "dynamic",
                "head_sha": HEAD_SHA,
                "run_number": 11,
                "run_attempt": 1,
                "status": "completed",
                "conclusion": "success",
            },
        ],
    )


def test_allowed_files_matches_refresh_script_sources(
    merger: ModuleType, refresher: ModuleType
) -> None:
    expected = {
        f"{skill_dir}/references/current-models.md" for skill_dir in refresher.SOURCES
    }
    assert expected == merger.ALLOWED_FILES


def test_ready_snapshot_passes(merger: ModuleType) -> None:
    snapshot = _make_snapshot(merger)
    result = merger.evaluate_snapshot(snapshot, repository=REPO, expected_head=HEAD_SHA)
    assert result.state == "ready"


@pytest.mark.parametrize(
    ("pr_overrides", "expected_fragment"),
    [
        ({"state": "closed"}, "not open"),
        ({"draft": True}, "draft"),
        ({"base_ref": "develop"}, "targets"),
        ({"head_ref": "feat/something"}, "head is"),
        ({"head_repo": "someone/family-assistant"}, "head is"),
        ({"head_sha": "deadbeef" * 5}, "head moved"),
        ({"labels": ["stop-updating"]}, "hold label"),
        ({"labels": ["hold"]}, "hold label"),
        ({"mergeable": False}, "merge conflict"),
    ],
)
def test_admission_and_mergeable_blocks(
    merger: ModuleType, pr_overrides: dict[str, object], expected_fragment: str
) -> None:
    snapshot = _make_snapshot(merger, pr_overrides=pr_overrides)
    result = merger.evaluate_snapshot(snapshot, repository=REPO, expected_head=HEAD_SHA)
    assert result.state == "blocked"
    assert expected_fragment in result.reason


def test_blocks_unexpected_or_deleted_files(merger: ModuleType) -> None:
    non_mirror = _make_snapshot(
        merger,
        files=[
            {
                "filename": ".agents/skills/gemini-api-dev/SKILL.md",
                "status": "modified",
            }
        ],
    )
    result = merger.evaluate_snapshot(
        non_mirror, repository=REPO, expected_head=HEAD_SHA
    )
    assert result.state == "blocked"
    assert "unexpected file" in result.reason

    deleted = _make_snapshot(
        merger,
        files=[
            {
                "filename": ".agents/skills/gemini-api-dev/references/current-models.md",
                "status": "removed",
            }
        ],
    )
    result = merger.evaluate_snapshot(deleted, repository=REPO, expected_head=HEAD_SHA)
    assert result.state == "blocked"
    assert "disallowed file status" in result.reason


def test_blocks_on_changes_requested_unless_superseded(merger: ModuleType) -> None:
    requested = _make_snapshot(
        merger, reviews=[{"user_id": 1, "state": "CHANGES_REQUESTED"}]
    )
    assert (
        merger.evaluate_snapshot(
            requested, repository=REPO, expected_head=HEAD_SHA
        ).state
        == "blocked"
    )

    dismissed = _make_snapshot(
        merger,
        reviews=[
            {"user_id": 1, "state": "CHANGES_REQUESTED"},
            {"user_id": 1, "state": "DISMISSED"},
        ],
    )
    assert (
        merger.evaluate_snapshot(
            dismissed, repository=REPO, expected_head=HEAD_SHA
        ).state
        == "ready"
    )


def test_blocks_on_unknown_branch_rule(merger: ModuleType) -> None:
    snapshot = _make_snapshot(
        merger,
        rules=[
            {"type": "merge_queue", "required_contexts": []},
            {"type": "required_status_checks", "required_contexts": ["all-tests"]},
        ],
    )
    result = merger.evaluate_snapshot(snapshot, repository=REPO, expected_head=HEAD_SHA)
    assert result.state == "blocked"
    assert "merge_queue" in result.reason


def test_pending_while_checks_or_mergeability_incomplete(merger: ModuleType) -> None:
    missing_checks = _make_snapshot(
        merger, statuses=[], check_runs=[], workflow_runs=[]
    )
    assert (
        merger.evaluate_snapshot(
            missing_checks, repository=REPO, expected_head=HEAD_SHA
        ).state
        == "pending"
    )

    computing_mergeable = _make_snapshot(merger, pr_overrides={"mergeable": None})
    assert (
        merger.evaluate_snapshot(
            computing_mergeable, repository=REPO, expected_head=HEAD_SHA
        ).state
        == "pending"
    )


def test_failure_outranks_pending(merger: ModuleType) -> None:
    snapshot = _make_snapshot(
        merger,
        check_runs=[
            {
                "id": 200,
                "name": "all-tests",
                "status": "in_progress",
                "conclusion": None,
                "app_slug": "github-actions",
            },
            {
                "id": 201,
                "name": "lint",
                "status": "completed",
                "conclusion": "failure",
                "app_slug": "github-actions",
            },
        ],
    )
    result = merger.evaluate_snapshot(snapshot, repository=REPO, expected_head=HEAD_SHA)
    assert result.state == "blocked"
    assert "lint" in result.reason


def test_rerun_success_supersedes_earlier_failure(merger: ModuleType) -> None:
    snapshot = _make_snapshot(
        merger,
        check_runs=[
            {
                "id": 100,
                "name": "all-tests",
                "status": "completed",
                "conclusion": "failure",
                "app_slug": "github-actions",
            },
            {
                "id": 200,
                "name": "all-tests",
                "status": "completed",
                "conclusion": "success",
                "app_slug": "github-actions",
            },
        ],
        workflow_runs=[
            {
                "path": ".github/workflows/ci-with-devcontainer.yml",
                "event": "pull_request",
                "head_sha": HEAD_SHA,
                "run_number": 10,
                "run_attempt": 1,
                "status": "completed",
                "conclusion": "failure",
            },
            {
                "path": ".github/workflows/ci-with-devcontainer.yml",
                "event": "pull_request",
                "head_sha": HEAD_SHA,
                "run_number": 10,
                "run_attempt": 2,
                "status": "completed",
                "conclusion": "success",
            },
        ],
    )
    assert (
        merger.evaluate_snapshot(
            snapshot, repository=REPO, expected_head=HEAD_SHA
        ).state
        == "ready"
    )


def test_blocks_untrusted_alembic_status_or_missing_ci_workflow(
    merger: ModuleType,
) -> None:
    untrusted_status = _make_snapshot(
        merger,
        statuses=[
            {
                "id": 100,
                "context": "alembic-heads",
                "state": "success",
                "created_at": "2026-12-28T07:24:19Z",
                "creator": "random-bot",
            }
        ],
    )
    result = merger.evaluate_snapshot(
        untrusted_status, repository=REPO, expected_head=HEAD_SHA
    )
    assert result.state == "blocked"
    assert "untrusted status" in result.reason

    no_ci_workflow = _make_snapshot(merger, workflow_runs=[])
    result = merger.evaluate_snapshot(
        no_ci_workflow, repository=REPO, expected_head=HEAD_SHA
    )
    assert result.state == "pending"
    assert "CI pull_request" in result.reason


def test_enforces_extra_required_check_from_branch_rules(merger: ModuleType) -> None:
    snapshot = _make_snapshot(
        merger,
        rules=[
            {
                "type": "required_status_checks",
                "required_contexts": ["alembic-heads", "all-tests", "extra-gate"],
            }
        ],
    )
    result = merger.evaluate_snapshot(snapshot, repository=REPO, expected_head=HEAD_SHA)
    assert result.state == "pending"
    assert "extra-gate" in result.reason


def test_wait_until_ready_retries_pending_and_transient_errors(
    merger: ModuleType,
) -> None:
    now = [0.0]
    slept: list[float] = []
    responses: list[object] = [
        merger.GitHubApiError("temporary 502"),
        _make_snapshot(merger, pr_overrides={"mergeable": None}),
        _make_snapshot(merger),
    ]

    def fake_collect() -> object:
        item = responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    result = merger.wait_until_ready(
        fake_collect,
        repository=REPO,
        expected_head=HEAD_SHA,
        timeout_seconds=60.0,
        poll_interval_seconds=10.0,
        monotonic=lambda: now[0],
        sleep=fake_sleep,
    )
    assert result.state == "ready"
    assert slept == [10.0, 10.0]


def test_wait_until_ready_times_out_when_still_pending(merger: ModuleType) -> None:
    now = [0.0]

    def fake_sleep(seconds: float) -> None:
        now[0] += seconds

    result = merger.wait_until_ready(
        lambda: _make_snapshot(merger, pr_overrides={"mergeable": None}),
        repository=REPO,
        expected_head=HEAD_SHA,
        timeout_seconds=25.0,
        poll_interval_seconds=10.0,
        monotonic=lambda: now[0],
        sleep=fake_sleep,
    )
    assert result.state == "pending"
    assert "timed out" in result.reason


def test_main_wait_and_merge_modes(
    merger: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    merge_calls: list[tuple[str, int, str, str]] = []

    monkeypatch.setattr(
        merger,
        "collect_snapshot",
        lambda _repo, _pr, _head: _make_snapshot(merger),
    )

    def fake_merge(repo: str, pr: int, head: str, token: str) -> tuple[int, str]:
        merge_calls.append((repo, pr, head, token))
        return 0, '{"merged": true}'

    monkeypatch.setattr(merger, "gh_api_merge", fake_merge)

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "merge_provider_model_refresh.py",
            "--wait",
            "--repository",
            REPO,
            "--pr",
            "1983",
            "--head",
            HEAD_SHA,
        ],
    )
    assert merger.main() == 0
    assert merge_calls == []

    monkeypatch.setenv("MERGE_TOKEN", "secret-token")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "merge_provider_model_refresh.py",
            "--merge",
            "--repository",
            REPO,
            "--pr",
            "1983",
            "--head",
            HEAD_SHA,
        ],
    )
    assert merger.main() == 0
    assert merge_calls == [(REPO, 1983, HEAD_SHA, "secret-token")]
