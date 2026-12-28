#!/usr/bin/env python3
"""Wait for CI on the weekly provider-model refresh PR and merge at the exact head SHA.

Invoked by `.github/workflows/refresh-provider-model-skills.yml`:
- `--wait`: poll using read-only `GH_TOKEN` until required checks pass and the PR is mergeable.
- `--merge`: re-verify using read-only `GH_TOKEN` and merge at the exact expected head SHA
  using `MERGE_TOKEN` (minted lazily only after `--wait` succeeds).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, TypedDict, cast

if TYPE_CHECKING:
    from collections.abc import Callable

EXPECTED_BRANCH = "automation/provider-model-skills"
ALLOWED_FILES = frozenset({
    ".agents/skills/gemini-api-dev/references/current-models.md",
    ".agents/skills/openai-api-dev/references/current-models.md",
    ".agents/skills/anthropic-api-dev/references/current-models.md",
})
HOLD_LABELS = frozenset({"stop-updating", "do-not-merge", "hold", "automerge: hold"})
KNOWN_RULES = frozenset({
    "creation",
    "update",
    "deletion",
    "non_fast_forward",
    "pull_request",
    "required_status_checks",
    "required_linear_history",
    "required_signatures",
})
FAILED_CONCLUSIONS = frozenset({
    "failure",
    "cancelled",
    "timed_out",
    "action_required",
    "startup_failure",
    "stale",
})
CORE_REQUIRED_CHECKS = frozenset({"all-tests", "alembic-heads"})
TRUSTED_STATUS_CREATORS = frozenset({"github-actions[bot]"})
TRUSTED_CHECK_APPS = frozenset({"github-actions", "github-advanced-security"})
CI_WORKFLOW_PATH = ".github/workflows/ci-with-devcontainer.yml"
MERGE_METHOD = "merge"


class GitHubApiError(Exception):
    """Failed GitHub API read."""


class PullRequestInfo(TypedDict):
    number: int
    state: str
    draft: bool
    mergeable: bool | None
    base_ref: str
    base_repo: str
    head_ref: str
    head_repo: str
    head_sha: str
    labels: list[str]


class ChangedFile(TypedDict):
    filename: str
    status: str


class ReviewInfo(TypedDict):
    user_id: int | None
    state: str


class CommitStatusInfo(TypedDict):
    id: int
    context: str
    state: str
    created_at: str
    creator: str


class CheckRunInfo(TypedDict):
    id: int
    name: str
    status: str
    conclusion: str | None
    app_slug: str


class WorkflowRunInfo(TypedDict):
    path: str
    event: str
    head_sha: str
    run_number: int
    run_attempt: int
    status: str
    conclusion: str | None


class BranchRuleInfo(TypedDict):
    type: str
    required_contexts: list[str]


@dataclass(frozen=True)
class Snapshot:
    pr: PullRequestInfo
    files: list[ChangedFile]
    reviews: list[ReviewInfo]
    rules: list[BranchRuleInfo]
    statuses: list[CommitStatusInfo]
    check_runs: list[CheckRunInfo]
    workflow_runs: list[WorkflowRunInfo]


@dataclass(frozen=True)
class EvaluationResult:
    state: Literal["ready", "pending", "blocked"]
    reason: str


def _as_dict(value: object, context: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise GitHubApiError(f"unexpected JSON object for {context}")
    return cast("dict[str, object]", value)


def _as_list(value: object, context: str) -> list[object]:
    if not isinstance(value, list):
        raise GitHubApiError(f"unexpected JSON array for {context}")
    return cast("list[object]", value)


def _as_str(value: object, default: str = "") -> str:
    return value if isinstance(value, str) else default


def _as_int(value: object, default: int = 0) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else default


def _as_optional_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _as_optional_bool(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


def _as_optional_str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def gh_api_get(
    endpoint: str, *, paginated: bool = False, key: str | None = None
) -> object:
    command = ["gh", "api", "--method", "GET", endpoint]
    if paginated:
        command += ["--paginate", "--slurp"]
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, check=False, timeout=120
        )
    except subprocess.TimeoutExpired as error:
        raise GitHubApiError("GitHub read timed out") from error
    if result.returncode != 0:
        path = endpoint.split("?", maxsplit=1)[0]
        raise GitHubApiError(f"GitHub read failed ({result.returncode}): {path}")
    try:
        parsed: object = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise GitHubApiError("GitHub read returned invalid JSON") from error
    if not paginated:
        return parsed
    pages = _as_list(parsed, endpoint)
    items: list[object] = []
    for page in pages:
        if key is not None:
            page_dict = _as_dict(page, endpoint)
            items.extend(_as_list(page_dict.get(key), f"{endpoint}.{key}"))
        else:
            items.extend(_as_list(page, endpoint))
    return items


def gh_api_merge(
    repository: str, pr_number: int, head_sha: str, token: str
) -> tuple[int, str]:
    command = [
        "gh",
        "api",
        "--method",
        "PUT",
        f"repos/{repository}/pulls/{pr_number}/merge",
        "-f",
        f"sha={head_sha}",
        "-f",
        f"merge_method={MERGE_METHOD}",
    ]
    env = dict(os.environ, GH_TOKEN=token)
    result = subprocess.run(
        command, capture_output=True, text=True, check=False, timeout=120, env=env
    )
    return result.returncode, (result.stdout + result.stderr).strip()


def _parse_pr(raw: object) -> PullRequestInfo:
    pr = _as_dict(raw, "pull_request")
    base = _as_dict(pr.get("base"), "pull_request.base")
    base_repo = _as_dict(base.get("repo"), "pull_request.base.repo")
    head = _as_dict(pr.get("head"), "pull_request.head")
    head_repo_raw = head.get("repo")
    head_repo = (
        _as_dict(head_repo_raw, "pull_request.head.repo") if head_repo_raw else {}
    )
    labels_raw = _as_list(pr.get("labels", []), "pull_request.labels")
    labels = [_as_str(_as_dict(item, "label").get("name")) for item in labels_raw]
    return {
        "number": _as_int(pr.get("number")),
        "state": _as_str(pr.get("state")),
        "draft": bool(pr.get("draft")),
        "mergeable": _as_optional_bool(pr.get("mergeable")),
        "base_ref": _as_str(base.get("ref")),
        "base_repo": _as_str(base_repo.get("full_name")),
        "head_ref": _as_str(head.get("ref")),
        "head_repo": _as_str(head_repo.get("full_name")),
        "head_sha": _as_str(head.get("sha")),
        "labels": labels,
    }


def _parse_rules(raw: object) -> list[BranchRuleInfo]:
    rules: list[BranchRuleInfo] = []
    for item in _as_list(raw, "branch_rules"):
        rule = _as_dict(item, "branch_rule")
        rule_type = _as_str(rule.get("type"))
        contexts: list[str] = []
        if rule_type == "required_status_checks":
            params = _as_dict(rule.get("parameters", {}), "required_status_checks")
            checks = _as_list(
                params.get("required_status_checks", []), "required_status_checks"
            )
            contexts = [
                _as_str(_as_dict(check, "status_check").get("context"))
                for check in checks
            ]
        rules.append({"type": rule_type, "required_contexts": contexts})
    return rules


def collect_snapshot(repository: str, pr_number: int, expected_head: str) -> Snapshot:
    prefix = f"repos/{repository}"
    pr = _parse_pr(gh_api_get(f"{prefix}/pulls/{pr_number}"))

    raw_files = _as_list(
        gh_api_get(f"{prefix}/pulls/{pr_number}/files?per_page=100", paginated=True),
        "files",
    )
    files: list[ChangedFile] = [
        {
            "filename": _as_str(_as_dict(item, "file").get("filename")),
            "status": _as_str(_as_dict(item, "file").get("status")),
        }
        for item in raw_files
    ]

    raw_reviews = _as_list(
        gh_api_get(f"{prefix}/pulls/{pr_number}/reviews?per_page=100", paginated=True),
        "reviews",
    )
    reviews: list[ReviewInfo] = []
    for item in raw_reviews:
        review = _as_dict(item, "review")
        user_raw = review.get("user")
        user = _as_dict(user_raw, "review.user") if user_raw else {}
        reviews.append({
            "user_id": _as_optional_int(user.get("id")),
            "state": _as_str(review.get("state")),
        })

    rules = _parse_rules(
        gh_api_get(f"{prefix}/rules/branches/main?per_page=100", paginated=True)
    )

    raw_statuses = _as_list(
        gh_api_get(
            f"{prefix}/commits/{expected_head}/statuses?per_page=100", paginated=True
        ),
        "statuses",
    )
    statuses: list[CommitStatusInfo] = []
    for item in raw_statuses:
        status = _as_dict(item, "status")
        creator_raw = status.get("creator")
        creator = _as_dict(creator_raw, "status.creator") if creator_raw else {}
        statuses.append({
            "id": _as_int(status.get("id")),
            "context": _as_str(status.get("context")),
            "state": _as_str(status.get("state")),
            "created_at": _as_str(status.get("created_at")),
            "creator": _as_str(creator.get("login")),
        })

    raw_check_runs = _as_list(
        gh_api_get(
            f"{prefix}/commits/{expected_head}/check-runs?per_page=100",
            paginated=True,
            key="check_runs",
        ),
        "check_runs",
    )
    check_runs: list[CheckRunInfo] = []
    for item in raw_check_runs:
        run = _as_dict(item, "check_run")
        app_raw = run.get("app")
        app = _as_dict(app_raw, "check_run.app") if app_raw else {}
        check_runs.append({
            "id": _as_int(run.get("id")),
            "name": _as_str(run.get("name")),
            "status": _as_str(run.get("status")),
            "conclusion": _as_optional_str(run.get("conclusion")),
            "app_slug": _as_str(app.get("slug")),
        })

    raw_workflow_runs = _as_list(
        gh_api_get(
            f"{prefix}/actions/runs?head_sha={expected_head}&per_page=100",
            paginated=True,
            key="workflow_runs",
        ),
        "workflow_runs",
    )
    workflow_runs: list[WorkflowRunInfo] = []
    for item in raw_workflow_runs:
        run = _as_dict(item, "workflow_run")
        workflow_runs.append({
            "path": _as_str(run.get("path")),
            "event": _as_str(run.get("event")),
            "head_sha": _as_str(run.get("head_sha")),
            "run_number": _as_int(run.get("run_number")),
            "run_attempt": _as_int(run.get("run_attempt")),
            "status": _as_str(run.get("status")),
            "conclusion": _as_optional_str(run.get("conclusion")),
        })

    return Snapshot(
        pr=pr,
        files=files,
        reviews=reviews,
        rules=rules,
        statuses=statuses,
        check_runs=check_runs,
        workflow_runs=workflow_runs,
    )


def _check_admission(
    snapshot: Snapshot, *, repository: str, expected_head: str, expected_branch: str
) -> str | None:
    pr = snapshot.pr
    if pr["state"] != "open":
        return f"PR #{pr['number']} is {pr['state']}, not open"
    if pr["draft"]:
        return f"PR #{pr['number']} is a draft"
    if pr["base_ref"] != "main" or pr["base_repo"] != repository:
        return f"PR #{pr['number']} targets {pr['base_repo']}:{pr['base_ref']}, not {repository}:main"
    if pr["head_ref"] != expected_branch or pr["head_repo"] != repository:
        return f"PR #{pr['number']} head is {pr['head_repo']}:{pr['head_ref']}, expected {repository}:{expected_branch}"
    if pr["head_sha"] != expected_head:
        return f"PR #{pr['number']} head moved from {expected_head[:7]} to {pr['head_sha'][:7]}"
    held = sorted(set(pr["labels"]) & HOLD_LABELS)
    if held:
        return f"PR #{pr['number']} carries hold label(s): {', '.join(held)}"
    if not snapshot.files:
        return f"PR #{pr['number']} has no changed files"
    for entry in snapshot.files:
        if entry["status"] not in {"modified", "added"}:
            return f"disallowed file status {entry['status']} for {entry['filename']}"
        if entry["filename"] not in ALLOWED_FILES:
            return (
                f"unexpected file outside provider model mirrors: {entry['filename']}"
            )
    latest_reviews: dict[int, str] = {}
    for review in snapshot.reviews:
        user_id = review["user_id"]
        if user_id is not None and review["state"] in {
            "APPROVED",
            "CHANGES_REQUESTED",
            "DISMISSED",
        }:
            latest_reviews[user_id] = review["state"]
    if "CHANGES_REQUESTED" in latest_reviews.values():
        return f"PR #{pr['number']} has requested changes"
    return None


def _newest_workflow_runs(
    workflow_runs: list[WorkflowRunInfo], expected_head: str
) -> dict[tuple[str, str], WorkflowRunInfo]:
    newest: dict[tuple[str, str], WorkflowRunInfo] = {}
    for run in workflow_runs:
        if run["head_sha"] != expected_head:
            continue
        key = (run["path"], run["event"])
        prev = newest.get(key)
        if prev is None or (run["run_number"], run["run_attempt"]) > (
            prev["run_number"],
            prev["run_attempt"],
        ):
            newest[key] = run
    return newest


def _newest_check_runs(
    check_runs: list[CheckRunInfo], *, trusted_only: bool = False
) -> dict[str, CheckRunInfo]:
    newest: dict[str, CheckRunInfo] = {}
    for run in check_runs:
        if trusted_only and run["app_slug"] not in TRUSTED_CHECK_APPS:
            continue
        prev = newest.get(run["name"])
        if prev is None or run["id"] > prev["id"]:
            newest[run["name"]] = run
    return newest


def _newest_status(
    statuses: list[CommitStatusInfo], context: str
) -> CommitStatusInfo | None:
    matching = [s for s in statuses if s["context"] == context]
    if not matching:
        return None
    return max(matching, key=lambda s: (s["created_at"], s["id"]))


def _evaluate_required_context(
    context: str,
    snapshot: Snapshot,
    trusted_checks: dict[str, CheckRunInfo],
    newest_workflows: dict[tuple[str, str], WorkflowRunInfo],
) -> tuple[str | None, str | None]:
    """Return `(blocked_reason, pending_reason)` for one required status context."""
    if context == "alembic-heads":
        status = _newest_status(snapshot.statuses, context)
        if status is None:
            return None, f"waiting for required status: {context}"
        if status["creator"] not in TRUSTED_STATUS_CREATORS:
            return f"untrusted status creator for {context}: {status['creator']}", None
        if status["state"] == "pending":
            return None, f"required status pending: {context}"
        if status["state"] != "success":
            return f"required status failed: {context} ({status['state']})", None
        return None, None

    if context == "all-tests":
        ci_run = newest_workflows.get((CI_WORKFLOW_PATH, "pull_request"))
        if ci_run is None:
            return None, "waiting for CI pull_request workflow run"
        if ci_run["status"] != "completed":
            return None, f"CI workflow still {ci_run['status']}"
        if ci_run["conclusion"] != "success":
            return f"CI workflow failed ({ci_run['conclusion']})", None

    check = trusted_checks.get(context)
    if check is not None:
        if check["status"] != "completed":
            return None, f"required check still {check['status']}: {context}"
        if check["conclusion"] != "success":
            return f"required check failed: {context} ({check['conclusion']})", None
        return None, None

    status = _newest_status(snapshot.statuses, context)
    if status is not None:
        if status["creator"] not in TRUSTED_STATUS_CREATORS:
            return f"untrusted status creator for {context}: {status['creator']}", None
        if status["state"] == "pending":
            return None, f"required status pending: {context}"
        if status["state"] != "success":
            return f"required status failed: {context} ({status['state']})", None
        return None, None

    return None, f"waiting for required check: {context}"


def evaluate_snapshot(
    snapshot: Snapshot,
    *,
    repository: str,
    expected_head: str,
    expected_branch: str = EXPECTED_BRANCH,
) -> EvaluationResult:
    unknown_rules = sorted({rule["type"] for rule in snapshot.rules} - KNOWN_RULES)
    if unknown_rules:
        return EvaluationResult(
            "blocked", f"unsupported branch rule(s): {', '.join(unknown_rules)}"
        )

    admission_block = _check_admission(
        snapshot,
        repository=repository,
        expected_head=expected_head,
        expected_branch=expected_branch,
    )
    if admission_block is not None:
        return EvaluationResult("blocked", admission_block)

    required_contexts = set(CORE_REQUIRED_CHECKS)
    for rule in snapshot.rules:
        if rule["type"] == "required_status_checks":
            required_contexts.update(c for c in rule["required_contexts"] if c)

    newest_workflows = _newest_workflow_runs(snapshot.workflow_runs, expected_head)
    newest_checks = _newest_check_runs(snapshot.check_runs, trusted_only=False)
    trusted_checks = _newest_check_runs(snapshot.check_runs, trusted_only=True)

    pending: str | None = None

    for (path, _event), run in sorted(newest_workflows.items()):
        if run["status"] != "completed":
            pending = pending or f"workflow still {run['status']}: {path}"
        elif run["conclusion"] in FAILED_CONCLUSIONS:
            return EvaluationResult(
                "blocked", f"workflow failed: {path} ({run['conclusion']})"
            )

    for name, check in sorted(newest_checks.items()):
        if check["status"] != "completed":
            pending = pending or f"check still {check['status']}: {name}"
        elif check["conclusion"] in FAILED_CONCLUSIONS:
            return EvaluationResult(
                "blocked", f"check failed: {name} ({check['conclusion']})"
            )

    for context in sorted(required_contexts):
        blocked, ctx_pending = _evaluate_required_context(
            context, snapshot, trusted_checks, newest_workflows
        )
        if blocked is not None:
            return EvaluationResult("blocked", blocked)
        if ctx_pending is not None:
            pending = pending or ctx_pending

    if snapshot.pr["mergeable"] is False:
        return EvaluationResult("blocked", "PR has a merge conflict")
    if snapshot.pr["mergeable"] is None:
        pending = pending or "mergeability still computing"

    if pending is not None:
        return EvaluationResult("pending", pending)
    return EvaluationResult("ready", "all checks and guards passed")


def wait_until_ready(
    collect_fn: Callable[[], Snapshot],
    *,
    repository: str,
    expected_head: str,
    expected_branch: str = EXPECTED_BRANCH,
    timeout_seconds: float = 1200.0,
    poll_interval_seconds: float = 15.0,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> EvaluationResult:
    deadline = monotonic() + timeout_seconds
    last_reason = "no evaluation completed"
    while True:
        try:
            snapshot = collect_fn()
        except GitHubApiError as error:
            last_reason = str(error)
            remaining = deadline - monotonic()
            if remaining <= 0:
                return EvaluationResult("pending", f"timed out: {last_reason}")
            print(f"Transient GitHub read error ({last_reason}); retrying...")
            sleep(min(poll_interval_seconds, remaining))
            continue

        result = evaluate_snapshot(
            snapshot,
            repository=repository,
            expected_head=expected_head,
            expected_branch=expected_branch,
        )
        if result.state != "pending":
            return result
        last_reason = result.reason
        remaining = deadline - monotonic()
        if remaining <= 0:
            return EvaluationResult("pending", f"timed out: {last_reason}")
        print(f"Waiting: {result.reason}")
        sleep(min(poll_interval_seconds, remaining))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--wait",
        action="store_true",
        help="Poll until checks pass and the PR is ready to merge.",
    )
    mode.add_argument(
        "--merge",
        action="store_true",
        help="Re-verify PR readiness and merge at the exact head SHA using MERGE_TOKEN.",
    )
    parser.add_argument("--repository", required=True)
    parser.add_argument("--pr", required=True, type=int)
    parser.add_argument("--head", required=True)
    parser.add_argument("--branch", default=EXPECTED_BRANCH)
    parser.add_argument("--timeout-seconds", type=float, default=1200.0)
    parser.add_argument("--poll-interval-seconds", type=float, default=15.0)
    args = parser.parse_args()

    def collect_fn() -> Snapshot:
        return collect_snapshot(args.repository, args.pr, args.head)

    timeout = args.timeout_seconds if args.wait else min(args.timeout_seconds, 60.0)
    poll = (
        args.poll_interval_seconds
        if args.wait
        else min(args.poll_interval_seconds, 5.0)
    )

    result = wait_until_ready(
        collect_fn,
        repository=args.repository,
        expected_head=args.head,
        expected_branch=args.branch,
        timeout_seconds=timeout,
        poll_interval_seconds=poll,
    )
    print(f"PR #{args.pr} ({args.head[:7]}): {result.state} - {result.reason}")
    if result.state != "ready":
        return 1

    if args.wait:
        return 0

    merge_token = os.environ.get("MERGE_TOKEN", "")
    if not merge_token:
        print("MERGE_TOKEN is not set", file=sys.stderr)
        return 1

    code, output = gh_api_merge(args.repository, args.pr, args.head, merge_token)
    print(f"merge exit {code}: {output[:500]}")
    return 0 if code == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
