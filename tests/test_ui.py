from __future__ import annotations

import curses

import pytest

from wttr.ui import key_name


@pytest.mark.parametrize(
    ("raw", "name"),
    [
        ("h", "h"),
        ("G", "G"),
        ("/", "/"),
        (" ", " "),
        ("日", "日"),
        ("\n", "enter"),
        ("\r", "enter"),
        ("\x1b", "esc"),
        ("\x7f", "backspace"),
        ("\x08", "backspace"),
        ("\x01", None),
        ("\x00", None),
        (curses.KEY_LEFT, "left"),
        (curses.KEY_RIGHT, "right"),
        (curses.KEY_UP, "up"),
        (curses.KEY_DOWN, "down"),
        (curses.KEY_ENTER, "enter"),
        (curses.KEY_BACKSPACE, "backspace"),
        (curses.KEY_NPAGE, "pagedown"),
        (curses.KEY_PPAGE, "pageup"),
        (curses.KEY_RESIZE, "resize"),
        (curses.KEY_F1, None),
    ],
)
def test_key_name(raw: int | str, name: str | None) -> None:
    assert key_name(raw) == name


class PasteScreen:
    """get_wch() from a queue of keys; raises curses.error when empty, like nodelay."""

    def __init__(self, keys: str) -> None:
        self.keys = list(keys)

    def get_wch(self) -> str:
        import curses

        if not self.keys:
            raise curses.error
        return self.keys.pop(0)

    def nodelay(self, _: bool) -> None:
        pass

    def timeout(self, _: int) -> None:
        pass


def test_a_bracketed_paste_arrives_as_text() -> None:
    from wttr.ui import _pasted

    screen = PasteScreen("[200~hello\nworld\x1b[201~j")
    assert _pasted(screen) == "hello\nworld"  # type: ignore[arg-type]
    assert screen.keys == ["j"]
