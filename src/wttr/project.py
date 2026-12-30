"""Find the project a task belongs to.

agentcron runs each job in a git worktree under its own data directory, so the current
folder's name says nothing. `git rev-parse --git-common-dir` points at the main
repository's .git directory, whose parent is the real project.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path, PurePath
from typing import Callable

from .sanitize import clean_line

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


def project_from_common_dir(common_dir: str, cwd: str) -> str:
    path = PurePath(common_dir)
    if not path.is_absolute():
        path = PurePath(cwd) / path
    parts = PurePath(os.path.normpath(path)).parts
    if ".git" in parts:
        index = len(parts) - 1 - parts[::-1].index(".git")
        if index + 1 < len(parts) and parts[index + 1] == "modules":
            name = parts[-1]  # a submodule: <super>/.git/modules/<name>
        else:
            name = parts[index - 1] if index > 0 else ""
    else:
        name = (parts[-1] if parts else "").removesuffix(".git")  # a bare repo such as shop.git
    return clean_line(name).strip()


def detect_project(cwd: str | None = None, *, run: Runner = subprocess.run) -> str:
    """The project name for cwd, or "" outside a git repository."""
    cwd = cwd or os.getcwd()
    try:
        proc = run(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=5,
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    common_dir = (proc.stdout or "").strip()
    if proc.returncode != 0 or not common_dir:
        return ""
    return project_from_common_dir(common_dir, str(Path(cwd)))
