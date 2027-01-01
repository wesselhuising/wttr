"""Where wttr keeps its database and config."""

from __future__ import annotations

import json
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


# Settings: a WTTR_* variable wins; else `wttr settings` keeps them in settings.json, so the
# board, the CLI and wttr serve (which does not see your shell) all read the same.
SETTINGS = {
    "WTTR_COMMENTS": "oldest: a ticket's conversation from the first message down",
    "WTTR_CONFIRM": "1: answer y/N before a delete, run, cancel or start",
    "WTTR_DONE_DAYS": "days Done shows (default 7; 0 shows all)",
    "WTTR_CLOSE_AFTER": "good runs before a report its schedule stopped making closes (3; 0 never)",
    "WTTR_REPLY_STARTS": "1: any reply of yours hands the ticket to its runner (To do), not only "
    "to one that waits for you",
}


def settings_file(env: Mapping[str, str] | None = None) -> Path:
    return config_dir(env) / "settings.json"


def saved_settings(env: Mapping[str, str] | None = None) -> dict[str, str]:
    try:
        data = json.loads(settings_file(env).read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: str(v) for k, v in data.items() if k in SETTINGS}


def setting_name(name: str) -> str:
    """reply-starts, REPLY_STARTS or WTTR_REPLY_STARTS: WTTR_REPLY_STARTS."""
    key = name.strip().upper().replace("-", "_")
    key = key if key.startswith("WTTR_") else f"WTTR_{key}"
    if key not in SETTINGS:
        raise ValueError(f"no setting {name!r}; known: {', '.join(sorted(SETTINGS))}")
    return key


def save_setting(name: str, value: str, env: Mapping[str, str] | None = None) -> str:
    """Keep a setting in settings.json ('' removes it); returns its full name."""
    key = setting_name(name)
    data = saved_settings(env)
    if value.strip():
        data[key] = value.strip()
    else:
        data.pop(key, None)
    path = settings_file(env)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, path)
    return key


def _value(env: Mapping[str, str] | None, name: str) -> str:
    real = env is None
    env = os.environ if env is None else env
    if env.get(name, "").strip():
        return env[name].strip()
    # The file only for the real environment, or one that names its own config folder.
    if real or "XDG_CONFIG_HOME" in env:
        return saved_settings(env).get(name, "")
    return ""


def _on(env: Mapping[str, str] | None, name: str) -> bool:
    return _value(env, name).lower() in ("1", "true", "yes", "on")


def oldest_first(env: Mapping[str, str] | None = None) -> bool:
    """WTTR_COMMENTS=oldest: a ticket's conversation from the first message down."""
    return _value(env, "WTTR_COMMENTS").lower() in ("oldest", "oldest-first")


def reply_starts(env: Mapping[str, str] | None = None) -> bool:
    """WTTR_REPLY_STARTS=1: any reply of the owner hands the ticket to its runner."""
    return _on(env, "WTTR_REPLY_STARTS")


def _days(env: Mapping[str, str] | None, name: str, default: int) -> int:
    try:
        return max(0, int(_value(env, name) or default))
    except ValueError:
        return default


def done_days(env: Mapping[str, str] | None = None) -> int:
    """WTTR_DONE_DAYS (default 7): Done shows tickets closed this many days back; 0: all."""
    return _days(env, "WTTR_DONE_DAYS", 7)


def close_after(env: Mapping[str, str] | None = None) -> int:
    """WTTR_CLOSE_AFTER (default 3): a schedule's report closes after this many good runs
    of that schedule that did not report it again; 0: never."""
    return _days(env, "WTTR_CLOSE_AFTER", 3)


def confirming(env: Mapping[str, str] | None = None) -> bool:
    """WTTR_CONFIRM=1: ask y/N before acting (delete, run, cancel, start, write jobs)."""
    return _on(env, "WTTR_CONFIRM")
