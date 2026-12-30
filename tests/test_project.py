from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from wttr.project import detect_project, project_from_common_dir

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


def git(*args: str, cwd: Path) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


@needs_git
def test_worktree_reports_the_main_repository(tmp_path: Path) -> None:
    repo = tmp_path / "shop"
    repo.mkdir()
    git("init", "-q", cwd=repo)
    git("commit", "-q", "--allow-empty", "-m", "init", cwd=repo)
    worktree = tmp_path / "data" / "worktrees" / "shop-ci" / "r_123"
    git("worktree", "add", "-q", "--detach", str(worktree), cwd=repo)

    assert detect_project(str(repo)) == "shop"
    assert detect_project(str(worktree)) == "shop"
    sub = repo / "src" / "deep"
    sub.mkdir(parents=True)
    assert detect_project(str(sub)) == "shop"


@needs_git
def test_outside_a_repository(tmp_path: Path) -> None:
    assert detect_project(str(tmp_path)) == ""


@pytest.mark.parametrize(
    ("common", "cwd", "expected"),
    [
        ("/home/me/shop/.git", "/anything", "shop"),
        (".git", "/home/me/shop", "shop"),
        ("../../.git", "/home/me/shop/a/b", "shop"),
        ("/home/me/shop/.git/modules/vendor", "/x", "vendor"),
        ("/srv/git/shop.git", "/srv/git/shop.git", "shop"),
        ("/home/me/we\x1b[2Jird/.git", "/", "weird"),
    ],
)
def test_project_from_common_dir(common: str, cwd: str, expected: str) -> None:
    assert project_from_common_dir(common, cwd) == expected


def test_git_missing_or_hanging() -> None:
    def missing(*a: Any, **k: Any) -> Any:
        raise FileNotFoundError("git")

    def hanging(*a: Any, **k: Any) -> Any:
        raise subprocess.TimeoutExpired("git", 5)

    def failing(args: list[str], **k: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 128, "", "fatal: not a git repository")

    assert detect_project("/x", run=missing) == ""
    assert detect_project("/x", run=hanging) == ""
    assert detect_project("/x", run=failing) == ""
