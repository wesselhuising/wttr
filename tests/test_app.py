"""The controller with a real store and a fake agentcron: keys change the database."""

from __future__ import annotations

import dataclasses
import datetime as dt
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest

from wttr.agentcron import NO_OUTPUT, Client, Job, JobsResult, LogResult, LogTail, Run
from wttr.app import (
    JOBS_EVERY,
    JOBS_EVERY_ACTIVE,
    LIVE_EVERY,
    RELOAD_EVERY,
    Controller,
    describe_cron,
)
from wttr.board import Mode
from wttr.page import layout, plain
from wttr.storage import Store
from wttr.transcript import transcript

from helpers import NOW, Clock, FakeClient, InlineExecutor, PendingExecutor


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    with Store(tmp_path / "board.db") as s:
        s.add("older", job="shop-ci", project="shop", run_id="r_1")
        s.add("newer", body="line one\nline two", job="shop-ci", project="shop", run_id="r_2")
        yield s


def make(store: Store, client: Any = None, executor: Any = None, clock: Any = None) -> Controller:
    return Controller(
        store,
        cast(Client, client or FakeClient()),
        executor=executor or InlineExecutor(),
        clock=clock or Clock(),
        now=lambda: NOW,
    )


def test_loads_tickets_and_schedules(store: Store) -> None:
    c = make(store)
    assert [t.title for t in c.board.column(0)] == ["newer", "older"]
    c.request_jobs()
    c.poll()
    assert c.board.jobs is not None and c.board.jobs.jobs[0].name == "shop-ci"
    assert not c.board.jobs_loading


def test_L_and_H_persist(store: Store) -> None:
    c = make(store)
    c.handle("L")
    moved = store.get(2)
    assert moved is not None and moved.status == "todo"
    assert c.board.col == 1 and c.board.selected is not None and c.board.selected.id == 2
    assert c.board.message == "Moved #2 to To do · u undoes it"
    c.handle("L")
    c.handle("L")
    assert store.get(2).status == "done"  # type: ignore[union-attr]
    c.handle("H")
    assert store.get(2).status == "doing"  # type: ignore[union-attr]


def test_reopening_a_duplicate_shows_an_error(store: Store) -> None:
    c = make(store)
    store.move(2, "done")
    store.add("newer", job="shop-ci", project="shop")
    c.reload(select_id=2)
    c.handle("H")
    assert "cannot be reopened" in c.board.message
    assert store.get(2).status == "done"  # type: ignore[union-attr]


def test_dd_deletes_and_u_brings_it_back(store: Store) -> None:
    c = make(store)
    store.comment(2, "keep this")
    c.handle("d")
    c.handle("d")
    assert store.get(2) is None
    assert c.board.message == "Deleted #2 · u undoes it"
    assert c.board.selected is not None and c.board.selected.id == 1
    c.handle("u")
    back = store.get(2)
    assert back is not None and back.title == "newer" and c.board.message == "Brought back #2"
    assert [x.body for x in store.comments(2)] == ["keep this"]
    assert [x.run_id for x in store.sightings(2)] == ["r_2"]
    c.handle("u")
    assert c.board.message == "Nothing to undo"


def test_with_confirm_dd_asks_and_n_keeps(store: Store) -> None:
    c = make(store)
    c.board.confirm_actions = True
    c.handle("d")
    c.handle("d")
    c.handle("n")
    assert store.get(2) is not None
    c.handle("d")
    c.handle("d")
    c.handle("y")
    assert store.get(2) is None


def test_n_adds_and_dedups(store: Store) -> None:
    c = make(store)
    for key in ["n", *"Write docs", "enter"]:
        c.handle(key)
    assert c.board.message.startswith("Added #3")
    assert c.board.selected is not None and c.board.selected.title == "Write docs"
    for key in ["n", *"Write docs", "enter"]:
        c.handle(key)
    assert "Already on the board as #3, seen 2 times" in c.board.message


def test_enter_shows_detail_with_runs(store: Store) -> None:
    store.add("newer", job="shop-ci", project="shop", run_id="r_3")
    c = make(store)
    c.request_jobs()
    c.poll()
    c.handle("enter")
    assert c.board.mode is Mode.PAGER and c.board.pager is not None
    lines = "\n".join(c.board.pager.lines)
    assert "Schedule  shop-ci" in lines
    assert "last succeeded, next in 1h 0m" in lines
    assert "Seen      2 times" in lines
    assert "line one\nline two" in lines
    assert "r_2" in lines and "r_3" in lines
    assert c.board.pager.run_id == "r_3"


def test_enter_on_ticket_deleted_elsewhere(store: Store) -> None:
    c = make(store)
    store.delete(2)
    c.handle("enter")
    assert c.board.message == "That ticket is gone"
    assert c.board.mode is Mode.NORMAL


def test_o_opens_log(store: Store) -> None:
    client = FakeClient(logs={"r_2": LogResult(text="run output\nmore")})
    c = make(store, client)
    c.handle("o")
    c.poll()
    assert c.board.mode is Mode.PAGER and c.board.pager is not None
    assert c.board.pager.lines == ["run output", "more"]
    assert c.board.pager.title == "Run log r_2"
    c.handle("q")
    c.handle("enter")
    c.handle("o")  # from the detail view
    c.poll()
    assert c.board.pager is not None and c.board.pager.title == "Run log r_2"
    assert len(c.board.pagers) == 2


def test_o_with_failing_agentcron(store: Store) -> None:
    c = make(store, FakeClient())
    c.handle("o")
    c.poll()
    assert c.board.mode is Mode.NORMAL
    assert c.board.message == "Log unavailable: run not found"


def test_hanging_agentcron_never_blocks(store: Store) -> None:
    c = make(store, FakeClient(), PendingExecutor())
    c.request_jobs()
    c.handle("o")
    for _ in range(3):
        c.poll()
    assert c.board.jobs_loading and c.board.jobs is None
    assert c.board.message.startswith("Loading log")
    c.handle("j")  # keys still work
    c.handle("L")
    assert store.get(1).status == "todo"  # type: ignore[union-attr]


def test_raising_client_is_contained(store: Store) -> None:
    c = make(store, FakeClient(boom=True))
    c.request_jobs()
    c.poll()
    assert c.board.jobs == JobsResult(error="agentcron: client exploded")


def test_r_reloads_everything(store: Store) -> None:
    client = FakeClient()
    c = make(store, client)
    store.add("from a run", job="x")
    c.handle("r")
    c.poll()
    assert "from a run" in [t.title for t in c.board.tasks]
    assert client.calls == ["ls"]
    assert c.board.message == "Reloaded"


def test_tick_reloads_tickets_and_jobs(store: Store) -> None:
    clock, client = Clock(), FakeClient()
    c = make(store, client, clock=clock)
    with Store(store.path) as run:  # a run filing a ticket: another connection
        run.add("arrived later")
    c.tick()
    assert "arrived later" not in [t.title for t in c.board.tasks]
    clock.t += RELOAD_EVERY
    c.tick()
    assert "arrived later" in [t.title for t in c.board.tasks]
    assert client.calls == []
    clock.t += JOBS_EVERY
    c.tick()
    assert client.calls == ["ls"]


class CountingStore(Store):
    """Counts full reads of the ticket table."""

    reads = 0

    def __enter__(self) -> CountingStore:
        return self

    def tasks(self, **kw: Any) -> list[Any]:
        self.reads += 1
        return super().tasks(**kw)


def test_idle_ticks_do_not_read_every_ticket(tmp_path: Path) -> None:
    clock = Clock()
    with CountingStore(tmp_path / "board.db") as store:
        store.add("one")
        c = make(store, clock=clock)
        assert store.reads == 1
        for _ in range(40):  # 200 s without a change anywhere
            clock.t += RELOAD_EVERY
            c.tick()
        assert store.reads == 1
        with Store(store.path) as run:  # another process commits: the next reload sees it
            run.add("from a run")
        clock.t += RELOAD_EVERY - 0.1
        c.tick()
        assert store.reads == 1
        clock.t += 0.1
        c.tick()
        assert store.reads == 2 and "from a run" in [t.title for t in c.board.tasks]
        clock.t += RELOAD_EVERY
        c.tick()
        assert store.reads == 2


def test_a_write_during_a_reload_is_not_missed(tmp_path: Path) -> None:
    clock = Clock()
    with CountingStore(tmp_path / "board.db") as store, Store(store.path) as run:
        c = make(store, clock=clock)
        tasks = store.tasks

        def write_meanwhile(**kw: Any) -> list[Any]:
            found = tasks(**kw)  # the board has read; then a run commits before it is done
            run.add("landed mid-reload")
            return found

        store.tasks = write_meanwhile  # type: ignore[method-assign]
        clock.t += RELOAD_EVERY
        c.reload()
        store.tasks = tasks  # type: ignore[method-assign]
        assert "landed mid-reload" not in [t.title for t in c.board.tasks]
        clock.t += RELOAD_EVERY
        c.tick()
        assert "landed mid-reload" in [t.title for t in c.board.tasks]


def test_the_boards_own_writes_still_show(tmp_path: Path) -> None:
    clock = Clock()
    with CountingStore(tmp_path / "board.db") as store:
        store.add("one")
        c = make(store, clock=clock)
        for key in ["n", *"mine", "enter"]:
            c.handle(key)
        assert "mine" in [t.title for t in c.board.tasks]
        c.handle("L")  # own commits leave data_version alone: the action reloads itself
        assert [t.title for t in c.board.column(1)] == ["mine"]
        reads = store.reads
        clock.t += RELOAD_EVERY
        c.tick()
        assert store.reads == reads


def test_dates_move_on_without_a_reload(store: Store) -> None:
    clock = Clock()
    now = [NOW]
    c = Controller(
        store,
        cast(Client, FakeClient()),
        executor=InlineExecutor(),
        clock=clock,
        now=lambda: now[0],
        service=lambda: True,  # wttr serve wakes Later tickets; here nothing is written
    )
    store.comment(1, "tomorrow", until="2026-12-29")  # parked in Later
    c.reload()
    assert c.board.hidden(0) == 1 and c.board.today == "2026-12-28"
    now[0] = NOW + dt.timedelta(days=1)  # midnight passes, nothing is written
    clock.t += RELOAD_EVERY
    c.tick()
    assert c.board.today == "2026-12-29" and c.board.hidden(0) == 0
    assert c.board.done_since.startswith("2026-12-22")


def test_q_quits(store: Store) -> None:
    c = make(store)
    c.handle("q")
    assert c.quit
    c.close()


def test_schedule_details_and_actions(store: Store) -> None:
    client = FakeClient()
    c = make(store, client)
    c.request_jobs()
    c.poll()
    c.handle("tab")
    c.handle("enter")
    c.poll()
    assert c.board.mode is Mode.PAGER and c.board.pager is not None
    assert c.board.pager.job == "shop-ci"
    text = "\n".join(c.board.pager.lines)
    assert "0 9 * * *" in text and "2 open on the board" in text and "No runs yet" in text
    assert "every day at 09:00" in text
    c.handle("q")
    c.handle("R")
    c.handle("y")
    c.poll()
    assert c.board.message == "Started shop-ci (r_new, queued)"
    c.handle("p")
    c.poll()
    assert c.board.message == "Paused shop-ci"
    assert client.calls == ["ls", "show shop-ci", "run shop-ci", "ls", "pause shop-ci", "ls"]


def test_action_errors_are_shown(store: Store) -> None:
    jobs = JobsResult((Job("shop-ci", last_state="running", last_run_id="r_9"),))
    c = make(store, FakeClient(jobs=jobs))
    c.request_jobs()
    c.poll()
    c.handle("tab")
    c.handle("c")
    c.handle("y")
    c.poll()
    assert c.board.message == "agentcron cancel failed (exit 1): not running"


def test_jobs_refresh_faster_while_a_run_is_going(store: Store) -> None:
    clock = Clock()
    client = FakeClient(jobs=JobsResult((Job("shop-ci", last_state="queued"),)))
    c = make(store, client, clock=clock)
    c.request_jobs()
    c.poll()
    clock.t += JOBS_EVERY_ACTIVE
    c.tick()
    assert client.calls == ["ls", "ls"]


def test_v_loads_history_and_refreshes_while_running(store: Store) -> None:
    clock, client = Clock(), FakeClient()
    c = make(store, client, clock=clock)
    c.handle("v")
    c.poll()
    assert c.board.mode is Mode.RUNS and c.board.history is not None
    assert [r.id for r in c.board.history.runs] == ["r_2", "r_1"]
    clock.t += JOBS_EVERY_ACTIVE
    c.tick()
    assert client.calls == ["runs", "runs"]  # r_2 is still running
    c.handle("enter")
    c.poll()
    assert c.board.message == "Log unavailable: run not found"


def test_empty_log_of_a_running_run_says_so(store: Store) -> None:
    run = Run(
        "r_2", job="shop-ci", state="running", started_at="2026-12-28T11:45:00Z", worktree="/w"
    )
    jobs = JobsResult((Job("shop-ci", last_state="running", last_run_id="r_2"),), running=(run,))
    c = make(store, FakeClient(jobs=jobs, logs={"r_2": LogResult(text=NO_OUTPUT)}))
    c.request_jobs()
    c.poll()
    c.handle("o")
    c.poll()
    assert c.board.pager is not None
    assert c.board.pager.lines[0] == "This run is still going: 15m so far."
    assert "/w" in c.board.pager.lines[-1]


@pytest.mark.parametrize(
    ("expr", "words"),
    [
        ("23 9 * * *", "every day at 09:23"),
        ("37 11 * * 1", "every Monday at 11:37"),
        ("0 8 * * 0", "every Sunday at 08:00"),
        ("17 10 2 * *", "on day 2 of every month at 10:17"),
        ("*/5 * * * *", ""),
        ("0 9 1 1 *", ""),
        ("every 1h", ""),
        ("0 9 * * 9", ""),
    ],
)
def test_describe_cron(expr: str, words: str) -> None:
    assert describe_cron(expr) == words


def test_log_of_a_running_run_follows_live(store: Store) -> None:
    clock = Clock()
    run = Run("r_2", job="shop-ci", state="running", started_at="2026-12-28T11:45:00Z")
    jobs = JobsResult((Job("shop-ci", last_state="running", last_run_id="r_2"),), running=(run,))
    step = '{"type":"assistant","message":{"content":[{"type":"text","text":"step %d"}]}}'
    client = FakeClient(jobs=jobs, logs={"r_2": LogResult(text=step % 1)})
    c = make(store, client, clock=clock)
    c.request_jobs()
    c.poll()
    c.handle("o")
    c.poll()
    pager = c.board.pager
    assert pager is not None and pager.live and pager.follow and pager.log
    assert "Claude  step 1" in pager.lines
    client.log_results["r_2"] = LogResult(text="\n".join(step % i for i in range(1, 40)))
    clock.t += LIVE_EVERY
    c.tick()
    assert "Claude  step 39" in pager.lines
    assert pager.offset > 0  # it followed the new lines down
    c.handle("g")
    assert not pager.follow  # scrolling up stops following
    done = JobsResult((Job("shop-ci", last_state="succeeded", last_run_id="r_2"),))
    client.jobs = done
    c.request_jobs(force=True)
    c.poll()
    clock.t += LIVE_EVERY
    c.tick()
    assert not pager.live  # the run ended: no more fetching
    calls = len(client.calls)
    clock.t += LIVE_EVERY * 3
    c.tick()
    assert len(client.calls) == calls


def test_new_ticket_gets_the_shown_project(store: Store) -> None:
    c = make(store)
    c.handle("P")  # the store's tickets are in "shop"
    assert c.board.project == "shop"
    for key in ["n", *"Fix it", "enter"]:
        c.handle(key)
    added = next(t for t in store.tasks() if t.title == "Fix it")
    assert added.project == "shop"


def test_comment_and_start_from_the_board(store: Store) -> None:
    jobs = JobsResult((Job("shop-tickets", repo="/x/shop"),))
    client = FakeClient(jobs=jobs)
    c = make(store, client)
    c.request_jobs()
    c.poll()
    c.handle("enter")  # details of #2
    for key in ["c", *"Use the new route", "enter"]:
        c.handle(key)
    assert c.board.message == "Commented on #2"
    assert c.board.pager is not None
    assert any("Use the new route" in line for line in c.board.pager.lines)
    assert c.board.comment_counts == {2: 1}
    c.handle("S")
    c.handle("y")
    c.poll()
    task = store.get(2)
    assert task is not None and (task.status, task.agent) == ("todo", "queued")
    assert "run shop-tickets" in client.calls
    assert "queued" in "\n".join(c.board.pager.lines)


def test_start_while_the_worker_runs_does_not_start_it_twice(store: Store) -> None:
    jobs = JobsResult((Job("shop-tickets", repo="/x/shop", last_state="running"),))
    client = FakeClient(jobs=jobs)
    c = make(store, client)
    c.request_jobs()
    c.poll()
    c.handle("S")
    c.poll()
    assert "run shop-tickets" not in client.calls
    assert c.board.message == "Queued #2: shop-tickets is running and will take it"


def test_change_a_schedule_with_claude(store: Store, tmp_path: Path) -> None:
    from wttr.editing import FileChange, Proposal

    target = tmp_path / "shop-ci.toml"
    target.write_text('schedule = "0 9 * * *"\n')
    asked: list[tuple[str, str]] = []

    def editor(job: str, request: str) -> Proposal:
        asked.append((job, request))
        change = FileChange(target, target.read_text(), 'schedule = "0 10 * * *"\n')
        return Proposal(job, request, [change], "Moved it to 10:00.")

    c = Controller(
        store, cast(Client, FakeClient()), executor=InlineExecutor(), clock=Clock(),
        now=lambda: NOW, editor=editor,
    )  # fmt: skip
    c.request_jobs()
    c.poll()
    c.handle("tab")
    for key in ["e", *"run at ten", "enter"]:
        c.handle(key)
    c.poll()
    assert asked == [("shop-ci", "run at ten")]
    assert c.board.pager is not None and c.board.pager.proposal
    assert "1 file change(s)" in c.board.message
    assert target.read_text() == 'schedule = "0 9 * * *"\n'  # nothing written yet
    c.handle("y")
    c.poll()
    c.poll()
    assert target.read_text() == 'schedule = "0 10 * * *"\n'
    assert c.board.message == "Changed 1 file(s) of shop-ci"
    assert c.board.pager is not None and not c.board.pager.proposal  # fresh details


def test_first_S_sets_up_the_runner_then_starts_the_ticket(store: Store, tmp_path: Path) -> None:
    from wttr.editing import FileChange, Proposal

    target = tmp_path / "shop-tickets.toml"

    def drafter(project: str, names: list[str]) -> Proposal:
        assert (project, names) == ("shop", ["shop-ci"])
        proposal = Proposal("shop-tickets", "set up", [FileChange(target, "", "x = 1\n")], "why")
        proposal.runner = True
        return proposal

    client = FakeClient(jobs=JobsResult((Job("shop-ci", repo="/x/shop"),)))
    c = Controller(
        store, cast(Client, client), executor=InlineExecutor(), clock=Clock(), now=lambda: NOW,
        drafter=drafter,
    )  # fmt: skip
    c.request_jobs()
    c.poll()
    c.handle("S")  # on ticket #2, project shop: no runner yet
    assert c.board.pager is not None and c.board.pager.title == "Ticket runner · shop-tickets"
    assert c.board.message == "First ticket in shop: y sets up its runner and starts it"
    assert not target.exists()
    c.handle("y")
    c.poll()
    c.poll()
    assert target.read_text() == "x = 1\n"
    assert client.calls.index("resume shop-tickets") < client.calls.index("run shop-tickets")
    task = store.get(2)
    assert task is not None and (task.status, task.agent) == ("todo", "queued")
    assert c.board.pager is None  # back on the board


def test_a_paused_runner_is_repaired_before_the_ticket_starts(store: Store, tmp_path: Path) -> None:
    from wttr.editing import Proposal

    repaired: list[tuple[str, bool]] = []

    def repairer(name: str, paused: bool) -> Proposal:
        repaired.append((name, paused))
        proposal = Proposal(name, "fix", [], "why")
        proposal.runner = True
        return proposal

    jobs = (Job("shop-ci", repo="/x/shop"), Job("shop-tickets", repo="/x/shop", paused=True))
    client = FakeClient(jobs=JobsResult(jobs))
    c = Controller(
        store, cast(Client, client), executor=InlineExecutor(), clock=Clock(), now=lambda: NOW,
        repairer=repairer,
    )  # fmt: skip
    c.request_jobs()
    c.poll()
    c.handle("S")
    assert repaired == [("shop-tickets", True)]
    assert c.board.message == "shop-tickets needs a fix first: y fixes it and starts the ticket"
    c.handle("y")
    c.poll()
    c.poll()
    assert client.calls.index("resume shop-tickets") < client.calls.index("run shop-tickets")


def test_queued_tickets_keep_the_runner_going(store: Store) -> None:
    clock = Clock()
    runner = Job("shop-tickets", repo="/x/shop", last_state="succeeded")
    client = FakeClient(jobs=JobsResult((Job("shop-ci", repo="/x/shop"), runner)))
    c = Controller(
        store, cast(Client, client), executor=InlineExecutor(), clock=clock, now=lambda: NOW
    )
    c.request_jobs()
    c.poll()
    assert "run shop-tickets" not in client.calls  # nothing queued
    store.start(2)  # queued as the last run was ending
    c.request_jobs(force=True)
    c.poll()
    assert client.calls.count("run shop-tickets") == 1
    assert c.board.message == "Started shop-tickets (r_new, queued)"
    c.request_jobs(force=True)
    c.poll()
    assert client.calls.count("run shop-tickets") == 1  # the service needs a moment
    clock.t += 121
    client.jobs = JobsResult((dataclasses.replace(runner, last_state="failed"),))
    c.request_jobs(force=True)
    c.poll()
    assert client.calls.count("run shop-tickets") == 1  # never loop on a failing runner


def test_conversation_newest_first_unless_oldest(tmp_path: Path) -> None:
    import datetime as dt

    from wttr.app import detail_page
    from wttr.page import plain
    from wttr.paths import oldest_first

    with Store(tmp_path / "b.db") as store:
        task = store.add("t", "Where: here.").task
        store.comment(task.id, "first", author="you")
        store.comment(task.id, "second", author="claude")
        comments, found = store.comments(task.id), store.get(task.id)
    assert found is not None
    task = found
    now = dt.datetime.now(dt.timezone.utc)
    talk = plain(detail_page(task, [], None, now, comments)[2])
    assert talk[0].startswith("c adds") and talk.index("  second") < talk.index("  first")
    talk = plain(detail_page(task, [], None, now, comments, oldest=True)[2])
    assert talk.index("  first") < talk.index("  second") and talk[-1].startswith("c adds")
    assert oldest_first({"WTTR_COMMENTS": "oldest"}) and not oldest_first({})


def counted(store: Store, name: str) -> list[int]:
    """Count calls of one of the store's methods (over the API each is a request)."""
    calls: list[int] = []
    real = getattr(store, name)

    def wrapper(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        return real(*args, **kwargs)

    setattr(store, name, wrapper)
    return calls


def test_open_questions_are_looked_for_every_LIVE_EVERY_not_every_tick(store: Store) -> None:
    clock = Clock()
    c = make(store, clock=clock)
    looked = counted(store, "open_questions")
    for key in "jkjk":  # keys and ticks between two looks ask nothing
        c.handle(key)
        c.tick()
    assert looked == []
    clock.t += LIVE_EVERY
    for _ in range(8):
        c.tick()
        c.handle("j")
    assert len(looked) == 1
    clock.t += LIVE_EVERY
    c.tick()
    c.tick()
    assert len(looked) == 2


def test_a_question_being_answered_is_still_followed_every_LIVE_EVERY(store: Store) -> None:
    import json

    from wttr.ask import JOB
    from wttr.manifest import NEVER

    clock, client = Clock(), FakeClient()
    c = make(store, client, clock=clock)
    clock.t += LIVE_EVERY
    c.tick()  # nothing open yet
    store.ask("why?")  # asked elsewhere (wttr ask, the hub); wttr serve's run claims it
    store.claim_question("r_9")
    client.log_results["r_9"] = LogResult(json.dumps({"type": "assistant"}))
    c.tick()
    assert client.calls.count("logs r_9") == 0  # within LIVE_EVERY of the last look
    clock.t += LIVE_EVERY
    c.tick()
    c.tick()
    assert client.calls.count("logs r_9") == 1
    clock.t += LIVE_EVERY
    c.tick()
    assert client.calls.count("logs r_9") == 2
    client.log_results["r_9"] = LogResult(json.dumps({"type": "result", "result": "Because."}))
    c.board.set_jobs(JobsResult((Job(JOB, NEVER, last_state="succeeded", last_run_id="r_9"),)))
    clock.t += LIVE_EVERY
    c.tick()
    assert store.questions()[-1].answer == "Because."


class GrowingClient(FakeClient):
    """A running run's log that grows; records the offsets the board asks from."""

    def __init__(self, jobs: JobsResult) -> None:
        super().__init__(jobs=jobs)
        self.text = ""
        self.since: list[int] = []
        self.fail = False

    def log_tail(self, run_id: str, since: int = 0) -> LogTail:
        self.since.append(since)
        if self.fail:
            return LogTail(error="agentcron did not answer within 5s")
        self.log_results[run_id] = LogResult(text=self.text)
        return super().log_tail(run_id, since)


STEP = '{"type":"assistant","message":{"content":[{"type":"text","text":"step %d"}]}}\n'


def running() -> JobsResult:
    run = Run("r_2", job="shop-ci", state="running", started_at="2026-12-28T11:45:00Z")
    return JobsResult((Job("shop-ci", last_state="running", last_run_id="r_2"),), running=(run,))


def open_live(store: Store, client: GrowingClient, clock: Clock) -> Controller:
    c = make(store, client, clock=clock)
    c.board.set_size(80, 30)
    c.request_jobs()
    c.poll()
    c.handle("o")
    c.poll()
    return c


def test_a_live_log_reads_only_what_is_new_and_shows_the_same_as_a_full_read(
    store: Store,
) -> None:
    clock, client = Clock(), GrowingClient(running())
    client.text = STEP % 1 + '{"type":"assistant","mess'  # the run is writing a line
    c = open_live(store, client, clock)
    pager = c.board.pager
    assert pager is not None and pager.live and "Claude  step 1" in pager.lines
    for i in range(2, 30):
        client.text = client.text.rsplit("\n", 1)[0] + "\n" + "".join(STEP % i for _ in "ab")
        clock.t += LIVE_EVERY
        c.tick()
        full = transcript(client.text, live=True)
        assert full is not None and pager.sections == full
        assert c.board.pager_lines() == layout(full, 80)
    assert client.since[0] == 0 and client.since == sorted(client.since)
    assert c._follow is not None and c._follow.offset == len(client.text)
    assert all(since > 0 for since in client.since[1:])  # later reads ask only for the end
    shown = pager.sections
    clock.t += LIVE_EVERY
    c.tick()
    assert pager.sections is shown  # nothing new: no parsing, no layout


def test_a_live_log_stops_reading_when_the_run_ends_or_the_log_closes(store: Store) -> None:
    clock, client = Clock(), GrowingClient(running())
    client.text = STEP % 1
    c = open_live(store, client, clock)
    pager = c.board.pager
    assert pager is not None and pager.live
    client.text += '{"type":"result","subtype":"success","result":"Done."}\n'
    client.jobs = JobsResult((Job("shop-ci", last_state="succeeded", last_run_id="r_2"),))
    c.request_jobs(force=True)
    c.poll()
    clock.t += LIVE_EVERY
    c.tick()
    assert not pager.live and pager.sections[0].title == "Summary"
    reads = len(client.since)
    clock.t += LIVE_EVERY * 5
    c.tick()
    assert len(client.since) == reads
    c.handle("q")  # close the log
    c.tick()
    assert c._follow is None  # what was read is let go


def test_a_closed_live_log_is_no_longer_read(store: Store) -> None:
    clock, client = Clock(), GrowingClient(running())
    client.text = STEP % 1
    c = open_live(store, client, clock)
    c.handle("q")
    reads = len(client.since)
    for _ in range(5):
        clock.t += LIVE_EVERY
        c.tick()
    assert len(client.since) == reads and c._follow is None


def test_a_live_log_keeps_its_page_through_a_failed_read(store: Store) -> None:
    clock, client = Clock(), GrowingClient(running())
    client.text = STEP % 1
    c = open_live(store, client, clock)
    pager = c.board.pager
    assert pager is not None
    client.fail, client.text = True, client.text + STEP % 2
    clock.t += LIVE_EVERY
    c.tick()
    assert "Claude  step 1" in pager.lines and "Claude  step 2" not in pager.lines
    assert pager.live and not c.board.message.startswith("Log unavailable")
    client.fail = False
    clock.t += LIVE_EVERY
    c.tick()
    assert "Claude  step 2" in pager.lines


def test_a_live_log_cut_at_its_start_says_so(store: Store) -> None:
    clock, client = Clock(), GrowingClient(running())
    client.text = "".join(STEP % i for i in range(30_000))
    c = open_live(store, client, clock)
    pager = c.board.pager
    assert pager is not None and pager.sections[0].title == "Cut"
    assert "Claude  step 29999" in pager.lines and "Claude  step 0" not in pager.lines


def test_a_read_that_finishes_late_is_not_shown(store: Store) -> None:
    class Later(InlineExecutor):
        def __init__(self) -> None:
            self.held: list[Any] = []

        def submit(self, fn: Any, /, *args: Any, **kwargs: Any) -> Any:
            if getattr(self, "hold", False):
                from concurrent.futures import Future

                future: Future[Any] = Future()
                self.held.append((future, fn))
                return future
            return super().submit(fn, *args, **kwargs)

    clock, client, executor = Clock(), GrowingClient(running()), Later()
    client.text = STEP % 1
    c = make(store, client, executor=executor, clock=clock)
    c.board.set_size(80, 30)
    c.request_jobs()
    c.poll()
    c.handle("o")
    c.poll()
    executor.hold = True  # type: ignore[attr-defined]
    c._fetch_log("r_2", refresh=True)
    client.text += STEP % 2
    c._fetch_log("r_2", refresh=True)
    (first, read1), (second, read2) = executor.held
    second.set_result(read2())  # the newer read runs first ...
    first.set_result(read1())  # ... and the older one finishes after it
    c.poll()
    pager = c.board.pager
    assert pager is not None and "Claude  step 2" in pager.lines
    assert [line for line in plain(pager.sections[-1]) if "step" in line][-1].endswith("step 2")


def test_a_selection_moves_together_and_u_undoes_it_all(store: Store) -> None:
    c = make(store)
    tickets = [t.id for t in c.board.column(0)]
    assert len(tickets) >= 2
    c.handle("g")
    c.handle("J")
    c.handle("x")
    assert all(store.get(i).status == "done" for i in tickets[:2])  # type: ignore[union-attr]
    assert c.board.message == "Moved to Done: 2 tickets · u undoes it"
    c.handle("u")
    assert all(store.get(i).status == "inbox" for i in tickets[:2])  # type: ignore[union-attr]
    assert c.board.message == "Brought back 2 tickets"
    c.handle("g")
    c.handle("J")
    c.handle("d")
    c.handle("d")
    assert all(store.get(i) is None for i in tickets[:2])
    c.handle("u")
    assert all(store.get(i) is not None for i in tickets[:2])
