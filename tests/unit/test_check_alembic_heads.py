"""Tests for the alembic head check that guards against parallel migrations."""

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "check_alembic_heads.py"


def _script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_alembic_heads", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


heads = _script()


def _migration(revision: str, down: str) -> str:
    return (
        "from collections.abc import Sequence\n"
        f'revision: str = "{revision}"\n'
        f"down_revision: str | Sequence[str] | None = {down}\n"
        "def upgrade() -> None:\n    raise RuntimeError('must not run')\n"
    )


def test_parses_annotated_plain_and_tuple_down_revisions() -> None:
    assert heads.parse_migration(_migration("b", '"a"'), "b.py") == heads.Migration(
        "b", ("a",)
    )
    assert heads.parse_migration(_migration("a", "None"), "a.py") == heads.Migration(
        "a", ()
    )
    assert heads.parse_migration(
        'revision = "m"\ndown_revision = (\n    "b",\n    "c",\n)\n', "m.py"
    ) == heads.Migration("m", ("b", "c"))


def test_rejects_computed_revision_identifiers() -> None:
    with pytest.raises(ValueError, match="string literals"):
        heads.parse_migration('revision = "b"\ndown_revision = PARENT\n', "b.py")


def test_module_without_revision_is_ignored() -> None:
    assert heads.parse_migration("HELPER = 1\n", "helpers.py") is None


def test_two_children_of_one_parent_are_two_heads_until_merged() -> None:
    migrations = [
        heads.Migration("a", ()),
        heads.Migration("b", ("a",)),
        heads.Migration("c", ("a",)),
    ]
    assert heads.find_heads(migrations) == ["b", "c"]
    assert heads.find_heads([*migrations, heads.Migration("m", ("b", "c"))]) == ["m"]


def test_describe_reports_heads() -> None:
    assert heads.describe(["m"])[0] == "success"
    state, description = heads.describe(["b", "c"])
    assert state == "failure"
    assert "b, c" in description


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(repo: Path, files: dict[str, str], message: str) -> None:
    for name, content in files.items():
        path = repo / "alembic" / "versions" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)


def test_merged_tree_of_parallel_migration_branches_has_two_heads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _commit(repo, {"a.py": _migration("a", "None")}, "base")
    _git(repo, "branch", "other")
    _commit(repo, {"b.py": _migration("b", '"a"')}, "first PR")
    _git(repo, "checkout", "-q", "other")
    _commit(repo, {"c.py": _migration("c", '"a"')}, "second PR")
    monkeypatch.chdir(repo)

    assert heads.find_heads(heads.migrations_in_tree("main")) == ["b"]
    assert heads.find_heads(heads.migrations_in_tree("other")) == ["c"]
    tree = heads.merged_tree("main", "other")
    assert tree is not None
    assert heads.find_heads(heads.migrations_in_tree(tree)) == ["b", "c"]


def test_select_pull_requests_filters_by_head_sha() -> None:
    class _FakeGitHub:
        def __init__(self) -> None:
            self.paths: list[str] = []

        def paginate(self, path: str) -> list[dict[str, object]]:
            self.paths.append(path)
            if path == "pulls?state=open&base=main":
                return [
                    {"number": 10, "head": {"sha": "aaa111"}},
                    {"number": 11, "head": {"sha": "bbb222"}},
                    {"number": 12, "head": {"sha": "aaa111"}},
                ]
            if path == "pulls/11/files":
                return [{"filename": "alembic/versions/001_init.py"}]
            if path == "commits/aaa111/statuses":
                return [
                    {
                        "id": 1,
                        "context": "alembic-heads",
                        "created_at": "2026-12-18T00:00:00Z",
                        "creator": {"login": "github-actions[bot]"},
                    }
                ]
            if path == "commits/bbb222/statuses":
                return [
                    {
                        "id": 1,
                        "context": "alembic-heads",
                        "created_at": "2026-12-18T00:00:00Z",
                        "creator": {"login": "github-actions[bot]"},
                    },
                    {
                        "id": 2,
                        "context": "alembic-heads",
                        "created_at": "2026-12-18T00:01:00Z",
                        "creator": {"login": "someone-else"},
                    },
                ]
            return [{"filename": "README.md"}]

    github = _FakeGitHub()
    assert heads.select_pull_requests(github, "main", head_sha="aaa111") == [10, 12]
    assert heads.select_pull_requests(github, "main", head_sha="ccc333") == []
    assert heads.select_pull_requests(github, "main", pr_numbers=[42]) == [42]
    assert heads.select_pull_requests(github, "main", check_all=True) == [10, 11, 12]
    assert heads.select_pull_requests(github, "main", only_missing=True) == [11]
    assert heads.select_pull_requests(github, "main") == [11]


def test_competing_migration_on_main_fails_open_pr_on_recheck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    remote = tmp_path / "remote.git"
    subprocess.run(
        ["git", "init", "--bare", "-q", "-b", "main", str(remote)], check=True
    )

    work = tmp_path / "work"
    _git(tmp_path, "clone", "-q", str(remote), str(work))
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "config", "user.name", "Test")
    _commit(work, {"a.py": _migration("a", "None")}, "base")
    _git(work, "push", "-q", "origin", "main")

    # PR #1 adds migration b on parent a and passes before competing migration c lands.
    _git(work, "checkout", "-q", "-b", "pr-1")
    _commit(work, {"b.py": _migration("b", '"a"')}, "pr 1")
    pr1_sha = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "-q", "origin", "HEAD:refs/pull/1/head")

    # PR #2 adds migration c on parent a and merges into main.
    _git(work, "checkout", "-q", "main")
    _git(work, "checkout", "-q", "-b", "pr-2")
    _commit(work, {"c.py": _migration("c", '"a"')}, "pr 2")
    _git(work, "checkout", "-q", "main")
    _git(work, "merge", "-q", "--no-ff", "pr-2", "-m", "merge pr 2")
    _git(work, "push", "-q", "origin", "main")

    # Runner checks out main and re-evaluates PR #1.
    runner = tmp_path / "runner"
    _git(tmp_path, "clone", "-q", str(remote), str(runner))
    monkeypatch.chdir(runner)

    class _RecordingGitHub:
        def __init__(self) -> None:
            self.posts: list[tuple[str, dict[str, object]]] = []

        def request(
            self,
            method: str,
            path: str,
            payload: dict[str, object] | None = None,
        ) -> object:
            if method == "GET" and path == "pulls/1":
                return {"number": 1, "head": {"sha": pr1_sha}}
            if method == "POST" and payload is not None:
                self.posts.append((path, payload))
                return {}
            raise AssertionError(f"Unexpected request: {method} {path}")

        def paginate(self, path: str) -> list[dict[str, object]]:
            if path == "pulls?state=open&base=main":
                return [{"number": 1, "head": {"sha": pr1_sha}}]
            if path == "pulls/1/files":
                return [{"filename": "alembic/versions/b.py"}]
            raise AssertionError(f"Unexpected paginate: {path}")

    github = _RecordingGitHub()
    for number in heads.select_pull_requests(github, "main"):
        heads.check_pull_request(github, "main", number)

    assert len(github.posts) == 1
    post_path, payload = github.posts[0]
    assert post_path == f"statuses/{pr1_sha}"
    assert payload["state"] == "failure"
    assert payload["context"] == "alembic-heads"
    assert "2 alembic heads after merging: b, c." in str(payload["description"])
