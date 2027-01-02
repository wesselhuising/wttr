"""Connect the Board to the store and agentcron. No curses here either.

agentcron calls run on worker threads, so a slow or hanging agentcron never freezes the
board; poll() picks up finished results. The store is only used from the calling thread.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import functools
import io
import json
import re
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import Executor, Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import tidy
from .agentcron import (
    ACTIVE_STATES,
    FAILED_STATES,
    NO_OUTPUT,
    ActionResult,
    Client,
    Job,
    JobDetail,
    JobsResult,
    LogResult,
    Run,
    RunsResult,
    parse_time,
    project_of,
)
from .approval import approves
from .ask import JOB as ASK_JOB
from .ask import PROMPT as ASK_PROMPT
from .ask import TIMEOUT as ASK_TIMEOUT
from .ask import args as ask_args
from .ask import conversation as ask_page
from .ask import final_answer, job_change, merged_mcp, runner_ready
from .board import (
    AddComment,
    ApplyChange,
    AskQuestion,
    Batch,
    Board,
    CancelRun,
    CopyText,
    Create,
    Delete,
    DraftWorker,
    Effect,
    ImportChanges,
    Mode,
    Move,
    OpenAsk,
    OpenChats,
    OpenDetail,
    OpenLog,
    OpenRuns,
    OpenSchedule,
    OpenUrl,
    ProposeChange,
    Quit,
    Refresh,
    RunJob,
    SetPaused,
    StartTicket,
    Undo,
    worker_job,
)
from .chat import project_dirs
from .editing import Proposal, proposal_page, propose
from .editing import apply as apply_proposal
from .editing import config_dir as agentcron_config_dir
from .manifest import FILE as MANIFEST
from .manifest import PLACEHOLDER
from .page import Layout, Line, Row, Section, kv, markdown_lines
from .paths import close_after, confirming, done_days, oldest_first, reply_starts
from .paths import config_dir as wttr_config_dir
from .render import relative, run_style, short_time, span, took
from .serve import service_alive
from .setup import installed_mcp, run_import, write_private
from .storage import (
    AGENT_LABELS,
    OWNER,
    STATUS_LABELS,
    Comment,
    Deleted,
    Sighting,
    Store,
    StoreError,
    Task,
)
from .transcript import Stream, transcript
from .worker import draft_worker, repair_runner

RELOAD_EVERY = 5.0  # seconds: pick up tickets that runs add while the board is open
JOBS_EVERY = 60.0
JOBS_EVERY_ACTIVE = 5.0  # while a run is queued or going on
KICK_AGAIN = 120  # seconds before a queue is started again
LIVE_EVERY = 2.0  # an open log of a running run is fetched again this often


@dataclass
class _Follow:
    """The open run log: what was read of it so far, parsed and laid out.

    A live log is read again every LIVE_EVERY seconds, but only what it gained: agentcron's
    output after the offset (see agentcron.LogTail). Its new lines are parsed and wrapped
    on a worker thread; the screen thread only swaps in the finished rows.
    """

    run_id: str
    lock: threading.Lock = field(default_factory=threading.Lock)
    offset: int = 0
    stream: Stream = field(default_factory=Stream)
    layout: Layout = field(default_factory=Layout)
    partial: str = ""
    live: bool | None = None
    width: int = 0
    read: int = 0  # reads made
    shown: int = 0  # the newest read shown
    page: _LogPage | None = None  # the last one laid out


@dataclass(frozen=True)
class _LogPage:
    read: int = 0
    sections: list[Section] | None = None  # the same list as before when nothing changed
    rows: list[Row] = field(default_factory=list)
    width: int = 0
    empty: bool = False  # the run printed nothing (yet)
    error: str = ""


def _local(value: str) -> str:
    when = parse_time(value)
    return when.astimezone().strftime("%Y-%m-%d %H:%M") if when else value


DAYS = ("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def describe_cron(expr: str) -> str:
    """Plain words for the common cron shapes; "" when it is anything fancier."""
    fields = expr.split()
    if len(fields) != 5 or not all(f.isdigit() or f == "*" for f in fields):
        return ""
    minute, hour, dom, month, dow = fields
    if not (minute.isdigit() and hour.isdigit()) or month != "*":
        return ""
    at = f"at {int(hour):02d}:{int(minute):02d}"
    if dom == "*" and dow == "*":
        return f"every day {at}"
    if dom == "*" and int(dow) <= 7:
        return f"every {DAYS[int(dow)]} {at}"
    if dow == "*" and 1 <= int(dom) <= 31:
        return f"on day {int(dom)} of every month {at}"
    return ""


def conversation(comments: list[Comment], oldest: bool = False) -> list[Line]:
    """The messages on a ticket, newest first (oldest: from the first one down)."""
    lines: list[Line] = []
    for index, c in enumerate(comments if oldest else reversed(comments)):
        if index:
            lines.append([])
        who = "accent" if c.author == OWNER else "tag"
        lines.append([(_local(c.created_at), "dim"), ("  ", "normal"), (c.author, who)])
        lines += markdown_lines(c.body, "  ") or [[("  (empty)", "dim")]]
    return lines


def detail_page(
    task: Task,
    sightings: list[Sighting],
    job: Job | None,
    now: dt.datetime,
    comments: list[Comment] | None = None,
    oldest: bool = False,
) -> list[Section]:
    ticket = [
        [(task.title, "title")],
        [],
        kv("Status", STATUS_LABELS[task.status], "accent"),
        kv("Claude", AGENT_LABELS.get(task.agent, "not on it"), "warn" if task.agent else "dim"),
        kv("Project", task.project or "-", "tag" if task.project else "dim"),
        kv("Schedule", task.job or "- (added by hand)"),
    ]
    if job is not None:
        when = parse_time(job.next_fire)
        nxt = "paused" if job.paused else (relative(when, now) if when else "-")
        last = f"last {job.last_state}" if job.last_state else "not run yet"
        ticket.append(kv("", f"{last}, next {nxt}", "dim"))
    ticket += [
        kv("Seen", f"{task.seen} time{'s' if task.seen != 1 else ''}"),
        kv("Created", _local(task.created_at)),
        kv("Updated", _local(task.updated_at)),
    ]
    if task.run_id:
        ticket.append(kv("Last run", task.run_id, "normal", ("   o opens its log", "dim")))
    else:
        ticket.append(kv("Last run", "-", "dim"))
    sections = [
        Section(f"Ticket #{task.id}", ticket),
        Section("Details", markdown_lines(task.body) or [[("No details", "dim")]]),
    ]
    talk = conversation(comments or [], oldest)
    hint = "c adds a comment · S starts Claude on this ticket"
    if task.agent == "waiting":
        hint = "Claude needs your answer: c to reply, then S to hand it back"
    style = "warn" if task.agent == "waiting" else "dim"
    sections.append(
        Section(
            f"Conversation · {len(comments or [])}" if comments else "Conversation",
            # The hint sits next to the newest message: on top, or at the end when oldest first.
            (
                [*talk, *([[]] if talk else []), [(hint, style)]]
                if oldest
                else [[(hint, style)], *([[]] if talk else []), *talk]
            ),
            on=task.agent == "waiting",
        )
    )
    runs = [s for s in sightings if s.run_id]
    if runs:
        sections.append(
            Section(
                f"Reported by · {len(runs)}",
                [
                    [
                        (_local(s.seen_at), "dim"),
                        (f"  {s.job or '-'}", "normal"),
                        (f"  {s.run_id}", "dim"),
                    ]
                    for s in reversed(runs)
                ],
            )
        )
    return sections


def run_line(run: Run, now: dt.datetime) -> Line:
    style = run_style(run)
    started = short_time(run.started_at or run.scheduled_for)
    error = f"  {run.error}" if run.error else ""
    return [
        ("● ", style),
        (f"{started:<16}  ", "normal"),
        (f"{took(run, now):<8}  ", "normal"),
        (f"{run.state:<10}  ", style),
        (f"{run.exit_code or '-':<4}  ", "normal"),
        (f"{run.trigger or '-':<8}  ", "dim"),
        (run.id + error, "dim"),
    ]


RUN_COLUMNS: Line = [
    (f"  {'Started':<16}  {'Took':<8}  {'State':<10}  {'Exit':<4}  {'Trigger':<8}  Run", "heading")
]


def schedule_page(detail: JobDetail, open_tickets: int, now: dt.datetime) -> list[Section]:
    words = describe_cron(detail.schedule)
    zone = detail.timezone or "local time"
    settings = [
        [(detail.name, "title")],
        [],
        kv("When", words or detail.schedule or "-", "normal", (f"  ({zone})", "dim")),
    ]
    if words:
        settings.append(kv("Cron", detail.schedule, "dim"))
    project = project_of(detail.repo)
    settings += [
        kv("Project", project or "-", "tag" if project else "dim"),
        kv("State", "paused" if detail.paused else "active", "warn" if detail.paused else "ok"),
        kv("Runner", detail.runner or "-"),
        kv("Folder", detail.repo or "- (a scratch folder per run)"),
        kv("Timeout", detail.timeout or "-"),
        kv("Catch-up", detail.catchup or "-", "normal", ("  (after the Mac was asleep)", "dim")),
        kv("Tickets", f"{open_tickets} open on the board"),
    ]
    fires: list[Line] = []
    for value in detail.next:
        when = parse_time(value)
        fires.append(
            [(_local(value), "normal"), (f"  {relative(when, now)}" if when else "", "dim")]
        )
    runs: list[Line] = [RUN_COLUMNS, *(run_line(run, now) for run in detail.runs[:20])]
    if not detail.runs:
        runs = [[("No runs yet", "dim")]]
    return [
        Section("Schedule", settings),
        Section("Next fires", fires or [[("None: paused, or no more fires", "dim")]]),
        Section(f"Recent runs · {len(detail.runs)}" if detail.runs else "Recent runs", runs),
    ]


SAFE_URL = re.compile(r"https?://[!-~]+")  # printable ASCII only: no spaces or control bytes


def open_url(url: str, run: Callable[..., Any] = subprocess.Popen) -> str:
    """Open an http(s) link in the browser: open on macOS, xdg-open elsewhere."""
    if not SAFE_URL.fullmatch(url):
        return "Not opened: not a plain http(s) link"
    opener = "open" if sys.platform == "darwin" else "xdg-open"
    if shutil.which(opener) is None:
        return f"Cannot open links here ({opener} is missing): {url}"
    try:
        run([opener, url], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True)  # fmt: skip
    except OSError as exc:
        return f"Could not open the link: {exc}"
    return f"Opened {url}"


CLIPBOARDS = (["pbcopy"], ["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "-b", "-i"])


def copy_text(text: str, what: str, run: Callable[..., Any] = subprocess.run) -> str:
    """Put text on the clipboard (pbcopy, wl-copy, xclip or xsel)."""
    for tool in CLIPBOARDS:
        if shutil.which(tool[0]) is None:
            continue
        try:
            run(tool, input=text, text=True, timeout=5, check=True,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)  # fmt: skip
        except (OSError, subprocess.SubprocessError) as exc:
            return f"Could not copy: {exc}"
        return f"Copied {what} ({len(text.splitlines()) or 1} lines)"
    return "No clipboard tool found (pbcopy, wl-copy, xclip or xsel)"


class Controller:
    def __init__(
        self,
        store: Store,
        client: Client,
        *,
        executor: Executor | None = None,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.timezone.utc),
        editor: Callable[[str, str], Proposal] = propose,
        drafter: Callable[[str, list[str]], Proposal] = draft_worker,
        repairer: Callable[[str, bool], Proposal] = repair_runner,
        service: Callable[[], bool] | None = None,
    ) -> None:
        self.store = store
        # True while wttr serve runs: it starts queued runners and wttr-ask, not the board.
        self._service = service or service_alive
        self.client = client
        self.board = Board()
        self.board.confirm_actions = confirming()
        self.quit = False
        self._executor = executor or ThreadPoolExecutor(max_workers=2)
        self._clock = clock
        self._now = now
        self._jobs: Future[JobsResult] | None = None
        self._pending: list[tuple[Future[Any], Callable[[Any], None]]] = []
        self._reloaded = self._jobs_at = self._history_at = clock()
        self._version: int | None = None  # the store's data_version the board shows
        self._history_out = False
        self._live_at, self._live_out = clock(), False
        self._follow: _Follow | None = None
        self._editor = editor
        self._drafter = drafter
        self._repairer = repairer
        self._kicked: dict[str, float] = {}
        self._proposal: Proposal | None = None
        self._ask_at, self._ask_out = clock(), False
        self._imports_text = ""
        self._undo: list[list[Deleted | Task]] = []  # u: what deletes, closes, moves undo to
        self._woken_at, self._tidied_at = clock() - 60, clock()  # quiet reports: in 10 min
        self.reload()

    # -- ask wttr ---------------------------------------------------------------------------

    def _batch(self, effect: Batch) -> None:
        """A selection's action: every ticket, one message, one undo, each runner once."""
        board = self.board
        steps: list[Deleted | Task] = []
        workers: set[str] = set()
        done = 0
        for one in effect.effects:
            try:
                if isinstance(one, Delete):
                    kept = self.store.snapshot(one.task_id)
                    if self.store.delete(one.task_id) and kept is not None:
                        steps.append(kept)
                        done += 1
                    continue
                before = self.store.get(one.task_id)
                if isinstance(one, Move):
                    self.store.move(one.task_id, one.status)
                else:
                    self.store.start(one.task_id)
                    workers.add(one.worker)
                if before is not None:
                    steps.append(before)
                done += 1
            except StoreError:
                continue  # gone or busy meanwhile: the rest still happens
        if steps:
            self._undo.append(steps)
        for name in sorted(workers):
            job = board.jobs.get(name) if board.jobs else None
            if job is None or job.last_state not in ACTIVE_STATES:
                self._kicked[name] = self._clock()
                self._submit(functools.partial(self.client.run_now, name), self._action_done)
        self.reload()
        first = effect.effects[0] if effect.effects else None
        what = (
            "Deleted" if isinstance(first, Delete)
            else "Queued" if isinstance(first, StartTicket)
            else f"Moved to {STATUS_LABELS[first.status]}" if isinstance(first, Move)
            else "Did"
        )  # fmt: skip
        board.message = f"{what}: {done} tickets · u undoes it"

    def open_conversation(self) -> None:
        board = self.board
        if not (board.pager and board.pager.ask):
            board.open_pager("Ask wttr", self._conversation(None), ask=True)
        self._ask_at = self._clock() - LIVE_EVERY  # refresh at the next tick

    def _conversation(self, live: list[Section] | None) -> list[Section]:
        """The chat the board shows (board.chat; 0 is a new chat, with nothing in it yet)."""
        chat = self.board.chat
        questions = self.store.questions(limit=50, chat=chat) if chat else []
        return ask_page(questions, live, self._imports_text, short_time)

    def _draft_ask(self, jobs: JobsResult | None) -> Proposal:
        """wttr-ask's job file as it should be now (projects and MCP servers change)."""
        servers: dict[str, Any] = {}
        names: list[str] = []
        for folder in project_dirs(jobs).values():
            found, every = installed_mcp(Path(folder), Path.home())
            servers.update(found)
            names += every
        mcp_path = ""
        if servers:
            path = wttr_config_dir() / "mcp" / f"{ASK_JOB}.json"
            write_private(path, json.dumps(merged_mcp([servers]), indent=2) + "\n")
            mcp_path = str(path)
        text, error = self.client.draft_job(
            ASK_JOB, schedule=PLACEHOLDER, prompt=ASK_PROMPT, repo="", timeout=ASK_TIMEOUT,
            catchup="none", args=ask_args(jobs, mcp_path, dict.fromkeys(names)),
        )  # fmt: skip
        return job_change(text, error, agentcron_config_dir() / "jobs")

    def _ask_job_drafted(self, proposal: Proposal) -> None:
        board = self.board
        if proposal.error:
            board.message = f"{ASK_JOB} could not be made: {proposal.error}"
            return
        job = board.jobs.get(ASK_JOB) if board.jobs else None
        if proposal.changes:
            self._proposal_done(proposal)
            board.message = (
                f"wttr answers with its own job, {ASK_JOB}: y sets it up and asks"
                if job is None
                else f"{ASK_JOB} needs updating first: y updates it and asks"
            )
            return
        if job is not None and not runner_ready(job):
            self._submit(lambda: self._apply(proposal), self._applied)
            return
        self._kick_ask()

    def _kick_ask(self) -> None:
        job = self.board.jobs.get(ASK_JOB) if self.board.jobs else None
        if job is not None and job.last_state in ACTIVE_STATES:
            self.board.message = f"{ASK_JOB} is answering; your question is next"
            return
        self._kicked[ASK_JOB] = self._clock()
        self._submit(lambda: self.client.run_now(ASK_JOB), self._ask_started)

    def _ask_started(self, result: ActionResult) -> None:
        self.board.message = result.error or "wttr is on it"
        self.request_jobs(force=True)

    def _check_questions(self) -> None:
        """Follow the question being answered; keep the answer when its run ends."""
        self._ask_at, self._ask_out = self._clock(), True
        questions = self.store.questions()
        current = next((q for q in questions if q.state == "answering" and q.run_id), None)
        if current is None:
            self._ask_out = False
            self.board.update_conversation(self._conversation(None), "")
            self._continue_questions(questions)
            return
        run_id, question_id = current.run_id, current.id

        def done(result: LogResult) -> None:
            self._ask_out = False
            live = self._is_live(run_id)
            answer = final_answer(result.text) if not result.error else ""
            job = self.board.jobs.get(ASK_JOB) if self.board.jobs else None
            ended = (
                job is not None
                and job.last_run_id == run_id
                and (job.last_state in FAILED_STATES or job.last_state == "succeeded")
            )
            if answer and not live:
                self.store.answer_question(question_id, answer)
                self._submit(lambda: self._pending_imports(job_dirs), self._imports_found)
            elif ended and not live:
                note = f"The run ended without an answer ({job.last_state if job else '?'})."
                self.store.answer_question(question_id, note + " o opens its log.", failed=True)
            sections = transcript(result.text, live) if result.text else None
            self.board.update_conversation(self._conversation(sections), run_id)

        job_dirs = list(project_dirs(self.board.jobs).values())
        self._submit(lambda: self.client.logs(run_id), done)

    def _continue_questions(self, questions: list[Any]) -> None:
        """Start wttr-ask again while questions wait (asked while it was finishing)."""
        if not any(q.state == "queued" for q in questions) or self._service():
            return
        job = self.board.jobs.get(ASK_JOB) if self.board.jobs else None
        if not runner_ready(job) or job is None or job.last_state in ACTIVE_STATES:
            return
        if self._clock() - self._kicked.get(ASK_JOB, -KICK_AGAIN) >= KICK_AGAIN:
            self._kick_ask()

    def _pending_imports(self, folders: list[str]) -> tuple[list[str], str]:
        """Projects whose wttr.json no longer matches their jobs, with the plans."""
        repos, notes = [], []
        for folder in folders:
            if not (Path(folder) / MANIFEST).is_file():
                continue
            out = io.StringIO()
            run_import(Path(folder), check=True, client=self.client, out=out)
            text = out.getvalue()
            if "to write" in text or "Nothing written" in text:
                repos.append(folder)
                notes.append(f"{folder}:\n{text.strip()}")
        return repos, "\n\n".join(notes)

    def _imports_found(self, found: tuple[list[str], str]) -> None:
        self.board.imports, self._imports_text = found
        if self.board.imports:
            self.board.message = "The answer changed wttr.json: y in the conversation imports it"
        self.board.update_conversation(self._conversation(None), "")

    def _import(self, repos: list[str]) -> str:
        results = []
        for folder in repos:
            out = io.StringIO()
            code = run_import(
                Path(folder), check=False, client=self.client, ask=lambda _: "y", out=out
            )
            name = Path(folder).name
            results.append(f"{name}: {'imported' if code == 0 else 'failed, see wttr import'}")
        return "; ".join(results)

    def _imported(self, message: str) -> None:
        self.board.imports, self._imports_text = [], ""
        self.board.message = message
        self.board.update_conversation(self._conversation(None), "")
        self.request_jobs(force=True)

    def close(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)

    def reload(self, select_id: int | None = None) -> None:
        """Read every ticket again. The board's own writes call this; tick() calls it only
        when another connection (runs, wttr serve) has committed since."""
        self._reloaded = self._clock()
        try:
            # Read the version first: a commit landing during the read just reloads again.
            version = self.store.data_version()
            tasks, counts = self.store.tasks(), self.store.comment_counts()
        except StoreError as exc:  # a remote board that lost its server: keep what it shows
            self.board.message = f"Tickets unavailable: {exc}"
            return
        self._version = version
        self._dates()
        self.board.set_tasks(tasks, select_id)
        self.board.comment_counts = counts

    def _dates(self) -> None:
        """Later and old Done fold by date: keep them right past midnight without a reload."""
        now = self._now()
        self.board.today = tidy.today(now.astimezone())
        self.board.done_since = tidy.done_cutoff(done_days(), now)

    def _reload_if_changed(self) -> None:
        try:
            changed = self.store.data_version() != self._version
        except StoreError:
            changed = True  # let reload() say what is wrong
        if changed:
            self.reload()
        else:
            self._reloaded = self._clock()
            self._dates()

    def request_jobs(self, force: bool = False) -> None:
        """Ask agentcron for the schedules; force asks again even if a request is out."""
        if self._jobs is not None and not self._jobs.done() and not force:
            return
        self.board.jobs_loading = True
        self._jobs_at = self._clock()
        self._jobs = self._executor.submit(self.client.list_jobs)

    def tick(self) -> None:
        """Call regularly: reload tickets and schedules when they are due, collect results."""
        now = self._clock()
        if now - self._reloaded >= RELOAD_EVERY:
            self._reload_if_changed()
        if now - self._jobs_at >= self._jobs_interval():
            self.request_jobs()
        if (not self._ask_out or now - self._ask_at > 30) and now - self._ask_at >= LIVE_EVERY:
            if self.store.open_questions() or (self.board.pager and self.board.pager.ask):
                self._check_questions()
            else:  # none open: look again in LIVE_EVERY, not on every tick and key
                self._ask_at, self._ask_out = now, False
        pager = self.board.pager
        follow = self._follow
        if follow is not None and not any(
            p.log and p.run_id == follow.run_id for p in self.board.pagers
        ):
            self._follow = None  # its log was closed: let go of what was read
        if (
            pager is not None
            and pager.log
            and pager.live
            and (not self._live_out or now - self._live_at > 30)
            and now - self._live_at >= LIVE_EVERY
        ):
            self._live_at, self._live_out = now, True
            self._fetch_log(pager.run_id, refresh=True)
        self._tidy(now)
        history = self.board.history
        if (
            history is not None
            and (not self._history_out or now - self._history_at > 30)  # 30s: lost request
            and now - self._history_at >= JOBS_EVERY_ACTIVE
            and any(run.state in ACTIVE_STATES for run in history.runs)
        ):
            self.request_history(history.job)
        self.poll()

    def _tidy(self, now: float) -> None:
        """What wttr serve does to keep the board tidy, while it does not run. Only on this
        machine's own board: a remote board's server does it there."""
        if not isinstance(self.store, Store) or now - self._woken_at < 60:
            return
        self._woken_at = now
        if self._service():
            return
        if tidy.wake(self.store):
            self.reload()
        if now - self._tidied_at < tidy.EVERY:
            return
        self._tidied_at = now
        store, jobs, after = self.store, self.board.jobs, close_after()
        prs = tidy.open_prs(store)
        if prs:
            links = {link for _, link in prs}

            def merged(states: dict[str, str]) -> None:
                if tidy.close_merged(store, prs, states):
                    self.reload()

            self._submit(lambda: {link: tidy.pr_state(link) for link in links}, merged)
        found = tidy.quiet_candidates(store, jobs) if jobs is not None and after > 0 else []
        if found:
            names = {task.job for task, _ in found}

            def done(starts: dict[str, list[dt.datetime]]) -> None:
                if tidy.close(store, found, starts, after):
                    self.reload()

            self._submit(lambda: tidy.good_runs(self.client, names), done)

    def request_history(self, job: str) -> None:
        self._history_at, self._history_out = self._clock(), True

        def done(result: RunsResult) -> None:
            self._history_out = False
            self.board.set_history(job, result)

        # Every run is the whole history; one schedule's runs fit in the default.
        self._submit(lambda: self.client.runs(job, 100 if job else 500), done)

    def _jobs_interval(self) -> float:
        active = any(job.last_state in ACTIVE_STATES for job in self.board.all_jobs)
        queued = any(task.agent == "queued" for task in self.board.tasks)
        return JOBS_EVERY_ACTIVE if active or queued else JOBS_EVERY

    def _continue_queues(self) -> None:
        """Start a project's ticket runner again while its To do still has queued tickets.

        Covers tickets queued as a run was ending. Not after a failed run (it would only fail
        again); not within KICK_AGAIN of the last start (the service needs a moment).
        """
        jobs = self.board.jobs
        if jobs is None or (jobs.error and not jobs.jobs) or jobs.running or self._service():
            return
        now = self._clock()
        for project in sorted(self.store.queued_projects()):
            runner = jobs.get(worker_job(project, jobs))
            if runner is None or runner.paused or runner.last_state in ACTIVE_STATES:
                continue
            if runner.last_state not in ("", "succeeded"):
                continue  # failed, cancelled, skipped: the owner presses S to try again
            if now - self._kicked.get(runner.name, -KICK_AGAIN) < KICK_AGAIN:
                continue
            self._kicked[runner.name] = now
            self.board.message = f"Tickets still queued in {project}: starting {runner.name} again…"
            self._submit(functools.partial(self.client.run_now, runner.name), self._action_done)

    def _submit(self, call: Callable[[], Any], done: Callable[[Any], None]) -> None:
        self._pending.append((self._executor.submit(call), done))

    def _is_live(self, run_id: str) -> bool:
        jobs = self.board.jobs
        if jobs is not None and jobs.run(run_id) is not None:
            return True
        return any(
            job.last_run_id == run_id and job.last_state in ACTIVE_STATES
            for job in self.board.all_jobs
        )

    def _read_log(self, follow: _Follow, live: bool, width: int) -> _LogPage:
        """On a worker thread: read what the log gained, parse and lay out only that."""
        with follow.lock:
            tail = self.client.log_tail(follow.run_id, follow.offset)
            if tail.error:
                return _LogPage(error=tail.error)
            if tail.restart:
                follow.stream, follow.layout = Stream(tail.cut), Layout()
            follow.stream.feed(tail.text)
            follow.offset = tail.offset
            follow.read += 1
            same = (tail.partial, live, width) == (follow.partial, follow.live, follow.width)
            if follow.page is not None and same and not (tail.restart or tail.text):
                # Nothing new: no parsing, no layout; the page already made is the newest.
                follow.page = dataclasses.replace(follow.page, read=follow.read)
                return follow.page
            follow.partial, follow.live, follow.width = tail.partial, live, width
            page = follow.stream.page(live, tail.partial)
            whole = tail.restart and (tail.text + tail.partial).strip() == NO_OUTPUT
            empty = whole and follow.stream.sections(live, tail.partial) is None
            rows = follow.layout(page, width)
            follow.page = _LogPage(follow.read, page, rows, width, empty)
            return follow.page

    def _fetch_log(self, run_id: str, refresh: bool = False) -> None:
        follow = self._follow
        if follow is None or follow.run_id != run_id or not refresh:
            follow = self._follow = _Follow(run_id)
        live = self._is_live(run_id)

        def done(result: _LogPage) -> None:
            if refresh:
                self._live_out = False
            if result.error:
                if not refresh:
                    self.board.message = f"Log unavailable: {result.error}"
                return
            if result.read <= follow.shown:
                return  # an older read that finished late
            follow.shown = result.read
            page = result.sections
            shown = self.board.pager
            if page is None or (refresh and shown is not None and shown.sections is page):
                return  # the log did not change
            rows: tuple[int, list[Row]] | None = (result.width, result.rows)
            if result.empty:
                page = self._still_going(run_id) or page
                rows = rows if page is result.sections else None
            if refresh:
                self.board.update_log(run_id, page, live, rows=rows)
                return
            self.board.message = ""
            title = f"Run log {run_id}"
            self.board.open_pager(title, page, run_id=run_id, log=True, live=live, rows=rows)

        width = self.board.width
        self._submit(lambda: self._read_log(follow, live, width), done)

    def _detail(self, task: Task) -> list[Section]:
        board = self.board
        job = board.jobs.get(task.job) if board.jobs and task.job else None
        sightings, comments = self.store.sightings(task.id), self.store.comments(task.id)
        return detail_page(task, sightings, job, self._now(), comments, oldest_first())

    def _refresh_detail(self, task: Task) -> None:
        self.board.update_detail(task.id, self._detail(task))

    def _still_going(self, run_id: str) -> list[Section]:
        """What to show instead of an empty log while the run is still going."""
        jobs = self.board.jobs
        run = jobs.run(run_id) if jobs else None
        job = next((j for j in self.board.all_jobs if j.last_run_id == run_id), None)
        if run is None and (job is None or job.last_state not in ACTIVE_STATES):
            return []
        if run is None:
            waiting = [[("This run is waiting for the agentcron service to start it.", "warn")]]
            return [Section("Queued", [*waiting, [], [("Press o again to look later.", "dim")]])]
        started = parse_time(run.started_at)
        so_far = span(max(0, int((self._now() - started).total_seconds()))) if started else "?"
        sections = [
            Section(
                "Still going",
                [
                    [(f"This run is still going: {so_far} so far.", "warn")],
                    [],
                    [
                        (
                            "Claude prints its answer when it finishes, so the log stays empty.",
                            "normal",
                        )
                    ],
                    [
                        (
                            "Press o again to look later; the board shows a spinner while it runs.",
                            "dim",
                        )
                    ],
                ],
            )
        ]
        if run.worktree:
            sections.append(Section("It works in", [[(run.worktree, "normal")]]))
        return sections

    def _proposal_done(self, proposal: Proposal) -> None:
        self._proposal = proposal if not proposal.error else None
        self.board.message = proposal.error or (
            f"Claude proposes {len(proposal.changes)} file change(s): y applies, n discards"
            if proposal.changes
            else "Claude changed nothing"
        )
        title = f"Proposed change · {proposal.job}"
        if proposal.runner:
            title = f"Ticket runner · {proposal.job}"
        self.board.open_pager(title, proposal_page(proposal), job=proposal.job, proposal=True)

    def _apply(self, proposal: Proposal) -> tuple[Proposal, str]:
        def check() -> str:
            return self.client.show(proposal.job).error

        message = apply_proposal(proposal, check)
        if proposal.runner and (message.startswith("Changed") or not proposal.changes):
            resumed = self.client.set_paused(proposal.job, False)
            what = "you ask wttr" if proposal.job == ASK_JOB else "you start a ticket"
            message = (
                f"Set up {proposal.job}: it runs only when {what}"
                if not resumed.error
                else f"Wrote {proposal.job}, but resuming it failed: {resumed.error}"
            )
        return proposal, message

    def _applied(self, outcome: tuple[Proposal, str]) -> None:
        proposal, message = outcome
        board = self.board
        changed = message.startswith(("Changed", "Created", "Set up"))
        if changed:
            self._proposal = None
            skill_files = [c for c in proposal.changes if c.path.suffix != ".toml"]
            if skill_files:
                message += (
                    "; the skill changed in the repo: runs start from origin's main, "
                    "so commit and push it"
                )
            while board.pager is not None and board.pager.job == proposal.job:
                board.pagers.pop()  # the proposal and the stale details
            board._back()
            self.request_jobs(force=True)
            if proposal.runner:
                board.message = message
                if proposal.job == ASK_JOB and message.startswith("Set up"):
                    self.open_conversation()
                    self._kick_ask()
                if proposal.then_start and message.startswith("Set up"):
                    self.apply(StartTicket(proposal.then_start, proposal.job))
                return
            self.apply(OpenSchedule(proposal.job))
        board.message = message

    def _action_done(self, result: ActionResult) -> None:
        self.board.message = result.error or result.message
        self.request_jobs(force=True)

    def _schedule_done(self, detail: JobDetail) -> None:
        if detail.error:
            self.board.message = f"Schedule unavailable: {detail.error}"
            return
        if self.board.message.startswith("Loading"):
            self.board.message = ""
        tickets = sum(1 for t in self.board.tasks if t.job == detail.name and t.status != "done")
        page = schedule_page(detail, tickets, self._now())
        self.board.open_pager(detail.name, page, run_id=detail.last_run_id, job=detail.name)

    def poll(self) -> None:
        if self._jobs is not None and self._jobs.done():
            future, self._jobs = self._jobs, None
            try:
                self.board.set_jobs(future.result())
            except Exception as exc:  # the client should not raise, but never crash the board
                self.board.set_jobs(JobsResult(error=f"agentcron: {exc}"))
            self.board.jobs_loading = False
            self._continue_queues()
        pending, self._pending = self._pending, []
        for future, done in pending:
            if not future.done():
                self._pending.append((future, done))
                continue
            try:
                result = future.result()
            except Exception as exc:  # the client should not raise, but never crash the board
                self.board.message = f"agentcron: {exc}"
                continue
            done(result)

    def paste(self, text: str) -> None:
        """Text the terminal says was pasted (bracketed paste): typed into the open box."""
        self.board.paste(text)

    def handle(self, key: str) -> None:
        effect = self.board.handle_key(key)
        if effect is not None:
            try:
                self.apply(effect)
            except StoreError as exc:
                self.board.message = str(exc)
                self.reload()

    def apply(self, effect: Effect) -> None:
        board = self.board
        if isinstance(effect, Quit):
            self.quit = True
        elif isinstance(effect, Refresh):
            self.reload()
            self.request_jobs()
            board.message = "Reloaded"
        elif isinstance(effect, Move):
            before = self.store.get(effect.task_id)
            task = self.store.move(effect.task_id, effect.status)
            if before is not None:
                self._undo.append([before])
            self.reload(select_id=task.id)
            self._refresh_detail(task)
            board.message = f"Moved #{task.id} to {STATUS_LABELS[task.status]} · u undoes it"
        elif isinstance(effect, Delete):
            kept = self.store.snapshot(effect.task_id)
            deleted = self.store.delete(effect.task_id)
            self.reload()
            if deleted and kept is not None:
                self._undo.append([kept])
                board.message = f"Deleted #{effect.task_id} · u undoes it"
            else:
                board.message = "Already gone"
        elif isinstance(effect, Batch):
            self._batch(effect)
        elif isinstance(effect, Undo):
            if not self._undo:
                board.message = "Nothing to undo"
                return
            steps = self._undo.pop()
            for step in steps:
                if isinstance(step, Deleted):
                    self.store.restore(step)
                else:  # a ticket as it was before a move, close or start
                    self.store.move(step.id, step.status)
                    if step.agent == "queued":
                        self.store.start(step.id)
            first = steps[0]
            first_id = int(first.task["id"]) if isinstance(first, Deleted) else first.id
            self.reload(select_id=first_id)
            n = len(steps)
            board.message = f"Brought back #{first_id}" if n == 1 else f"Brought back {n} tickets"
        elif isinstance(effect, Create):
            result = self.store.add(effect.title, project=board.project)
            self.reload(select_id=result.task.id)
            board.message = (
                f"Added #{result.task.id} to Inbox"
                if result.created
                else f"Already on the board as #{result.task.id}, seen {result.task.seen} times"
            )
        elif isinstance(effect, OpenDetail):
            found = self.store.get(effect.task_id)
            if found is None:
                self.reload()
                board.message = "That ticket is gone"
                return
            board.open_pager(
                f"Ticket #{found.id}", self._detail(found), run_id=found.run_id, task_id=found.id
            )
        elif isinstance(effect, OpenLog):
            board.message = f"Loading log for {effect.run_id}…"
            self._live_at = self._clock()
            self._fetch_log(effect.run_id)
        elif isinstance(effect, OpenSchedule):
            board.message = f"Loading {effect.name}…"
            name = effect.name
            self._submit(lambda: self.client.show(name), self._schedule_done)
        elif isinstance(effect, RunJob):
            board.message = f"Starting {effect.name}…"
            name = effect.name
            self._submit(lambda: self.client.run_now(name), self._action_done)
        elif isinstance(effect, SetPaused):
            board.message = f"{'Pausing' if effect.paused else 'Resuming'} {effect.name}…"
            name, paused = effect.name, effect.paused
            self._submit(lambda: self.client.set_paused(name, paused), self._action_done)
        elif isinstance(effect, AddComment):
            task = self.store.reply(effect.task_id, effect.text, starts=reply_starts())
            self.reload(select_id=task.id)
            self._refresh_detail(task)
            if task.status == "done":
                board.message = f"Closed #{task.id}"
            elif task.agent == "queued":
                board.message = f"Handed #{task.id} back to {worker_job(task.project, board.jobs)}"
                self._continue_queues()
            elif approves(effect.text) and self.store.asks_import(task.id):
                board.message = f"Approved #{task.id}: wttr serve imports it within 5 minutes"
            else:
                board.message = f"Commented on #{task.id}"
        elif isinstance(effect, StartTicket):
            task = self.store.start(effect.task_id)
            self.reload(select_id=task.id)
            self._refresh_detail(task)
            worker = board.jobs.get(effect.worker) if board.jobs else None
            if worker is not None and worker.last_state in ACTIVE_STATES:
                board.message = f"Queued #{task.id}: {effect.worker} is running and will take it"
            else:
                board.message = f"Queued #{task.id}; starting {effect.worker}…"
                name = effect.worker
                self._kicked[name] = self._clock()
                self._submit(lambda: self.client.run_now(name), self._action_done)
        elif isinstance(effect, OpenUrl):
            board.message = open_url(effect.url)
        elif isinstance(effect, CopyText):
            board.message = copy_text(effect.text, effect.what)
        elif isinstance(effect, ProposeChange):
            board.message = f"Claude is drafting the change to {effect.job}… (keys still work)"
            job, request = effect.job, effect.request
            self._submit(lambda: self._editor(job, request), self._proposal_done)
        elif isinstance(effect, DraftWorker):
            names = [job.name for job in board.all_jobs if job.project == effect.project]
            existing = (
                board.jobs.get(worker_job(effect.project, board.jobs)) if board.jobs else None
            )
            if existing is not None:
                draft = self._repairer(existing.name, existing.paused)
            else:
                draft = self._drafter(effect.project, names)
            draft.then_start = effect.task_id
            self._proposal_done(draft)
            if self._proposal is not None:
                board.message = (
                    f"{existing.name} needs a fix first: y fixes it and starts the ticket"
                    if existing is not None
                    else f"First ticket in {effect.project}: y sets up its runner and starts it"
                )
        elif isinstance(effect, ApplyChange):
            proposal = self._proposal
            if proposal is None or proposal.job != effect.job:
                board.message = "That change is gone; ask again with e"
                return
            board.message = f"Applying the change to {effect.job}…"
            self._submit(lambda: self._apply(proposal), self._applied)
        elif isinstance(effect, AskQuestion):
            question = self.store.ask(effect.text, effect.chat)
            board.chat = question.chat
            self.open_conversation()
            board.update_conversation(self._conversation(None), "")
            board.message = f"Asked #{question.id}" + (" in this chat" if effect.chat else "")
            jobs = board.jobs
            self._submit(lambda: self._draft_ask(jobs), self._ask_job_drafted)
        elif isinstance(effect, OpenAsk):
            if effect.chat >= 0:
                board.chat = effect.chat
            self.open_conversation()
            board.update_conversation(self._conversation(None), "")
            if effect.typing:
                board.mode, board.input, board.ask_focus = Mode.ASK, "", "box"
                board.chats = self.store.chats()
        elif isinstance(effect, OpenChats):
            chats = self.store.chats()
            if not chats:
                board.chat = 0
                self.open_conversation()
                board.update_conversation(self._conversation(None), "")
                board.mode, board.input = Mode.ASK, ""
                board.message = "No chats yet: ask something"
                return
            self.open_conversation()
            board.update_conversation(self._conversation(None), "")
            board.chats, board.input = chats, ""
            board.chat_row = next((i for i, c in enumerate(chats) if c.id == board.chat), 0)
            board.mode, board.ask_focus = Mode.ASK, "chats"
        elif isinstance(effect, ImportChanges):
            repos = list(board.imports)
            board.message = "Importing…"
            self._submit(lambda: self._import(repos), self._imported)
        elif isinstance(effect, OpenRuns):
            board.show_history(effect.job)
            self.request_history(effect.job)
        elif isinstance(effect, CancelRun):
            board.message = f"Cancelling {effect.run_id}…"
            run_id = effect.run_id
            self._submit(lambda: self.client.cancel(run_id), self._action_done)
