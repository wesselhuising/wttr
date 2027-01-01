from __future__ import annotations

import json

import pytest

from wttr.page import layout, plain
from wttr.sanitize import text_width
from wttr.transcript import CUT_NOTE, Stream, is_stream, transcript


def ev(**fields: object) -> str:
    return json.dumps(fields)


INIT = ev(type="system", subtype="init", model="claude-opus-5-6")
SAID = ev(
    type="assistant",
    timestamp="2026-12-29T08:02:02.859Z",
    message={"content": [{"type": "text", "text": "Checking traffic.\nThen the sitemap."}]},
)
TOOL = ev(
    type="assistant",
    message={
        "content": [{"type": "tool_use", "name": "Bash", "input": {"command": "git status\n--x"}}]
    },
)
RESULT = ev(
    type="user",
    message={
        "content": [
            {"type": "tool_result", "content": "On branch main\nclean\n", "is_error": False}
        ]
    },
)
FAILED = ev(
    type="user",
    message={
        "content": [
            {
                "type": "tool_result",
                "content": [{"type": "text", "text": "\x1b[31mdenied"}],
                "is_error": True,
            }
        ]
    },
)
DONE = ev(
    type="result",
    subtype="success",
    num_turns=7,
    duration_ms=125_000,
    total_cost_usd=0.4321,
    result="Shipped one fix.\nFiled #3.",
    permission_denials=[{"tool_name": "Bash", "tool_input": {"command": "rm -rf build"}}],
)


def text(sections: list) -> str:  # type: ignore[type-arg]
    return "\n".join(line for s in sections for line in plain(s))


def test_plain_text_logs_are_left_alone() -> None:
    assert transcript("All done.\nBye", live=False) is None
    assert not is_stream("") and not is_stream("[1, 2]") and not is_stream('"x"')


def test_live_transcript_while_running() -> None:
    log = "\n".join([INIT, SAID, TOOL, RESULT, FAILED, '{"type":"assis'])  # last line half written
    sections = transcript(log, live=True)
    assert sections is not None
    assert [s.title for s in sections] == ["Activity · live"] and sections[0].on
    out = text(sections)
    assert "Claude  Checking traffic." in out and "Then the sitemap." in out
    assert "▸ Bash  git status" in out and "--x" not in out
    assert "↳ On branch main  (+1 lines)" in out
    assert "denied" in out


def test_finished_transcript_has_summary_and_answer() -> None:
    sections = transcript("\n".join([INIT, SAID, DONE]), live=True)
    assert sections is not None
    assert [s.title for s in sections] == ["Summary", "Activity", "Final answer"]
    out = text(sections)
    assert "Result    finished" in out and "Turns     7" in out and "Took      2m 5s" in out
    assert "Cost      $0.43" in out and "1 permission request(s)" in out and "rm -rf build" in out
    assert "Shipped one fix." in out


def test_rows_are_clean_and_fit() -> None:
    sections = transcript("\n".join([INIT, SAID, TOOL, FAILED, DONE]), live=False)
    assert sections is not None
    for row in layout(sections, 50):
        assert sum(text_width(t) for t, _ in row) == 50
        assert all("\x1b" not in t for t, _ in row)


def test_opencode_and_codex_events_show_as_activity() -> None:
    from wttr.page import plain
    from wttr.transcript import transcript

    said = {"type": "text", "text": "Looking."}
    ran = {"status": "completed", "input": {"command": "git status"}, "output": "clean\nok"}
    failed = {"name": "APIError", "data": {"message": "Update OpenCode"}}
    opencode = "\n".join(
        json.dumps(e)
        for e in [
            {"type": "text", "timestamp": 1798555736431, "sessionID": "s", "part": said},
            {
                "type": "tool_use",
                "sessionID": "s",
                "part": {"type": "tool", "tool": "bash", "state": ran},
            },
            {"type": "error", "sessionID": "s", "error": failed},
        ]
    )
    (activity,) = transcript(opencode, live=True) or []
    text = "\n".join(plain(activity))
    assert activity.title == "Activity · live"
    assert (
        "OpenCode  Looking." in text
        and "▸ bash  git status" in text
        and "↳ clean  (+1 lines)" in text
    )
    assert "Update OpenCode" in text
    codex = "\n".join(
        json.dumps(e)
        for e in [
            {"type": "item.completed", "item": {"type": "agent_message", "text": "Done it."}},
            {"type": "item.completed", "item": {"type": "command_execution", "command": "make test",
                                                "aggregated_output": "FAIL x", "exit_code": 2}},
            {"type": "turn.completed", "usage": {}},
        ]
    )  # fmt: skip
    (activity,) = transcript(codex, live=True) or []
    text = "\n".join(plain(activity))
    assert (
        activity.title == "Activity" and "Codex  Done it." in text and "▸ shell  make test" in text
    )


CODEX = "\n".join(
    ev(type="item.completed", item={"type": t, "text": f"{t} {i}", "command": "ls"})
    for i, t in enumerate(["agent_message", "command_execution", "reasoning"] * 3)
)
LOGS = {
    "claude": "\n".join(
        [INIT, SAID, TOOL, RESULT, "not json", FAILED, SAID, ev(type="result", result="Hi.\nOk")]
    ),
    "codex": CODEX + "\n" + ev(type="turn.completed"),
    "plain": "hello\n\nworld {}\n" + SAID,
    "blank first": "\n\n" + INIT + "\n" + SAID,
}


@pytest.mark.parametrize("name", sorted(LOGS))
@pytest.mark.parametrize("live", [True, False])
def test_reading_a_log_bit_by_bit_gives_the_same_as_reading_it_whole(name: str, live: bool) -> None:
    text = LOGS[name]
    for step in (1, 7, 50, 333):
        stream, fed = Stream(), 0
        for end in [*range(step, len(text), step), len(text)]:
            # What a live log gives: whole lines, and the line still being written.
            whole = text.rfind("\n", 0, end) + 1
            if whole > fed:
                stream.feed(text[fed:whole])
                fed = whole
            assert stream.sections(live, text[fed:end]) == transcript(text[:end], live)
        assert stream.sections(live, text[fed:]) == transcript(text, live)


def test_a_cut_log_says_so_at_the_top() -> None:
    sections = transcript(INIT + "\n" + SAID, live=False, cut=True)
    assert sections is not None and sections[0].title == "Cut"
    assert plain(sections[0]) == [CUT_NOTE]
    page = Stream(cut=True).feed("plain words").page(live=False)
    assert [s.title for s in page] == ["Cut", "Output"]
