"""Framed sections, the one look every screen shares.

A screen is a list of Sections; layout() turns them into rows of (text, style) segments,
each exactly as wide as asked. Text is cleaned here, so nothing from a task, a log or
agentcron reaches the terminal unfiltered.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .sanitize import clean_line, fit, pad, text_width, wrap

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


# A sentence that starts with a label ("Where: ...", "Smallest fix: ..."): agents often write
# a whole report as one paragraph of these.
_LABEL_START = re.compile(r"(?<=[.;!?])\s+(?=[A-Z][a-z]+(?: [a-z]+){0,2}: )")
_LABEL = re.compile(r"([A-Z][A-Za-z]+(?: [a-z]+){0,2}): +(\S.*)")
_BULLET = re.compile(r"(\s*)(?:[-*+•]|(\d+)[.)]) +(\S.*)")
_HEADING = re.compile(r"#{1,6} +(.*?)[ #]*")
_BOLD = re.compile(r"\*\*(.+?)\*\*|__(.+?)__")
_CODE = re.compile(r"`([^`]+)`")


def _plain(text: str) -> str:
    """Without markdown's markers: the board shows the words, not the stars."""
    return _CODE.sub(r"\1", _BOLD.sub(lambda m: m.group(1) or m.group(2), text))


def markdown_lines(text: str, indent: str = "") -> list[Line]:
    """Text an agent wrote, as board lines: headings, lists, labels, code blocks, paragraphs.

    A bullet or a label is the line's first segment, so wrapping hangs the rest under its
    own start (see _wrapped). Paragraphs keep one empty line between them.
    """
    lines: list[Line] = []

    def gap() -> None:
        if lines and lines[-1]:
            lines.append([])

    code = False
    for raw in text.splitlines():
        stripped = raw.strip()
        if stripped.startswith("```"):
            code = not code
            continue
        if code:
            lines.append([(indent + "  ", "normal"), (raw.rstrip() or " ", "dim")])
            continue
        if not stripped:
            gap()
            continue
        heading = _HEADING.fullmatch(stripped)
        if heading:
            gap()
            lines.append([(indent + _plain(heading.group(1)), "title")])
            continue
        bullet = _BULLET.fullmatch(raw)
        if bullet:
            depth = "  " * (len(bullet.group(1).expandtabs(4)) // 2)
            mark = f"{bullet.group(2)}." if bullet.group(2) else "•"
            lines.append(
                [(f"{indent}{depth}{mark} ", "accent"), (_plain(bullet.group(3)), "normal")]
            )
            continue
        parts = _LABEL_START.split(_plain(stripped))
        for part in parts:
            label = _LABEL.fullmatch(part)
            if label and len(parts) > 1:
                gap()
            if label:
                lines.append(
                    [(f"{indent}{label.group(1)}: ", "accent"), (label.group(2), "normal")]
                )
            else:
                lines.append([(indent + part, "normal")])
    while lines and not lines[-1]:
        lines.pop()
    return _align_labels(lines)


LABEL_COLUMN = 18  # wider labels put their text on the next line instead


def _align_labels(lines: list[Line]) -> list[Line]:
    """One column for every label's text; a label too wide for it gets its text below."""
    labels = [line for line in lines if len(line) == 2 and line[0][1] == "accent"]
    labels = [line for line in labels if line[0][0].rstrip().endswith(":")]
    if not labels:
        return lines
    widths = [text_width(line[0][0]) for line in labels]
    column = max((w for w in widths if w <= LABEL_COLUMN), default=0)
    out: list[Line] = []
    for line in lines:
        if line in labels:
            label, text = line
            if text_width(label[0]) <= column:
                out.append([(pad(label[0], column), "accent"), text])
            else:
                indent = label[0][: len(label[0]) - len(label[0].lstrip())]
                out += [[(label[0].rstrip(), "accent")], [(indent + "  ", "normal"), text]]
        else:
            out.append(line)
    return out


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


@dataclass
class _Laid:
    """One section's lines and the framed rows they wrapped to."""

    lines: list[Line]
    ends: list[int]  # rows wrapped so far after each line
    body: list[Row]  # fitted to the inside of the frame
    framed: list[Row]
    on: bool


class Layout:
    """layout() for sections that only grow, like a live run's log: lines it has wrapped
    before (the same Line objects, at the start of a section) are not wrapped again."""

    KEEP_BACK = 64  # lines at a section's end that may be replaced (a run's unfinished line)

    def __init__(self) -> None:
        self._width = 0
        self._kept: dict[int, _Laid] = {}

    def __call__(self, sections: list[Section], width: int) -> list[Row]:
        if width < 4 or width != self._width:
            self._kept = {}
            self._width = width
            if width < 4:
                return layout(sections, width)
        kept: dict[int, _Laid] = {}
        rows: list[Row] = []
        for index, section in enumerate(sections):
            if index:
                rows.append(row(width))
            if not section.lines:
                rows += box(width, section.title, [[(" ", "normal"), ("-", "dim")]], section.on)
                continue
            laid = self._laid(section, width)
            kept[id(section.lines[0])] = laid
            line = "line_on" if section.on else "line"
            head = fit(f" {clean_line(section.title)} ", width - 3) if section.title else ""
            rows.append(
                row(
                    width,
                    ("╭─", line),
                    (head, "accent" if section.on else "heading"),
                    ("─" * (width - 3 - text_width(head)) + "╮", line),
                )
            )
            rows += laid.framed
            rows.append(row(width, ("╰" + "─" * (width - 2) + "╯", line)))
        self._kept = kept
        return rows

    def _laid(self, section: Section, width: int) -> _Laid:
        lines, inner = section.lines, width - 4
        found = self._kept.get(id(lines[0]))
        laid, done = found or _Laid([], [], [], [], section.on), 0
        if found is not None and laid.lines[0] is lines[0]:
            done = min(len(laid.lines), len(lines))
            floor = max(0, done - self.KEEP_BACK)
            while done > floor and laid.lines[done - 1] is not lines[done - 1]:
                done -= 1
            if done == floor and floor and laid.lines[done - 1] is not lines[done - 1]:
                done = 0
        if not done:
            laid = _Laid([], [], [], [], section.on)
        if done < len(laid.lines):  # lines at the end were replaced: unwrap them
            keep = laid.ends[done - 1] if done else 0
            del laid.lines[done:], laid.ends[done:], laid.body[keep:], laid.framed[keep:]
        border = "line_on" if laid.on else "line"
        for line in lines[done:]:
            for part in _wrapped(line, inner) if inner > 0 else [line]:
                fitted = row(width - 2, (" ", "normal"), *part)
                laid.body.append(fitted)
                laid.framed.append([("│", border), *fitted, ("│", border)])
            laid.lines.append(line)
            laid.ends.append(len(laid.body))
        if laid.on != section.on:
            laid.on, border = section.on, "line_on" if section.on else "line"
            laid.framed = [[("│", border), *fitted, ("│", border)] for fitted in laid.body]
        return laid
