"""Make untrusted text (task titles, bodies, agentcron output) safe to show in a terminal.

Everything that reaches the screen or stdout goes through clean_line or clean_text, and
everything that is laid out in cells goes through text_width, fit, pad or wrap.
"""

from __future__ import annotations

import re
import unicodedata
from functools import lru_cache

# CSI sequences (colours, cursor moves), OSC sequences (titles, hyperlinks), and two-byte escapes.
_ESCAPES = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?"
    r"|\x1b[@-Z\\-_]"
)
_ZERO_WIDTH_JOINER = "\u200d"
_DROPPED_CATEGORIES = frozenset({"Cc", "Cs", "Zl", "Zp"})
# Every character _allowed drops (Cc, Cf but the joiner, Cs, Zl, Zp) in the Unicode data of
# Python 3.9 to 3.14 (Unicode 13 to 16), less tab and line feed, which clean_text handles.
# Text without any of them needs no filtering; a match only means the exact, slower path.
# tests/test_sanitize_fast_paths.py checks it against every code point. A newer Unicode may
# add format characters, so it is used only up to the Unicode version checked.
_DROPPABLE = re.compile(
    r"[\x00-\x08\x0b-\x1f\x7f-\x9f\xad\u0600-\u0605\u061c\u06dd\u070f\u0890-\u0891"
    r"\u08e2\u180e\u200b-\u200c\u200e-\u200f\u2028-\u202e\u2060-\u2064\u2066-\u206f"
    r"\ud800-\udfff\ufeff\ufff9-\ufffb\U000110bd\U000110cd\U00013430-\U0001343f"
    r"\U0001bca0-\U0001bca3\U0001d173-\U0001d17a\U000e0001\U000e0020-\U000e007f]"
)
_UNICODE = tuple(int(part) for part in unicodedata.unidata_version.split("."))
_DROPPABLE_CHECKED = _UNICODE <= (16, 0, 0)
ELLIPSIS = "…"
_CACHED_TEXT = 512  # widths of frame lines and labels are kept: they repeat every frame


@lru_cache(maxsize=4096)
def _allowed(ch: str) -> bool:
    category = unicodedata.category(ch)
    if category in _DROPPED_CATEGORIES:
        return False
    # Format characters include the bidi overrides that can make text read backwards.
    # The joiner stays: emoji sequences need it.
    return not (category == "Cf" and ch != _ZERO_WIDTH_JOINER)


def clean_line(text: str) -> str:
    """Return text as one line, without escape sequences or control characters."""
    # Printable text has nothing to remove: isprintable() is False for every escape, line
    # break, tab, and every Cc, Cf (bidi controls, the joiner too), Cs, Zl and Zp character.
    if text.isprintable():
        return text
    text = _ESCAPES.sub("", text)
    text = text.replace("\r\n", " ").replace("\n", " ").replace("\r", " ").replace("\t", " ")
    return "".join(ch for ch in text if _allowed(ch))


def clean_text(text: str) -> str:
    """Like clean_line, but keep line breaks and expand tabs."""
    text = _ESCAPES.sub("", text).replace("\r\n", "\n").replace("\r", "\n")
    if _DROPPABLE_CHECKED and not _DROPPABLE.search(text):
        # Nothing to drop (no escape is left either: ESC is droppable): only tabs to expand.
        if "\t" not in text:
            return text
        return "\n".join(line.expandtabs(4) for line in text.split("\n"))
    return "\n".join(clean_line(line.expandtabs(4)) for line in text.split("\n"))


@lru_cache(maxsize=4096)
def char_width(ch: str) -> int:
    """Terminal cells taken by one character."""
    if ch == _ZERO_WIDTH_JOINER or unicodedata.combining(ch):
        return 0
    if unicodedata.category(ch) in ("Mn", "Me", "Cf"):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


def text_width(text: str) -> int:
    # Every ASCII character, control characters included, takes one cell.
    if text.isascii():
        return len(text)
    if len(text) <= _CACHED_TEXT:
        return _wide_text_width(text)
    return sum(map(char_width, text))


@lru_cache(maxsize=4096)
def _wide_text_width(text: str) -> int:
    return sum(map(char_width, text))


def fit(text: str, width: int) -> str:
    """Cut text to at most width cells, ending in an ellipsis if anything was cut."""
    if width <= 0:
        return ""
    if text.isascii():
        return text if len(text) <= width else text[: width - 1] + ELLIPSIS
    if text_width(text) <= width:
        return text
    out: list[str] = []
    used = 0
    for ch in text:
        w = char_width(ch)
        if used + w > width - 1:
            break
        out.append(ch)
        used += w
    return "".join(out) + ELLIPSIS


def pad(text: str, width: int) -> str:
    """Fit text and fill it with spaces to exactly width cells."""
    text = fit(text, width)
    return text + " " * max(0, width - text_width(text))


def wrap(text: str, width: int) -> list[str]:
    """Wrap one line to lines of at most width cells, breaking at spaces where possible."""
    if width <= 0:
        return []
    if not text:
        return [""]
    if text.isascii():
        return _wrap_ascii(text, width)
    lines: list[str] = []
    current: list[str] = []
    used = 0
    for ch in text:
        w = char_width(ch)
        if w > width:  # a wide character in a one-cell column: it cannot be shown
            ch, w = "?", 1
        if used + w > width and ch == " ":
            lines.append("".join(current))
            current, used = [], 0
            continue
        if used + w > width:
            line = "".join(current)
            space = line.rfind(" ")
            if space > 0 and text_width(line[space + 1 :]) + w <= width:
                lines.append(line[:space])
                current = list(line[space + 1 :])
            else:
                lines.append(line)
                current = []
            used = text_width("".join(current))
        current.append(ch)
        used += w
    lines.append("".join(current))
    return lines


def _wrap_ascii(text: str, width: int) -> list[str]:
    """wrap for ASCII text, where every character takes one cell: whole runs at a time."""
    lines: list[str] = []
    current = ""
    at, end = 0, len(text)
    while True:
        taken = text[at : at + width - len(current)]
        current += taken
        at += len(taken)
        if at >= end:
            break
        ch = text[at]  # the line is full and this character does not fit
        at += 1
        if ch == " ":
            lines.append(current)
            current = ""
            continue
        space = current.rfind(" ")
        if space > 0:  # the word moves to the next line; it fits, being shorter than width
            lines.append(current[:space])
            current = current[space + 1 :] + ch
        else:
            lines.append(current)
            current = ch
    lines.append(current)
    return lines
