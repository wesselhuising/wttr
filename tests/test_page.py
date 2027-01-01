from __future__ import annotations

import pytest

from wttr.page import Layout, Section, kv, layout, plain, text_lines
from wttr.sanitize import text_width

SECTIONS = [
    Section("Ticket #1", [[("A title", "title")], [], kv("Folder", "/very/long/path/" * 8)]),
    Section("Details", text_lines("\x1b[2Jline one\nline two 修复登录页面")),
    Section("Empty"),
]


def words(rows: list[list[tuple[str, str]]]) -> list[str]:
    return ["".join(t for t, _ in r) for r in rows]


@pytest.mark.parametrize("width", [0, 1, 3, 4, 10, 30, 80, 200])
def test_every_row_is_exactly_as_wide_as_asked(width: int) -> None:
    for r in layout(SECTIONS, width):
        assert sum(text_width(t) for t, _ in r) == width
        assert all("\x1b" not in t for t, _ in r)


def test_frames_titles_and_hanging_labels() -> None:
    rows = words(layout(SECTIONS, 40))
    assert rows[0].startswith("╭─ Ticket #1 ") and rows[0].endswith("╮")
    start = next(i for i, r in enumerate(rows) if "Folder" in r)
    folder = rows[start : rows.index(next(r for r in rows if r.startswith("╰")))]
    assert len(folder) > 2  # the long path wraps under its value, not under the label
    assert all(r[2:12].strip() in ("", "Folder") for r in folder)
    assert "".join(r[12:-2].strip() for r in folder) == "/very/long/path/" * 8
    assert "│ -" in "\n".join(rows)  # an empty section says so
    assert rows.count("") == 0 and rows[len(rows) // 2] != ""


def test_plain_and_kv() -> None:
    assert plain(SECTIONS[0])[2].startswith("Folder    /very")
    assert kv("State", "ok", "ok") == [("State     ", "dim"), ("ok", "ok")]


def test_markdown_lines_splits_a_labelled_paragraph_and_hangs_labels() -> None:
    from wttr.page import markdown_lines

    text = (
        "Severity: low. Where: a.py line 3. With Content-Length: -1 it reads. Smallest fix: refuse."
    )
    rows = ["".join(t for t, _ in line) for line in markdown_lines(text)]
    assert rows == [
        "Severity:     low.",
        "",
        "Where:        a.py line 3. With Content-Length: -1 it reads.",
        "",
        "Smallest fix: refuse.",
    ]  # one column for the text, so it lines up
    assert markdown_lines(text)[0][0] == ("Severity:     ", "accent")
    wide = markdown_lines("Where: here. Recommendations given: a lot.")
    assert ["".join(t for t, _ in line) for line in wide] == [
        "Where: here.",
        "",
        "Recommendations given:",
        "  a lot.",
    ]


def test_markdown_lines_headings_lists_bold_and_code() -> None:
    from wttr.page import markdown_lines

    text = "## Plan\n\n\n- **one** thing\n  - nested `x`\n2. second\n```\nmake test\n```\n"
    lines = markdown_lines(text)
    rows = ["".join(t for t, _ in line) for line in lines]
    assert rows == ["Plan", "", "• one thing", "  • nested x", "2. second", "  make test"]
    assert lines[0] == [("Plan", "title")] and lines[-1][1] == ("make test", "dim")


def test_layout_of_growing_sections_wraps_only_new_lines_and_matches_layout() -> None:
    lines = [[("12:00 ", "dim"), ("Claude  ", "accent"), (f"line {i} " * (i % 9), "normal")]
             for i in range(300)]  # fmt: skip
    laid = Layout()
    for count in (1, 2, 50, 51, 300):
        for on in (True, False):
            sections = [
                Section("Summary", [kv("Result", "ok")]),
                Section("Activity", lines[:count], on),
            ]
            sections.append(Section("Empty"))
            assert laid(sections, 60) == layout(sections, 60)
    kept = laid._kept[id(lines[0])]
    assert kept.lines[0] is lines[0] and len(kept.lines) == 300
    changed = [*lines[:299], [("replaced", "normal")]]  # the unfinished line, now whole
    assert laid([Section("A", changed)], 60) == layout([Section("A", changed)], 60)
    assert laid([Section("A", changed)], 33) == layout([Section("A", changed)], 33)  # resized
    other = [[("x", "normal")] for _ in range(10)]
    assert laid([Section("A", other)], 33) == layout([Section("A", other)], 33)
    assert laid([Section("A", other)], 3) == layout([Section("A", other)], 3)
