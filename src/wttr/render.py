"""Turn a Board into rows of styled text, without curses.

render() returns exactly board.height rows; each row is a list of (text, style) segments
whose total width is at most board.width cells. All text is cleaned here, again, so rows
from older databases or odd agentcron output cannot reach the terminal unfiltered.
"""

from __future__ import annotations

import datetime as dt

from .agentcron import (
    ACTIVE_STATES,
    FAILED_STATES,
    Job,
    JobsResult,
    Run,
    parse_time,
    short_name,
)
from .board import ASK_JOB, COLUMNS, Board, Mode, is_runner, job_label
from .page import Row, Segment
from .page import box as _box
from .page import row as _row
from .sanitize import clean_line, fit, pad, text_width, wrap
from .storage import AGENT_LABELS, STATUS_LABELS, STATUSES, Task

MIN_COLUMN = 11
GAP = 2  # cells between columns
HINTS: tuple[tuple[str, str], ...] = (
    ("a", "ask wttr"),
    ("v", "all runs"),
    ("w", "watch running"),
    ("h/l", "column"),
    ("j/k", "ticket"),
    ("H/L", "move"),
    ("⏎", "open"),
    ("o", "log"),
    ("n", "new"),
    ("c", "comment"),
    ("S", "start Claude"),
    ("x", "close"),
    ("dd", "delete"),
    ("V", "select"),
    ("/", "filter"),
    ("P", "project"),
    ("tab", "schedules"),
    ("?", "help"),
    ("q", "quit"),
)
SCHEDULE_HINTS = (
    ("a", "ask wttr"),
    ("j/k", "schedule"),
    ("⏎", "details"),
    ("R", "run now"),
    ("p", "pause/resume"),
    ("o", "last log"),
    ("c", "cancel run"),
    ("e", "change"),
    ("v", "runs"),
    ("w", "watch running"),
    ("tab", "tickets"),
    ("q", "quit"),
)
TICKET_PAGER_HINTS = (
    ("y", "yes"),
    ("j/k", "scroll"),
    ("enter", "links / copy"),
    ("c", "comment"),
    ("S", "start Claude"),
    ("x", "close"),
    ("dd", "delete"),
    ("o", "run log"),
    ("q", "back"),
)
ASK_HINTS = (("⏎", "ask"), ("tab", "your chats"), ("esc", "close"), ("↑", "this chat"))
CONVERSATION_HINTS = (
    ("a", "ask in this chat"), ("n", "new chat"), ("c", "chats"), ("enter", "links / copy"),
    ("y", "import changes"), ("o", "run log"), ("j/k", "scroll"), ("q", "back"),
)  # fmt: skip
PROPOSAL_HINTS = (("y", "apply / create"), ("n", "discard"), ("j/k", "scroll"))
PAGER_HINTS = (
    ("j/k", "scroll"),
    ("space/b", "page"),
    ("g/G", "top/end"),
    ("o", "run log"),
    ("q", "back"),
)
LIST_HINTS = (
    ("j/k", "row"),
    ("h/l", "fold"),
    ("⏎", "details"),
    ("R", "run now"),
    ("p", "pause"),
    ("o", "log"),
    ("/", "filter"),
    ("zM/zR", "fold all/none"),
    ("q", "back"),
)
UP_NEXT = 5  # schedules the Up next box shows; s shows them all
RUNS_HINTS = (("j/k", "run"), ("⏎", "log"), ("r", "reload"), ("q", "back"))
JOB_PAGER_HINTS = (
    ("e", "change with Claude"),
    ("j/k", "scroll"),
    ("R", "run now"),
    ("p", "pause/resume"),
    ("o", "last log"),
    ("q", "back"),
)


SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


def relative(when: dt.datetime, now: dt.datetime) -> str:
    seconds = int((when - now).total_seconds())
    text = span(abs(seconds))
    return f"in {text}" if seconds >= 0 else f"{text} ago"


def span(seconds: int) -> str:
    if seconds < 60:
        text = f"{seconds}s"
    elif seconds < 600 and seconds % 60:  # short runs: seconds matter
        text = f"{seconds // 60}m {seconds % 60}s"
    elif seconds < 3600:
        text = f"{seconds // 60}m"
    elif seconds < 86400:
        text = f"{seconds // 3600}h {seconds % 3600 // 60}m"
    else:
        text = f"{seconds // 86400}d {seconds % 86400 // 3600}h"
    return text


def job_style(job: Job) -> str:
    if job.error or job.last_state in FAILED_STATES:
        return "error"
    if job.paused:
        return "dim"
    if job.last_state == "succeeded":
        return "ok"
    return "warn" if job.last_state in ACTIVE_STATES else "normal"


def running_for(jobs: JobsResult | None, job: Job, now: dt.datetime) -> str:
    """How long the job's run has been going, or "" when that is not known."""
    run = jobs.run(job.last_run_id) if jobs else None
    started = parse_time(run.started_at) if run else None
    return span(max(0, int((now - started).total_seconds()))) if started else ""


def job_summary(job: Job, now: dt.datetime, jobs: JobsResult | None = None) -> str:
    if job.name == ASK_JOB and job.last_state not in ACTIVE_STATES:
        last = f"last {job.last_state} · " if job.last_state else ""
        return f"{last}on demand: runs when you ask wttr"
    if is_runner(job.name) and job.last_state not in ACTIVE_STATES:
        last = f"last {job.last_state} · " if job.last_state else ""
        return f"{last}on demand: runs when you start a ticket"
    if job.paused:
        nxt = "paused"
    else:
        when = parse_time(job.next_fire)
        nxt = f"next {relative(when, now)}" if when else "no next run"
    if job.last_state == "running":
        took = running_for(jobs, job, now)
        text = f"running for {took} · {nxt}" if took else f"running · {nxt}"
    elif job.last_state == "queued":
        text = f"queued, waiting for the agentcron service · {nxt}"
    elif job.last_state:
        text = f"last {job.last_state} · {nxt}"
    else:
        text = f"not run yet · {nxt}"
    return f"{text} · {job.error}" if job.error else text


def _schedule_rows(board: Board, width: int, budget: int, now: dt.datetime) -> list[Row]:
    result = board.jobs
    if budget <= 0:
        return []
    if result is None or (board.jobs_loading and not result.jobs and not result.error):
        return [_row(width, (" Loading schedules from agentcron…", "dim"))]
    if result.error:
        return [_row(width, (" Schedules unavailable: ", "error"), (result.error, "error"))]
    if not result.jobs:
        return [_row(width, (" No agentcron schedules yet", "dim"))]
    open_counts: dict[str, int] = {}
    for task in board.tasks:
        if task.status != "done" and task.job:
            open_counts[task.job] = open_counts.get(task.job, 0) + 1
    jobs = list(board.schedules)
    if not jobs:
        return [_row(width, (f" No schedules in {board.project}", "dim"))]
    focused = board.focus == "schedules"
    top = 0
    if len(jobs) <= budget:
        shown = jobs
    elif focused:  # scroll so the chosen schedule stays in view
        top = max(0, min(board.sched - budget + 1, len(jobs) - budget))
        shown = jobs[top : top + budget]
    else:
        shown = jobs[: budget - 1]
    name_width = min(max(text_width(job.short) for job in shown), max(8, width // 4))
    tag_width = min(max(text_width(job.project) for job in shown), max(0, width // 4))
    rows = []
    for index, job in enumerate(shown, start=top):
        style = job_style(job)
        mark = "●" if style != "dim" else "○"
        if job.last_state == "running":
            mark = SPINNER[int(now.timestamp() * 4) % len(SPINNER)]
        count = open_counts.get(job.name, 0)
        on = focused and index == board.sched
        summary_style = "error" if style == "error" else "sel_meta" if on else "dim"
        rows.append(
            _row(
                width,
                ("▎", "sel_bar") if on else (" ", "normal"),
                (f"{mark} ", style),
                (
                    pad(job.project, tag_width) + "  " if tag_width else "",
                    "sel_tag" if on else "tag",
                ),
                (pad(job.short, name_width) + "  ", "selected" if on else "bold"),
                (job_summary(job, now, result), "warn" if style == "warn" else summary_style),
                (f" · {count} open" if count else "", "accent"),
                ("", "selected" if on else "normal"),
            )
        )
    if len(shown) < len(jobs) and not focused:
        rows.append(
            _row(
                width,
                (f"   +{len(jobs) - len(shown)} more", "dim"),
                ("  s", "key"),
                (" shows all", "dim"),
            )
        )
    return rows


def _listing_rows(board: Board, height: int, now: dt.datetime) -> list[Row]:
    """The schedules screen: every schedule in a frame, by project, the soonest first."""
    listing = board.listing
    if listing is None or height <= 0:
        return []
    width = board.width
    inner = width - 2 if width >= 20 and height >= 4 else width
    rows = board.list_rows()
    total = sum(1 for row in rows if row.job is not None) or len(board.schedules)
    body: list[Row] = []
    if board.jobs is None or board.jobs.error:
        body.append(_row(inner, (" Schedules unavailable", "error")))
    elif not rows:
        text = f" No schedules match “{listing.filter}”" if listing.filter else " No schedules yet"
        body.append(_row(inner, (text, "dim")))
    open_counts: dict[str, int] = {}
    for task in board.tasks:
        if task.status != "done" and task.job:
            open_counts[task.job] = open_counts.get(task.job, 0) + 1
    jobs_of: dict[str, list[Job]] = {}
    for job in board.schedules:
        jobs_of.setdefault(job.project, []).append(job)
    names = [text_width(row.job.short) for row in rows if row.job]
    cadences = {row.job.name: cadence(row.job.schedule) for row in rows if row.job}
    cadence_width = min(24, max((text_width(c) for c in cadences.values()), default=0))
    name_width = min(max(names, default=8), max(8, inner // 3))
    visible = max(1, (height - 2 if inner != width else height))
    top = max(0, min(listing.row - visible + 1, len(rows) - visible))
    for index, row in enumerate(rows[top : top + visible], start=top):
        on = index == listing.row
        bar = ("▎", "sel_bar") if on else (" ", "normal")
        if row.job is None:
            mine = jobs_of.get(row.project, [])
            failed = sum(1 for job in mine if job_style(job) == "error")
            busy = sum(1 for job in mine if job.last_state in ACTIVE_STATES)
            facts = [f"{len(mine)} schedule{'s' if len(mine) != 1 else ''}"]
            facts += [f"{busy} running"] if busy else []
            fold = "▸" if row.project in listing.folded and not listing.filter else "▾"
            body.append(
                _row(
                    inner,
                    bar,
                    (f"{fold} ", "accent"),
                    (row.project or "(no project)", "sel_tag" if on else "tag"),
                    (f"  · {' · '.join(facts)}", "sel_meta" if on else "dim"),
                    (f" · {failed} failed" if failed else "", "error"),
                    ("", "selected" if on else "normal"),
                )
            )
            continue
        job = row.job
        style = job_style(job)
        mark = "●" if style != "dim" else "○"
        if job.last_state == "running":
            mark = SPINNER[int(now.timestamp() * 4) % len(SPINNER)]
        count = open_counts.get(job.name, 0)
        summary_style = "error" if style == "error" else "sel_meta" if on else "dim"
        body.append(
            _row(
                inner,
                bar,
                (f"    {mark} ", style),
                (pad(job.short, name_width) + "  ", "selected" if on else "bold"),
                (pad(cadences[job.name], cadence_width) + "  ", "sel_meta" if on else "accent"),
                (job_summary(job, now, board.jobs), "warn" if style == "warn" else summary_style),
                (f" · {count} open" if count else "", "accent"),
                ("", "selected" if on else "normal"),
            )
        )
    if inner == width:
        return body
    title = f"All schedules · {total}"
    return _box(width, title, body, on=True)


DAYS = ("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _days(field: str) -> str:
    """0-6 (7 is Sunday too), lists and ranges: 1-5 gives Mon to Fri, 1,3 gives Mon, Wed."""
    parts = []
    for part in field.split(","):
        ends = part.split("-")
        if not all(e.isdigit() and int(e) <= 7 for e in ends) or len(ends) > 2:
            return ""
        parts.append("–".join(DAYS[int(e)] for e in ends))
    return ", ".join(parts)


def cadence(schedule: str) -> str:
    """How often a cron schedule fires, in words: daily 09:13, weekly Mon 09:13, hourly :07,
    every 15 min, monthly 1st 08:00. Anything else stays the cron line itself."""
    fields = schedule.split()
    if schedule.strip() == "0 0 31 2 *":
        return "on demand"  # wttr's never-firing runners and wttr-ask
    if len(fields) != 5:
        return schedule.strip()
    minute, hour, dom, month, dow = fields
    plain = minute.isdigit() and month == "*"
    hours = hour.split(",")
    if minute.startswith("*/") and minute[2:].isdigit() and fields[1:] == ["*"] * 4:
        return f"every {minute[2:]} min"
    if plain and hour == "*" and dom == dow == "*":
        return f"hourly :{int(minute):02d}"
    span = hour.split("-")
    if plain and len(span) == 2 and all(h.isdigit() for h in span) and dom == dow == "*":
        return f"hourly :{int(minute):02d}, {int(span[0]):02d}–{int(span[1]):02d}h"
    if plain and hour.startswith("*/") and hour[2:].isdigit() and dom == dow == "*":
        return f"every {hour[2:]} h at :{int(minute):02d}"
    if not plain or not all(h.isdigit() and int(h) < 24 for h in hours):
        return schedule.strip()
    times = ", ".join(f"{int(h):02d}:{int(minute):02d}" for h in hours)
    if dom == "*" and dow == "*":
        return f"daily {times}"
    if dom == "*" and _days(dow):
        days = _days(dow)
        return f"{'weekdays' if days == 'Mon–Fri' else 'weekly ' + days} {times}"
    if dow == "*" and dom.isdigit():
        n = int(dom)
        suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
        return f"monthly {n}{suffix} {times}"
    return schedule.strip()


def ticket_meta(task: Task) -> str:
    """Where a ticket came from, next to its project tag: <project>-<task> shows as <task>."""
    source = short_name(task.job, task.project) if task.job else "by hand"
    return f"{source} ×{task.seen}" if task.seen > 1 else source


def _ticket_lines(
    task: Task, on: bool, compact: bool, comments: int = 0, now: dt.datetime | None = None
) -> tuple[Row, Row]:
    seen = f" ×{task.seen}" if compact and task.seen > 1 else ""
    meta, tag = ("sel_meta", "sel_tag") if on else ("dim", "tag")
    info: Row = [(f"#{task.id} ", meta)]
    # The project first, so a narrow column never cuts it off.
    if task.project:
        info += [(task.project, tag), (" · ", meta)]
    # Everything in the Inbox waits for you (to To do, or away): "needs you" says nothing there.
    if task.agent in AGENT_LABELS and not (task.status == "inbox" and task.agent == "waiting"):
        mark = "●"
        if task.agent == "working" and now is not None:
            mark = SPINNER[int(now.timestamp() * 4) % len(SPINNER)]
        info += [(f"{mark} {AGENT_LABELS[task.agent]}", "warn"), (" · ", meta)]
    if task.until and task.status != "done":
        info += [(f"◷ later, {task.until}", "accent"), (" · ", meta)]
    info.append((ticket_meta(task), meta))
    if comments:
        info.append((f" · ✎{comments}", meta))
    if on:
        return (
            [("▎", "sel_bar"), (task.title, "selected"), (seen, "sel_meta")],
            [("▎", "sel_bar"), *info],
        )
    return [(f" {task.title}", "normal"), (seen, "dim")], [(" ", "normal"), *info]


def _folded_note(board: Board, index: int) -> list[tuple[str, str]]:
    hidden = board.hidden(index)
    if not hidden:
        return []
    what = "later" if STATUSES[index] != "done" else "older"
    return [(f"  +{hidden} {what}", "dim")]


def _column_rows(
    board: Board, index: int, width: int, height: int, now: dt.datetime | None = None
) -> list[Row]:
    tickets = board.column(index)
    active = index == board.col
    label = STATUS_LABELS[STATUSES[index]]
    rows = [
        _row(
            width,
            (f" {label} ", "active" if active else "heading"),
            (str(len(tickets)), "accent" if active else "dim"),
            *_folded_note(board, index),
        )
    ]
    if height >= 6:
        rows.append(_row(width, ("─" * width, "line_on" if active else "line")))
    body = height - len(rows)
    if body <= 0:
        return rows[:height]
    boxed = width >= 12 and body >= 8
    ticket_h = 4 if boxed else 2 if body >= 4 else 1
    visible = max(1, body // ticket_h)
    selected = board.rows[index] if tickets else -1
    top = max(0, selected - visible + 1)
    if not tickets:
        rows.append(_row(width, (" nothing here", "dim")))
    picked = {t.id for t in board.chosen} if active and board.anchor is not None else set()
    for row, task in enumerate(tickets[top : top + visible], start=top):
        on = active and row == selected and board.focus == "tickets"
        comments = board.comment_counts.get(task.id, 0)
        title, meta = _ticket_lines(task, on or task.id in picked, ticket_h == 1, comments, now)
        if boxed:
            pad_style = "selected" if on else "normal"
            rows += _box(width, "", [[*title, (" ", pad_style)], [*meta, (" ", pad_style)]], on)
        elif ticket_h == 2:
            rows += [_row(width, *title), _row(width, *meta)]
        else:
            rows.append(_row(width, *title))
    while len(rows) < height:
        rows.append(_row(width))
    return rows[:height]


def _board_rows(board: Board, height: int, now: dt.datetime | None = None) -> list[Row]:
    width = board.width
    if width >= COLUMNS * MIN_COLUMN + GAP * (COLUMNS - 1):
        inner = width - GAP * (COLUMNS - 1)
        widths = [inner // COLUMNS + (1 if i < inner % COLUMNS else 0) for i in range(COLUMNS)]
        columns = [_column_rows(board, i, widths[i], height, now) for i in range(COLUMNS)]
        rows: list[Row] = []
        for y in range(height):
            row: Row = []
            for i, column in enumerate(columns):
                if i:
                    row.append((" " * GAP, "normal"))
                row.extend(column[y])
            rows.append(row)
        return rows
    # Too narrow for four columns: show the active one, with arrows to the others.
    rows = _column_rows(board, board.col, width, height, now)
    if rows:
        left = "‹ " if board.col > 0 else ""
        right = " ›" if board.col < COLUMNS - 1 else ""
        label = f"{left}{STATUS_LABELS[STATUSES[board.col]]} {len(board.column(board.col))}"
        label += f" ({board.col + 1}/{COLUMNS}){right}"
        rows[0] = _row(width, (f" {label}", "active"))
    return rows


def _label(job: Job) -> str:
    return job_label(job.name, job.short)


def _running_rows(board: Board, width: int, now: dt.datetime) -> list[Row]:
    """What is going on now: running and queued runs, or when the next one starts."""
    result = board.jobs
    if result is None or (board.jobs_loading and not result.jobs and not result.error):
        return [_row(width, (" Checking agentcron…", "dim"))]
    if result.error:
        return [_row(width, (" Unknown: agentcron is unavailable", "error"))]
    spin = SPINNER[int(now.timestamp() * 4) % len(SPINNER)]
    busy = [
        job
        for job in board.all_jobs
        if board.in_project(job.project) and job.last_state in ACTIVE_STATES
    ]
    if not busy:
        upcoming = [
            (when, job) for job in board.schedules if not job.paused
            for when in [parse_time(job.next_fire)] if when is not None and when >= now
        ]  # fmt: skip
        if not upcoming:
            return [_row(width, (" Nothing running", "dim"))]
        when, job = min(upcoming, key=lambda item: item[0])
        return [
            _row(
                width,
                (" Nothing running", "normal"),
                (" · next is ", "dim"),
                (job.project, "tag"),
                (" " if job.project else "", "dim"),
                (job.short, "bold"),
                (f" {relative(when, now)}", "dim"),
            )
        ]
    name_width = min(max(text_width(_label(job)) for job in busy), max(8, width // 4))
    tag_width = min(max(text_width(job.project) for job in busy), max(0, width // 4))
    rows = []
    for job in busy:
        run = result.run(job.last_run_id)
        if job.last_state == "queued":
            what, since = "queued, waiting for the agentcron service", ""
        else:
            took_text = running_for(result, job, now)
            what = f"running for {took_text}" if took_text else "running"
            since = f" · started {short_time(run.started_at)}" if run else ""
        trigger = f" · {run.trigger}" if run and run.trigger else ""
        rows.append(
            _row(
                width,
                (f" {spin if job.last_state == 'running' else '○'} ", "warn"),
                (pad(job.project, tag_width) + "  " if tag_width else "", "tag"),
                (pad(_label(job), name_width) + "  ", "bold"),
                (what, "warn"),
                (since + trigger, "dim"),
                (f"  {job.last_run_id}" if job.last_run_id else "", "dim"),
            )
        )
    return rows


def run_style(run: Run) -> str:
    if run.state in FAILED_STATES or run.error:
        return "error"
    if run.state == "succeeded":
        return "ok"
    return "warn" if run.state in ACTIVE_STATES else "dim"


def took(run: Run, now: dt.datetime) -> str:
    started = parse_time(run.started_at)
    if started is None:
        return "-"
    ended = parse_time(run.ended_at) or (now if run.state == "running" else None)
    return span(max(0, int((ended - started).total_seconds()))) if ended else "-"


def short_time(value: str) -> str:
    when = parse_time(value)
    return when.astimezone().strftime("%a %d %b %H:%M") if when else "-"


def _history_rows(board: Board, height: int, now: dt.datetime) -> list[Row]:
    """The run history in a frame, when there is room for one."""
    if board.width < 20 or height < 4:
        return _history_body(board, board.width, height, now)
    body = _history_body(board, board.width - 2, height - 2, now)
    count = len(board.history.runs) if board.history else 0
    return _box(board.width, f"Runs · {count}" if count else "Runs", body)


def _history_body(board: Board, width: int, height: int, now: dt.datetime) -> list[Row]:
    history = board.history
    if history is None or height <= 0:
        return []
    projects = {run.id: board.job_project(run.job) for run in history.runs}
    shorts = {
        run.id: job_label(run.job, short_name(run.job, projects[run.id])) for run in history.runs
    }
    names = min(max(8, max(map(text_width, shorts.values()), default=8)), max(8, width // 4))
    tags = min(max(7, max(map(text_width, projects.values()), default=7)), max(7, width // 4))
    columns = f"   {'Started':<16}  {'Took':<8}  {'State':<10}  {'Exit':<4}  "
    columns += pad("Project", tags) + "  " + pad("Job", names)
    rows = [_row(width, (columns + "  Trigger   Run", "heading"))]
    if history.error:
        return [*rows, _row(width, (f" Runs unavailable: {history.error}", "error"))]
    if not history.runs:
        text = " Loading runs from agentcron…" if history.loading else " No runs yet"
        return [*rows, _row(width, (text, "dim"))]
    visible = max(1, height - 1)
    top = max(0, min(history.row - visible + 1, len(history.runs) - visible))
    for index, run in enumerate(history.runs[top : top + visible], start=top):
        on = index == history.row
        style = run_style(run)
        mark = SPINNER[int(now.timestamp() * 4) % len(SPINNER)] if run.state == "running" else "●"
        text, meta = ("selected", "sel_meta") if on else ("normal", "dim")
        rows.append(
            _row(
                width,
                ("▎", "sel_bar") if on else (" ", "normal"),
                (f" {mark} ", style),
                (f"{short_time(run.started_at or run.scheduled_for):<16}  ", text),
                (f"{took(run, now):<8}  ", text),
                (f"{run.state:<10}  ", style),
                (f"{run.exit_code or '-':<4}  ", text),
                (pad(projects[run.id] or "-", tags) + "  ", "sel_tag" if on else "tag"),
                (pad(shorts[run.id], names) + "  ", text),
                (f"{run.trigger or '-':<8}  ", meta),
                (run.id + (f"  {run.error}" if run.error else ""), meta),
            )
        )
    return rows


def _header(board: Board) -> Row:
    open_count = sum(1 for t in board.tasks if t.status != "done" and board.in_project(t.project))
    busy = sum(
        1 for job in board.all_jobs if board.in_project(job.project) and job.last_state == "running"
    )
    right = f"{busy} running · {open_count} open" if busy else f"{open_count} open"
    if board.filter:
        right = f"filter “{board.filter}” · {right}"
    left: list[Segment] = [(" ■ ", "accent"), ("wttr", "title")]
    if board.project:
        left += [("  project ", "dim"), (board.project, "tag")]
    left += [("   a ", "key"), ("ask wttr", "dim")]
    if board.mode is Mode.RUNS and board.history is not None:
        title = (
            f"Runs of {board.history.job}"
            if board.history.job
            else "All runs: schedules, ticket runners and ask wttr"
        )
        left = [(" ■ ", "accent"), (title, "title")]
        count = len(board.history.runs)
        right = f"{board.history.row + 1}/{count}" if count else ""
        if board.history.loading and count:
            right = f"reloading… {right}"
    elif board.listing is not None and board.pager is None:
        left = [(" ■ ", "accent"), ("All schedules", "title")]
        if board.project:
            left += [("  project ", "dim"), (board.project, "tag")]
        listed = board.list_rows()
        right = f"{board.listing.row + 1}/{len(listed)}" if listed else ""
        if board.listing.filter:
            right = f"filter “{board.listing.filter}” · {right}"
    elif board.pager is not None:
        left = [(" ■ ", "accent"), (board.pager.title, "title")]
        lines = board.pager_lines()
        last = min(len(lines), board.pager.offset + board.pager_height())
        right = f"{last}/{len(lines)}"
        if board.pager.live:
            right = f"● live{' · following' if board.pager.follow else ''} · {right}"
    used = sum(text_width(clean_line(t)) for t, _ in left)
    room = board.width - text_width(right) - 1
    if room < used + 1:
        return _row(board.width, *left)
    return _row(board.width, *left, (" " * (room - used), "normal"), (right + " ", "dim"))


def _hints(width: int, hints: tuple[tuple[str, str], ...]) -> Row:
    segments: list[Segment] = [(" ", "normal")]
    for key, label in hints:
        segments += [(key, "key"), (f" {label}   ", "dim")]
    return _row(width, *segments)


def _footer(board: Board) -> Row:
    width = board.width
    if board.mode is Mode.FILTER:
        return _row(width, (" /", "key"), (board.input + "▏", "normal"))
    if board.mode is Mode.NEW:
        return _row(width, (" New ticket title: ", "key"), (board.input + "▏", "normal"))
    if board.mode in (Mode.COMMENT, Mode.CHANGE):
        label = f" Comment on #{board.comment_on}: "
        if board.mode is Mode.CHANGE:
            label = f" Change {board.change_job}: "
        room = max(1, width - text_width(label) - 2)
        shown = board.input[-room:]  # keep the end in view while typing
        return _row(width, (label, "key"), (shown + "▏", "normal"))
    if board.mode is Mode.CONFIRM and board.confirm is not None:
        return _row(width, (f" {board.confirm.question} ", "warn"), ("y", "key"), ("/N", "dim"))
    if board.message:
        return _row(width, (f" {board.message}", "warn"))
    if board.mode is Mode.ASK:
        return _hints(width, CHATS_HINTS if board.ask_focus == "chats" else ASK_HINTS)
    if board.mode is Mode.LINKS:
        return _hints(width, LINKS_HINTS)
    if board.mode is Mode.PAGER:
        pager = board.pager
        if pager is not None and pager.ask:
            return _hints(width, CONVERSATION_HINTS)
        if pager is not None and pager.task_id:
            return _hints(width, TICKET_PAGER_HINTS)
        if pager is not None and pager.proposal:
            return _hints(width, PROPOSAL_HINTS)
        return _hints(width, JOB_PAGER_HINTS if pager and pager.job else PAGER_HINTS)
    if board.mode is Mode.RUNS:
        return _hints(width, RUNS_HINTS)
    if board.mode is Mode.SCHEDULES and board.listing is not None:
        if board.listing.typing:
            return _row(width, (" /", "key"), (board.listing.filter + "▏", "normal"))
        return _hints(width, LIST_HINTS)
    if board.anchor is not None and board.focus == "tickets":
        count = len(board.chosen)
        return _row(width, (f" {count} selected ", "key"), *_hints(width, SELECTION_HINTS)[1:])
    if board.pending == "d":
        return _row(width, (" d", "key"), ("  d again deletes · any other key cancels", "dim"))
    return _hints(width, SCHEDULE_HINTS if board.focus == "schedules" else HINTS)


def render(board: Board, now: dt.datetime) -> list[Row]:
    width, height = board.width, board.height
    if width <= 0 or height <= 0:
        return []
    if height == 1:
        return [_footer(board)]
    rows = [_header(board)]
    spacious = board.spacious
    if spacious:
        rows.append(_row(width))
    if board.pager is not None and board.mode is not Mode.RUNS:
        lines = board.pager_lines()
        offset = board.pager.offset
        rows += [_row(width, *line) for line in lines[offset : offset + board.pager_height()]]
    elif board.mode is Mode.RUNS:
        rows += _history_rows(board, height - len(rows) - 1, now)
    elif board.listing is not None and board.mode in (Mode.SCHEDULES, Mode.CHANGE, Mode.CONFIRM):
        rows += _listing_rows(board, height - len(rows) - 1, now)
    else:
        middle = height - len(rows) - (2 if spacious else 1)
        wanted = len(board.jobs.jobs) if board.jobs and board.jobs.jobs else 1
        running: list[Row] = []
        if middle >= 20 and width >= 24:
            busy = sum(
                1
                for job in board.all_jobs
                if board.in_project(job.project) and job.last_state in ACTIVE_STATES
            )  # ticket runners too, as the rows below show
            inner = _running_rows(board, width - 2, now)[:3]
            running = _box(
                width, f"Running now · {busy} · w watches live" if busy else "Running now", inner
            )
            running.append(_row(width))
        rows += running
        middle -= len(running)
        if middle >= 14 and width >= 24:
            budget = min(wanted, UP_NEXT + 1, max(1, middle // 3 - 2))
            inner = _schedule_rows(board, width - 2, budget, now)
            schedules = _box(width, "Up next", inner, on=board.focus == "schedules")
            schedules.append(_row(width))
        else:
            small = middle < 6 and not (board.focus == "schedules" and middle >= 2)
            budget = 0 if small else min(wanted, UP_NEXT + 1, max(1, middle // 3))
            schedules = _schedule_rows(board, width, budget, now)
        rows += schedules
        rows += _board_rows(board, middle - len(schedules), now)
    while len(rows) < height - 1:
        rows.append(_row(width))
    if board.mode is Mode.ASK:
        _overlay(rows, _ask_box(board, height, now), width)
    if board.mode is Mode.LINKS:
        _overlay(rows, _links_box(board, height), width)
    rows.append(_footer(board))
    return rows[:height]


SELECTION_HINTS = (
    ("J/K", "extend"), ("H/L", "move"), ("x", "close"), ("dd", "delete"), ("S", "start Claude"),
    ("esc", "clear"),
)  # fmt: skip
CHATS_HINTS = (
    ("enter", "continue this chat"), ("n", "new chat"), ("j/k", "choose"),
    ("tab", "back to the box"), ("esc", "close"),
)  # fmt: skip
CHAT_STATES = {"queued": "waiting", "answering": "answering…", "failed": "no answer"}


def _chat_rows(board: Board, inner: int, room: int, now: dt.datetime) -> list[Row]:
    """The chats under the question box, the latest first; tab moves the focus here."""
    focus = board.ask_focus == "chats"
    top = max(0, board.chat_row - room + 1) if focus else 0
    rows: list[Row] = []
    for index, chat in enumerate(board.chats[top : top + room], start=top):
        on = focus and index == board.chat_row
        current = chat.id == board.chat
        last = parse_time(chat.last_at)
        when = relative(last, now) if last else ""
        state = CHAT_STATES.get(chat.state, "")
        meta = f"{chat.questions} asked · {when}" + (f" · {state}" if state else "")
        title_room = max(8, inner - 4 - text_width(meta))
        rows.append([
            (" ", "normal"),
            ("› " if on else ("• " if current else "  "), "accent"),
            (pad(fit(clean_line(chat.title), title_room - 1), title_room),
             "selected" if on else "normal"),
            (meta, "sel_meta" if on else "dim"),
        ])  # fmt: skip
    hidden = len(board.chats) - top - len(rows)
    if hidden > 0:
        rows.append([(" ", "normal"), (f"  +{hidden} more: j/k scrolls", "dim")])
    return rows


LINKS_HINTS = (("enter", "open / copy"), ("c", "copy the link"), ("j/k", "choose"), ("esc", "back"))


def _links_box(board: Board, height: int) -> list[Row]:
    """enter in a page: its links to open in the browser, its messages to copy."""
    inner = max(20, min(100, board.width - 8) - 4)
    room = max(3, height - 8)
    top = max(0, board.pick - room + 1)
    body: list[Row] = [[(" ", "normal")]]
    for index, pick in enumerate(board.picks[top : top + room], start=top):
        on = index == board.pick
        number = index + 1 if pick.url and index < 9 else None
        tag = f"{number} " if number else "  "
        body.append(
            [
                (" ", "normal"),
                (tag, "key"),
                (fit(pick.label, inner - 4), "selected" if on else "normal"),
            ]
        )
    body.append([(" ", "normal")])
    return _box(inner + 4, "Open a link or copy", body, on=True)


ASK_LINES = 4  # rows of typed text the question box shows


def _ask_box(board: Board, height: int = 40, now: dt.datetime | None = None) -> list[Row]:
    """The question box, and your earlier chats under it (tab switches between them)."""
    inner = max(10, min(90, board.width - 8) - 4)
    typed = [row for line in (board.input + "▏").split("\n") for row in wrap(line, inner)]
    shown = typed[-ASK_LINES:]
    body: list[Row] = [[(" ", "normal")]]
    body += [[(" ", "normal"), (line, "normal")] for line in shown]
    body += [[(" ", "normal")]] * (ASK_LINES - len(shown))
    hint = "About the projects, schedules or tickets, or what to change." if not board.input else ""
    if board.input.count("\n") or len(typed) > ASK_LINES:
        lines = board.input.count("\n") + 1
        hint = f"{lines} lines, {len(board.input)} characters · enter asks, esc cancels"
    title = f"Ask wttr · chat {board.chat}" if board.chat else "Ask wttr · new chat"
    body += [[(" ", "normal"), (hint, "dim")]]
    typing = board.ask_focus != "chats"
    framed = _box(inner + 4, title, body, on=typing)
    margin: Row = [(" " * (inner + 4), "normal")]
    room = height - len(framed) - 8
    if board.chats and room >= 3:
        chats = _chat_rows(board, inner, min(12, room), now or dt.datetime.now(dt.timezone.utc))
        label = f"Your chats · {len(board.chats)} · " + (
            "enter continues one" if not typing else "tab to choose"
        )
        framed += _box(inner + 4, label, [[(" ", "normal")], *chats], on=not typing)
    return [margin, *framed, margin]


def _overlay(rows: list[Row], modal: list[Row], width: int) -> None:
    """Put the modal in the middle of the screen, the board above and below it."""
    left = max(0, (width - _width(modal[0])) // 2)
    top = max(1, (len(rows) - len(modal)) // 2)
    for index, line in enumerate(modal):
        if top + index < len(rows):
            rows[top + index] = _row(width, (" " * left, "normal"), *line)


def _width(row: Row) -> int:
    return sum(text_width(text) for text, _ in row)
