"""Exercise the required CI check with failed prerequisites and skipped tests."""

import re
import subprocess
from pathlib import Path

import pytest
import yaml


@pytest.mark.parametrize(
    "prerequisite",
    [
        "prepare",
        "detect-changes",
        "build-ci-container",
        "build-main-container",
        "build-devcontainer",
    ],
)
@pytest.mark.parametrize("result", ["failure", "cancelled"])
def test_required_check_rejects_failed_prerequisite(
    prerequisite: str, result: str
) -> None:
    """A failed build must fail the check even when every test is skipped."""
    assert _run_required_check({prerequisite: result}) == 1


def test_required_check_allows_intentionally_skipped_jobs() -> None:
    """Documentation changes may skip all builds and tests."""
    assert _run_required_check({"prepare": "success", "detect-changes": "success"}) == 0


def test_required_check_accepts_successful_jobs() -> None:
    """Passing prerequisites and tests allow merging."""
    workflow = yaml.safe_load(
        Path(".github/workflows/ci-with-devcontainer.yml").read_text(encoding="utf-8")
    )
    results = {name: "success" for name in workflow["jobs"] if name != "all-tests"}
    assert _run_required_check(results) == 0


def test_detect_changes_covers_non_python_runtime_and_test_inputs() -> None:
    """Runtime YAML, templates, pytest config, runner scripts, and cassettes must trigger tests."""
    workflow = yaml.safe_load(
        Path(".github/workflows/ci-with-devcontainer.yml").read_text(encoding="utf-8")
    )
    detect_steps = workflow["jobs"]["detect-changes"]["steps"]
    filter_step = next(step for step in detect_steps if step.get("id") == "filter")
    filters = yaml.safe_load(filter_step["with"]["filters"])

    assert {
        "defaults.yaml",
        "prompts.yaml",
        "pytest.ini",
        "scripts/run_pytest_*.py",
        "scripts/memory_gate.py",
        "src/family_assistant/templates/**",
        "src/family_assistant/skills/**",
    } <= set(filters["backend_source"])
    assert {
        "tests/**/*.py",
        "tests/data/**",
        "tests/fixtures/**",
        "tests/cassettes/**",
    } <= set(filters["backend_tests_unit"])
    assert "src/family_assistant/templates/**" in filters["web_api"]


def test_backend_jobs_always_upload_compact_reports_and_joblogs() -> None:
    """Passing backend runs must retain compact JSON reports and shard joblogs."""
    workflow = yaml.safe_load(
        Path(".github/workflows/ci-with-devcontainer.yml").read_text(encoding="utf-8")
    )
    for job_name in ("test-backend", "test-backend-postgres"):
        upload_step = next(
            step
            for step in workflow["jobs"][job_name]["steps"]
            if step["name"].startswith("Upload backend test results")
        )
        assert upload_step["if"] == "always()"
        upload_path = upload_step["with"]["path"]
        assert ".pytest-adaptive/joblog.tsv" in upload_path
        assert "report.json" in upload_path


def _run_required_check(results: dict[str, str]) -> int:
    workflow = yaml.safe_load(
        Path(".github/workflows/ci-with-devcontainer.yml").read_text(encoding="utf-8")
    )
    job = workflow["jobs"]["all-tests"]
    assert job["if"] == "always()"
    script = re.sub(
        r"\$\{\{ needs\.([\w-]+)\.result }}",
        lambda match: results.get(match[1], "skipped"),
        job["steps"][0]["run"],
    )
    completed = subprocess.run(
        ["bash", "-eu", "-c", script],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert completed.returncode in {0, 1}, completed.stderr
    return completed.returncode
