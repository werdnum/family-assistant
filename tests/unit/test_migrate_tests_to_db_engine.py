"""The db_engine codemod never hands ast-grep an empty scope.

With no path operands `ast-grep scan --update-all` rewrites the current
directory. Each test runs a copy of the script, with the real ast-grep, in a
throwaway tree whose sentinel files would be rewritten by an unscoped run.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[2] / "scripts" / "migrate_tests_to_db_engine.py"
)
UNMIGRATED = "async def test_example(test_db_engine):\n    pass\n"
MIGRATED = "async def test_example(db_engine):\n    pass\n"


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    for name in (
        "scripts",
        "tests/empty",
        "tests/only_conftest",
        "tests/selected",
    ):
        (tmp_path / name).mkdir(parents=True)
    shutil.copy(SCRIPT, tmp_path / "scripts")
    for name in (
        "test_sentinel.py",
        "tests/helper.py",
        "tests/only_conftest/conftest.py",
        "tests/selected/test_a.py",
        "tests/selected/test_b.py",
    ):
        (tmp_path / name).write_text(UNMIGRATED, encoding="utf-8")
    return tmp_path


def _run(tree: Path, *args: str) -> subprocess.CompletedProcess[str]:
    path = f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}"
    return subprocess.run(
        [sys.executable, "scripts/migrate_tests_to_db_engine.py", *args],
        cwd=tree,
        env={**os.environ, "PATH": path},
        input="y\n",
        capture_output=True,
        text=True,
        check=False,
    )


def _migrated(tree: Path) -> set[str]:
    """The files in the tree that were rewritten."""
    contents = {
        str(path.relative_to(tree)): path.read_text(encoding="utf-8")
        for path in tree.rglob("*.py")
        if path.parent != tree / "scripts"
    }
    assert set(contents.values()) <= {UNMIGRATED, MIGRATED}
    return {name for name, content in contents.items() if content == MIGRATED}


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize(
    ("path", "message"),
    [
        ("", "Path not found"),
        ("tests/missing", "Path not found"),
        ("tests/empty", "No test files to migrate"),
        ("tests/only_conftest", "No test files to migrate"),
        ("tests/only_conftest/conftest.py", "No test files to migrate"),
    ],
)
def test_empty_or_invalid_scope_is_refused(
    tree: Path, path: str, message: str, dry_run: bool
) -> None:
    result = _run(tree, "--path", path, *(["--dry-run"] if dry_run else []))

    assert result.returncode == 1
    assert message in result.stdout
    assert _migrated(tree) == set()


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["--path", "tests/selected/test_a.py"], {"tests/selected/test_a.py"}),
        (
            ["--path", "tests/selected"],
            {"tests/selected/test_a.py", "tests/selected/test_b.py"},
        ),
        ([], {"tests/selected/test_a.py", "tests/selected/test_b.py"}),
    ],
    ids=["file", "directory", "default"],
)
def test_only_the_selected_files_are_migrated(
    tree: Path, args: list[str], expected: set[str]
) -> None:
    dry_run = _run(tree, *args, "--dry-run")
    assert dry_run.returncode == 0, dry_run.stdout
    assert _migrated(tree) == set()

    result = _run(tree, *args)
    assert result.returncode == 0, result.stdout
    assert _migrated(tree) == expected
