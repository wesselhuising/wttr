"""Make untrusted text (task titles, bodies, agentcron output) safe to show in a terminal.

Everything that reaches the screen or stdout goes through clean_line or clean_text, and
everything that is laid out in cells goes through text_width, fit, pad or wrap.
"""

from __future__ import annotations

import re
import unicodedata

# CSI sequences (colours, cursor moves), OSC sequences (titles, hyperlinks), and two-byte escapes.
_ESCAPES = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?"
    r"|\x1b[@-Z\\-_]"
)
_ZERO_WIDTH_JOINER = "\u200d"
_DROPPED_CATEGORIES = frozenset({"Cc", "Cs", "Zl", "Zp"})
ELLIPSIS = "…"


def _allowed(ch: str) -> bool:
    category = unicodedata.category(ch)
    if category in _DROPPED_CATEGORIES:
        return False
    # Format characters include the bidi overrides that can make text read backwards.
    # The joiner stays: emoji sequences need it.
    return not (category == "Cf" and ch != _ZERO_WIDTH_JOINER)


def clean_line(text: str) -> str:
    """Return text as one line, without escape sequences or control characters."""
    text = _ESCAPES.sub("", text)
    text = text.replace("\r\n", " ").replace("\n", " ").replace("\r", " ").replace("\t", " ")
    return "".join(ch for ch in text if _allowed(ch))


def clean_text(text: str) -> str:
    """Like clean_line, but keep line breaks and expand tabs."""
    text = _ESCAPES.sub("", text).replace("\r\n", "\n").replace("\r", "\n")
    return "\n".join(clean_line(line.expandtabs(4)) for line in text.split("\n"))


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
    return sum(char_width(ch) for ch in text)


def fit(text: str, width: int) -> str:
    """Cut text to at most width cells, ending in an ellipsis if anything was cut."""
    if width <= 0:
        return ""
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
