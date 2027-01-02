"""Board state and key handling, free of curses so it can be tested.

Keys arrive as names: single characters ("h", "G", "/"), or "left", "right", "up",
"down", "enter", "esc", "backspace", "pageup", "pagedown", "resize". handle_key changes
the view state and returns an Effect when the store or agentcron must be touched; the
controller (app.py) carries it out.
"""

from __future__ import annotations

import enum
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Union

from .agentcron import ACTIVE_STATES, FAILED_STATES, Job, JobsResult, Run, RunsResult, parse_time
from .page import KEY_WIDTH, Row, Section, layout, plain
from .storage import (
    MAX_COMMENT,
    MAX_QUESTION,
    MAX_TITLE,
    STATUS_LABELS,
    STATUSES,
    Chat,
    Task,
)  # fmt: skip

WORKER_SUFFIX = "-tickets"
LEGACY_SUFFIX = "-cards"  # runners made before tickets were called tickets


def worker_job(project: str, jobs: JobsResult | None = None) -> str:
    """A project's ticket runner: the never-firing agentcron job that runs started tickets.

    With the job list, a runner still named <project>-cards (not yet imported again) counts,
    and so does the one runner that runs in the project's folder under another name.
    """
    if not project:
        return ""
    name = f"{project}{WORKER_SUFFIX}"
    legacy = f"{project}{LEGACY_SUFFIX}"
    if jobs is None or jobs.get(name) is not None:
        return name
    if jobs.get(legacy) is not None:
        return legacy
    # Tickets carry the folder's name; wttr.json may name the project otherwise (folder
    # vacanseek_v2, project "vacanseek": runner vacanseek-tickets). The runner is the one
    # that runs in this folder.
    here = sorted(
        j.name for j in jobs.jobs
        if j.project == project and j.name.endswith((WORKER_SUFFIX, LEGACY_SUFFIX))
    )  # fmt: skip
    return here[0] if len(here) == 1 else name


ASK_JOB = "wttr-ask"  # wttr's own job that answers questions (a)


def is_hidden(name: str) -> bool:
    """Jobs that run on demand, not on a schedule: ticket runners and wttr-ask."""
    return is_runner(name) or name == ASK_JOB


def job_label(name: str, short: str) -> str:
    """How an on-demand job is named in lists; others keep their short name."""
    if name == ASK_JOB:
        return "ask wttr"
    return "ticket runner" if is_runner(name) else short


def is_runner(name: str) -> bool:
    """Ticket runners are run settings, not schedules: the board keeps them out of that list."""
    return name.endswith((WORKER_SUFFIX, LEGACY_SUFFIX))


COLUMNS = len(STATUSES)


class Mode(enum.Enum):
    NORMAL = "normal"
    FILTER = "filter"
    NEW = "new"
    CONFIRM = "confirm"
    PAGER = "pager"
    RUNS = "runs"
    SCHEDULES = "schedules"  # the full list of schedules, by project
    COMMENT = "comment"
    CHANGE = "change"
    ASK = "ask"  # the question box (a)
    LINKS = "links"  # enter in a page: open one of its links, or copy a message


@dataclass(frozen=True)
class Quit:
    pass


@dataclass(frozen=True)
class OpenUrl:
    url: str


@dataclass(frozen=True)
class CopyText:
    text: str
    what: str


@dataclass(frozen=True)
class Pick:
    """One choice in the links box: open a link, or copy some text."""

    label: str
    url: str = ""
    text: str = ""


URL = re.compile(r"https?://[^\s<>\"'`]+")
TRAILING = ".,;:!?)]}'\""


def links_in(lines: list[str]) -> list[str]:
    """http(s) links in the text, in order, each once; trailing punctuation left off."""
    found: list[str] = []
    for line in lines:
        for match in URL.findall(line):
            url = match.rstrip(TRAILING)
            if url.count("(") > url.count(")") and match[len(url) : len(url) + 1] == ")":
                url += ")"  # a link that ends in its own bracket, like a wiki page
            if url not in found:
                found.append(url)
    return found


@dataclass(frozen=True)
class Refresh:
    pass


@dataclass(frozen=True)
class Move:
    task_id: int
    status: str


@dataclass(frozen=True)
class Batch:
    """Several ticket actions at once (a selection): one message, one undo."""

    effects: tuple[Move | Delete | StartTicket, ...]


@dataclass(frozen=True)
class Delete:
    task_id: int


@dataclass(frozen=True)
class Create:
    title: str


@dataclass(frozen=True)
class OpenDetail:
    task_id: int


@dataclass(frozen=True)
class OpenLog:
    run_id: str


@dataclass(frozen=True)
class OpenSchedule:
    name: str


@dataclass(frozen=True)
class RunJob:
    name: str


@dataclass(frozen=True)
class SetPaused:
    name: str
    paused: bool


@dataclass(frozen=True)
class CancelRun:
    run_id: str


@dataclass(frozen=True)
class AddComment:
    task_id: int
    text: str


@dataclass(frozen=True)
class StartTicket:
    task_id: int
    worker: str  # the project's worker job, <project>-tickets


@dataclass(frozen=True)
class ProposeChange:
    job: str
    request: str


@dataclass(frozen=True)
class ApplyChange:
    job: str


@dataclass(frozen=True)
class DraftWorker:
    project: str
    task_id: int = 0  # the ticket to start once the runner exists


@dataclass(frozen=True)
class Undo:
    """Bring back the ticket deleted last (u)."""


@dataclass(frozen=True)
class AskQuestion:
    """Queue a question for wttr's own job and show its chat (0: a new chat)."""

    text: str
    chat: int = 0


@dataclass(frozen=True)
class OpenAsk:
    """Show a chat with wttr; typing: with the question box open on top of it.

    chat: the chat to show (0: a new one), or -1 for the one shown last."""

    typing: bool = False
    chat: int = -1


@dataclass(frozen=True)
class OpenChats:
    """The list of chats with wttr."""


@dataclass(frozen=True)
class ImportChanges:
    """Import the wttr.json changes the last answer made (y in the conversation)."""


@dataclass(frozen=True)
class OpenRuns:
    job: str  # "" for every schedule


Effect = Union[
    Quit, Refresh, Move, Delete, Create, OpenDetail, OpenLog, OpenSchedule, RunJob, SetPaused,
    CancelRun, OpenRuns, Undo, AskQuestion, OpenAsk, OpenChats, ImportChanges, AddComment,
    StartTicket, ProposeChange, ApplyChange, DraftWorker, Batch, OpenUrl, CopyText,
]  # fmt: skip


@dataclass(frozen=True)
class Confirm:
    """A y/N question; effect is returned only on y."""

    question: str
    effect: Effect
    refused: str


HELP: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    (
        "Chat",
        (
            ("a", "ask wttr about the projects, schedules and tickets, or to change them"),
            ("", "wttr's own job answers, live, in the conversation"),
            ("↑", "in the question box: the conversation so far"),
            ("y", "in the conversation: import the wttr.json changes an answer made"),
            ("o", "in the conversation: the full log of the run answering now"),
        ),
    ),
    (
        "Tickets",
        (
            ("h / l", "previous / next column (or ← →)"),
            ("j / k", "next / previous ticket (or ↓ ↑)"),
            ("g / G", "first / last ticket in the column"),
            ("H / L", "move the ticket one column left / right"),
            (
                "V / J / K",
                "select tickets, like vim: V starts, J / K (or j / k) extend; the keys "
                "below act on all of them; esc clears",
            ),
            ("enter", "open the ticket: details and the runs that reported it"),
            ("o", "open the log of the run that last reported the ticket"),
            ("n", "new ticket in Inbox"),
            ("c", "comment on the ticket: feedback for you or for Claude"),
            ("S", "start Claude on the ticket; moving it into To do does the same"),
            ("x", "close the ticket: move it to Done"),
            ("dd", "delete the ticket"),
            ("u", "undo the last delete, close or move"),
            ("/", "filter tickets; enter keeps it, esc clears it"),
            ("P", "show one project, the next, … then all again"),
            ("r", "reload tickets and schedules"),
            ("w", "watch what is running now: its live log"),
            ("v", "all runs, newest first: schedules, ticket runners, ask wttr"),
            ("tab", "switch between the tickets and the Up next box"),
            ("s", "every schedule, by project: fold, filter, act on one"),
            ("?", "this help"),
            ("q", "quit"),
        ),
    ),
    (
        "Up next (after tab)",
        (
            ("j / k", "next / previous schedule"),
            ("enter", "details: settings, next fires and recent runs"),
            ("R", "start a run now"),
            ("p", "pause or resume the schedule"),
            ("o", "open the log of its last run"),
            ("c", "cancel the run that is going on"),
            ("v", "its run history"),
            ("e", "change it: ask Claude, see the diff, y applies"),
            ("esc  tab", "back to the tickets"),
        ),
    ),
    (
        "All schedules (s)",
        (
            ("j / k  g / G", "next / previous / first / last row"),
            ("h  l", "fold / unfold the project"),
            ("enter", "a schedule's details; on a project, fold or unfold it"),
            ("za  zM  zR", "toggle this project / fold all / unfold all"),
            ("/", "filter by name or project; esc clears it"),
            ("R  p  o  v  e  c", "run now, pause, last log, runs, change, cancel"),
            ("q  s", "back to the board"),
        ),
    ),
    (
        "Details, logs and history",
        (
            ("j / k", "scroll, or pick a run in the history"),
            ("g / G", "top / bottom"),
            ("space  b", "page down / up"),
            ("enter  o", "open the run's log"),
            ("R  p", "run now / pause or resume, in a schedule's details"),
            ("c  S", "comment / start Claude, in a ticket's details"),
            ("d  x", "close / delete, in a ticket's details"),
            ("q  esc", "back"),
        ),
    ),
)


def help_sections() -> list[Section]:
    return [
        Section(title, [[(f"{key:<{KEY_WIDTH}}", "key"), (what, "normal")] for key, what in keys])
        for title, keys in HELP
    ]


@dataclass
class Pager:
    title: str
    sections: list[Section]
    run_id: str = ""
    job: str = ""
    offset: int = 0
    task_id: int = 0  # a ticket's details: c and S act on that ticket
    proposal: bool = False  # a drafted schedule change: y applies, n discards
    log: bool = False  # a run's log: refreshed while the run is going
    ask: bool = False  # the conversation with wttr: refreshed while a question is open
    live: bool = False
    follow: bool = False  # stay at the bottom as new lines arrive
    # The laid-out rows for (these sections, this width): wrapping a long log on every key
    # and every frame made scrolling lag behind the keys.
    _rows: tuple[int, int, list[Row]] | None = field(default=None, repr=False, compare=False)

    @property
    def lines(self) -> list[str]:
        """Every line's words, without frames or styles."""
        return [text for section in self.sections for text in plain(section)]


@dataclass
class ScheduleList:
    """The schedules screen (s): every schedule, grouped by project, folds and a filter."""

    row: int = 0
    folded: set[str] = field(default_factory=set)
    filter: str = ""
    typing: bool = False  # / pressed: keys go to the filter
    z: bool = False  # z pressed: the next key is a fold command (za, zM, zR)


@dataclass(frozen=True)
class ListRow:
    """One row of the schedules screen: a project's header, or one of its schedules."""

    project: str
    job: Job | None = None


def upcoming(job: Job) -> tuple[int, float]:
    """Up next order: a failed last run first (it needs you), then by next run; schedules
    without one (paused, on demand) last. Ties keep agentcron's order (sorted is stable)."""
    when = None if job.paused else parse_time(job.next_fire)
    if job.error or job.last_state in FAILED_STATES:
        return 0, when.timestamp() if when else 0.0
    return (1, when.timestamp()) if when else (2, 0.0)


@dataclass
class History:
    """The run history view: recent runs of one schedule, or of all."""

    job: str
    runs: tuple[Run, ...] = ()
    error: str = ""
    loading: bool = True
    row: int = 0

    @property
    def selected(self) -> Run | None:
        return self.runs[self.row] if 0 <= self.row < len(self.runs) else None


@dataclass
class Board:
    tasks: list[Task] = field(default_factory=list)
    col: int = 0
    rows: list[int] = field(default_factory=lambda: [0] * COLUMNS)
    filter: str = ""
    mode: Mode = Mode.NORMAL
    input: str = ""
    message: str = ""
    pagers: list[Pager] = field(default_factory=list)
    jobs: JobsResult | None = None
    jobs_loading: bool = False
    width: int = 80
    height: int = 24
    confirm: Confirm | None = None
    focus: str = "tickets"  # or "schedules"
    sched: int = 0
    history: History | None = None
    listing: ScheduleList | None = None
    project: str = ""  # show only this project; "" shows all
    comment_on: int = 0  # the ticket a comment being typed is for
    change_job: str = ""  # the schedule a change request being typed is for
    imports: list[str] = field(default_factory=list)  # repos whose wttr.json an answer changed
    confirm_actions: bool = False  # WTTR_CONFIRM=1: ask y/N before delete, run, cancel, start
    comment_counts: dict[int, int] = field(default_factory=dict)
    picks: list[Pick] = field(default_factory=list)  # the links box (enter in a page)
    chat: int = 0  # the chat with wttr the conversation shows; 0: a new one
    chats: list[Chat] = field(default_factory=list)  # the chats list (A)
    chat_row: int = 0
    ask_focus: str = "box"  # the question box, or "chats": the chats under it (tab)
    anchor: int | None = None  # V, J or K: the row a selection started at, in this column
    pending: str = ""  # d pressed: dd deletes
    pick: int = 0
    today: str = ""  # YYYY-MM-DD: tickets parked in Later until after it stay out of the Inbox
    done_since: str = ""  # Done shows tickets closed since this timestamp; '' shows them all

    # -- data ------------------------------------------------------------------------------

    def set_tasks(self, tasks: Sequence[Task], select_id: int | None = None) -> None:
        """Replace the tickets, keeping the cursor on the same ticket where possible."""
        if select_id is None and self.selected is not None:
            select_id = self.selected.id
        self.tasks = list(tasks)
        self._clamp()
        if select_id is not None:
            self.select(select_id)

    def set_jobs(self, jobs: JobsResult) -> None:
        """Replace the schedules, keeping the cursor on the same schedule where possible."""
        keep = self.selected_job.name if self.selected_job else None
        self.jobs = jobs
        names = [job.name for job in self.schedules]
        if keep in names:
            self.sched = names.index(keep)
        self.sched = max(0, min(self.sched, len(names) - 1))
        if not names and self.focus == "schedules":
            self.focus = "tickets"

    def show_history(self, job: str) -> None:
        if self.history is None or self.history.job != job:
            self.history = History(job)
        self.history.loading = True
        self.mode = Mode.RUNS

    def set_history(self, job: str, result: RunsResult) -> None:
        history = self.history
        if history is None or history.job != job:
            return  # closed, or another view was opened meanwhile
        keep = history.selected.id if history.selected else None
        runs = tuple(r for r in result.runs if self.in_project(self.job_project(r.job)))
        history.runs, history.error, history.loading = runs, result.error, False
        ids = [run.id for run in result.runs]
        history.row = ids.index(keep) if keep in ids else 0 if keep is None else history.row
        history.row = max(0, min(history.row, len(ids) - 1))

    def history_height(self) -> int:
        # title bar, blank row, frame, column names, frame, footer
        return max(1, self.height - 3 - self.spacious - (2 if self.width >= 20 else 0))

    def _back(self) -> None:
        """Leave a pager or question for what is under it."""
        if self.pagers:
            self.mode = Mode.PAGER
        elif self.history is not None:
            self.mode = Mode.RUNS
        elif self.listing is not None:
            self.mode = Mode.SCHEDULES
        else:
            self.mode = Mode.NORMAL

    @property
    def all_jobs(self) -> tuple[Job, ...]:
        return self.jobs.jobs if self.jobs else ()

    @property
    def schedules(self) -> tuple[Job, ...]:
        """The schedules shown: those of the chosen project, or all; ticket runners are not."""
        return tuple(
            sorted(
                (
                    job
                    for job in self.all_jobs
                    if self.in_project(job.project) and not is_hidden(job.name)
                ),
                key=upcoming,
            )
        )

    def list_rows(self) -> list[ListRow]:
        """The schedules screen's rows: each project's header, then its schedules unless folded."""
        listing = self.listing or ScheduleList()
        needle = listing.filter.lower()
        groups: dict[str, list[Job]] = {}
        for job in self.schedules:
            if needle and needle not in f"{job.project} {job.name}".lower():
                continue
            groups.setdefault(job.project, []).append(job)
        rows: list[ListRow] = []
        for project in sorted(groups, key=lambda name: (name == "", name.lower())):
            rows.append(ListRow(project))
            if project not in listing.folded or needle:
                rows += [ListRow(project, job) for job in groups[project]]
        return rows

    def list_height(self) -> int:
        return self.history_height()

    def cycle_project(self) -> None:
        names = self.projects
        if not names:
            self.message = "No projects yet: tickets and schedules get one from their folder"
            return
        order = ["", *names]
        current = order.index(self.project) if self.project in order else 0
        self.project = order[(current + 1) % len(order)]
        keep = self.selected.id if self.selected else None
        self._clamp()
        if keep is not None:
            self.select(keep)
        self.set_jobs(self.jobs or JobsResult())
        self.message = f"Project: {self.project}" if self.project else "All projects"

    @property
    def selected_job(self) -> Job | None:
        jobs = self.schedules
        return jobs[self.sched] if 0 <= self.sched < len(jobs) else None

    def set_size(self, width: int, height: int) -> None:
        self.width, self.height = max(0, width), max(0, height)
        if self.pagers:
            self._scroll(0)

    @property
    def projects(self) -> list[str]:
        """Every project the tickets and schedules know, sorted."""
        names = {t.project for t in self.tasks} | {j.project for j in self.all_jobs}
        return sorted(name for name in names if name)

    def in_project(self, project: str) -> bool:
        return not self.project or project == self.project

    def job_project(self, name: str) -> str:
        job = self.jobs.get(name) if self.jobs else None
        return job.project if job else ""

    def matches(self, task: Task) -> bool:
        if not self.in_project(task.project):
            return False
        if not self.filter:
            return True
        needle = self.filter.casefold()
        later = f"later until {task.until}" if task.until else ""
        haystack = (task.title, task.body, task.project, task.job, f"#{task.id}", later)
        return any(needle in text.casefold() for text in haystack)

    def folded(self, task: Task) -> bool:
        """Out of sight unless searched for: parked in Later, or closed long ago."""
        if task.until and task.status != "done":
            return not self.today or task.until > self.today
        return bool(task.status == "done" and self.done_since and task.updated_at < self.done_since)

    def column(self, index: int) -> list[Task]:
        status = STATUSES[index]
        return [
            t for t in self.tasks
            if t.status == status and self.matches(t) and (self.filter or not self.folded(t))
        ]  # fmt: skip

    def hidden(self, index: int) -> int:
        """Tickets of a column folded away (Later, older Done); a search shows them."""
        if self.filter:
            return 0
        status = STATUSES[index]
        return sum(
            t.status == status and self.in_project(t.project) and self.folded(t) for t in self.tasks
        )

    @property
    def selected(self) -> Task | None:
        tickets = self.column(self.col)
        return tickets[self.rows[self.col]] if tickets else None

    def select(self, task_id: int) -> bool:
        for index in range(COLUMNS):
            for row, task in enumerate(self.column(index)):
                if task.id == task_id:
                    self.col, self.rows[index] = index, row
                    return True
        return False

    def _clamp(self) -> None:
        for index in range(COLUMNS):
            self.rows[index] = max(0, min(self.rows[index], len(self.column(index)) - 1))

    # -- pagers ----------------------------------------------------------------------------

    def open_pager(
        self,
        title: str,
        content: Sequence[str] | Sequence[Section],
        run_id: str = "",
        job: str = "",
        *,
        log: bool = False,
        live: bool = False,
        task_id: int = 0,
        proposal: bool = False,
        ask: bool = False,
        rows: tuple[int, list[Row]] | None = None,
    ) -> None:
        """Open a page over the board; plain lines get one frame titled Output.

        rows: the sections already laid out (width, rows), as a live log is off the screen
        thread."""
        if content and all(isinstance(item, Section) for item in content):
            sections = [item for item in content if isinstance(item, Section)]
        else:
            sections = [Section("Output", [[(str(line), "normal")] for line in content])]
        pager = Pager(
            title,
            sections,
            run_id=run_id,
            job=job,
            task_id=task_id,
            proposal=proposal,
            log=log,
            live=live,
            ask=ask,
            follow=live or ask,
        )
        self.pagers.append(pager)
        self._keep_rows(pager, rows)
        if live or ask:
            self._scroll(0, to=len(self.pager_lines()))
        self.mode = Mode.PAGER

    @property
    def pager(self) -> Pager | None:
        return self.pagers[-1] if self.pagers else None

    @property
    def spacious(self) -> bool:
        """Tall enough for a blank row under the title bar, as on every screen."""
        return self.height >= 16

    def pager_height(self) -> int:
        return max(1, self.height - 2 - self.spacious)

    def pager_lines(self) -> list[Row]:
        pager = self.pager
        if pager is None:
            return []
        cached = pager._rows
        if cached is None or cached[0] != id(pager.sections) or cached[1] != self.width:
            cached = pager._rows = (
                id(pager.sections),
                self.width,
                layout(pager.sections, self.width),
            )
        return cached[2]

    def update_detail(self, task_id: int, sections: list[Section]) -> bool:
        """New content for the open details of a ticket, keeping the scroll position."""
        pager = self.pager
        if pager is None or not task_id or pager.task_id != task_id:
            return False
        pager.sections = sections
        self._scroll(0)
        return True

    def _keep_rows(self, pager: Pager, rows: tuple[int, list[Row]] | None) -> None:
        if rows is not None and rows[0] == self.width:
            pager._rows = (id(pager.sections), rows[0], rows[1])

    def update_log(
        self,
        run_id: str,
        sections: list[Section],
        live: bool,
        rows: tuple[int, list[Row]] | None = None,
    ) -> bool:
        """New content for the open log of run_id; False when that log is not on top."""
        pager = self.pager
        if pager is None or not pager.log or pager.run_id != run_id:
            return False
        pager.sections, pager.live = sections, live
        self._keep_rows(pager, rows)
        self._scroll(0, to=len(self.pager_lines()) if pager.follow else None)
        return True

    def update_conversation(self, sections: list[Section], run_id: str) -> bool:
        """New content for the open conversation with wttr, following the end."""
        pager = next((p for p in reversed(self.pagers) if p.ask), None)
        if pager is None:
            return False
        pager.sections, pager.run_id = sections, run_id
        if pager is self.pager:
            self._scroll(0, to=len(self.pager_lines()) if pager.follow else None)
        return True

    def _scroll(self, delta: int, *, to: int | None = None) -> None:
        pager = self.pager
        if pager is None:
            return
        top = max(0, len(self.pager_lines()) - self.pager_height())
        target = to if to is not None else pager.offset + delta
        pager.offset = max(0, min(target, top))
        pager.follow = pager.offset >= top

    # -- keys ------------------------------------------------------------------------------

    def handle_key(self, key: str) -> Effect | None:
        if key == "resize":
            return None
        handler = {
            Mode.NORMAL: self._normal,
            Mode.FILTER: self._filter_key,
            Mode.NEW: self._new_key,
            Mode.CONFIRM: self._confirm_key,
            Mode.PAGER: self._pager_key,
            Mode.RUNS: self._runs_key,
            Mode.SCHEDULES: self._list_key,
            Mode.COMMENT: self._comment_key,
            Mode.CHANGE: self._change_key,
            Mode.ASK: self._ask_key,
            Mode.LINKS: self._links_key,
        }[self.mode]
        return handler(key)

    TYPING = (Mode.FILTER, Mode.NEW, Mode.COMMENT, Mode.CHANGE, Mode.ASK)
    LONG = (Mode.COMMENT, Mode.CHANGE, Mode.ASK)  # boxes that keep a paste's lines

    def _chats_key(self, key: str) -> Effect | None:
        """The chats under the question box (tab): j/k choose, enter continues that chat,
        n starts a new one, tab back to the box, esc closes."""
        if key in ("j", "down"):
            self.chat_row = min(max(0, len(self.chats) - 1), self.chat_row + 1)
        elif key in ("k", "up"):
            self.chat_row = max(0, self.chat_row - 1)
        elif key == "g":
            self.chat_row = 0
        elif key == "G":
            self.chat_row = max(0, len(self.chats) - 1)
        elif key == "tab":
            self.ask_focus = "box"
        elif key in ("esc", "q"):
            self._back()
        elif key == "n":
            self.chat, self.ask_focus = 0, "box"
            return OpenAsk(typing=True, chat=0)
        elif key == "enter" and self.chats:
            self.chat, self.ask_focus = self.chats[self.chat_row].id, "box"
            return OpenAsk(typing=True, chat=self.chat)
        return None

    def paste(self, text: str) -> None:
        """Pasted text goes into the box being typed in, as text: a newline in it is a space,
        never enter (which would send a question half-pasted)."""
        text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", "    ")
        keep = self.mode in self.LONG
        flat = "".join(
            ch if ch.isprintable() or (keep and ch == "\n") else " "
            for ch in (text if keep else " ".join(text.split("\n")))
        )
        if self.mode in self.TYPING:
            limit = MAX_COMMENT if self.mode is Mode.COMMENT else MAX_QUESTION
            if self.mode in (Mode.FILTER, Mode.NEW):
                limit = MAX_TITLE
            room = max(0, limit - len(self.input))
            self.input += flat[:room]
            if len(flat) > room:
                self.message = f"Pasted {room} of {len(flat)} characters: the box holds {limit}"
            if self.mode is Mode.FILTER:
                self.filter = self.input
                self._clamp()
        elif self.listing is not None and self.listing.typing:
            self.listing.filter += flat
        else:
            self.message = "Paste into a box: c comments, a asks, / filters"

    def _open_links(self) -> None:
        """The links box: this page's links to open, and its messages to copy."""
        pager = self.pager
        if pager is None:
            return
        picks = [Pick(f"open  {url}", url=url) for url in links_in(pager.lines)]
        for section in pager.sections[:9]:
            text = "\n".join(plain(section)).strip()
            if text:
                picks.append(Pick(f"copy  {section.title or 'text'}", text=text))
        everything = "\n\n".join(
            "\n".join([s.title, *plain(s)]).strip() for s in pager.sections
        ).strip()
        if everything:
            picks.append(Pick("copy  the whole page", text=everything))
        if not picks:
            self.message = "Nothing to open or copy here"
            return
        self.picks, self.pick, self.mode = picks, 0, Mode.LINKS

    def _links_key(self, key: str) -> Effect | None:
        """j/k choose, enter opens the link or copies the text, c copies a link, esc back."""
        picks = self.picks
        if key in ("j", "down"):
            self.pick = min(len(picks) - 1, self.pick + 1)
        elif key in ("k", "up"):
            self.pick = max(0, self.pick - 1)
        elif key in ("esc", "q"):
            self.mode = Mode.PAGER
        elif key in ("enter", "c", "y") and picks:
            chosen = picks[self.pick]
            self.mode = Mode.PAGER
            if chosen.url and key == "enter":
                return OpenUrl(chosen.url)
            if chosen.url:
                return CopyText(chosen.url, "the link")
            return CopyText(chosen.text, chosen.label.split("  ", 1)[1])
        return None

    def task(self, task_id: int) -> Task | None:
        return next((t for t in self.tasks if t.id == task_id), None)

    def _ticket_action(self, task: Task, key: str) -> Effect | None:
        """c comments; S starts the ticket runner; x closes (to Done); dd deletes."""
        if key == "c":
            self.mode, self.input, self.comment_on = Mode.COMMENT, "", task.id
            return None
        if key == "x":
            if task.status == "done":
                self.message = f"#{task.id} is already done"
                return None
            return Move(task.id, "done")
        if key == "dd":
            return self._delete([task])
        return self._start(task, ask=True)

    @property
    def chosen(self) -> list[Task]:
        """The selected tickets (V, J, K), or the one under the cursor."""
        tickets = self.column(self.col)
        if self.anchor is None or not tickets:
            task = self.selected
            return [task] if task is not None else []
        low, high = sorted((min(self.anchor, len(tickets) - 1), self.rows[self.col]))
        return tickets[low : high + 1]

    def _delete(self, tasks: list[Task]) -> Effect | None:
        self.anchor = None
        if not tasks:
            self.message = "No ticket selected"
            return None
        if len(tasks) == 1:
            task = tasks[0]
            return self._ask(f"Delete #{task.id} “{task.title}”?", Delete(task.id), "Not deleted")
        effect = Batch(tuple(Delete(t.id) for t in tasks))
        return self._ask(f"Delete these {len(tasks)} tickets?", effect, "Not deleted")

    def _on_selection(self, key: str) -> Effect | None:
        """H / L move, x closes, S starts: every selected ticket at once."""
        tasks, self.anchor = self.chosen, None
        effects: list[Move | Delete | StartTicket] = []
        if key == "x":
            effects = [Move(t.id, "done") for t in tasks if t.status != "done"]
        elif key in ("H", "L"):
            target = self.col + (-1 if key == "H" else 1)
            if not 0 <= target < COLUMNS:
                self.message = f"Already in {STATUS_LABELS[STATUSES[self.col]]}"
                return None
            status = STATUSES[target]
            for t in tasks:
                worker = worker_job(t.project, self.jobs) if t.project else ""
                runner = self.jobs.get(worker) if self.jobs and worker else None
                if status == "todo" and runner is not None and not self._runner_broken(worker):
                    if t.agent != "working":
                        effects.append(StartTicket(t.id, worker))
                else:
                    effects.append(Move(t.id, status))
        else:  # S
            for t in tasks:
                worker = worker_job(t.project, self.jobs) if t.project else ""
                runner = self.jobs.get(worker) if self.jobs and worker else None
                if runner is not None and t.agent != "working" and not self._runner_broken(worker):
                    effects.append(StartTicket(t.id, worker))
            skipped = len(tasks) - len(effects)
            if not effects:
                self.message = "None of these can be started (no ticket runner, or working)"
                return None
            if skipped:
                self.message = f"{skipped} of them cannot be started: skipped"
            question = f"Start Claude on these {len(effects)} tickets?"
            return self._ask(question, Batch(tuple(effects)), "Not started")
        if not effects:
            self.message = "Nothing to do for these tickets"
            return None
        return Batch(tuple(effects))

    def _start(self, task: Task, *, ask: bool) -> Effect | None:
        """Queue the ticket for its project's ticket runner (setting one up first if needed)."""
        if task.agent == "working":
            self.message = f"#{task.id} is already being worked on"
            return None
        worker = worker_job(task.project, self.jobs)
        if not worker:
            self.message = f"#{task.id} has no project, so Claude cannot be started on it"
        elif self.jobs is None or (self.jobs.error and not self.jobs.jobs):
            self.message = "agentcron is not answering, so Claude cannot be started"
        elif self.jobs.get(worker) is None or self._runner_broken(worker):
            return DraftWorker(task.project, task.id)
        elif not ask:
            return StartTicket(task.id, worker)
        else:
            question = f"Start Claude on #{task.id} in {task.project}?"
            return self._ask(question, StartTicket(task.id, worker), "Not started")
        return None

    def _runner_broken(self, name: str) -> bool:
        """A paused runner never runs: agentcron skips queued runs of paused jobs."""
        job = self.jobs.get(name) if self.jobs else None
        return job is not None and (job.paused or bool(job.next_fire))

    def _ask(self, question: str, effect: Effect, refused: str) -> Effect | None:
        """Ask y/N first only when the owner wants that (WTTR_CONFIRM); else just do it."""
        if not self.confirm_actions:
            return effect
        self.confirm, self.mode = Confirm(question, effect, refused), Mode.CONFIRM
        return None

    def _run_actions(self, job: Job, key: str) -> Effect | None:
        """Keys that act on a schedule, from the list or from its details."""
        if key == "R":
            note = " (one is already going)" if job.last_state in ACTIVE_STATES else ""
            return self._ask(
                f"Start a run of {job.name} now{note}?", RunJob(job.name), "Not started"
            )
        elif key == "p":
            return SetPaused(job.name, not job.paused)
        return None

    def _schedule_key(self, key: str) -> Effect | None:
        jobs, job = self.schedules, self.selected_job
        if key in ("j", "down"):
            self.sched = min(self.sched + 1, len(jobs) - 1)
        elif key in ("k", "up"):
            self.sched = max(0, self.sched - 1)
        elif key == "g":
            self.sched = 0
        elif key == "G":
            self.sched = max(0, len(jobs) - 1)
        elif key == "esc":
            self.focus = "tickets"
        elif job is None:
            self.focus = "tickets"
            self.message = "No schedules"
        else:
            return self._job_key(job, key)
        return None

    def _job_key(self, job: Job, key: str) -> Effect | None:
        """What a key does to one schedule, in the Up next box and on the schedules screen."""
        if key == "enter":
            return OpenSchedule(job.name)
        elif key == "v":
            return OpenRuns(job.name)
        elif key in ("R", "p"):
            return self._run_actions(job, key)
        elif key == "e":
            self.mode, self.input, self.change_job = Mode.CHANGE, "", job.name
        elif key == "o":
            if job.last_run_id:
                return OpenLog(job.last_run_id)
            self.message = f"{job.name} has not run yet"
        elif key == "c":
            if job.last_state == "running" and job.last_run_id:
                question = f"Cancel run {job.last_run_id} of {job.name}?"
                return self._ask(question, CancelRun(job.last_run_id), "Not cancelled")
            elif job.last_state == "queued":
                self.message = (
                    f"{job.name}'s run has not started yet; agentcron cancels only running runs"
                )
            else:
                self.message = f"{job.name} has no run going on"
        return None

    def open_listing(self) -> None:
        """s: the schedules screen, on the schedule chosen in the Up next box if there is one."""
        if self.listing is None:
            self.listing = ScheduleList()
        chosen = self.selected_job if self.focus == "schedules" else None
        rows = self.list_rows()
        if chosen is not None:
            names = [row.job.name if row.job else "" for row in rows]
            if chosen.name in names:
                self.listing.row = names.index(chosen.name)
        self.listing.row = max(0, min(self.listing.row, len(rows) - 1))
        self.mode = Mode.SCHEDULES

    def _list_key(self, key: str) -> Effect | None:
        listing = self.listing
        if listing is None:
            self.mode = Mode.NORMAL
            return None
        self.message = ""
        if listing.typing:
            if key in ("enter", "esc"):
                listing.typing = False
                if key == "esc":
                    listing.filter = ""
            elif key == "backspace":
                listing.filter = listing.filter[:-1]
            elif len(key) == 1:
                listing.filter += key
            listing.row = 0
            return None
        rows = self.list_rows()
        last = len(rows) - 1
        if listing.z:
            listing.z = False
            projects = {row.project for row in rows}
            if key == "M":
                listing.folded |= projects
            elif key == "R":
                listing.folded.clear()
            elif key in ("a", "c", "o") and rows:
                project = rows[min(listing.row, last)].project
                fold = key == "c" or (key == "a" and project not in listing.folded)
                (listing.folded.add if fold else listing.folded.discard)(project)
            self._list_to_project(rows)
            return None
        row = rows[listing.row] if 0 <= listing.row <= last else None
        page = self.list_height()
        if key in ("j", "down"):
            listing.row = min(listing.row + 1, last)
        elif key in ("k", "up"):
            listing.row = max(0, listing.row - 1)
        elif key == "g":
            listing.row = 0
        elif key == "G":
            listing.row = max(0, last)
        elif key in (" ", "f", "pagedown"):
            listing.row = max(0, min(listing.row + page, last))
        elif key in ("b", "pageup"):
            listing.row = max(0, listing.row - page)
        elif key == "z":
            listing.z = True
        elif key == "/":
            listing.typing, listing.filter = True, ""
        elif key in ("q", "s") or (key == "esc" and not listing.filter):
            self.listing = None
            self._back()
        elif key == "esc":
            listing.filter, listing.row = "", 0
        elif row is None:
            self.message = "No schedules" + (f" match “{listing.filter}”" if listing.filter else "")
        elif key in ("h", "left"):
            listing.folded.add(row.project)
            self._list_to_project(rows)
        elif key in ("l", "right") and row.job is None:
            listing.folded.discard(row.project)
        elif key == "enter" and row.job is None:
            if row.project in listing.folded:
                listing.folded.discard(row.project)
            else:
                listing.folded.add(row.project)
        elif row.job is not None:
            return self._job_key(row.job, key)
        return None

    def _list_to_project(self, before: list[ListRow]) -> None:
        """After a fold: keep the cursor on the same project's header or schedule."""
        listing = self.listing
        if listing is None or not before:
            return
        was = before[min(listing.row, len(before) - 1)]
        rows = self.list_rows()
        if was in rows:
            listing.row = rows.index(was)
        else:
            listing.row = rows.index(ListRow(was.project)) if ListRow(was.project) in rows else 0

    def watch(self) -> Effect | None:
        """w: the live log (the agent's chat) of what is running now."""
        busy = [
            job for job in self.all_jobs
            if self.in_project(job.project) and job.last_state == "running" and job.last_run_id
        ]  # fmt: skip
        if not busy:
            self.message = "Nothing running now"
            return None
        if len(busy) > 1:
            self.message = f"{len(busy)} runs going on: pick one, enter shows it live"
            return OpenRuns("")
        return OpenLog(busy[0].last_run_id)

    def _normal(self, key: str) -> Effect | None:
        self.message = ""
        if key == "P":
            self.cycle_project()
            return None
        if key == "a":  # a new chat with wttr; A shows the chats
            self.chat = 0
            return OpenAsk(typing=True, chat=0)
        if key == "A":
            return OpenChats()
        if key == "w":
            return self.watch()
        if key == "s":
            self.open_listing()
            return None
        if key == "tab":
            if self.focus == "schedules":
                self.focus = "tickets"
            elif self.schedules:
                self.focus = "schedules"
            else:
                self.message = "No schedules to choose from"
            return None
        if self.focus == "schedules":
            if key not in ("q", "?", "r", "/", "n", "h", "l", "left", "right"):
                return self._schedule_key(key)
            if key not in ("q", "?", "r"):
                self.focus = "tickets"
        task = self.selected
        pending, self.pending = self.pending, ""
        if pending == "d" and key == "d":
            return self._delete(self.chosen)
        if key in ("h", "left", "l", "right", "/", "esc") and self.anchor is not None:
            self.anchor = None  # a selection stays in its column
            if key == "esc":
                return None
        if key == "V":
            self.anchor = None if self.anchor is not None else self.rows[self.col]
            return None
        if key in ("J", "K"):
            if task is None:
                self.message = "No ticket selected"
                return None
            if self.anchor is None:
                self.anchor = self.rows[self.col]
            key = "j" if key == "J" else "k"
        if key == "d":
            if task is None:
                self.message = "No ticket selected"
            else:
                self.pending = "d"
            return None
        if self.anchor is not None and key in ("H", "L", "x", "S"):
            return self._on_selection(key)
        if self.anchor is not None and key in ("c", "enter", "o"):
            self.message = "That acts on one ticket: esc clears the selection"
            return None
        if key in ("h", "left"):
            self.col = max(0, self.col - 1)
        elif key in ("l", "right"):
            self.col = min(COLUMNS - 1, self.col + 1)
        elif key in ("j", "down"):
            self.rows[self.col] = min(self.rows[self.col] + 1, len(self.column(self.col)) - 1)
            self._clamp()
        elif key in ("k", "up"):
            self.rows[self.col] = max(0, self.rows[self.col] - 1)
        elif key == "g":
            self.rows[self.col] = 0
        elif key == "G":
            self.rows[self.col] = max(0, len(self.column(self.col)) - 1)
        elif key in ("H", "L"):
            if task is None:
                self.message = "No ticket selected"
                return None
            target = self.col + (-1 if key == "H" else 1)
            if not 0 <= target < COLUMNS:
                self.message = f"Already in {STATUS_LABELS[STATUSES[self.col]]}"
                return None
            reachable = self.jobs is not None and not (self.jobs.error and not self.jobs.jobs)
            if STATUSES[target] == "todo" and task.project and task.agent != "working":
                if reachable:
                    return self._start(task, ask=False)  # To do is Claude's queue
                pass  # without agentcron it is only a move
            return Move(task.id, STATUSES[target])
        elif key == "enter":
            if task is None:
                self.message = "No ticket selected"
                return None
            return OpenDetail(task.id)
        elif key == "o":
            if task is None:
                self.message = "No ticket selected"
            elif not task.run_id:
                self.message = f"#{task.id} was not reported by an agentcron run"
            else:
                return OpenLog(task.run_id)
        elif key == "n":
            self.mode, self.input = Mode.NEW, ""
        elif key in ("c", "S", "x"):
            if task is None:
                self.message = "No ticket selected"
            else:
                return self._ticket_action(task, key)
        elif key == "/":
            self.mode, self.input = Mode.FILTER, self.filter
        elif key == "?":
            self.open_pager("Keys", help_sections())
        elif key == "q":
            return Quit()
        elif key == "esc":
            if self.filter:
                self.filter = ""
                self._clamp()
                self.message = "Filter cleared"
        elif key == "r":
            return Refresh()
        elif key == "u":
            return Undo()
        elif key == "v":
            return OpenRuns("")
        return None

    def _edit(self, key: str, limit: int = MAX_TITLE) -> None:
        if key == "backspace":
            self.input = self.input[:-1]
        elif len(key) == 1 and key.isprintable() and len(self.input) < limit:
            self.input += key

    def _ask_key(self, key: str) -> Effect | None:
        """The question box: enter asks, esc closes, ↑ shows the conversation, tab goes to
        the chats under it."""
        if self.ask_focus == "chats":
            return self._chats_key(key)
        if key == "tab":
            if self.chats:
                self.ask_focus = "chats"
                self.chat_row = next((i for i, c in enumerate(self.chats) if c.id == self.chat), 0)
            else:
                self.message = "No earlier chats yet"
            return None
        if key == "enter":
            self._back()
            text = self.input.strip()
            if text:
                return AskQuestion(text, self.chat)
            self.message = "Nothing asked"
        elif key == "esc":
            self._back()
        elif key == "up":
            self._back()
            if not (self.pager and self.pager.ask):
                return OpenAsk()
        else:
            self._edit(key, MAX_QUESTION)
        return None

    def _change_key(self, key: str) -> Effect | None:
        if key == "enter":
            self._back()
            text = self.input.strip()
            if text:
                return ProposeChange(self.change_job, text)
            self.message = "Nothing asked: nothing changed"
        elif key == "esc":
            self._back()
            self.message = "Cancelled"
        else:
            self._edit(key, MAX_COMMENT)
        return None

    def _comment_key(self, key: str) -> Effect | None:
        if key == "enter":
            self._back()
            text = self.input.strip()
            if text:
                return AddComment(self.comment_on, text)
            self.message = "Empty comment: nothing added"
        elif key == "esc":
            self._back()
            self.message = "Cancelled"
        else:
            self._edit(key, MAX_COMMENT)
        return None

    def _filter_key(self, key: str) -> Effect | None:
        keep = self.selected.id if self.selected else None
        if key == "enter":
            self.mode = Mode.NORMAL
        elif key == "esc":
            self.mode, self.filter = Mode.NORMAL, ""
        else:
            self._edit(key)
            self.filter = self.input
        self._clamp()
        if keep is not None:
            self.select(keep)
        return None

    def _new_key(self, key: str) -> Effect | None:
        if key == "enter":
            self.mode = Mode.NORMAL
            title = self.input.strip()
            if title:
                return Create(title)
            self.message = "Empty title: nothing added"
        elif key == "esc":
            self.mode, self.message = Mode.NORMAL, "Cancelled"
        else:
            self._edit(key)
        return None

    def _confirm_key(self, key: str) -> Effect | None:
        confirm, self.confirm = self.confirm, None
        self._back()
        if confirm is None:
            return None
        if key in ("y", "Y"):
            return confirm.effect
        self.message = confirm.refused
        return None

    def _pager_key(self, key: str) -> Effect | None:
        if key != "d":
            self.pending = ""
        pager = self.pager
        if pager is None:
            self.mode = Mode.NORMAL
            return None
        page = self.pager_height()
        if key == "enter":
            self._open_links()
        elif key.isdigit() and key != "0":
            links = links_in(pager.lines)
            if int(key) <= len(links):
                return OpenUrl(links[int(key) - 1])
            self.message = f"No link {key} on this page" if links else "No links on this page"
        elif key in ("j", "down"):
            self._scroll(1)
        elif key in ("k", "up"):
            self._scroll(-1)
        elif key == "g":
            self._scroll(0, to=0)
        elif key == "G":
            self._scroll(0, to=len(self.pager_lines()))
        elif key in (" ", "f", "pagedown"):
            self._scroll(page)
        elif key in ("b", "pageup"):
            self._scroll(-page)
        elif key == "o":
            if pager.run_id:
                return OpenLog(pager.run_id)
            self.message = "No run linked here"
        elif pager.proposal and key in ("y", "Y"):
            return ApplyChange(pager.job)
        elif pager.proposal and key in ("n", "N"):
            self.pagers.pop()
            self._back()
            self.message = "Discarded: nothing was changed"
        elif pager.ask and key == "a":  # in this chat
            self.mode, self.input = Mode.ASK, ""
        elif pager.ask and key == "n":
            self.chat = 0
            return OpenAsk(typing=True, chat=0)
        elif pager.ask and key == "c":
            return OpenChats()
        elif pager.ask and key in ("y", "Y"):
            if not self.imports:
                self.message = "No changes waiting to be imported"
                return None
            return ImportChanges()
        elif key == "e" and pager.job and not pager.proposal:
            self.mode, self.input, self.change_job = Mode.CHANGE, "", pager.job
        elif key in ("y", "Y") and pager.task_id and not pager.proposal:
            # Yes, in one key: approves an import the ticket waits for, or answers its question.
            ticket = self.task(pager.task_id)
            if ticket is None or ticket.status == "done":
                self.message = "That ticket is closed"
                return None
            return AddComment(ticket.id, "Yes.")
        elif key in ("c", "S", "d", "x") and pager.task_id:
            ticket = self.task(pager.task_id)
            if ticket is None:
                self.message = "That ticket is gone"
                return None
            if key == "d":
                if self.pending != "d":
                    self.pending = "d"  # dd deletes
                    return None
                self.pending, key = "", "dd"
                self.pagers.pop()  # the details of a deleted ticket would be left behind
                self._back()
            return self._ticket_action(ticket, key)
        elif key in ("R", "p") and pager.job:
            job = self.jobs.get(pager.job) if self.jobs else None
            if job is None:
                self.message = f"{pager.job} is not in the schedule list"
                return None
            return self._run_actions(job, key)
        elif key in ("q", "esc", "h", "left"):
            self.pagers.pop()
            self._back()
        return None

    def _runs_key(self, key: str) -> Effect | None:
        history = self.history
        if history is None:
            self.mode = Mode.NORMAL
            return None
        self.message = ""
        last = len(history.runs) - 1
        page = self.history_height()
        if key in ("j", "down"):
            history.row = min(history.row + 1, last)
        elif key in ("k", "up"):
            history.row = max(0, history.row - 1)
        elif key == "g":
            history.row = 0
        elif key == "G":
            history.row = max(0, last)
        elif key in (" ", "f", "pagedown"):
            history.row = max(0, min(history.row + page, last))
        elif key in ("b", "pageup"):
            history.row = max(0, history.row - page)
        elif key in ("enter", "o", "l", "right"):
            if history.selected is None:
                self.message = "No run selected"
                return None
            return OpenLog(history.selected.id)
        elif key == "r":
            return OpenRuns(history.job)
        elif key in ("q", "esc", "h", "left", "v"):
            self.history = None
            self._back()
        return None
