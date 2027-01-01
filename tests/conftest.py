from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _own_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No test sees this machine's wttr data (a running wttr serve's heartbeat) or the
    owner's settings (~/.config/wttr/settings.json, WTTR_* in the shell)."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    for name in ("WTTR_REPLY_STARTS", "WTTR_DONE_DAYS", "WTTR_CLOSE_AFTER", "WTTR_CONFIRM",
                 "WTTR_COMMENTS"):  # fmt: skip
        monkeypatch.delenv(name, raising=False)
