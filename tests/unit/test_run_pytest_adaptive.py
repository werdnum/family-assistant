"""Tests for the adaptive pytest runner."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from types import ModuleType


def _load_runner_module() -> ModuleType:
    script_path = Path(__file__).parents[2] / "scripts" / "run_pytest_adaptive.py"
    spec = importlib.util.spec_from_file_location("run_pytest_adaptive", script_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load {script_path}")

    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_default_jobs_follow_the_machines_cpu_count() -> None:
    runner = _load_runner_module()

    assert runner._default_jobs(4) == "6"
    assert runner._default_jobs(16) == "18"


def test_a_cgroup_cpu_quota_caps_the_cpus_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A two-CPU container on a large node must not be sized for the node."""
    runner = _load_runner_module()
    monkeypatch.setattr(runner.os, "process_cpu_count", lambda: 64)
    (tmp_path / "cpu.max").write_text("200000 100000\n")

    assert runner._available_cpus(tmp_path) == 2


@pytest.mark.parametrize(
    "cpu_max", ["max 100000\n", None], ids=["no-quota", "no-cgroup-file"]
)
def test_without_a_cgroup_quota_the_process_cpu_count_stands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cpu_max: str | None
) -> None:
    runner = _load_runner_module()
    monkeypatch.setattr(runner.os, "process_cpu_count", lambda: 4)
    if cpu_max is not None:
        (tmp_path / "cpu.max").write_text(cpu_max)

    assert runner._available_cpus(tmp_path) == 4


def test_sanitize_pytest_args_strips_quiet_from_compact_fail_fast() -> None:
    runner = _load_runner_module()

    assert runner._sanitize_pytest_args(["--db", "postgres", "-xq"]) == [
        "--db",
        "postgres",
        "-x",
    ]


def test_adaptive_collection_defaults_to_tests_without_explicit_selector() -> None:
    runner = _load_runner_module()

    assert runner._with_default_collection_selector([
        "--db",
        "sqlite",
        "-m",
        "not playwright",
        "--timeout=300",
    ]) == ["--db", "sqlite", "-m", "not playwright", "--timeout=300", "tests"]


def test_adaptive_collection_preserves_explicit_path_selector() -> None:
    runner = _load_runner_module()

    assert runner._with_default_collection_selector([
        "--db",
        "sqlite",
        "tests/unit/test_run_pytest_adaptive.py",
    ]) == ["--db", "sqlite", "tests/unit/test_run_pytest_adaptive.py"]


def test_batches_keep_module_fixtures_together_and_preserve_all_nodeids() -> None:
    runner = _load_runner_module()
    nodeids = [
        "tests/test_a.py::test_one[sqlite]",
        "tests/test_a.py::test_one[postgres]",
        "tests/test_b.py::test_two",
        "tests/test_b.py::test_three",
        "tests/test_b.py::test_four",
        "tests/test_c.py::test_five",
    ]

    batches = runner._batch_nodeids(nodeids, 2)

    assert batches == [nodeids[:2], nodeids[2:5], nodeids[5:]]
    assert [nodeid for batch in batches for nodeid in batch] == nodeids


def test_batches_combine_small_modules() -> None:
    runner = _load_runner_module()
    nodeids = [f"tests/test_{index}.py::test_case" for index in range(5)]

    assert runner._batch_nodeids(nodeids, 3) == [nodeids[:3], nodeids[3:]]


def test_batches_empty_collection() -> None:
    runner = _load_runner_module()

    assert runner._batch_nodeids([], 25) == []


@pytest.mark.parametrize("fails", [False, True])
def test_shard_manifest_executes_exact_selection_and_propagates_failure(
    tmp_path: Path, fails: bool
) -> None:
    runner = _load_runner_module()
    test_module = tmp_path / "test_example.py"
    test_module.write_text(
        "import pytest\n"
        "@pytest.mark.parametrize('value', ['spaces and :: delimiters'])\n"
        f"def test_selected(value):\n    assert {not fails}\n"
        "def test_unselected():\n    assert False\n",
        encoding="utf-8",
    )
    nodeid = f"{test_module}::test_selected[spaces and :: delimiters]"
    nodeids_file = tmp_path / "nodeids.txt"
    nodeids_file.write_text(nodeid + "\n", encoding="utf-8")
    manifests = runner._write_shard_manifests(nodeids_file, 25, tmp_path)
    manifest = manifests.read_text(encoding="utf-8").strip()
    environment = os.environ.copy()
    environment["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    environment["PYTEST_ADAPTIVE_BASE_COMMAND"] = json.dumps([
        sys.executable,
        "-m",
        "pytest",
        "-q",
    ])
    environment.pop("PYTEST_ADAPTIVE_SHARD_REPORT_DIR", None)
    environment.pop("PYTEST_ADDOPTS", None)
    script = Path(__file__).parents[2] / "scripts" / "run_pytest_shard.py"

    result = subprocess.run(
        [sys.executable, str(script), "--adaptive-manifest", manifest],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == int(fails), result.stdout + result.stderr
    assert ("1 failed" if fails else "1 passed") in result.stdout


def test_browser_batches_remain_small_in_a_large_mixed_collection() -> None:
    runner = _load_runner_module()
    backend = [f"tests/test_mixed.py::test_backend[{index}]" for index in range(160)]
    browser = [f"tests/test_mixed.py::test_browser[{index}]" for index in range(60)]
    other_backend = ["tests/test_playwright_name_only.py::test_backend"]
    nodeids = backend + browser + other_backend

    batches = runner._batch_nodeids(nodeids, 150, set(browser))

    assert batches == [
        browser[:25],
        browser[25:50],
        browser[50:],
        backend,
        other_backend,
    ]
    assert sorted(nodeid for batch in batches for nodeid in batch) == sorted(nodeids)


def test_browser_batches_respect_a_smaller_explicit_target() -> None:
    runner = _load_runner_module()
    nodeids = [f"tests/test_browser.py::test_case[{index}]" for index in range(5)]

    assert runner._batch_nodeids(nodeids, 2, set(nodeids)) == [
        nodeids[:2],
        nodeids[2:4],
        nodeids[4:],
    ]


def test_merge_summary_records_wall_duration_separately_from_shard_sum() -> None:
    runner = _load_runner_module()
    merged = runner._merge_summary(
        [
            {"duration": 12.5, "summary": {"passed": 2}, "tests": [{"nodeid": "a"}]},
            {"duration": 15.0, "summary": {"passed": 3}, "tests": [{"nodeid": "b"}]},
        ],
        exit_code=0,
        wall_duration=16.25,
    )

    assert merged["duration"] == 27.5
    assert merged["wall_duration"] == 16.25
    assert merged["summary"] == {"passed": 5}
    assert merged["tests"] == [{"nodeid": "a"}, {"nodeid": "b"}]


NODEID = "tests/test_sample.py::test_ok"

JOBLOG = "Seq\tHost\tStarttime\tJobRuntime\n"

FAKE_PYTEST = f"""#!{sys.executable}
import json, sys
from pathlib import Path

prefix = "--adaptive-nodeids-file="
report = next(arg for arg in sys.argv if arg.startswith(prefix))
Path(report.removeprefix(prefix)).write_text(
    json.dumps({{"nodeids": ["{NODEID}"], "playwright_nodeids": []}})
)
"""

FAKE_PARALLEL = f"""#!{sys.executable}
import json, os, sys
from pathlib import Path

args = sys.argv
with Path(args[args.index("--joblog") + 1]).open("x") as joblog:
    joblog.write("Seq\\tHost\\tStarttime\\tJobRuntime\\n")
manifests = Path(args[-1]).read_text().splitlines()
nodeids = [nodeid for path in manifests for nodeid in json.loads(Path(path).read_text())]
reports = Path(os.environ["PYTEST_ADAPTIVE_SHARD_REPORT_DIR"])
(reports / "shard-0.json").write_text(
    json.dumps({{"summary": {{"passed": len(nodeids)}}, "tests": nodeids}})
)
"""


@pytest.fixture
def fake_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A throwaway checkout, so no cleanup under test can reach the real one."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "sentinel.txt").write_text("keep")
    for name, source, variable in (
        ("pytest", FAKE_PYTEST, "PYTEST_BIN"),
        ("parallel", FAKE_PARALLEL, "GNU_PARALLEL"),
    ):
        executable = tmp_path / name
        executable.write_text(source)
        executable.chmod(0o755)
        monkeypatch.setenv(variable, str(executable))
    monkeypatch.setattr(sys, "argv", ["runner", "--json-report-file=.report.json"])
    return repo


def _runner_for(repo: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    runner = _load_runner_module()
    monkeypatch.setattr(runner, "_repo_root", lambda: repo)
    return runner


@pytest.mark.parametrize("configured", [None, "", ".", "src", "../unrelated"])
def test_repeated_runs_only_replace_the_job_log(
    fake_repo: Path, monkeypatch: pytest.MonkeyPatch, configured: str | None
) -> None:
    """No environment setting may aim the cleanup outside the work directory."""
    runner = _runner_for(fake_repo, monkeypatch)
    if configured is None:
        monkeypatch.delenv("PYTEST_ADAPTIVE_DIR", raising=False)
    else:
        monkeypatch.setenv("PYTEST_ADAPTIVE_DIR", configured)
    work_dir = fake_repo / ".pytest-adaptive"
    sentinels = [
        fake_repo / "sentinel.txt",
        fake_repo / "results" / "sentinel.txt",
        fake_repo / "src" / "sentinel.txt",
        fake_repo.parent / "unrelated" / "sentinel.txt",
        work_dir / "sentinel.txt",
    ]
    for sentinel in sentinels:
        sentinel.parent.mkdir(exist_ok=True)
        sentinel.write_text("keep")

    for _ in range(3):
        assert runner.main() == 0

    assert [sentinel.read_text() for sentinel in sentinels] == ["keep"] * 5
    assert (work_dir / "joblog.tsv").read_text() == JOBLOG
    assert {entry.name for entry in work_dir.iterdir()} == {
        "joblog.tsv",
        "lock",
        "sentinel.txt",
    }
    report = json.loads((fake_repo / ".report.json").read_text())
    assert report["summary"] == {"passed": 1}
    assert report["tests"] == [NODEID]


def test_a_symlinked_work_directory_is_refused(
    fake_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = _runner_for(fake_repo, monkeypatch)
    target = fake_repo.parent / "target"
    (target / "results").mkdir(parents=True)
    (target / "results" / "sentinel.txt").write_text("keep")
    (fake_repo / ".pytest-adaptive").symlink_to(target)

    with pytest.raises(SystemExit, match="symlink"):
        runner.main()

    assert (target / "results" / "sentinel.txt").read_text() == "keep"


@pytest.mark.parametrize("kind", ["directory", "file", "symlink"])
def test_a_job_log_path_holding_something_else_is_refused(
    fake_repo: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """The name alone does not make an entry the runner's to delete."""
    runner = _runner_for(fake_repo, monkeypatch)
    joblog = fake_repo / ".pytest-adaptive" / "joblog.tsv"
    joblog.parent.mkdir()
    sentinel = joblog
    if kind == "directory":
        joblog.mkdir()
        sentinel = joblog / "keep.txt"
    elif kind == "symlink":
        sentinel = fake_repo.parent / "target.tsv"
        joblog.symlink_to(sentinel)
    content = JOBLOG if kind == "symlink" else "keep"
    sentinel.write_text(content)

    for _ in range(2):
        with pytest.raises(SystemExit, match="not a GNU Parallel job log"):
            runner.main()

    assert sentinel.read_text() == content
    assert joblog.is_symlink() == (kind == "symlink")


def test_user_files_under_the_runners_scratch_names_survive_repeated_runs(
    fake_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = _runner_for(fake_repo, monkeypatch)
    work_dir = fake_repo / ".pytest-adaptive"
    sentinels = [
        work_dir / name
        for name in (
            "json-reports/shard-0.json",
            "lock",
            "memory-gate-state.json",
            "nodeids.json",
            "nodeids.txt/keep.txt",
            "results/keep.txt",
            "shards/shard-0.json",
            "shards.txt",
        )
    ]
    for sentinel in sentinels:
        sentinel.parent.mkdir(parents=True, exist_ok=True)
        sentinel.write_text("keep")

    for _ in range(2):
        assert runner.main() == 0

    assert [sentinel.read_text() for sentinel in sentinels] == ["keep"] * 8


def test_a_concurrent_run_is_refused_and_leaves_the_first_runs_output(
    fake_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = _runner_for(fake_repo, monkeypatch)

    with runner._claimed_joblog() as joblog:
        joblog.write_text(JOBLOG)
        with pytest.raises(SystemExit, match="Another adaptive pytest run"):
            runner.main()
        assert joblog.read_text() == JOBLOG

    assert runner.main() == 0
