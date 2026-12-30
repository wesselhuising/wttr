"""Where wttr keeps its database and config."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

APP = "wttr"
LEGACY = "agentcron-board"  # the name before wttr; its folders move over on first start


def _base(env: Mapping[str, str], var: str, default: Path) -> Path:
    value = env.get(var, "").strip()
    # The XDG spec says relative values are invalid and must be ignored.
    return Path(value) if value and os.path.isabs(value) else default


def data_dir(env: Mapping[str, str] | None = None) -> Path:
    env = os.environ if env is None else env
    return _base(env, "XDG_DATA_HOME", Path.home() / ".local" / "share") / APP


def config_dir(env: Mapping[str, str] | None = None) -> Path:
    env = os.environ if env is None else env
    return _base(env, "XDG_CONFIG_HOME", Path.home() / ".config") / APP


def db_path(env: Mapping[str, str] | None = None) -> Path:
    """WTTR_DB, else $XDG_DATA_HOME/wttr/board.db, else ~/.local/share/wttr/board.db."""
    env = os.environ if env is None else env
    override = env.get("WTTR_DB", "").strip()
    if override:
        return Path(override).expanduser()
    return data_dir(env) / "board.db"


def move_legacy(env: Mapping[str, str] | None = None) -> list[str]:
    """Move agentcron-board's data and config folders to wttr's, if wttr has none yet.

    A rename on the same disk: an open database follows it, so a run writing at that moment
    loses nothing. Returns what moved, for one line of output.
    """
    moved = []
    for new in (data_dir(env), config_dir(env)):
        old = new.with_name(LEGACY)
        if old.is_dir() and not new.exists():
            try:
                old.rename(new)
            except OSError:
                continue
            moved.append(f"{old} -> {new}")
    return moved


def oldest_first(env: Mapping[str, str] | None = None) -> bool:
    """WTTR_COMMENTS=oldest: a ticket's conversation from the first message down."""
    env = os.environ if env is None else env
    return env.get("WTTR_COMMENTS", "").strip().lower() in ("oldest", "oldest-first")


def confirming(env: Mapping[str, str] | None = None) -> bool:
    """WTTR_CONFIRM=1: ask y/N before acting (delete, run, cancel, start, write jobs)."""
    env = os.environ if env is None else env
    return env.get("WTTR_CONFIRM", "").strip().lower() in ("1", "true", "yes", "on")
