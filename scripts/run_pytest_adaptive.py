#!/usr/bin/env python3
"""Run pytest shards through GNU Parallel with live load and memory gates."""

from __future__ import annotations

import contextlib
import fcntl
import json
import math
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Generator
from pathlib import Path
from typing import cast

PYTEST_EXIT_NO_TESTS_COLLECTED = 5
DEFAULT_COLLECTION_SELECTOR = "tests"
WORK_DIR_NAME = ".pytest-adaptive"
JOBLOG_NAME = "joblog.tsv"
# How GNU Parallel starts every job log, which is how a run knows one from a user's file.
JOBLOG_HEADER = b"Seq\tHost\tStarttime\t"
JsonObject = dict[str, object]

OPTION_TAKES_VALUE = {
    "--basetemp",
    "--browser",
    "--db",
    "--ignore",
    "--ignore-glob",
    "--maxfail",
    "--record-mode",
    "--rootdir",
    "--tb",
    "--timeout",
    "-k",
    "-m",
    "-o",
}


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _pytest_bin() -> str:
    configured = os.environ.get("PYTEST_BIN")
    if configured:
        return configured
    return str(_repo_root() / ".venv" / "bin" / "pytest")


def _parallel_bin() -> str:
    configured = os.environ.get("GNU_PARALLEL")
    if configured:
        return configured

    discovered = shutil.which("parallel")
    if discovered is None:
        raise RuntimeError(
            "GNU Parallel is required for PYTEST_RUNNER=adaptive. "
            "Install 'parallel' or set GNU_PARALLEL=/path/to/parallel."
        )
    return discovered


def _sanitize_pytest_args(args: list[str]) -> list[str]:
    """Remove options that are unsafe or counterproductive inside shards."""
    sanitized: list[str] = []
    skip_next = False

    for arg in args:
        if skip_next:
            skip_next = False
            continue

        sanitized_arg = arg
        if arg.startswith("-") and not arg.startswith("--") and len(arg) > 2:
            compact_flags = arg[1:]
            if set(compact_flags) <= {"q", "x"}:
                compact_flags = compact_flags.replace("q", "")
                if not compact_flags:
                    continue
                sanitized_arg = f"-{compact_flags}"

        if sanitized_arg in {
            "--disable-warnings",
            "--json-report",
            "--json-report-file",
            "--quiet",
            "--tb",
            "-n",
            "-q",
            "--numprocesses",
        }:
            if sanitized_arg in {"--json-report-file", "--tb", "-n", "--numprocesses"}:
                skip_next = True
            continue
        if sanitized_arg.startswith("--json-report-file="):
            continue
        if sanitized_arg.startswith("--tb="):
            continue
        if sanitized_arg.startswith("--numprocesses="):
            continue
        if sanitized_arg.startswith("-n") and sanitized_arg != "-n0":
            continue
        sanitized.append(sanitized_arg)

    return sanitized


def _json_report_file(args: list[str]) -> Path | None:
    skip_next = False

    for index, arg in enumerate(args):
        if skip_next:
            skip_next = False
            continue
        if arg == "--json-report-file":
            if index + 1 < len(args):
                return Path(args[index + 1])
            return None
        if arg.startswith("--json-report-file="):
            return Path(arg.removeprefix("--json-report-file="))
        if arg in {"--tb", "-n", "--numprocesses"}:
            skip_next = True

    return None


def _strip_collection_selectors(args: list[str]) -> list[str]:
    """Keep pytest options for shard runs, but drop paths/nodeids already scheduled."""
    shard_args: list[str] = []
    skip_next = False

    for arg in args:
        if skip_next:
            shard_args.append(arg)
            skip_next = False
            continue

        if arg in OPTION_TAKES_VALUE:
            shard_args.append(arg)
            skip_next = True
            continue
        if arg.startswith("-"):
            shard_args.append(arg)

    return shard_args


def _has_collection_selector(args: list[str]) -> bool:
    """Return true when pytest args include an explicit path or nodeid selector."""
    skip_next = False

    for arg in args:
        if skip_next:
            skip_next = False
            continue
        if arg == "--":
            return True
        if arg in OPTION_TAKES_VALUE:
            skip_next = True
            continue
        if arg.startswith("-"):
            continue
        return True

    return False


def _with_default_collection_selector(args: list[str]) -> list[str]:
    """Ensure pytest loads tests/conftest.py when no selectors were provided."""
    if _has_collection_selector(args):
        return args
    return [*args, DEFAULT_COLLECTION_SELECTOR]


def _collect_nodeids(
    pytest_bin: str, pytest_args: list[str], nodeids_file: Path
) -> int:
    collect_report = nodeids_file.with_suffix(".json")
    command = [
        pytest_bin,
        "--collect-only",
        f"--adaptive-nodeids-file={collect_report}",
        "-q",
        "-n0",
        *pytest_args,
    ]
    print("Collecting pytest nodeids for adaptive scheduling...")
    result = subprocess.run(
        command,
        check=False,
        cwd=_repo_root(),
        stderr=subprocess.STDOUT,
        stdout=subprocess.PIPE,
        text=True,
    )

    if result.returncode not in {0, PYTEST_EXIT_NO_TESTS_COLLECTED}:
        print(result.stdout, end="")
        return result.returncode

    collection = json.loads(collect_report.read_text(encoding="utf-8"))
    nodeids = collection["nodeids"]
    nodeids_file.write_text(
        "\n".join(nodeids) + ("\n" if nodeids else ""),
        encoding="utf-8",
    )
    print(f"Collected {len(nodeids)} pytest nodeids.")
    return 0


def _batch_nodeids(
    nodeids: list[str], batch_size: int, playwright_nodeids: set[str] | None = None
) -> list[list[str]]:
    """Amortize backend setup while keeping slow browser work parallelizable."""
    if batch_size < 1:
        raise ValueError("PYTEST_ADAPTIVE_BATCH_SIZE must be positive")
    browser_ids = playwright_nodeids or set()
    browser_nodeids = [nodeid for nodeid in nodeids if nodeid in browser_ids]
    modules: dict[str, list[str]] = {}
    for nodeid in nodeids:
        if nodeid not in browser_ids:
            modules.setdefault(nodeid.split("::", 1)[0], []).append(nodeid)

    # Browser tests are substantially slower per nodeid. Start them first and cap
    # their batches even when a single module exceeds the normal backend target.
    browser_batch_size = min(batch_size, 25)
    batches = [
        browser_nodeids[index : index + browser_batch_size]
        for index in range(0, len(browser_nodeids), browser_batch_size)
    ]
    current: list[str] = []
    for module_nodeids in modules.values():
        if current and len(current) + len(module_nodeids) > batch_size:
            batches.append(current)
            current = []
        current.extend(module_nodeids)
    if current:
        batches.append(current)
    return batches


def _write_shard_manifests(
    nodeids_file: Path,
    batch_size: int,
    work_dir: Path,
    playwright_nodeids: set[str] | None = None,
) -> Path:
    nodeids = nodeids_file.read_text(encoding="utf-8").splitlines()
    batches = _batch_nodeids(nodeids, batch_size, playwright_nodeids)
    manifests_dir = work_dir / "shards"
    manifests_dir.mkdir()
    manifest_paths: list[str] = []
    for index, batch in enumerate(batches):
        manifest = manifests_dir / f"shard-{index}.json"
        manifest.write_text(json.dumps(batch), encoding="utf-8")
        manifest_paths.append(str(manifest))
    shards_file = work_dir / "shards.txt"
    shards_file.write_text("\n".join(manifest_paths) + "\n", encoding="utf-8")
    print(f"Packed {len(nodeids)} nodeids into {len(batches)} shards.")
    return shards_file


def _merge_summary(
    reports: list[JsonObject],
    exit_code: int,
    wall_duration: float | None = None,
) -> JsonObject:
    merged_summary: dict[str, int] = {}
    tests: list[object] = []
    warnings: list[object] = []
    first_report: JsonObject | None = None

    for report in reports:
        if first_report is None:
            first_report = report
        summary = report.get("summary", {})
        if isinstance(summary, dict):
            for key, value in summary.items():
                if isinstance(value, int):
                    merged_summary[key] = merged_summary.get(key, 0) + value
        report_tests = report.get("tests", [])
        if isinstance(report_tests, list):
            tests.extend(report_tests)
        report_warnings = report.get("warnings", [])
        if isinstance(report_warnings, list):
            warnings.extend(report_warnings)

    duration = 0.0
    for report in reports:
        report_duration = report.get("duration", 0)
        if isinstance(report_duration, int | float):
            duration += report_duration

    merged: JsonObject = {
        "created": time.time(),
        "duration": duration,
        "exitcode": exit_code,
        "root": first_report.get("root") if first_report else str(_repo_root()),
        "environment": first_report.get("environment", {}) if first_report else {},
        "summary": merged_summary,
        "tests": tests,
        "warnings": warnings,
    }
    if wall_duration is not None:
        merged["wall_duration"] = wall_duration
    return merged


def _write_merged_json_report(
    report_file: Path,
    shard_reports_dir: Path,
    exit_code: int,
    wall_duration: float | None = None,
) -> None:
    reports: list[JsonObject] = []
    for shard_report_file in sorted(shard_reports_dir.glob("shard-*.json")):
        report = json.loads(shard_report_file.read_text(encoding="utf-8"))
        if isinstance(report, dict):
            reports.append(cast("JsonObject", report))

    if not report_file.is_absolute():
        report_file = _repo_root() / report_file
    report_file.parent.mkdir(parents=True, exist_ok=True)
    report_file.write_text(
        json.dumps(
            _merge_summary(reports, exit_code, wall_duration=wall_duration), indent=2
        )
        + "\n",
        encoding="utf-8",
    )


def _cgroup_cpu_quota(cgroup_path: Path = Path("/sys/fs/cgroup")) -> float | None:
    """CPUs this container may use under cgroup v2, or None when unlimited."""
    try:
        quota, period = (cgroup_path / "cpu.max").read_text().split()
    except OSError, ValueError:
        return None
    if quota == "max":
        return None
    return int(quota) / int(period)


def _available_cpus(cgroup_path: Path = Path("/sys/fs/cgroup")) -> int:
    """CPUs this process can actually use.

    `os.cpu_count()` is the machine's. A container on a large node may be
    pinned to a few of them, or limited by a quota that leaves the count
    untouched, as the Kubernetes dev pod's two-CPU limit does.
    """
    cpus = os.process_cpu_count() or 4
    quota = _cgroup_cpu_quota(cgroup_path)
    if quota is not None:
        cpus = min(cpus, max(1, math.ceil(quota)))
    return cpus


def _default_jobs(cpu_count: int | None = None) -> str:
    """Concurrent shards for this machine: its usable CPUs plus two.

    Shards are CPU-bound with some waiting on a database or a browser, so a
    little more than one per CPU keeps the machine busy. Past that each shard
    slows the others down: on a 4-CPU CI runner, 12 shards did twice the total
    work of 6 on PostgreSQL and finished later. The load and memory gates only
    delay shard starts; they cannot undo having too many.
    """
    cpus = cpu_count if cpu_count is not None else _available_cpus()
    return str(cpus + 2)


def _remove_previous_joblog(joblog: Path) -> None:
    """Delete the last run's job log, or refuse if something else has its name."""
    if not joblog.is_symlink() and not joblog.exists():
        return
    if joblog.is_file() and not joblog.is_symlink():
        with joblog.open("rb") as existing:
            start = existing.read(len(JOBLOG_HEADER))
        if start in {b"", JOBLOG_HEADER}:
            joblog.unlink()
            return
    raise SystemExit(
        f"Refusing to replace {joblog}: it is not a GNU Parallel job log. "
        "Move it elsewhere and run again."
    )


@contextlib.contextmanager
def _claimed_joblog() -> Generator[Path]:
    """Hold the checkout's job log path for one run.

    The job log is the only thing a run leaves in the work directory, and the only
    thing the next run deletes there. The lock keeps a second run in this checkout
    from deleting the log of one still in progress.
    """
    work_dir = _repo_root() / WORK_DIR_NAME
    if work_dir.is_symlink():
        raise SystemExit(f"Refusing to use {work_dir}: it is a symlink.")
    work_dir.mkdir(exist_ok=True)

    with (work_dir / "lock").open("a", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit(
                f"Another adaptive pytest run is using {work_dir}. "
                "Wait for it to finish, or run from a separate worktree."
            ) from None

        joblog = work_dir / JOBLOG_NAME
        _remove_previous_joblog(joblog)
        yield joblog


def _run(joblog: Path, scratch_dir: Path) -> int:
    pytest_bin = _pytest_bin()
    parallel_bin = _parallel_bin()
    json_report_file = _json_report_file(sys.argv[1:])
    pytest_args = _sanitize_pytest_args(sys.argv[1:])
    collection_pytest_args = _with_default_collection_selector(pytest_args)
    shard_pytest_args = _strip_collection_selectors(pytest_args)

    nodeids_file = scratch_dir / "nodeids.txt"
    collect_exit = _collect_nodeids(pytest_bin, collection_pytest_args, nodeids_file)
    if collect_exit != 0:
        return collect_exit

    if nodeids_file.stat().st_size == 0:
        print("No pytest nodeids collected.")
        return PYTEST_EXIT_NO_TESTS_COLLECTED

    jobs = os.environ.get("PYTEST_ADAPTIVE_JOBS", _default_jobs())
    nodeid_count = len(nodeids_file.read_text(encoding="utf-8").splitlines())
    # Leave several scheduling waves for load balancing, without restarting pytest
    # hundreds of times for a large suite. GNU Parallel also accepts nonnumeric jobs.
    default_batch_size = max(
        25,
        math.ceil(nodeid_count / (max(1, int(jobs)) * 4)) if jobs.isdecimal() else 25,
    )
    batch_size = int(os.environ.get("PYTEST_ADAPTIVE_BATCH_SIZE", default_batch_size))
    collection = json.loads(
        nodeids_file.with_suffix(".json").read_text(encoding="utf-8")
    )
    shards_file = _write_shard_manifests(
        nodeids_file, batch_size, scratch_dir, set(collection["playwright_nodeids"])
    )
    load_limit = os.environ.get("PYTEST_ADAPTIVE_LOAD", "100%")
    # Unset leaves the default to memory_gate.py, which picks one per platform.
    mem_threshold = os.environ.get("PYTEST_ADAPTIVE_MEM_THRESHOLD")
    delay = os.environ.get("PYTEST_ADAPTIVE_DELAY", "0.2")
    shard_reports_dir = scratch_dir / "json-reports"

    base_command = [
        pytest_bin,
        "-q",
        "--tb=short",
        "--disable-warnings",
        "-n0",
        *shard_pytest_args,
    ]
    env = os.environ.copy()
    env["PYTEST_ADAPTIVE_BASE_COMMAND"] = json.dumps(base_command)
    env.setdefault(
        "PYTEST_ADAPTIVE_GATE_STATE", str(scratch_dir / "memory-gate-state.json")
    )
    if json_report_file is not None:
        shard_reports_dir.mkdir()
        env["PYTEST_ADAPTIVE_SHARD_REPORT_DIR"] = str(shard_reports_dir)

    limit_command = " ".join([
        shlex.quote(sys.executable),
        shlex.quote(str(_repo_root() / "scripts" / "memory_gate.py")),
        *([shlex.quote(mem_threshold)] if mem_threshold else []),
    ])
    shard_runner = _repo_root() / "scripts" / "run_pytest_shard.py"
    command = [
        parallel_bin,
        "--will-cite",
        "--delimiter",
        "\n",
        "-N",
        "1",
        "--jobs",
        jobs,
        "--load",
        load_limit,
        "--limit",
        limit_command,
        "--delay",
        delay,
        "--joblog",
        str(joblog),
        "--line-buffer",
        shlex.quote(sys.executable),
        shlex.quote(str(shard_runner)),
        "--adaptive-manifest",
        "{}",
        "::::",
        str(shards_file),
    ]

    print(
        "Running adaptive pytest: "
        f"batch_size={batch_size}, jobs={jobs}, load={load_limit}, "
        f"mem_threshold={mem_threshold or 'platform default'}, delay={delay}"
    )
    run_start = time.monotonic()
    result = subprocess.run(command, check=False, cwd=_repo_root(), env=env)
    wall_duration = time.monotonic() - run_start
    if json_report_file is not None:
        _write_merged_json_report(
            json_report_file,
            shard_reports_dir,
            result.returncode,
            wall_duration=wall_duration,
        )
    return result.returncode


def main() -> int:
    # Everything but the job log goes in a directory created for this run alone, so
    # removing it afterwards cannot take anything that was there before.
    with (
        _claimed_joblog() as joblog,
        tempfile.TemporaryDirectory(prefix="pytest-adaptive-") as scratch_dir,
    ):
        return _run(joblog, Path(scratch_dir))


if __name__ == "__main__":
    raise SystemExit(main())
