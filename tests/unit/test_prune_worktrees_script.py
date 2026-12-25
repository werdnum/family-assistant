"""scripts/prune-worktrees.sh removes a worktree only when it is known to be idle.

Every test runs the script in a throwaway repository, with its own HOME and deps
directory, a local bare repository as origin and a fake `gh`.
"""

import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "prune-worktrees.sh"
HOUR = 3600

FAKE_GH = """#!/bin/bash
case "$1" in
repo) echo example/disposable ;;
pr)
    [ -z "${FAKE_GH_TOUCH:-}" ] || touch "$FAKE_GH_TOUCH"
    printf '%s\\n' "${FAKE_PR_STATES:-}"
    ;;
*) exit 1 ;;
esac
"""

# Fails the git call whose arguments contain FAKE_GIT_FAIL; runs any other.
FAKE_GIT = """#!/bin/bash
if [ -n "${{FAKE_GIT_FAIL:-}}" ] && [[ " $* " == *" $FAKE_GIT_FAIL "* ]]; then
    echo "fatal: simulated failure" >&2
    exit 128
fi
exec "{git}" "$@"
"""


@dataclass
class Sandbox:
    root: Path
    env: dict[str, str]

    @property
    def main(self) -> Path:
        return self.root / "main"

    @property
    def deps(self) -> Path:
        return self.root / "deps"

    def git(self, *args: str, cwd: Path | None = None, hours_ago: float = 0) -> str:
        when = f"@{int(time.time() - hours_ago * HOUR)} +0000"
        return subprocess.run(
            ["git", *args],
            cwd=cwd or self.main,
            env=self.env | {"GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when},
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    def add_worktree(self, name: str, hours_ago: float) -> Path:
        path = self.root / name
        self.git(
            "worktree", "add", "-q", "-b", path.name, str(path), hours_ago=hours_ago
        )
        return path

    def add_deps(self, checkout: Path, lock_key: str) -> tuple[Path, Path]:
        """Lay out what link-local-deps.sh makes for a checkout."""
        checkout_deps = self.deps / "checkouts" / checkout.name
        (checkout_deps / "venv").mkdir(parents=True)
        (checkout_deps / "venv" / "marker").touch()
        (checkout_deps / "checkout-path").write_text(f"{checkout}\n")
        (checkout_deps / "node_modules.lock-key").write_text(f"{lock_key}\n")
        (checkout / ".venv").symlink_to(checkout_deps / "venv")
        template = self.deps / "npm-templates" / lock_key
        template.mkdir(parents=True)
        return checkout_deps, template

    def has_branch(self, name: str) -> bool:
        return bool(self.git("branch", "--list", name))

    def prune(
        self, *args: str, git_fail: str = "", pr_states: str = "", gh_touch: str = ""
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(SCRIPT), *args],
            cwd=self.main,
            env=self.env
            | {
                "FAKE_GIT_FAIL": git_fail,
                "FAKE_PR_STATES": pr_states,
                "FAKE_GH_TOUCH": gh_touch,
            },
            capture_output=True,
            text=True,
            check=False,
        )


@pytest.fixture
def sandbox(tmp_path: Path) -> Sandbox:
    root = tmp_path.resolve()
    real_git = shutil.which("git")
    assert real_git is not None
    bin_dir = root / "bin"
    bin_dir.mkdir()
    for name, body in (("gh", FAKE_GH), ("git", FAKE_GIT.format(git=real_git))):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    (root / "home").mkdir()
    # Built from scratch, so no GIT_DIR from a commit hook reaches the script.
    box = Sandbox(
        root,
        {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(root / "home"),
            "FA_LOCAL_DEPS_DIR": str(root / "deps"),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        },
    )
    box.git("init", "-q", "--bare", "-b", "main", "origin.git", cwd=root)
    box.git("clone", "-q", "origin.git", "main", cwd=root)
    box.git("checkout", "-q", "-B", "main")
    (box.main / ".gitignore").write_text(".venv\nnested/\n")
    box.git("add", ".gitignore")
    box.git("commit", "-q", "-m", "old commit", hours_ago=1000)
    box.git("push", "-q", "origin", "main")
    return box


def test_an_idle_clean_worktree_and_its_deps_are_removed(sandbox: Sandbox) -> None:
    idle = sandbox.add_worktree("idle", hours_ago=100)
    active = sandbox.add_worktree("active", hours_ago=1)
    idle_deps, idle_template = sandbox.add_deps(idle, "aaaa")
    active_deps, active_template = sandbox.add_deps(active, "bbbb")

    result = sandbox.prune("--apply")

    assert result.returncode == 0, result.stderr
    assert not idle.exists()
    assert not sandbox.has_branch("idle")
    assert not idle_deps.exists()
    assert not idle_template.exists()
    assert active.is_dir()
    assert sandbox.has_branch("active")
    assert (active_deps / "venv" / "marker").exists()
    assert active_template.is_dir()


def test_commits_outside_main_are_backed_up_before_removal(sandbox: Sandbox) -> None:
    merged = sandbox.add_worktree("merged", hours_ago=100)
    sandbox.git("commit", "-q", "--allow-empty", "-m", "work", cwd=merged, hours_ago=90)
    head = sandbox.git("rev-parse", "HEAD", cwd=merged)

    result = sandbox.prune("--apply", pr_states="MERGED")

    assert result.returncode == 0, result.stderr
    assert not merged.exists()
    assert sandbox.git("rev-parse", "refs/worktree-backups/merged") == head


def test_a_dry_run_removes_nothing(sandbox: Sandbox) -> None:
    idle = sandbox.add_worktree("idle", hours_ago=100)
    deps, template = sandbox.add_deps(idle, "aaaa")
    gone = sandbox.add_worktree("gone", hours_ago=100)
    gone_deps, gone_template = sandbox.add_deps(gone, "cccc")
    shutil.rmtree(gone)
    refs = sandbox.git("for-each-ref")
    worktrees = sandbox.git("worktree", "list", "--porcelain")

    result = sandbox.prune()

    assert result.returncode == 0, result.stderr
    assert "prune: idle" in result.stdout
    assert idle.is_dir()
    assert sandbox.git("for-each-ref") == refs
    assert sandbox.git("worktree", "list", "--porcelain") == worktrees
    for kept in (deps, template, gone_deps, gone_template):
        assert kept.is_dir()


def test_a_new_checkout_of_an_old_commit_is_recent(sandbox: Sandbox) -> None:
    fresh = sandbox.add_worktree("fresh", hours_ago=0)

    result = sandbox.prune("--apply")

    assert result.returncode == 0, result.stderr
    assert "keep:  fresh (active 0h ago)" in result.stdout
    assert fresh.is_dir()


@pytest.mark.parametrize("command", ["status", "log", "--absolute-git-dir"])
def test_a_worktree_git_cannot_inspect_is_kept(sandbox: Sandbox, command: str) -> None:
    idle = sandbox.add_worktree("idle", hours_ago=100)

    result = sandbox.prune("--apply", git_fail=command)

    assert result.returncode == 0, result.stderr
    assert "keep:  idle (cannot" in result.stdout
    assert idle.is_dir()
    assert sandbox.has_branch("idle")


@pytest.mark.parametrize("missing", [True, False], ids=["missing", "empty"])
def test_a_worktree_without_a_reflog_is_kept(sandbox: Sandbox, missing: bool) -> None:
    """Git would answer with the branch's reflog, which is old here."""
    idle = sandbox.add_worktree("idle", hours_ago=100)
    reflog = sandbox.main / ".git" / "worktrees" / "idle" / "logs" / "HEAD"
    if missing:
        reflog.unlink()
    else:
        reflog.write_text("")

    result = sandbox.prune("--apply")

    assert result.returncode == 0, result.stderr
    assert "keep:  idle (cannot tell when it was last active)" in result.stdout
    assert idle.is_dir()


def test_a_nested_worktree_without_its_git_file_is_kept(sandbox: Sandbox) -> None:
    """Git run there would report on the main checkout around it."""
    nested = sandbox.add_worktree("main/nested/idle", hours_ago=100)
    (nested / "work.txt").write_text("unsaved")
    (nested / ".git").unlink()

    result = sandbox.prune("--apply")

    assert result.returncode == 0, result.stderr
    assert "keep:  idle (cannot read its status)" in result.stdout
    assert (nested / "work.txt").read_text() == "unsaved"


@pytest.mark.parametrize("filename", [".gitignore", "untracked.txt"])
def test_a_dirty_worktree_is_kept(sandbox: Sandbox, filename: str) -> None:
    dirty = sandbox.add_worktree("dirty", hours_ago=100)
    sandbox.git("config", "status.showUntrackedFiles", "no")
    (dirty / filename).write_text("unsaved")

    result = sandbox.prune("--apply")

    assert result.returncode == 0, result.stderr
    assert "keep:  dirty (uncommitted changes)" in result.stdout
    assert (dirty / filename).read_text() == "unsaved"


def test_a_locked_worktree_is_kept(sandbox: Sandbox) -> None:
    locked = sandbox.add_worktree("locked", hours_ago=100)
    sandbox.git("worktree", "lock", str(locked))

    result = sandbox.prune("--apply")

    assert result.returncode == 0, result.stderr
    assert "keep:  locked (locked)" in result.stdout
    assert locked.is_dir()


def test_nothing_is_deleted_when_git_refuses_to_remove(sandbox: Sandbox) -> None:
    idle = sandbox.add_worktree("idle", hours_ago=100)
    deps, template = sandbox.add_deps(idle, "aaaa")

    result = sandbox.prune("--apply", git_fail="worktree remove")

    assert result.returncode == 0, result.stderr
    assert f"git did not remove {idle}" in result.stderr
    assert (idle / ".gitignore").exists()
    assert sandbox.has_branch("idle")
    assert (deps / "venv" / "marker").exists()
    assert template.is_dir()


def test_work_that_appears_during_the_pr_lookup_is_kept(sandbox: Sandbox) -> None:
    idle = sandbox.add_worktree("idle", hours_ago=100)

    result = sandbox.prune("--apply", gh_touch=str(idle / "new.txt"))

    assert result.returncode == 0, result.stderr
    assert (idle / "new.txt").exists()
    assert sandbox.has_branch("idle")


@pytest.mark.parametrize("hours", ["", "soon", "-1"])
def test_an_invalid_idle_time_is_rejected(sandbox: Sandbox, hours: str) -> None:
    idle = sandbox.add_worktree("idle", hours_ago=1)

    result = sandbox.prune("--apply", "--min-idle-hours", hours)

    assert result.returncode == 2
    assert idle.is_dir()
