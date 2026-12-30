"""Framed sections, the one look every screen shares.

A screen is a list of Sections; layout() turns them into rows of (text, style) segments,
each exactly as wide as asked. Text is cleaned here, so nothing from a task, a log or
agentcron reaches the terminal unfiltered.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .sanitize import clean_line, fit, text_width, wrap

Segment = tuple[str, str]
Row = list[Segment]
Line = list[Segment]

KEY_WIDTH = 10


def row(width: int, *segments: Segment) -> Row:
    """Fit segments into width cells, padding with the last one's style."""
    out: Row = []
    used = 0
    for text, style in segments:
        room = width - used
        if room <= 0:
            break
        text = fit(clean_line(text), room)
        out.append((text, style))
        used += text_width(text)
    if used < width:
        out.append((" " * (width - used), out[-1][1] if out else "normal"))
    return out


def box(width: int, title: str, body: list[Row], on: bool = False) -> list[Row]:
    """A rounded frame around rows; each is fitted to width - 2 cells."""
    if width < 4:
        return [row(width, *r) for r in body]
    line = "line_on" if on else "line"
    head = fit(f" {clean_line(title)} ", width - 3) if title else ""
    top = row(
        width,
        ("╭─", line),
        (head, "accent" if on else "heading"),
        ("─" * (width - 3 - text_width(head)) + "╮", line),
    )
    rows = [top]
    rows += [[("│", line), *row(width - 2, *r), ("│", line)] for r in body]
    rows.append(row(width, ("╰" + "─" * (width - 2) + "╯", line)))
    return rows


@dataclass
class Section:
    title: str
    lines: list[Line] = field(default_factory=list)
    on: bool = False  # drawn in the accent colour


def kv(key: str, value: str, style: str = "normal", *extra: Segment) -> Line:
    """A label and its value, the label dim and in a fixed column."""
    return [(f"{key:<{KEY_WIDTH}}", "dim"), (value, style), *extra]


def text_lines(text: str, style: str = "normal") -> list[Line]:
    return [[(line, style)] for line in text.splitlines()]


def plain(section: Section) -> list[str]:
    """The section's words without styles, for tests and searching."""
    return ["".join(clean_line(t) for t, _ in line) for line in section.lines]


def _wrapped(line: Line, width: int) -> list[Row]:
    """Wrap a line's last segment under itself, so labels keep their column."""
    if not line:
        return [[]]
    head = [(clean_line(t), s) for t, s in line[:-1]]
    last_text, last_style = clean_line(line[-1][0]), line[-1][1]
    indent = sum(text_width(t) for t, _ in head)
    if indent + text_width(last_text) <= width:
        return [[*head, (last_text, last_style)]]
    if indent and width - indent < 8:  # too narrow to hang it under: wrap below the label
        return [head, *[[(part, last_style)] for part in wrap(last_text, width)]]
    parts = wrap(last_text, width - indent) or [""]
    rows: list[Row] = [[*head, (parts[0], last_style)]]
    rows += [[(" " * indent, "normal"), (part, last_style)] for part in parts[1:]]
    return rows


def layout(sections: list[Section], width: int) -> list[Row]:
    """Every section in its frame, one under the other, with a blank row between."""
    rows: list[Row] = []
    inner = width - 4  # frame and one space each side
    for index, section in enumerate(sections):
        if index:
            rows.append(row(width))
        body: list[Row] = []
        for line in section.lines or [[("-", "dim")]]:
            for part in _wrapped(line, inner) if inner > 0 else [line]:
                body.append([(" ", "normal"), *part])
        rows += box(width, section.title, body, section.on)
    return rows
