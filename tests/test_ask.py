"""Ask wttr: the questions table, wttr-ask's job, answers and the conversation."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import pytest

from wttr.agentcron import Client, Job, JobsResult, LogResult
from wttr.app import Controller
from wttr.ask import JOB, args, conversation, final_answer, job_change, next_text, places
from wttr.board import Mode
from wttr.manifest import NEVER
from wttr.storage import Store, StoreError

from helpers import NOW, Clock, FakeClient, InlineExecutor, task


@pytest.fixture
def store(tmp_path: Path) -> Any:
    with Store(tmp_path / "board.db") as s:
        yield s


def test_questions_are_claimed_in_order_and_answered(store: Store) -> None:
    first, second = store.ask("  why did pulse fail?  "), store.ask("what waits on me?")
    assert first.question == "why did pulse fail?" and first.state == "queued"
    assert store.open_questions() == 2
    claimed = store.claim_question("r_1")
    assert claimed is not None and claimed.id == first.id and claimed.run_id == "r_1"
    answered = store.answer_question(first.id, "The key expired.")
    assert answered.state == "answered" and answered.answered_at
    assert store.claim_question("r_2").id == second.id  # type: ignore[union-attr]
    assert store.claim_question("r_3") is None
    store.answer_question(second.id, "Nothing.", failed=True)
    assert [q.state for q in store.questions()] == ["answered", "failed"]
    assert store.open_questions() == 0
    with pytest.raises(StoreError):
        store.ask("   ")


def project(tmp_path: Path, name: str, manifest: bool = True) -> str:
    folder = tmp_path / name
    folder.mkdir()
    if manifest:
        (folder / "wttr.json").write_text("{}")
    return str(folder)


def test_job_may_do_what_the_owner_asks_but_not_write_jobs(tmp_path: Path) -> None:
    shop, blog = project(tmp_path, "shop"), project(tmp_path, "blog", manifest=False)
    jobs = JobsResult((Job("shop-ci", repo=shop), Job("blog-x", repo=blog)))
    out = args(jobs, "/cfg/mcp.json", ["cogny"])
    allowed = [out[i + 1] for i, a in enumerate(out) if a == "--allowedTools"]
    blocked = [out[i + 1] for i, a in enumerate(out) if a == "--disallowedTools"]
    dirs = [out[i + 1] for i, a in enumerate(out) if a == "--add-dir"]
    assert out[:3] == ["--output-format", "stream-json", "--verbose"]
    assert "--dangerously-skip-permissions" not in out and "bypassPermissions" not in out
    assert f"Edit(/{shop}/wttr.json)" in allowed and f"Write(/{shop}/wttr.json)" in allowed
    assert not any("blog/wttr.json" in rule for rule in allowed)  # no manifest there
    assert {"Bash(wttr ask --next)", "Bash(wttr add *)", "Bash(wttr rm *)",
            "Bash(agentcron logs *)", "mcp__cogny"} <= set(allowed)  # fmt: skip
    assert out[out.index("--permission-mode") + 1] == "auto"  # each action checked, not skipped
    assert {
        "Bash(agentcron run*)",
        "Bash(wttr import*)",
        "Bash(git push --force*)",
        "Edit(~/.config/agentcron/**)",
        "Edit(~/.claude/**)",
        "Bash(rm -rf *)",
    } <= set(blocked)
    assert "Bash(git push*)" not in blocked  # pushing is the owner's call, checked by auto
    assert not any(rule.startswith(("Bash(*", "Bash(bash", "Bash(sh ")) for rule in allowed)
    assert dirs == [shop, blog, str(tmp_path)]  # and their folder, for new projects
    assert out[out.index("--mcp-config") + 1] == "/cfg/mcp.json"


def test_the_run_is_told_where_things_live(tmp_path: Path) -> None:
    shop = project(tmp_path, "shop")
    skill = Path(shop) / ".claude" / "skills" / "seo-check"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: seo-check\n---\n")
    env = {"XDG_CONFIG_HOME": str(tmp_path / "cfg")}
    text = "\n".join(places(JobsResult((Job("shop-ci", repo=shop),)), env))
    assert f"{tmp_path}/cfg/agentcron/jobs/" in text
    assert f"wttr.json {shop}/wttr.json" in text and "seo-check" in text
    assert f"New projects usually go in: {tmp_path}" in text
    assert f"{tmp_path}/cfg/wttr/settings.json" in text


def test_job_change_creates_then_matches(tmp_path: Path) -> None:
    created = job_change('schedule = "0 9 1 1 *"\nrunner = "claude"', "", tmp_path)
    assert created.runner and len(created.changes) == 1
    change = created.changes[0]
    assert change.path == tmp_path / f"{JOB}.toml" and not change.old
    assert f'schedule = "{NEVER}"' in change.new and change.new.startswith("# Made by wttr")
    change.path.write_text(change.new)
    assert job_change('schedule = "0 9 1 1 *"\nrunner = "claude"', "", tmp_path).changes == []
    assert job_change("", "agentcron: bad", tmp_path).error == "agentcron: bad"


def test_final_answer_is_the_last_result() -> None:
    log = "\n".join([
        json.dumps({"type": "assistant", "message": {"content": []}}),
        "not json",
        json.dumps({"type": "result", "result": "first"}),
        json.dumps({"type": "result", "result": "The key \x1b[31mexpired\x1b[0m.\n"}),
    ])  # fmt: skip
    assert final_answer(log) == "The key expired."
    assert final_answer("plain output") == ""


def test_next_text_has_board_history_and_question(store: Store) -> None:
    old = store.ask("first?")
    store.claim_question("r_1")
    store.answer_question(old.id, "yes")
    new = store.ask("second?", old.chat)  # the same chat
    other = store.ask("another chat?")
    text = next_text([task(1, "a ticket")], None, store.questions(), new, "now")
    assert "# The board now" in text and "#1 [inbox]" in text
    assert "Owner: first?\nYou: yes" in text
    assert "another chat" not in text  # a chat sees only its own history
    assert "first?" not in next_text([], None, store.questions(), other, "now")
    assert text.rstrip().endswith("## The question\nsecond?")


def test_conversation_page(store: Store) -> None:
    assert "press a" in conversation([], None)[0].lines[0][0][0]
    a, b, c = store.ask("one"), store.ask("two"), store.ask("three")
    store.claim_question("r_1")
    store.answer_question(a.id, "answer one")
    store.claim_question("r_2")
    pages = conversation(store.questions(), None, "shop:\nplan", lambda stamp: "09:41")
    titles = [p.title for p in pages]
    assert titles == ["You · #1 · 09:41", "wttr", "You · #2 · 09:41", "wttr",
                      "You · #3 · 09:41", "wttr", "Changes to import"]  # fmt: skip
    assert pages[3].lines[0][0][0] == "Working on it…"
    assert "Waiting for wttr-ask" in pages[5].lines[0][0][0]
    assert b.id and c.id


def make(store: Store, client: FakeClient) -> Controller:
    return Controller(
        store, cast(Client, client), executor=InlineExecutor(), clock=Clock(), now=lambda: NOW
    )


def test_asking_sets_up_the_job_then_answers_in_place(
    store: Store, tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setenv("AGENTCRON_CONFIG_DIR", str(tmp_path / "ac"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    client = FakeClient()
    c = make(store, client)
    c.handle("a")
    assert c.board.mode is Mode.ASK
    for key in "why?":
        c.handle(key)
    c.handle("enter")
    c.poll()
    assert [q.question for q in store.questions()] == ["why?"]
    # No wttr-ask yet: its job file is shown; y writes it, resumes it and starts a run.
    assert c.board.pager is not None and c.board.pager.proposal
    assert "sets it up" in c.board.message
    client.jobs = JobsResult((*client.jobs.jobs, Job(JOB, NEVER)))
    c.handle("y")
    c.poll()
    c.poll()
    assert (tmp_path / "ac" / "jobs" / f"{JOB}.toml").is_file()
    assert f"resume {JOB}" in client.calls and f"run {JOB}" in client.calls
    assert c.board.pager is not None and c.board.pager.ask
    # The run claims the question; when its log has the result and it ended, it is kept.
    question = store.claim_question("r_7")
    assert question is not None
    client.log_results["r_7"] = LogResult(json.dumps({"type": "result", "result": "Because."}))
    client.jobs = JobsResult((Job(JOB, NEVER, last_state="succeeded", last_run_id="r_7"),))
    c.board.set_jobs(client.jobs)
    c._check_questions()
    c.poll()
    assert store.questions()[-1].answer == "Because."
    assert "Because." in [line[0][0] for s in c.board.pager.sections for line in s.lines]


def test_a_run_that_ends_without_an_answer_fails_the_question(store: Store) -> None:
    client = FakeClient()
    c = make(store, client)
    store.ask("why?")
    store.claim_question("r_8")
    client.log_results["r_8"] = LogResult("killed")
    c.board.set_jobs(JobsResult((Job(JOB, NEVER, last_state="timed_out", last_run_id="r_8"),)))
    c._check_questions()
    c.poll()
    last = store.questions()[-1]
    assert last.state == "failed" and "without an answer" in last.answer
