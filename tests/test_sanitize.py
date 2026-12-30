from __future__ import annotations

import pytest

from wttr.sanitize import (
    clean_line,
    clean_text,
    fit,
    pad,
    text_width,
    wrap,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("plain", "plain"),
        ("bell\x07 and nul\x00", "bell and nul"),
        ("\x1b[31mred\x1b[0m", "red"),
        ("\x1b]0;evil title\x07after", "after"),
        ("\x1b]8;;http://x\x1b\\link\x1b]8;;\x1b\\", "link"),
        ("clear\x1b[2J\x1b[Hscreen", "clearscreen"),
        ("bidi \u202eesrever\u202c", "bidi esrever"),
        ("isolate \u2066x\u2069", "isolate x"),
        ("c1 \x9b31m", "c1 31m"),
        ("line\nbreak\r\nand\ttab", "line break and tab"),
        ("sep\u2028para\u2029", "seppara"),
        ("surrogate \udcff", "surrogate "),
        ("backspace a\x08b", "backspace ab"),
    ],
)
def test_clean_line_removes_control_characters(raw: str, expected: str) -> None:
    assert clean_line(raw) == expected


def test_clean_line_keeps_emoji_joiner_and_wide_text() -> None:
    family = "\U0001f468\u200d\U0001f469\u200d\U0001f467"
    assert clean_line(family) == family
    assert clean_line("日本語 ok") == "日本語 ok"


def test_clean_text_keeps_lines_and_expands_tabs() -> None:
    assert clean_text("a\tb\r\n\x1b[1mc\x1b[0m\rd") == "a   b\nc\nd"


def test_widths() -> None:
    assert text_width("abc") == 3
    assert text_width("日本") == 4
    assert text_width("e\u0301") == 1  # combining accent
    assert text_width("\U0001f600") == 2


def test_fit_and_pad_never_exceed_width() -> None:
    assert fit("hello", 10) == "hello"
    assert fit("hello world", 5) == "hell…"
    assert fit("日本語テキスト", 5) == "日本…"
    assert text_width(fit("日本語テキスト", 5)) <= 5
    assert fit("abc", 0) == ""
    assert fit("abc", 1) == "…"
    assert pad("日本", 5) == "日本 "
    for width in range(8):
        assert text_width(pad("日本語テキスト", width)) == width


def test_wrap() -> None:
    assert wrap("", 10) == [""]
    assert wrap("one two three", 7) == ["one two", "three"]
    assert wrap("abcdefghij", 4) == ["abcd", "efgh", "ij"]
    assert wrap("abc", 0) == []
    for line in wrap("日本語のテキスト is wide", 5):
        assert text_width(line) <= 5
    assert wrap("日本", 1) == ["?", "?"]
