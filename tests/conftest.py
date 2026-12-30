from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _own_data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No test sees this machine's wttr data, such as a running wttr serve's heartbeat."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
