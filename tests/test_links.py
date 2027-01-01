"""enter in a page: open its links, copy its messages; pasting into a box."""

from __future__ import annotations

from typing import Any

import pytest

from wttr.app import copy_text, open_url
from wttr.board import (
    AskQuestion,
    Board,
    CopyText,
    Mode,
    OpenUrl,
    Pager,
    links_in,
)
from wttr.page import Section


def test_links_in_finds_each_link_once_without_trailing_punctuation() -> None:
    lines = [
        "PR ready for you to merge: https://github.com/me/shop/pull/5.",
        "(see https://example.com/a?b=1), and https://github.com/me/shop/pull/5 again",
        "wiki https://en.wikipedia.org/wiki/Foo_(bar) and ftp://no.example",
    ]
    assert links_in(lines) == [
        "https://github.com/me/shop/pull/5",
        "https://example.com/a?b=1",
        "https://en.wikipedia.org/wiki/Foo_(bar)",
    ]


def page(board: Board) -> Pager:
    pager = Pager(
        "Ask wttr",
        [
            Section("Answer", [[("Merged: https://github.com/me/shop/pull/5", "normal")]]),
            Section("You asked", [[("is it merged?", "normal")]]),
        ],
        ask=True,
    )
    board.pagers.append(pager)
    board.mode = Mode.PAGER
    return pager


def back_in_page(board: Board) -> bool:
    return board.mode is Mode.PAGER


def test_enter_in_a_page_offers_its_links_and_messages() -> None:
    board = Board()
    page(board)
    assert board.handle_key("enter") is None and board.mode is Mode.LINKS
    labels = [p.label for p in board.picks]
    assert labels == [
        "open  https://github.com/me/shop/pull/5",
        "copy  Answer",
        "copy  You asked",
        "copy  the whole page",
    ]
    assert board.handle_key("enter") == OpenUrl("https://github.com/me/shop/pull/5")
    assert back_in_page(board)
    board.handle_key("enter")
    assert board.handle_key("c") == CopyText("https://github.com/me/shop/pull/5", "the link")
    board.handle_key("enter")
    board.handle_key("j")
    effect = board.handle_key("enter")
    assert effect == CopyText("Merged: https://github.com/me/shop/pull/5", "Answer")
    board.handle_key("enter")
    assert board.handle_key("esc") is None and back_in_page(board)


def test_a_digit_opens_that_link_straight_away() -> None:
    board = Board()
    page(board)
    assert board.handle_key("1") == OpenUrl("https://github.com/me/shop/pull/5")
    assert board.handle_key("2") is None and "No link 2" in board.message


def test_a_pasted_newline_is_text_not_enter() -> None:
    board = Board()
    board.mode, board.input = Mode.ASK, ""
    board.paste("why did it fail?\nline two\r\nline three")
    assert board.mode is Mode.ASK  # not sent half-way
    assert board.input == "why did it fail?\nline two\nline three"  # its lines are kept
    effect = board.handle_key("enter")
    assert effect == AskQuestion("why did it fail?\nline two\nline three")


def test_a_long_paste_is_kept_whole() -> None:
    plan = "\n".join(f"| step {i} | `cmd --flag` | some words here |" for i in range(300))
    assert len(plan) > 10_000
    board = Board()
    board.mode, board.input = Mode.ASK, ""
    board.paste(plan)
    assert board.input == plan and not board.message
    board.mode, board.input = Mode.FILTER, ""
    board.paste("a\nb")
    assert board.input == "a b"  # a one-line box gets one line


def test_paste_outside_a_box_types_nothing() -> None:
    board = Board()
    board.paste("x\nd")  # d would close a ticket if it were read as keys
    assert board.mode is Mode.NORMAL and "Paste into a box" in board.message


class Calls:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []

    def __call__(self, *args: Any, **kwargs: Any) -> None:
        self.calls.append((args, kwargs))


def test_open_url_opens_only_plain_http_links(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("wttr.app.shutil.which", lambda name: f"/usr/bin/{name}")
    run = Calls()
    assert open_url("https://github.com/me/shop/pull/5", run).startswith("Opened")
    assert run.calls[0][0][0][1] == "https://github.com/me/shop/pull/5"
    for bad in ("file:///etc/passwd", "https://a.example/x y", "https://a.example/\x1b[2J"):
        assert open_url(bad, run).startswith("Not opened")
    assert len(run.calls) == 1


def test_copy_text_uses_the_first_clipboard_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "wttr.app.shutil.which", lambda name: "/usr/bin/xclip" if name == "xclip" else None
    )
    run = Calls()
    assert copy_text("a\nb", "the answer", run) == "Copied the answer (2 lines)"
    args, kwargs = run.calls[0]
    assert args[0][0] == "xclip" and kwargs["input"] == "a\nb"
    monkeypatch.setattr("wttr.app.shutil.which", lambda name: None)
    assert "No clipboard tool" in copy_text("x", "it", run)
