"""Every key, in every mode, without curses."""

# A mode is asserted, a key pressed, another mode asserted: mypy narrowing cannot see that.
# mypy: disable-error-code="comparison-overlap"

from __future__ import annotations

import dataclasses

import pytest

from wttr.agentcron import Job, JobsResult, Run, RunsResult
from wttr.board import (
    AddComment,
    ApplyChange,
    AskQuestion,
    Board,
    CancelRun,
    Create,
    Delete,
    DraftWorker,
    ImportChanges,
    Mode,
    Move,
    OpenAsk,
    OpenDetail,
    OpenLog,
    OpenRuns,
    OpenSchedule,
    ProposeChange,
    Quit,
    Refresh,
    RunJob,
    SetPaused,
    StartTicket,
)

from helpers import task


@pytest.fixture
def board() -> Board:
    """A board that asks y/N first (WTTR_CONFIRM=1); bare() acts at once, the default."""
    b = Board(confirm_actions=True)
    b.set_tasks(
        [
            task(1, "first inbox", run_id="r1", job="shop-ci"),
            task(2, "second inbox"),
            task(3, "third inbox", project="shop"),
            task(4, "a todo", "todo"),
            task(5, "doing it", "doing"),
        ]
    )
    return b


def press(board: Board, *keys: str) -> list[object]:
    return [board.handle_key(k) for k in keys]


def sel(board: Board) -> int | None:
    return board.selected.id if board.selected else None


@pytest.mark.parametrize(("right", "left"), [("l", "h"), ("right", "left")])
def test_columns(board: Board, right: str, left: str) -> None:
    assert board.col == 0
    press(board, left)
    assert board.col == 0
    press(board, right)
    assert (board.col, sel(board)) == (1, 4)
    press(board, right, right, right)
    assert (board.col, sel(board)) == (3, None)
    press(board, left)
    assert board.col == 2


@pytest.mark.parametrize(("down", "up"), [("j", "k"), ("down", "up")])
def test_rows(board: Board, down: str, up: str) -> None:
    assert sel(board) == 1
    press(board, up)
    assert sel(board) == 1
    press(board, down)
    assert sel(board) == 2
    press(board, down, down, down)
    assert sel(board) == 3
    press(board, up)
    assert sel(board) == 2


def test_rows_in_empty_column(board: Board) -> None:
    board.col = 3
    press(board, "j", "k", "g", "G")
    assert board.rows[3] == 0 and board.selected is None


def test_g_and_G(board: Board) -> None:
    press(board, "G")
    assert sel(board) == 3
    press(board, "g")
    assert sel(board) == 1


def test_columns_remember_their_row(board: Board) -> None:
    press(board, "G", "l", "h")
    assert sel(board) == 3


def test_H_and_L_return_moves(board: Board) -> None:
    assert board.handle_key("L") == Move(1, "todo")
    assert board.handle_key("H") is None
    assert "Already in Inbox" in board.message
    board.col = 2
    assert board.handle_key("H") == Move(5, "todo")
    assert board.handle_key("L") == Move(5, "done")
    board.col = 3
    assert board.handle_key("L") is None
    assert board.message == "No ticket selected"


def test_cursor_follows_moved_ticket(board: Board) -> None:
    moved = [t if t.id != 1 else task(1, "first inbox", "todo") for t in board.tasks]
    board.set_tasks(moved, select_id=1)
    assert (board.col, sel(board)) == (1, 1)


def test_set_tasks_keeps_selection_and_clamps(board: Board) -> None:
    press(board, "j")
    board.set_tasks([task(9, "new"), *board.tasks])
    assert sel(board) == 2
    board.set_tasks([task(1)])
    assert sel(board) == 1
    board.set_tasks([])
    assert board.selected is None
    assert board.rows == [0, 0, 0, 0]


def test_enter_opens_detail(board: Board) -> None:
    assert board.handle_key("enter") == OpenDetail(1)
    board.col = 3
    assert board.handle_key("enter") is None


def test_o_opens_log_only_with_a_run(board: Board) -> None:
    assert board.handle_key("o") == OpenLog("r1")
    press(board, "j")
    assert board.handle_key("o") is None
    assert "not reported by an agentcron run" in board.message
    board.col = 3
    assert board.handle_key("o") is None


def test_n_creates_a_ticket(board: Board) -> None:
    press(board, "n")
    assert board.mode is Mode.NEW
    press(board, *"Fix q", "backspace", *"it")  # q and h etc. are text here, not commands
    assert board.input == "Fix it"
    assert board.handle_key("enter") == Create("Fix it")
    assert board.mode is Mode.NORMAL


def test_n_empty_and_cancel(board: Board) -> None:
    press(board, "n", " ")
    assert board.handle_key("enter") is None
    assert "nothing added" in board.message
    press(board, "n", "a", "esc")
    assert board.mode is Mode.NORMAL and board.message == "Cancelled"


def test_text_input_ignores_named_keys(board: Board) -> None:
    press(board, "n", "left", "pagedown", "a")
    assert board.input == "a"


def test_dd_asks_before_delete(board: Board) -> None:
    press(board, "d", "d")
    assert board.mode is Mode.CONFIRM and board.confirm is not None
    assert board.confirm.effect == Delete(1)
    assert board.handle_key("y") == Delete(1)
    assert board.mode is Mode.NORMAL
    press(board, "d", "d")
    assert board.handle_key("Y") == Delete(1)


@pytest.mark.parametrize("key", ["n", "N", "esc", "enter", "x", "q"])
def test_anything_but_y_keeps_the_ticket(board: Board, key: str) -> None:
    press(board, "d", "d")
    assert board.handle_key(key) is None
    assert board.message == "Not deleted"
    assert board.mode is Mode.NORMAL


def test_x_without_ticket(board: Board) -> None:
    board.col = 3
    press(board, "x")
    assert board.mode is Mode.NORMAL


def test_filter_live_then_keep(board: Board) -> None:
    press(board, "/", *"shop")
    assert board.mode is Mode.FILTER
    assert [t.id for t in board.column(0)] == [1, 3]  # job and project match too
    press(board, "enter")
    assert board.mode is Mode.NORMAL and board.filter == "shop"
    press(board, "esc")
    assert board.filter == "" and board.message == "Filter cleared"


def test_filter_esc_clears_and_backspace(board: Board) -> None:
    press(board, "/", "z", "z", "backspace")
    assert board.filter == "z"
    assert board.selected is None
    press(board, "esc")
    assert board.filter == "" and board.mode is Mode.NORMAL
    assert sel(board) == 1


def test_filter_by_id_and_case(board: Board) -> None:
    press(board, "/", *"#5", "enter")
    assert [t.id for t in board.tasks if board.matches(t)] == [5]
    press(board, "/", "backspace", "backspace", *"THIRD", "enter")
    assert sel(board) == 3


def test_filter_keeps_selected_ticket(board: Board) -> None:
    press(board, "G", "/", *"inbox")
    assert sel(board) == 3


def test_help(board: Board) -> None:
    press(board, "?")
    assert board.mode is Mode.PAGER and board.pager is not None
    assert board.pager.title == "Keys"
    assert [s.title for s in board.pager.sections[:2]] == ["Chat", "Tickets"]
    assert board.handle_key("q") is None  # q closes help, it does not quit
    assert board.mode is Mode.NORMAL


def test_q_r_and_unknown(board: Board) -> None:
    assert board.handle_key("q") == Quit()
    assert board.handle_key("r") == Refresh()
    assert board.handle_key("z") is None
    assert board.handle_key("resize") is None


def test_message_clears_on_next_key(board: Board) -> None:
    board.message = "hello"
    press(board, "j")
    assert board.message == ""


def test_pager_keys() -> None:
    board = Board(width=20, height=7)  # 5 body lines: a frame around 20 lines is 22 rows
    board.open_pager("log", [f"line {i}" for i in range(20)], run_id="r1")
    pager = board.pager
    assert pager is not None and board.mode is Mode.PAGER
    press(board, "j", "down", "j")  # enter opens the links box now
    assert pager.offset == 3
    press(board, "k", "up")
    assert pager.offset == 1
    press(board, "G")
    assert pager.offset == 17
    press(board, "j")
    assert pager.offset == 17
    press(board, "g")
    assert pager.offset == 0
    press(board, " ")
    assert pager.offset == 5
    press(board, "f", "pagedown")
    assert pager.offset == 15
    press(board, "b", "pageup")
    assert pager.offset == 5
    press(board, "k", "k", "k", "k", "k", "k")
    assert pager.offset == 0
    assert board.handle_key("o") == OpenLog("r1")


@pytest.mark.parametrize("key", ["q", "esc", "h", "left"])
def test_pager_stack_closes(key: str) -> None:
    board = Board()
    board.open_pager("detail", ["a"], run_id="r1")
    board.open_pager("log", ["b"])
    assert board.handle_key("o") is None
    assert board.message == "No run linked here"
    press(board, key)
    assert board.pager is not None and board.pager.title == "detail"
    press(board, key)
    assert board.mode is Mode.NORMAL and board.pager is None


def test_pager_wraps_to_width_and_resizes() -> None:
    board = Board(width=10, height=4)
    board.open_pager("x", ["a" * 25])
    rows = ["".join(t for t, _ in r) for r in board.pager_lines()]
    assert rows[0].startswith("╭─") and rows[-1].startswith("╰")
    assert [r.count("a") for r in rows[1:-1]] == [6, 6, 6, 6, 1]  # 10 wide, minus frame
    assert all(len(r) == 10 for r in rows)
    press(board, "G")
    assert board.pager is not None and board.pager.offset == 5
    board.set_size(80, 24)
    assert board.pager.offset == 0


JOBS = JobsResult(
    (
        Job("alpha", last_state="succeeded", last_run_id="r_a"),
        Job("beta", last_state="running", last_run_id="r_b"),
        Job("gamma", paused=True),
        Job("delta", last_state="queued", last_run_id="r_d"),
    )
)


@pytest.fixture
def sboard(board: Board) -> Board:
    board.set_jobs(JOBS)
    return board


@pytest.mark.parametrize("key", ["tab"])
def test_tab_switches_to_schedules_and_back(sboard: Board, key: str) -> None:
    press(sboard, key)
    assert sboard.focus == "schedules" and sboard.selected_job == JOBS.jobs[0]
    press(sboard, "j", "j", "j", "j")
    assert sboard.selected_job == JOBS.jobs[3]
    press(sboard, "k", "g")
    assert sboard.sched == 0
    press(sboard, "G", key)
    assert sboard.focus == "tickets" and sboard.sched == 3
    assert sel(sboard) == 1  # the ticket cursor did not move
    press(sboard, key, "esc")
    assert sboard.focus == "tickets"


def test_no_schedules_no_focus(board: Board) -> None:
    press(board, "tab")
    assert board.focus == "tickets" and board.message == "No schedules to choose from"


def test_schedule_actions(sboard: Board) -> None:
    press(sboard, "tab")
    assert sboard.handle_key("enter") == OpenSchedule("alpha")
    assert sboard.handle_key("o") == OpenLog("r_a")
    assert sboard.handle_key("p") == SetPaused("alpha", True)
    assert sboard.handle_key("R") is None and sboard.mode is Mode.CONFIRM
    assert sboard.confirm is not None and sboard.confirm.question == "Start a run of alpha now?"
    assert sboard.handle_key("y") == RunJob("alpha")
    assert sboard.mode is Mode.NORMAL and sboard.focus == "schedules"
    press(sboard, "R", "n")
    assert sboard.message == "Not started"
    press(sboard, "c")
    assert sboard.message == "alpha has no run going on"
    press(sboard, "j", "c")
    assert sboard.confirm is not None and sboard.confirm.effect == CancelRun("r_b")
    assert sboard.handle_key("y") == CancelRun("r_b")
    press(sboard, "R")
    assert sboard.confirm is not None and "already going" in sboard.confirm.question
    press(sboard, "esc", "j")
    assert sboard.handle_key("p") == SetPaused("gamma", False)
    press(sboard, "o")
    assert sboard.message == "gamma has not run yet"
    press(sboard, "j", "c")
    assert sboard.mode is Mode.NORMAL and "not started yet" in sboard.message


def test_ticket_keys_from_schedules(sboard: Board) -> None:
    press(sboard, "tab")
    assert sboard.handle_key("q") == Quit()
    press(sboard, "l")
    assert sboard.focus == "tickets" and sboard.col == 1
    press(sboard, "tab", "n")
    assert sboard.focus == "tickets" and sboard.mode is Mode.NEW


def test_schedule_cursor_follows_the_name(sboard: Board) -> None:
    press(sboard, "tab", "j")
    sboard.set_jobs(JobsResult((Job("aaa"), *JOBS.jobs)))
    assert sboard.selected_job is not None and sboard.selected_job.name == "beta"
    sboard.set_jobs(JobsResult(error="gone"))
    assert sboard.focus == "tickets" and sboard.selected_job is None


def test_run_and_pause_from_schedule_details(sboard: Board) -> None:
    sboard.open_pager("alpha", ["x"], run_id="r_a", job="alpha")
    assert sboard.handle_key("p") == SetPaused("alpha", True)
    press(sboard, "R")
    assert sboard.mode is Mode.CONFIRM
    assert sboard.handle_key("y") == RunJob("alpha")
    assert sboard.mode is Mode.PAGER  # back in the details
    sboard.open_pager("ticket", ["x"])
    assert sboard.handle_key("R") is None and sboard.mode is Mode.PAGER


RUNS = RunsResult((Run("r_3", job="a"), Run("r_2", job="b"), Run("r_1", job="a")))


def test_v_opens_history_and_enter_opens_a_log(sboard: Board) -> None:
    assert sboard.handle_key("v") == OpenRuns("")
    sboard.show_history("")
    assert sboard.mode is Mode.RUNS and sboard.history is not None and sboard.history.loading
    sboard.set_history("", RUNS)
    press(sboard, "j", "j", "j")
    assert sboard.history.row == 2
    assert sboard.handle_key("enter") == OpenLog("r_1")
    sboard.open_pager("Run log r_1", ["x"], run_id="r_1")
    press(sboard, "q")
    assert sboard.mode is Mode.RUNS  # back to the history, not the board
    assert sboard.handle_key("r") == OpenRuns("")
    press(sboard, "k", "g")
    assert sboard.history.row == 0
    sboard.set_history("", RunsResult((Run("r_4"), *RUNS.runs)))
    assert sboard.history.selected is not None and sboard.history.selected.id == "r_3"
    sboard.set_history("other", RunsResult())  # a late answer for a view now closed
    assert len(sboard.history.runs) == 4
    press(sboard, "q")
    assert sboard.mode is Mode.NORMAL and sboard.history is None


def test_v_on_a_schedule_shows_only_its_runs(sboard: Board) -> None:
    press(sboard, "tab", "j")
    assert sboard.handle_key("v") == OpenRuns("beta")


def test_empty_history(sboard: Board) -> None:
    sboard.show_history("")
    sboard.set_history("", RunsResult(error="boom"))
    press(sboard, "enter")
    assert sboard.message == "No run selected"


def test_P_cycles_projects_across_tickets_schedules_and_runs() -> None:
    board = Board()
    board.set_tasks([task(1, "a", project="shop"), task(2, "b", project="blog"), task(3, "c")])
    board.set_jobs(JobsResult((Job("shop-ci", repo="/x/shop"), Job("blog-seo", repo="/y/blog"))))
    assert board.projects == ["blog", "shop"]
    press(board, "P")
    assert board.project == "blog" and board.message == "Project: blog"
    assert [t.id for t in board.column(0)] == [2]
    assert [j.name for j in board.schedules] == ["blog-seo"]
    board.show_history("")
    board.set_history("", RunsResult((Run("r1", job="shop-ci"), Run("r2", job="blog-seo"))))
    assert board.history is not None and [r.id for r in board.history.runs] == ["r2"]
    press(board, "q", "P", "P")
    assert board.project == "" and board.message == "All projects"
    assert len(board.column(0)) == 3


def test_P_without_projects(board: Board) -> None:
    board.set_tasks([task(1, "a")])
    press(board, "P")
    assert board.project == "" and "No projects yet" in board.message


def test_job_project_and_short_name() -> None:
    assert Job("shop-ci", repo="/src/shop/").project == "shop"
    assert Job("x", repo="/src/site.git").project == "site"
    assert Job("x").project == "" and Job("x").short == "x"
    assert Job("shop-ci", repo="/src/shop").short == "ci"
    assert Job("shop-", repo="/src/shop").short == "shop-"


def test_c_comments_on_a_ticket(board: Board) -> None:
    press(board, "c", *"use v2", "backspace", "3")
    assert board.mode is Mode.COMMENT and board.input == "use v3"
    assert board.handle_key("enter") == AddComment(1, "use v3")
    assert board.mode is Mode.NORMAL
    press(board, "c", "esc")
    assert board.message == "Cancelled"
    press(board, "c", " ", "enter")
    assert board.message == "Empty comment: nothing added"


def test_S_starts_claude_and_sets_up_the_runner_first(board: Board) -> None:
    press(board, "S")
    assert "has no project" in board.message  # ticket 1 has none
    board.set_tasks([task(1, "a", project="shop"), task(2, "b", project="shop")])
    press(board, "S")
    assert board.message == "agentcron is not answering, so Claude cannot be started"
    board.set_jobs(JobsResult((Job("shop-ci", repo="/x/shop"),)))
    assert board.handle_key("S") == DraftWorker("shop", 1)  # no runner yet: draft one
    paused = Job("shop-tickets", repo="/x/shop", paused=True)
    board.set_jobs(JobsResult((Job("shop-ci", repo="/x/shop"), paused)))
    assert board.handle_key("S") == DraftWorker("shop", 1)  # paused runners never run: fix
    runner = Job("shop-tickets", repo="/x/shop")  # never fires: no next_fire
    board.set_jobs(JobsResult((Job("shop-ci", repo="/x/shop"), runner)))
    assert [j.name for j in board.schedules] == ["shop-ci"]  # the runner is not a schedule
    press(board, "S")
    assert board.confirm is not None and board.confirm.question == "Start Claude on #1 in shop?"
    assert board.handle_key("y") == StartTicket(1, "shop-tickets")
    board.tasks = [dataclasses.replace(board.tasks[0], agent="working")]
    press(board, "S")
    assert board.message == "#1 is already being worked on"


def test_c_and_S_from_a_tickets_details(board: Board) -> None:
    board.open_pager("Ticket #2", ["x"], task_id=2)
    press(board, "c", *"ok", "enter")
    assert board.mode is Mode.PAGER  # back in the details after the comment
    board.open_pager("log", ["x"])
    assert board.handle_key("c") is None and board.mode is Mode.PAGER


def test_e_asks_for_a_schedule_change_and_y_applies(sboard: Board) -> None:
    press(sboard, "tab", "e", *"run at 10")
    assert sboard.mode is Mode.CHANGE and sboard.change_job == "alpha"
    assert sboard.handle_key("enter") == ProposeChange("alpha", "run at 10")
    sboard.open_pager("Proposed change · alpha", ["diff"], job="alpha", proposal=True)
    assert sboard.handle_key("e") is None and sboard.mode is Mode.PAGER  # not on a proposal
    assert sboard.handle_key("y") == ApplyChange("alpha")
    press(sboard, "n")
    assert sboard.pager is None and sboard.message == "Discarded: nothing was changed"
    sboard.open_pager("alpha", ["details"], job="alpha")
    press(sboard, "e", "esc")
    assert sboard.mode is Mode.PAGER and sboard.message == "Cancelled"


def test_moving_into_todo_queues_the_ticket_for_claude(board: Board) -> None:
    board.set_tasks(
        [task(1, "a", project="shop"), task(2, "b"), task(3, "c", "doing", project="shop")]
    )
    press(board, "L")
    assert board.mode is Mode.NORMAL  # without agentcron it is only a move
    board.set_jobs(JobsResult((Job("shop-ci", repo="/x/shop"),)))
    assert board.handle_key("L") == DraftWorker("shop", 1)  # no runner yet: set one up
    board.set_jobs(
        JobsResult((Job("shop-ci", repo="/x/shop"), Job("shop-tickets", repo="/x/shop")))
    )
    assert board.handle_key("L") == StartTicket(1, "shop-tickets")  # no question: the move is it
    press(board, "j")
    assert board.handle_key("L") == Move(2, "todo")  # no project: nobody to take it
    board.tasks = [dataclasses.replace(board.tasks[2], agent="working")]
    board.col = 2
    assert board.handle_key("H") == Move(3, "todo")  # being worked on: a plain move


def test_x_closes_and_dd_deletes_also_from_the_details(board: Board) -> None:
    assert press(board, "x") == [Move(1, "done")]
    assert press(board, "d", "d") == [None, None] and board.mode is Mode.CONFIRM
    assert press(board, "y") == [Delete(1)]
    assert press(board, "d", "j") == [None, None] and board.mode is Mode.NORMAL  # d then j: no
    board.open_pager("#1", [], task_id=1)
    assert press(board, "x") == [Move(1, "done")]
    press(board, "d", "d")
    assert board.mode is Mode.CONFIRM and not board.pagers
    board.set_tasks([task(9, "old", "done")])
    assert press(board, "y", "l", "l", "l", "x") == [Delete(1), None, None, None, None]
    assert board.message == "#9 is already done"


def ask(board: Board) -> None:
    """a, as the Controller carries it out: the conversation, the question box on top."""
    assert press(board, "a") == [OpenAsk(typing=True, chat=0)]  # a new chat
    board.open_pager("Ask wttr", [], ask=True)
    board.mode, board.input = Mode.ASK, ""


def test_a_opens_the_conversation_with_the_question_box(board: Board) -> None:
    ask(board)
    assert press(board, "h", "i", "?") == [None] * 3 and board.input == "hi?"
    assert press(board, "enter") == [AskQuestion("hi?")] and board.mode is Mode.PAGER
    press(board, "a")  # in the conversation: a asks again
    assert press(board, "esc") == [None] and board.mode is Mode.PAGER  # the answers stay
    press(board, "a")
    assert press(board, "enter") == [None] and board.message == "Nothing asked"
    press(board, "q")
    board.set_jobs(JobsResult((Job("shop-ci"),)))
    board.focus = "schedules"
    assert press(board, "a") == [OpenAsk(typing=True, chat=0)]


def test_w_watches_what_is_running(board: Board) -> None:
    board.set_jobs(JobsResult((Job("shop-ci"),)))
    assert press(board, "w") == [None] and board.message == "Nothing running now"
    board.set_jobs(JobsResult((Job("shop-ci", last_state="running", last_run_id="r9"),)))
    assert press(board, "w") == [OpenLog("r9")]
    board.set_jobs(
        JobsResult(
            (
                Job("shop-ci", last_state="running", last_run_id="r9"),
                Job("shop-tickets", last_state="running", last_run_id="r8"),
            )
        )
    )
    assert press(board, "w") == [OpenRuns("")] and "2 runs" in board.message


def test_conversation_keys(board: Board) -> None:
    board.open_pager("Ask wttr", [], ask=True)
    assert press(board, "y") == [None] and "No changes" in board.message
    board.imports = ["/src/shop"]
    assert press(board, "y") == [ImportChanges()]
    press(board, "a")
    assert board.mode is Mode.ASK
    assert press(board, "up") == [None] and board.mode is Mode.PAGER  # already showing it


def test_a_runner_with_the_old_name_still_runs_tickets() -> None:
    from wttr.board import is_runner, worker_job

    old = JobsResult((Job("shop-cards"),))
    assert worker_job("shop", old) == "shop-cards" and is_runner("shop-cards")
    both = JobsResult((Job("shop-cards"), Job("shop-tickets")))
    assert worker_job("shop", both) == "shop-tickets" == worker_job("shop")
    assert worker_job("") == ""


def test_by_default_nothing_asks_first() -> None:
    b = Board()
    b.set_tasks([task(1, "a", project="shop")])
    b.set_jobs(JobsResult((Job("shop-tickets", "0 0 31 2 *"),
                           Job("alpha", last_state="running", last_run_id="r_a"))))  # fmt: skip
    assert press(b, "d", "d") == [None, Delete(1)] and b.mode is Mode.NORMAL
    assert press(b, "S") == [StartTicket(1, "shop-tickets")]
    b.focus = "schedules"
    assert press(b, "R") == [RunJob("alpha")]
    assert press(b, "c") == [CancelRun("r_a")]


def test_u_undoes_a_delete(board: Board) -> None:
    from wttr.board import Undo

    assert press(board, "u") == [Undo()]


def test_wttr_ask_is_not_a_schedule() -> None:
    from wttr.board import job_label

    b = Board()
    b.set_jobs(JobsResult((Job("wttr-ask", "0 0 31 2 *"), Job("shop-tickets"), Job("shop-ci"))))
    assert [j.name for j in b.schedules] == ["shop-ci"]
    assert job_label("wttr-ask", "x") == "ask wttr" and job_label("shop-tickets", "x") == (
        "ticket runner"
    )


PROJECT_JOBS = JobsResult(
    (
        Job("shop-ci", repo="/x/shop", next_fire="2026-12-28T14:30:00Z", last_run_id="r1"),
        Job("blog-seo", repo="/y/blog", next_fire="2026-12-28T11:00:00Z"),
        Job("shop-deploy", repo="/x/shop", paused=True),
        Job("shop-tickets", repo="/x/shop"),  # a ticket runner: not a schedule
    )
)


def listed(board: Board) -> list[str]:
    return [r.job.name if r.job else f"[{r.project}]" for r in board.list_rows()]


def test_s_lists_every_schedule_by_project_and_acts_on_one(board: Board) -> None:
    board.set_jobs(PROJECT_JOBS)
    press(board, "s")
    assert board.mode is Mode.SCHEDULES
    assert listed(board) == ["[blog]", "blog-seo", "[shop]", "shop-ci", "shop-deploy"]
    press(board, "j", "j", "j")
    assert board.handle_key("enter") == OpenSchedule("shop-ci")
    assert board.handle_key("o") == OpenLog("r1")
    assert board.handle_key("v") == OpenRuns("shop-ci")
    board.show_history("shop-ci")  # as the Controller does
    press(board, "q")  # out of the runs: back on this screen
    assert board.mode is Mode.SCHEDULES
    press(board, "q")
    assert board.mode is Mode.NORMAL and board.listing is None


def test_schedules_screen_folds_and_filters(board: Board) -> None:
    board.set_jobs(PROJECT_JOBS)
    press(board, "s", "j", "h")  # on blog-seo: fold blog, the cursor goes to its header
    assert listed(board) == ["[blog]", "[shop]", "shop-ci", "shop-deploy"]
    assert board.listing is not None and board.listing.row == 0
    press(board, "l")
    assert "blog-seo" in listed(board)
    press(board, "z", "M")
    assert listed(board) == ["[blog]", "[shop]"]
    press(board, "z", "R", "G", "z", "a")
    assert listed(board) == ["[blog]", "blog-seo", "[shop]"]
    press(board, "/", *"dep", "enter")
    assert listed(board) == ["[shop]", "shop-deploy"]  # a filter shows folded ones too
    press(board, "esc")
    assert board.listing is not None and board.listing.filter == ""
    assert board.mode is Mode.SCHEDULES
    press(board, "esc")
    assert board.mode is Mode.NORMAL


def test_s_starts_on_the_schedule_chosen_in_up_next(board: Board) -> None:
    board.set_jobs(PROJECT_JOBS)
    press(board, "tab", "j")  # Up next: blog-seo, shop-ci, shop-deploy
    assert board.selected_job is not None and board.selected_job.name == "shop-ci"
    press(board, "s")
    rows = board.list_rows()
    assert board.listing is not None and rows[board.listing.row].job == board.selected_job


def test_a_project_named_otherwise_than_its_folder_finds_its_runner() -> None:
    from wttr.board import worker_job

    jobs = JobsResult(
        (
            Job("vacanseek-tickets", repo="/u/vacanseek_v2"),
            Job("vacanseek-scraper", repo="/u/vacanseek_v2"),
            Job("vacanseek-landing-tickets", repo="/u/vacanseek-landing"),
        )
    )
    assert worker_job("vacanseek_v2", jobs) == "vacanseek-tickets"
    assert worker_job("vacanseek-landing", jobs) == "vacanseek-landing-tickets"
    # No runner in that folder yet: the name a new one gets.
    assert worker_job("shop", jobs) == "shop-tickets"


def test_starting_a_ticket_uses_the_runner_of_its_folder() -> None:
    board = Board()
    board.set_jobs(JobsResult((Job("vacanseek-tickets", repo="/u/vacanseek_v2"),)))
    board.set_tasks([task(1, "Scrape faster", "todo", project="vacanseek_v2")])
    assert isinstance(board._start(board.tasks[0], ask=False), StartTicket)


def test_chats_new_follow_up_and_the_list(board: Board) -> None:
    from wttr.board import OpenChats

    assert press(board, "A") == [OpenChats()]
    board.chat = 7  # showing chat 7
    board.open_pager("Ask wttr", [], ask=True)
    assert press(board, "a") == [None] and board.mode is Mode.ASK
    press(board, "o", "k")
    assert press(board, "enter") == [AskQuestion("ok", 7)]  # a follows up in this chat
    assert press(board, "n") == [OpenAsk(typing=True, chat=0)] and board.chat == 0
    assert press(board, "c") == [OpenChats()]


def test_tab_moves_between_the_box_and_the_chats_under_it(board: Board) -> None:
    from wttr.storage import Chat

    board.mode, board.input, board.chat = Mode.ASK, "", 0
    press(board, "tab")
    assert board.ask_focus == "box" and board.message == "No earlier chats yet"
    board.chats = [
        Chat(9, "newest", 1, "answered", "", ""),
        Chat(7, "older", 3, "answered", "", ""),
    ]
    press(board, "h", "i")
    assert board.input == "hi"
    press(board, "tab")
    assert board.ask_focus == "chats" and board.chat_row == 0
    assert press(board, "j") == [None] and board.input == "hi"  # j moves, it is not typed
    assert press(board, "enter") == [OpenAsk(typing=True, chat=7)]  # continue chat 7
    assert board.chat == 7 and board.ask_focus == "box" and board.mode is Mode.ASK
    press(board, "tab")
    assert board.chat_row == 1  # the chat being continued is the one chosen
    assert press(board, "n") == [OpenAsk(typing=True, chat=0)] and board.chat == 0
    press(board, "tab", "tab")
    assert board.ask_focus == "box"
    press(board, "tab", "esc")
    assert board.mode is not Mode.ASK


def test_y_on_a_ticket_says_yes(board: Board) -> None:
    from wttr.board import AddComment

    board.set_tasks([task(1, "Add a security schedule", project="shop")])
    board.open_pager("#1", [], task_id=1)
    assert press(board, "y") == [AddComment(1, "Yes.")]


def test_select_tickets_like_vim(board: Board) -> None:
    from wttr.board import Batch

    board.confirm_actions = False
    press(board, "J", "J")  # shift-j selects from here down
    assert [t.id for t in board.chosen] == [1, 2, 3]
    press(board, "k")  # j / k move the end of the selection
    assert [t.id for t in board.chosen] == [1, 2]
    assert press(board, "x") == [Batch((Move(1, "done"), Move(2, "done")))]
    assert board.anchor is None  # done: the selection is gone
    press(board, "V", "j")
    assert press(board, "esc") == [None] and board.anchor is None
    press(board, "g", "j", "V", "j")  # from the second ticket to the third
    assert press(board, "d", "d") == [None, Batch((Delete(2), Delete(3)))]
    press(board, "g", "V", "j")
    assert press(board, "L") == [Batch((Move(1, "todo"), Move(2, "todo")))]
    press(board, "V", "c")
    assert board.message.startswith("That acts on one ticket")
    press(board, "l")  # another column: the selection stays behind
    assert board.anchor is None


def test_a_selection_asks_once_before_deleting(board: Board) -> None:
    from wttr.board import Batch

    press(board, "J", "J", "d", "d")
    assert board.mode is Mode.CONFIRM and board.confirm is not None
    assert board.confirm.question == "Delete these 3 tickets?"
    assert press(board, "y") == [Batch((Delete(1), Delete(2), Delete(3)))]
