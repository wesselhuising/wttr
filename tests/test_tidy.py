"""Later, replies that decide, reports that close themselves, and old Done folded away."""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from wttr import tidy
from wttr.agentcron import Job, JobsResult, Run, RunsResult
from wttr.board import Board
from wttr.cli import main
from wttr.storage import Store, StoreError

from helpers import FakeClient

UTC = dt.timezone.utc


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    with Store(tmp_path / "board.db") as s:
        yield s


def waiting(store: Store, project: str = "shop") -> int:
    task = store.add("Two pages compete", project=project, job=f"{project}-seo", run_id="r1").task
    store.start(task.id)
    store.claim(project=project, job=f"{project}-tickets")
    store.comment(task.id, "Need a decision", author=f"{project}-tickets", status="inbox",
                  agent="waiting")  # fmt: skip
    return task.id


# -- Later ---------------------------------------------------------------------------------


def test_until_parks_a_ticket_and_it_comes_back_to_the_runner_on_the_day(store: Store) -> None:
    tid = waiting(store)
    task = store.comment(tid, "Built the rest on the date", author="shop-tickets",
                         until="2027-01-28")  # fmt: skip
    assert (task.status, task.agent, task.until) == ("inbox", "", "2027-01-28")
    assert store.wake("2027-01-27") == []
    [woken] = store.wake("2027-01-28")
    assert (woken.status, woken.agent, woken.until) == ("todo", "queued", "")
    assert "Back from Later" in store.comments(tid)[-1].body


def test_a_parked_ticket_without_a_project_comes_back_to_the_inbox(store: Store) -> None:
    tid = store.add("Renew the domain").task.id
    store.comment(tid, "wait", until="2027-03-01")
    [woken] = store.wake("2027-03-02")
    assert (woken.status, woken.agent, woken.until) == ("inbox", "", "")


def test_until_must_be_a_date(store: Store) -> None:
    tid = store.add("x").task.id
    with pytest.raises(StoreError, match="not a date"):
        store.comment(tid, "wait", until="next week")


def test_moving_a_parked_ticket_by_hand_takes_it_out_of_later(store: Store) -> None:
    tid = store.add("x").task.id
    store.comment(tid, "wait", until="2027-03-01")
    assert store.move(tid, "todo").until == ""


# -- Replies -------------------------------------------------------------------------------


@pytest.mark.parametrize("text", ["done", "Done.", "close it", "fixed!", "klaar"])
def test_a_reply_of_done_closes_the_ticket(store: Store, text: str) -> None:
    tid = store.add("Approve the SSH login", project="shop", job="shop-feedback").task.id
    task = store.reply(tid, text)
    assert (task.status, task.agent) == ("done", "")
    assert store.comments(tid)[-1].body == text


def test_any_other_reply_hands_a_waiting_ticket_back_to_its_runner(store: Store) -> None:
    tid = waiting(store)
    task = store.reply(tid, "do it now")
    assert (task.status, task.agent) == ("todo", "queued")
    assert store.comments(tid)[-1].body == "do it now"


def test_a_reply_to_a_plain_report_stays_a_comment(store: Store) -> None:
    tid = store.add("x", project="shop", job="shop-seo").task.id
    task = store.reply(tid, "interesting, keep an eye on it")
    assert (task.status, task.agent) == ("inbox", "")


def test_the_cli_comment_of_the_owner_is_a_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("WTTR_DB", str(tmp_path / "b.db"))
    monkeypatch.delenv("AGENTCRON_JOB", raising=False)
    monkeypatch.delenv("AGENTCRON_RUN_ID", raising=False)
    with Store(tmp_path / "b.db") as s:
        tid = s.add("x").task.id
    assert main(["comment", str(tid), "done"]) == 0
    assert "closed it" in capsys.readouterr().out
    with Store(tmp_path / "b.db") as s:
        assert s.get(tid).status == "done"  # type: ignore[union-attr]


def test_a_runner_parks_with_the_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("WTTR_DB", str(tmp_path / "b.db"))
    monkeypatch.setenv("AGENTCRON_JOB", "shop-tickets")
    monkeypatch.setenv("AGENTCRON_RUN_ID", "r_20270101T000000Z_ABCDEFGH")
    with Store(tmp_path / "b.db") as s:
        tid = s.add("x", project="shop").task.id
    assert main(["comment", str(tid), "measured on the 28th", "--until", "2027-01-28"]) == 0
    assert "Later until 2027-01-28" in capsys.readouterr().out
    assert main(["list"]) == 0
    assert "No tasks." in capsys.readouterr().out
    assert main(["list", "--all"]) == 0
    assert f"#{tid}" in capsys.readouterr().out


# -- Quiet reports -------------------------------------------------------------------------


def client_with_runs(*started: str, state: str = "succeeded") -> FakeClient:
    client = FakeClient(jobs=JobsResult((Job("shop-seo", repo="/r/shop"),)))
    client.run_list = RunsResult(tuple(Run(f"r{i}", "shop-seo", state, started_at=s)
                                       for i, s in enumerate(started)))  # fmt: skip
    return client


def quiet(store: Store, client: Any, after: int) -> list[Any]:
    return tidy.close_quiet(store, client, client.list_jobs(), after)


def report(store: Store, title: str = "Slow page") -> int:
    # A schedule that repeats its reports: one ticket reported twice.
    store.add("Repeated", project="shop", job="shop-seo", run_id="rA")
    store.add("Repeated", project="shop", job="shop-seo", run_id="rB")
    return store.add(title, project="shop", job="shop-seo", run_id="r0").task.id


def test_a_report_closes_after_three_good_runs_that_did_not_repeat_it(store: Store) -> None:
    tid = report(store)
    later = (dt.datetime.now(UTC) + dt.timedelta(hours=1)).isoformat()
    client = client_with_runs(later, later)
    assert quiet(store, client, 3) == []
    client = client_with_runs(later, later, later)
    closed = {t.id: t for t in quiet(store, client, 3)}
    assert closed[tid].status == "done"
    assert "Closed by wttr" in store.comments(tid)[-1].body


def test_failed_runs_and_runs_before_the_report_do_not_count(store: Store) -> None:
    report(store)
    before = (dt.datetime.now(UTC) - dt.timedelta(hours=1)).isoformat()
    later = (dt.datetime.now(UTC) + dt.timedelta(hours=1)).isoformat()
    for client in (client_with_runs(before, before, before),
                   client_with_runs(later, later, later, state="failed")):  # fmt: skip
        assert quiet(store, client, 3) == []


def test_reports_the_owner_or_a_runner_is_on_stay_open(store: Store) -> None:
    mine = report(store, "Mine")
    store.comment(mine, "looking into it")
    parked = report(store, "Parked")
    store.comment(parked, "wait", until="2099-01-01")
    queued = report(store, "Queued")
    store.start(queued)
    later = (dt.datetime.now(UTC) + dt.timedelta(hours=1)).isoformat()
    client = client_with_runs(later, later, later)
    assert {t.id for t in quiet(store, client, 3)}.isdisjoint({mine, parked, queued})


def test_reports_of_a_schedule_agentcron_no_longer_has_stay_open(store: Store) -> None:
    store.add("x", project="shop", job="shop-gone", run_id="r0")
    later = (dt.datetime.now(UTC) + dt.timedelta(hours=1)).isoformat()
    client = client_with_runs(later, later, later)
    assert quiet(store, client, 3) == []
    assert quiet(store, client, 0) == []


# -- The board -----------------------------------------------------------------------------


def test_later_and_old_done_fold_away_and_a_search_finds_them(store: Store) -> None:
    parked = store.add("Parked one").task.id
    store.comment(parked, "wait", until="2027-01-28")
    store.add("Open one")
    old = store.add("Old done").task.id
    store.move(old, "done")
    board = Board(today="2027-01-01", done_since="9999-01-01")
    board.set_tasks(store.tasks())
    assert [t.title for t in board.column(0)] == ["Open one"]
    assert board.hidden(0) == 1 and board.column(3) == [] and board.hidden(3) == 1
    board.filter = "later"
    assert [t.title for t in board.column(0)] == ["Parked one"]
    board.filter = "old"
    assert [t.title for t in board.column(3)] == ["Old done"]
    board.filter, board.today = "", "2027-01-28"
    assert {t.title for t in board.column(0)} == {"Open one", "Parked one"}


def test_done_cutoff() -> None:
    now = dt.datetime(2027, 1, 10, tzinfo=UTC)
    assert tidy.done_cutoff(7, now).startswith("2027-01-03T00:00:00")
    assert tidy.done_cutoff(0, now) == ""


def test_a_schedule_that_never_repeats_its_reports_never_has_them_closed(store: Store) -> None:
    store.add("Finding", project="shop", job="shop-seo", run_id="r0")
    later = (dt.datetime.now(UTC) + dt.timedelta(hours=1)).isoformat()
    client = client_with_runs(later, later, later)
    assert quiet(store, client, 3) == []


def test_with_reply_starts_any_reply_hands_a_ticket_to_its_runner(store: Store) -> None:
    tid = store.add("x", project="shop", job="shop-seo").task.id
    assert store.reply(tid, "have a look").agent == ""
    task = store.reply(tid, "and fix it", starts=True)
    assert (task.status, task.agent) == ("todo", "queued")
    plain = store.add("no project").task.id
    assert store.reply(plain, "hm", starts=True).status == "inbox"  # no runner to hand it to


# -- Merged pull requests ------------------------------------------------------------------


def test_a_ticket_closes_once_its_pull_request_is_merged(store: Store) -> None:
    tid = waiting(store)
    link = "https://github.com/me/shop/pull/5"
    store.comment(tid, "replaces https://github.com/me/shop/pull/4", author="shop-tickets")
    store.comment(tid, f"PR ready for you to merge: {link}", author="shop-tickets",
                  status="inbox", agent="waiting")  # fmt: skip
    found = tidy.open_prs(store)
    assert [(t.id, url) for t, url in found] == [(tid, link)]
    assert tidy.close_merged(store, found, {link: "OPEN"}) == []
    [closed] = tidy.close_merged(store, found, {link: "MERGED"})
    assert closed.status == "done" and link in store.comments(tid)[-1].body


def test_only_the_runners_links_count_and_only_github_pull_requests(store: Store) -> None:
    mine = store.add("x", project="shop").task.id
    store.comment(mine, "see https://github.com/me/shop/pull/9")  # the owner's own link
    other = store.add("y", project="shop").task.id
    store.comment(other, "https://evil.example/pull/1", author="shop-tickets")
    assert tidy.open_prs(store) == []
    assert tidy.pr_state("https://github.com/me/shop/pull/1; rm -rf /") == ""


def test_a_parked_ticket_stays_parked_when_its_plan_pr_is_merged(store: Store) -> None:
    tid = waiting(store)
    store.comment(tid, "Plan merged: https://github.com/me/shop/pull/16; build on the 28th",
                  author="shop-tickets", until="2099-01-28")  # fmt: skip
    assert tidy.open_prs(store) == []
