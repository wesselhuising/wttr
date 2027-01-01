from __future__ import annotations

from pathlib import Path

import pytest

from wttr.paths import config_dir, data_dir, db_path, move_legacy


def test_paths(tmp_path: Path) -> None:
    env = {"XDG_DATA_HOME": str(tmp_path / "d"), "XDG_CONFIG_HOME": str(tmp_path / "c")}
    assert db_path(env) == tmp_path / "d" / "wttr" / "board.db"
    assert config_dir(env) == tmp_path / "c" / "wttr"
    assert db_path({"WTTR_DB": "~/x.db"}) == Path.home() / "x.db"
    assert data_dir({"XDG_DATA_HOME": "relative"}) == Path.home() / ".local" / "share" / "wttr"


def test_legacy_folders_move_once(tmp_path: Path) -> None:
    env = {"XDG_DATA_HOME": str(tmp_path / "d"), "XDG_CONFIG_HOME": str(tmp_path / "c")}
    (tmp_path / "d" / "agentcron-board").mkdir(parents=True)
    (tmp_path / "d" / "agentcron-board" / "board.db").write_text("tickets")
    (tmp_path / "c" / "agentcron-board" / "mcp").mkdir(parents=True)
    assert len(move_legacy(env)) == 2
    assert db_path(env).read_text() == "tickets" and (config_dir(env) / "mcp").is_dir()
    assert not (tmp_path / "d" / "agentcron-board").exists()
    (tmp_path / "d" / "agentcron-board").mkdir()  # wttr's own folder wins from now on
    assert move_legacy(env) == []


def test_settings_file_and_shell_variables(tmp_path: Path) -> None:
    from wttr.paths import done_days, reply_starts, save_setting, saved_settings, setting_name

    env = {"XDG_CONFIG_HOME": str(tmp_path)}
    assert not reply_starts(env) and done_days(env) == 7
    assert save_setting("reply-starts", "on", env) == "WTTR_REPLY_STARTS"
    save_setting("done_days", "14", env)
    assert reply_starts(env) and done_days(env) == 14
    assert not reply_starts({**env, "WTTR_REPLY_STARTS": "0"})  # the shell wins
    save_setting("reply-starts", "", env)
    assert saved_settings(env) == {"WTTR_DONE_DAYS": "14"}
    assert not reply_starts({"WTTR_DONE_DAYS": "3"})  # no config folder named: no file
    with pytest.raises(ValueError, match="no setting"):
        setting_name("colour")
