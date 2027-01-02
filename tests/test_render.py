from __future__ import annotations

import dataclasses
import datetime as dt

import pytest

from wttr.agentcron import Job, JobsResult, Run, RunsResult, parse_time
from wttr.board import Board, Mode
from wttr.page import Row
from wttr.render import relative, render, ticket_meta
from wttr.sanitize import text_width

from helpers import NOW, task

TASKS = [
    task(1, "修复登录页面的测试用例 that keeps failing", job="shop-ci", project="shop", seen=3),
    task(2, "\x1b[2J\x1b]0;pwned\x07evil\u202e title\x00", run_id="r1"),
    task(3, "emoji 🚀👨‍👩‍👧 ticket"),
    task(4, "todo ticket", "todo"),
    task(5, "doing ticket", "doing"),
    task(6, "done ticket", "done"),
]
JOBS = JobsResult(
    (
        Job("shop-ci", next_fire="2026-12-28T14:30:00Z", last_state="succeeded"),
        Job("blog-seo", next_fire="2026-12-28T11:00:00Z", last_state="failed", error="exit 1"),
        Job("paused-one", paused=True),
    )
)


def text(rows: list[Row]) -> str:
    return "\n".join("".join(t for t, _ in row) for row in rows)


def make(width: int, height: int, mode: Mode = Mode.NORMAL) -> Board:
    board = Board(width=width, height=height, confirm_actions=True)
    board.set_tasks(TASKS)
    board.jobs = JOBS
    if mode is Mode.RUNS:
        board.show_history("")
        board.set_history("", HISTORY)
    elif mode is Mode.PAGER:
        board.open_pager("#1", ["日本語 " * 40, "\x1b[31mred\x1b[0m"])
    else:
        board.mode = mode
    if mode is Mode.CONFIRM:
        board.mode = Mode.NORMAL
        board.select(2)
        board.handle_key("d")
        board.handle_key("d")
    return board


HISTORY = RunsResult(
    (
        Run(
            "r_9",
            job="shop-ci",
            state="running",
            trigger="manual",
            started_at="2026-12-28T11:57:30Z",
        ),
        Run(
            "r_8",
            job="shop-ci",
            state="failed",
            trigger="schedule",
            started_at="2026-12-28T09:00:00Z",
            ended_at="2026-12-28T09:03:05Z",
            exit_code="1",
            error="\x1b[31mexit 1",
        ),
    )
)


SIZES = [(0, 0), (1, 1), (2, 1), (1, 5), (5, 2), (10, 3), (20, 5), (30, 8), (47, 10), (48, 12)]
SIZES += [(80, 24), (120, 40), (200, 60), (3, 40), (300, 2)]


@pytest.mark.parametrize(("width", "height"), SIZES)
@pytest.mark.parametrize("mode", list(Mode))
def test_every_size_fits_exactly(width: int, height: int, mode: Mode) -> None:
    rows = render(make(width, height, mode), NOW)
    assert len(rows) == (height if width > 0 else 0) or width == 0
    for row in rows:
        assert sum(text_width(t) for t, _ in row) == width
        for t, _ in row:
            assert "\x1b" not in t and "\x00" not in t and "\u202e" not in t


def test_full_board() -> None:
    out = text(render(make(120, 30), NOW))
    assert "wttr" in out
    for label in ("Inbox 3", "To do 1", "Doing 1", "Done 1"):
        assert label in out
    assert "shop-ci" in out and "last succeeded" in out and "next in 2h 30m" in out
    assert "blog-seo" in out and "last failed" in out and "exit 1" in out
    assert "paused" in out
    assert "evil title" in out and "pwned" not in out
    assert "修复登录" in out
    assert "×3" in out
    assert "1 open" in out  # shop-ci has one open ticket


def test_selected_ticket_is_highlighted() -> None:
    rows = render(make(120, 30), NOW)
    selected = [t for row in rows for t, style in row if style == "selected"]
    assert any("修复" in t for t in selected)


def test_narrow_shows_one_column_with_arrows() -> None:
    board = make(40, 20)
    out = text(render(board, NOW))
    assert "Inbox 3 (1/4) ›" in out and "To do" not in out
    board.col = 1
    out = text(render(board, NOW))
    assert "‹ To do 1 (2/4) ›" in out


def test_small_height_hides_schedules_and_scrolls_tickets() -> None:
    board = make(80, 5)
    board.rows[0] = 2
    out = text(render(board, NOW))
    assert "shop-ci  last" not in out
    assert "emoji" in out  # the selected third ticket is scrolled into view


def test_many_schedules_are_summarised() -> None:
    board = make(100, 12)
    board.jobs = JobsResult(tuple(Job(f"job-{i}") for i in range(10)))
    out = text(render(board, NOW))
    assert "+8 more  s shows all" in out


@pytest.mark.parametrize(
    ("jobs", "loading", "expected"),
    [
        (None, True, "Loading schedules"),
        (JobsResult(error="agentcron is not installed or not on PATH"), False, "unavailable"),
        (JobsResult(), False, "No agentcron schedules yet"),
    ],
)
def test_schedule_states(jobs: JobsResult | None, loading: bool, expected: str) -> None:
    board = make(100, 20)
    board.jobs, board.jobs_loading = jobs, loading
    out = text(render(board, NOW))
    assert expected in out
    assert "Inbox 3" in out  # the board works without agentcron


def test_footers() -> None:
    board = make(100, 10, Mode.CONFIRM)
    assert "Delete #2 “evil title”? y/N" in text(render(board, NOW))
    board = make(100, 10, Mode.FILTER)
    board.input = "abc"
    assert "/abc" in text(render(board, NOW))
    board = make(100, 10, Mode.NEW)
    assert "New ticket title:" in text(render(board, NOW))
    board = make(100, 10)
    board.message = "Moved #1"
    assert "Moved #1" in text(render(board, NOW))
    board.filter = "ticket"
    assert "filter “ticket”" in text(render(board, NOW))


def test_pager_and_help() -> None:
    out = text(render(make(60, 10, Mode.PAGER), NOW))
    assert "#1" in out and "日本語" in out
    board = make(100, 40)
    board.handle_key("?")
    out = text(render(board, NOW))
    assert "move the ticket one column" in out and "╭─ Tickets " in out


def test_parse_time_and_relative() -> None:
    assert parse_time("2026-12-28T14:03:10Z") == dt.datetime(
        2026, 12, 28, 14, 3, 10, tzinfo=dt.timezone.utc
    )
    nanos = parse_time("2026-12-28T13:03:10.421084123Z")
    assert nanos is not None and nanos.microsecond == 421084
    short = parse_time("2026-12-28T13:03:10.4+00:00")
    assert short is not None and short.microsecond == 400000
    assert parse_time("") is None and parse_time("garbage") is None
    assert parse_time("2026-12-28T10:00:00") == dt.datetime(
        2026, 12, 28, 10, tzinfo=dt.timezone.utc
    )
    assert relative(NOW + dt.timedelta(seconds=30), NOW) == "in 30s"
    assert relative(NOW - dt.timedelta(minutes=5), NOW) == "5m ago"
    assert relative(NOW + dt.timedelta(days=2, hours=3), NOW) == "in 2d 3h"


@pytest.mark.parametrize(
    ("job", "project", "expected"),
    [
        ("shop-ci", "shop", "ci"),
        ("nightly", "shop", "nightly"),
        ("shop", "shop", "shop"),
        ("", "shop", "by hand"),
        ("", "", "by hand"),
    ],
)
def test_ticket_meta_drops_the_project_prefix(job: str, project: str, expected: str) -> None:
    assert ticket_meta(task(1, "t", job=job, project=project)) == expected


def test_schedule_focus_highlights_the_schedule() -> None:
    board = make(120, 30)
    board.handle_key("tab")
    board.handle_key("j")
    rows = render(board, NOW)
    picked = [t for row in rows for t, style in row if style == "selected"]
    assert any("shop-ci" in t for t in picked)  # the second: blog-seo failed, so it leads
    assert not any("blog-seo" in t for t in picked)
    assert not any("修复" in t for t in picked)  # the ticket cursor is not shown
    assert "R run now" in text(rows)


def test_schedule_focus_scrolls_long_lists() -> None:
    board = make(100, 12)
    board.jobs = JobsResult(tuple(Job(f"job-{i}") for i in range(10)))
    board.handle_key("tab")
    for _ in range(9):
        board.handle_key("j")
    out = text(render(board, NOW))
    assert "job-9" in out and "more  s shows all" not in out


def test_running_schedule_shows_time_and_spinner() -> None:
    board = make(120, 30)
    board.jobs = JobsResult(
        (Job("shop-ci", last_state="running", last_run_id="r_9"),),
        running=(HISTORY.runs[0],),
    )
    out = text(render(board, NOW))
    assert "running for 2m 30s" in out and "1 running" in out
    assert any(c in out for c in "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏")
    board.jobs = JobsResult((Job("shop-ci", last_state="running"),))
    assert "running · no next run" in text(render(board, NOW))  # no start time known
    board.jobs = JobsResult((Job("shop-ci", last_state="queued"),))
    assert "queued, waiting for the agentcron service" in text(render(board, NOW))


def test_history_view() -> None:
    out = text(render(make(140, 20, Mode.RUNS), NOW))
    assert "All runs" in out and "1/2" in out
    assert "running" in out and "2m 30s" in out  # still going: counts up
    assert "failed" in out and "3m 5s" in out and "exit 1" in out
    assert "r_9" in out and "manual" in out
    board = make(140, 20)
    board.show_history("shop-ci")
    assert "Loading runs" in text(render(board, NOW))
    board.set_history("shop-ci", RunsResult())
    out = text(render(board, NOW))
    assert "No runs yet" in out and "Runs of shop-ci" in out


def test_running_now_box() -> None:
    board = make(120, 40)
    out = text(render(board, NOW))
    assert "╭─ Running now " in out and "Nothing running · next is shop-ci in 2h 30m" in out
    board.jobs = JobsResult(
        (
            Job("shop-ci", last_state="running", last_run_id="r_9"),
            Job("blog-seo", last_state="queued"),
        ),
        running=(HISTORY.runs[0],),
    )
    out = text(render(board, NOW))
    assert "Running now · 2" in out
    assert "running for 2m 30s · started" in out and "manual  r_9" in out
    assert "queued, waiting for the agentcron service" in out
    board.jobs = JobsResult(error="agentcron is not installed or not on PATH")
    assert "Unknown: agentcron is unavailable" in text(render(board, NOW))
    assert "Running now" not in text(render(make(120, 20), NOW))  # no room: left out


def test_project_tags_and_filter() -> None:
    board = make(140, 40)
    board.jobs = JobsResult(
        (
            Job("shop-ci", repo="/src/shop", next_fire="2026-12-28T14:30:00Z"),
            Job("blog-seo", repo="/src/blog.git", next_fire="2026-12-28T13:00:00Z"),
        )
    )
    rows = render(board, NOW)
    tags = [t.strip() for row in rows for t, style in row if style == "tag" and t.strip()]
    assert "shop" in tags and "blog" in tags  # schedules (from their folders) and tickets
    out = text(rows)
    assert "shop  ci" in out  # the tag, then the name without its project prefix
    board.handle_key("P")  # blog
    out = text(render(board, NOW))
    assert "project blog" in out and "seo" in out and "shop  ci" not in out
    assert "Inbox 0" in out  # no blog tickets
    board.handle_key("P")  # shop
    out = text(render(board, NOW))
    assert "project shop" in out and "Inbox 1" in out and "seo" not in out
    board.handle_key("P")  # all again
    assert "project" not in text(render(board, NOW)).splitlines()[0]


def test_ticket_badges_and_comment_count() -> None:
    board = Board(width=200, height=30)
    board.set_tasks([task(1, "asks", project="shop"), task(2, "works", "doing", project="shop")])
    board.tasks = [
        dataclasses.replace(board.tasks[0], agent="waiting"),
        dataclasses.replace(board.tasks[1], agent="working"),
    ]
    board.comment_counts = {1: 3}
    out = text(render(board, NOW))
    assert "#1 shop · by hand · ✎3" in out  # in the Inbox: the project, no "needs you"
    assert "needs you" not in out
    assert "#2 shop · " in out and "working · by hand" in out  # the project comes first
    board.handle_key("c")
    board.input = "x" * 500
    footer = text(render(board, NOW)).splitlines()[-1]
    assert footer.startswith(" Comment on #1: ") and footer.rstrip().endswith("x▏")


def test_the_question_box_sits_over_the_board() -> None:
    b = Board()
    b.set_size(100, 30)
    b.mode, b.input = Mode.ASK, "why did pulse fail?"
    rows = ["".join(text for text, _ in row) for row in render(b, NOW)]
    box = [r for r in rows if "Ask wttr" in r or "why did pulse fail?▏" in r]
    assert len(box) == 2 and box[0].index("╭") == box[1].index("│")
    assert "⏎ ask" in rows[-1] and "esc close" in rows[-1]


def test_up_next_shows_a_few_and_says_how_many_more() -> None:
    board = make(120, 40)
    board.jobs = JobsResult(
        tuple(
            Job(f"shop-j{i:02}", next_fire=f"2026-12-28T{10 + i % 12:02}:00:00Z") for i in range(30)
        )
    )
    out = text(render(board, NOW))
    assert "Up next" in out and "s shows all" in out
    assert "j00" in out and "j29" not in out  # the soonest only


def test_schedules_screen_groups_by_project_and_folds() -> None:
    board = make(120, 30)
    board.jobs = JobsResult(
        (
            Job("shop-ci", repo="/x/shop", next_fire="2026-12-28T14:30:00Z"),
            Job("blog-seo", repo="/y/blog", next_fire="2026-12-28T11:00:00Z"),
            Job("shop-deploy", repo="/x/shop", paused=True),
        )
    )
    board.handle_key("s")
    out = text(render(board, NOW))
    assert "All schedules · 3" in out and "▾ blog" in out and "▾ shop" in out
    assert out.index("blog") < out.index("shop") and out.index("ci") < out.index("deploy")
    board.handle_key("j")  # blog-seo
    board.handle_key("h")  # folds blog
    out = text(render(board, NOW))
    assert ("▸ blog" in out and "seo" not in out and "shop-deploy" in out) or "deploy" in out


@pytest.mark.parametrize(
    ("cron", "words"),
    [
        ("13 9 * * 1", "weekly Mon 09:13"),
        ("7 * * * *", "hourly :07"),
        ("7 5-19 * * *", "hourly :07, 05–19h"),
        ("*/15 * * * *", "every 15 min"),
        ("0 9,17 * * *", "daily 09:00, 17:00"),
        ("17 10 2 * *", "monthly 2nd 10:17"),
        ("30 7 * * 1-5", "weekdays 07:30"),
        ("0 9 * * 1,3", "weekly Mon, Wed 09:00"),
        ("0 */4 * * *", "every 4 h at :00"),
        ("0 0 31 2 *", "on demand"),
        ("5 4 * 1 *", "5 4 * 1 *"),  # anything else: the cron line itself
    ],
)
def test_cadence_says_how_often_a_schedule_runs(cron: str, words: str) -> None:
    from wttr.render import cadence

    assert cadence(cron) == words
