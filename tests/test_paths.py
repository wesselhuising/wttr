from __future__ import annotations

from pathlib import Path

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
