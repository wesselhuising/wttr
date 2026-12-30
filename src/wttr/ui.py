"""The curses layer: draw rows from render() and turn curses input into key names."""

from __future__ import annotations

import contextlib
import curses
import datetime as dt
import locale
import os
import signal
import subprocess

from .app import Controller
from .chat import Session
from .page import Row
from .render import render
from .sanitize import text_width

KEY_NAMES = {
    curses.KEY_LEFT: "left",
    curses.KEY_RIGHT: "right",
    curses.KEY_UP: "up",
    curses.KEY_DOWN: "down",
    curses.KEY_ENTER: "enter",
    curses.KEY_BACKSPACE: "backspace",
    curses.KEY_DC: "backspace",
    curses.KEY_NPAGE: "pagedown",
    curses.KEY_PPAGE: "pageup",
    curses.KEY_HOME: "g",
    curses.KEY_END: "G",
    curses.KEY_RESIZE: "resize",
}
CHAR_NAMES = {
    "\t": "tab",
    "\n": "enter",
    "\r": "enter",
    "\x1b": "esc",
    "\x7f": "backspace",
    "\x08": "backspace",
}


def key_name(key: int | str) -> str | None:
    """Map get_wch() output to the names Board.handle_key understands."""
    if isinstance(key, int):
        return KEY_NAMES.get(key)
    if key in CHAR_NAMES:
        return CHAR_NAMES[key]
    return key if len(key) == 1 and key.isprintable() else None


STYLES = (
    "normal", "title", "accent", "heading", "active", "selected", "sel_meta", "sel_bar",
    "dim", "bold", "key", "line", "line_on", "ok", "warn", "error", "tag", "sel_tag",
)  # fmt: skip

# The 256-colour palette: white text on a dark ground, raised cards and one green accent.
# Change ACCENT to taste.
BASE, RAISED, LINE, TEXT, DIM, ACCENT = 234, 237, 240, 254, 245, 41
GOOD, WARN, BAD, TAG = 114, 221, 210, 108  # TAG: project names, a muted green
PALETTE = {  # style: (foreground, background, extra attributes)
    "normal": (TEXT, BASE, 0),
    "title": (TEXT, BASE, curses.A_BOLD),
    "accent": (ACCENT, BASE, curses.A_BOLD),
    "heading": (TEXT, BASE, curses.A_BOLD),
    "active": (ACCENT, BASE, curses.A_BOLD),
    "selected": (TEXT, RAISED, curses.A_BOLD),
    "sel_meta": (DIM, RAISED, 0),
    "sel_bar": (ACCENT, RAISED, curses.A_BOLD),
    "dim": (DIM, BASE, 0),
    "bold": (TEXT, BASE, curses.A_BOLD),
    "key": (ACCENT, BASE, curses.A_BOLD),
    "line": (LINE, BASE, 0),
    "line_on": (ACCENT, BASE, 0),
    "ok": (GOOD, BASE, 0),
    "warn": (WARN, BASE, 0),
    "error": (BAD, BASE, 0),
    "tag": (TAG, BASE, 0),
    "sel_tag": (TAG, RAISED, 0),
}


def _attributes() -> dict[str, int]:
    """Curses attributes per style: the palette when the terminal has 256 colours."""
    attrs = {name: curses.A_NORMAL for name in STYLES}
    attrs.update(
        title=curses.A_BOLD,
        accent=curses.A_BOLD,
        heading=curses.A_BOLD,
        active=curses.A_BOLD | curses.A_UNDERLINE,
        selected=curses.A_REVERSE,
        sel_meta=curses.A_REVERSE,
        sel_bar=curses.A_REVERSE,
        dim=curses.A_DIM,
        bold=curses.A_BOLD,
        key=curses.A_BOLD,
        line=curses.A_DIM,
    )
    if os.environ.get("NO_COLOR") or not curses.has_colors():
        return attrs
    curses.start_color()
    if curses.COLORS >= 256 and len(PALETTE) < curses.COLOR_PAIRS:
        for pair, (name, (fg, bg, extra)) in enumerate(PALETTE.items(), start=1):
            curses.init_pair(pair, fg, bg)
            attrs[name] = curses.color_pair(pair) | extra
        # No screen.bkgd(): with a coloured background some ncurses builds drop every other
        # pair. render() fills every cell of every row, so the ground is painted anyway.
        return attrs
    try:
        curses.use_default_colors()
        background = -1
    except curses.error:
        background = curses.COLOR_BLACK
    colours = {"ok": curses.COLOR_GREEN, "warn": curses.COLOR_YELLOW, "error": curses.COLOR_RED}
    green = curses.COLOR_GREEN
    colours.update(accent=green, active=green, key=green, line_on=green, tag=green)
    for pair, (name, colour) in enumerate(colours.items(), start=1):
        curses.init_pair(pair, colour, background)
        attrs[name] = curses.color_pair(pair) | (attrs[name] & ~curses.A_UNDERLINE)
    return attrs


def _draw(screen: curses.window, rows: list[Row], attrs: dict[str, int]) -> None:
    screen.erase()
    height, width = screen.getmaxyx()
    for y, row in enumerate(rows[:height]):
        x = 0
        for text, style in row:
            if x >= width:
                break
            # Writing the bottom-right cell moves the cursor off screen and raises; harmless.
            with contextlib.suppress(curses.error):
                screen.addstr(y, x, text, attrs.get(style, curses.A_NORMAL))
            x += text_width(text)
    screen.noutrefresh()
    curses.doupdate()


def _loop(screen: curses.window, controller: Controller) -> None:
    with contextlib.suppress(curses.error):
        curses.curs_set(0)
    screen.keypad(True)
    screen.timeout(250)
    attrs = _attributes()
    controller.request_jobs()
    while not controller.quit:
        controller.tick()
        height, width = screen.getmaxyx()
        controller.board.set_size(width, height)
        _draw(screen, render(controller.board, dt.datetime.now(dt.timezone.utc)), attrs)
        try:
            raw = screen.get_wch()
        except curses.error:
            continue  # timeout: no key
        except KeyboardInterrupt:
            break
        name = key_name(raw)
        if name is not None:
            controller.handle(name)
        if controller.chat is not None:
            _hand_over(screen, controller, controller.chat)


def _hand_over(screen: curses.window, controller: Controller, chat: Session) -> None:
    """Give the terminal to the chat session, then take it back and redraw."""
    curses.def_prog_mode()
    curses.endwin()
    # ctrl-c belongs to the session: a Python handler (unlike SIG_IGN) is not inherited.
    previous = signal.signal(signal.SIGINT, lambda *_: None)
    error = ""
    try:
        subprocess.run(chat.argv, cwd=chat.cwd, check=False)
    except OSError as exc:
        error = f"Could not start {chat.harness}: {exc}"
    finally:
        signal.signal(signal.SIGINT, previous)
        curses.reset_prog_mode()
        screen.clear()
        screen.refresh()
    controller.chat_done(error)


def run(controller: Controller) -> None:
    locale.setlocale(locale.LC_ALL, "")
    os.environ.setdefault("ESCDELAY", "25")
    try:
        curses.wrapper(_loop, controller)
    finally:
        controller.close()
