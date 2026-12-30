"""Connect the Board to the store and agentcron. No curses here either.

agentcron calls run on worker threads, so a slow or hanging agentcron never freezes the
board; poll() picks up finished results. The store is only used from the calling thread.
"""

from __future__ import annotations

import datetime as dt
import functools
import os
import time
from concurrent.futures import Executor, Future, ThreadPoolExecutor
from typing import Any, Callable

from .agentcron import (
    ACTIVE_STATES,
    NO_OUTPUT,
    ActionResult,
    Client,
    Job,
    JobDetail,
    JobsResult,
    LogResult,
    Run,
    RunsResult,
    project_of,
)
from .board import (
    AddComment,
    ApplyChange,
    Board,
    CancelRun,
    Create,
    Delete,
    DraftWorker,
    Effect,
    Move,
    OpenChat,
    OpenDetail,
    OpenLog,
    OpenRuns,
    OpenSchedule,
    ProposeChange,
    Quit,
    Refresh,
    RunJob,
    SetPaused,
    StartCard,
    worker_job,
)
from .chat import Session, context, session, start_dir
from .editing import Proposal, proposal_page, propose
from .editing import apply as apply_proposal
from .page import Line, Section, kv, text_lines
from .render import parse_time, relative, run_style, short_time, span, took
from .storage import AGENT_LABELS, OWNER, STATUS_LABELS, Comment, Sighting, Store, StoreError, Task
from .transcript import transcript
from .worker import draft_worker, repair_runner

RELOAD_EVERY = 5.0  # seconds: pick up cards that runs add while the board is open
JOBS_EVERY = 60.0
JOBS_EVERY_ACTIVE = 5.0  # while a run is queued or going on
KICK_AGAIN = 120  # seconds before a queue is started again
LIVE_EVERY = 2.0  # an open log of a running run is fetched again this often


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


def conversation(comments: list[Comment]) -> list[Line]:
    lines: list[Line] = []
    for index, c in enumerate(comments):
        if index:
            lines.append([])
        who = "accent" if c.author == OWNER else "tag"
        lines.append([(_local(c.created_at), "dim"), ("  ", "normal"), (c.author, who)])
        lines += [[("  ", "normal"), (line, "normal")] for line in c.body.splitlines()]
    return lines


def detail_page(
    task: Task,
    sightings: list[Sighting],
    job: Job | None,
    now: dt.datetime,
    comments: list[Comment] | None = None,
) -> list[Section]:
    card = [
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
        card.append(kv("", f"{last}, next {nxt}", "dim"))
    card += [
        kv("Seen", f"{task.seen} time{'s' if task.seen != 1 else ''}"),
        kv("Created", _local(task.created_at)),
        kv("Updated", _local(task.updated_at)),
    ]
    if task.run_id:
        card.append(kv("Last run", task.run_id, "normal", ("   o opens its log", "dim")))
    else:
        card.append(kv("Last run", "-", "dim"))
    sections = [
        Section(f"Card #{task.id}", card),
        Section("Details", text_lines(task.body) or [[("No details", "dim")]]),
    ]
    talk = conversation(comments or [])
    hint = "c adds a comment · S starts Claude on this card"
    if task.agent == "waiting":
        hint = "Claude needs your answer: c to reply, then S to hand it back"
    sections.append(
        Section(
            f"Conversation · {len(comments or [])}" if comments else "Conversation",
            [
                *talk,
                *([[]] if talk else []),
                [(hint, "warn" if task.agent == "waiting" else "dim")],
            ],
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


def schedule_page(detail: JobDetail, open_cards: int, now: dt.datetime) -> list[Section]:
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
        kv("Cards", f"{open_cards} open on the board"),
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
        chat_harness: str = "",
    ) -> None:
        self.store = store
        self.client = client
        self.board = Board()
        self.quit = False
        self._executor = executor or ThreadPoolExecutor(max_workers=2)
        self._clock = clock
        self._now = now
        self._jobs: Future[JobsResult] | None = None
        self._pending: list[tuple[Future[Any], Callable[[Any], None]]] = []
        self._reloaded = self._jobs_at = self._history_at = clock()
        self._history_out = False
        self._live_at, self._live_out = clock(), False
        self._editor = editor
        self._drafter = drafter
        self._repairer = repairer
        self._kicked: dict[str, float] = {}
        self._proposal: Proposal | None = None
        self.chat: Session | None = None  # set by a; ui.py runs it in the terminal
        self._chat_harness = chat_harness
        self.reload()

    def open_chat(self) -> None:
        """Get the chat session ready; ui.py hands it the terminal and calls chat_done."""
        board = self.board
        text = context(
            self.store.tasks(),
            board.jobs,
            project=board.project,
            now=self._now().astimezone().strftime("%Y-%m-%d %H:%M, UTC%z"),
        )
        cwd = start_dir(board.project, board.jobs, os.getcwd())
        dirs = [job.repo for job in board.jobs.jobs] if board.jobs else []
        chat = session(
            text, cwd=cwd, dirs=[d for d in dirs if os.path.isdir(d)], wanted=self._chat_harness
        )
        if chat is None:
            board.message = "No agent CLI found: install claude, codex or opencode to ask wttr"
            return
        self.chat = chat

    def chat_done(self, error: str = "") -> None:
        self.chat = None
        self.board.message = error or "Back from the chat"
        self.reload()
        self.request_jobs(force=True)

    def close(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)

    def reload(self, select_id: int | None = None) -> None:
        self.board.set_tasks(self.store.tasks(), select_id)
        self.board.comment_counts = self.store.comment_counts()
        self._reloaded = self._clock()

    def request_jobs(self, force: bool = False) -> None:
        """Ask agentcron for the schedules; force asks again even if a request is out."""
        if self._jobs is not None and not self._jobs.done() and not force:
            return
        self.board.jobs_loading = True
        self._jobs_at = self._clock()
        self._jobs = self._executor.submit(self.client.list_jobs)

    def tick(self) -> None:
        """Call regularly: reload cards and schedules when they are due, collect results."""
        now = self._clock()
        if now - self._reloaded >= RELOAD_EVERY:
            self.reload()
        if now - self._jobs_at >= self._jobs_interval():
            self.request_jobs()
        pager = self.board.pager
        if (
            pager is not None
            and pager.log
            and pager.live
            and (not self._live_out or now - self._live_at > 30)
            and now - self._live_at >= LIVE_EVERY
        ):
            self._live_at, self._live_out = now, True
            self._fetch_log(pager.run_id, refresh=True)
        history = self.board.history
        if (
            history is not None
            and (not self._history_out or now - self._history_at > 30)  # 30s: lost request
            and now - self._history_at >= JOBS_EVERY_ACTIVE
            and any(run.state in ACTIVE_STATES for run in history.runs)
        ):
            self.request_history(history.job)
        self.poll()

    def request_history(self, job: str) -> None:
        self._history_at, self._history_out = self._clock(), True

        def done(result: RunsResult) -> None:
            self._history_out = False
            self.board.set_history(job, result)

        self._submit(lambda: self.client.runs(job), done)

    def _jobs_interval(self) -> float:
        active = any(job.last_state in ACTIVE_STATES for job in self.board.all_jobs)
        queued = any(task.agent == "queued" for task in self.board.tasks)
        return JOBS_EVERY_ACTIVE if active or queued else JOBS_EVERY

    def _continue_queues(self) -> None:
        """Start a project's card runner again while its To do still has queued cards.

        Covers cards queued as a run was ending. Not after a failed run (it would only fail
        again); not within KICK_AGAIN of the last start (the service needs a moment).
        """
        jobs = self.board.jobs
        if jobs is None or (jobs.error and not jobs.jobs) or jobs.running:
            return
        now = self._clock()
        for project in sorted(self.store.queued_projects()):
            runner = jobs.get(worker_job(project))
            if runner is None or runner.paused or runner.last_state in ACTIVE_STATES:
                continue
            if runner.last_state not in ("", "succeeded"):
                continue  # failed, cancelled, skipped: the owner presses S to try again
            if now - self._kicked.get(runner.name, -KICK_AGAIN) < KICK_AGAIN:
                continue
            self._kicked[runner.name] = now
            self.board.message = f"Cards still queued in {project}: starting {runner.name} again…"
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

    def _fetch_log(self, run_id: str, refresh: bool = False) -> None:
        def done(result: LogResult) -> None:
            if refresh:
                self._live_out = False
            if result.error:
                if not refresh:
                    self.board.message = f"Log unavailable: {result.error}"
                return
            live = self._is_live(run_id)
            page = transcript(result.text, live)
            if page is None and result.text.strip() == NO_OUTPUT:
                page = self._still_going(run_id)
            if not page:
                page = [Section("Output", text_lines(result.text) or [[("(empty)", "dim")]])]
            if refresh:
                self.board.update_log(run_id, page, live)
                return
            self.board.message = ""
            title = f"Run log {run_id}"
            self.board.open_pager(title, page, run_id=run_id, log=True, live=live)

        self._submit(lambda: self.client.logs(run_id), done)

    def _detail(self, task: Task) -> list[Section]:
        board = self.board
        job = board.jobs.get(task.job) if board.jobs and task.job else None
        sightings, comments = self.store.sightings(task.id), self.store.comments(task.id)
        return detail_page(task, sightings, job, self._now(), comments)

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
            title = f"Card runner · {proposal.job}"
        self.board.open_pager(title, proposal_page(proposal), job=proposal.job, proposal=True)

    def _apply(self, proposal: Proposal) -> tuple[Proposal, str]:
        def check() -> str:
            return self.client.show(proposal.job).error

        message = apply_proposal(proposal, check)
        if proposal.runner and (message.startswith("Changed") or not proposal.changes):
            resumed = self.client.set_paused(proposal.job, False)
            message = (
                f"Set up {proposal.job}: it runs only when you start a card"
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
                if proposal.then_start and message.startswith("Set up"):
                    self.apply(StartCard(proposal.then_start, proposal.job))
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
        cards = sum(1 for t in self.board.tasks if t.job == detail.name and t.status != "done")
        page = schedule_page(detail, cards, self._now())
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
            task = self.store.move(effect.task_id, effect.status)
            self.reload(select_id=task.id)
            self._refresh_detail(task)
            board.message = f"Moved #{task.id} to {STATUS_LABELS[task.status]}"
        elif isinstance(effect, Delete):
            deleted = self.store.delete(effect.task_id)
            self.reload()
            board.message = f"Deleted #{effect.task_id}" if deleted else "Already gone"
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
                board.message = "That card is gone"
                return
            board.open_pager(
                f"Card #{found.id}", self._detail(found), run_id=found.run_id, task_id=found.id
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
            task = self.store.comment(effect.task_id, effect.text)
            self.reload(select_id=task.id)
            self._refresh_detail(task)
            board.message = f"Commented on #{task.id}"
            if task.agent == "waiting":
                board.message += " · press S to hand it back to Claude"
        elif isinstance(effect, StartCard):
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
        elif isinstance(effect, ProposeChange):
            board.message = f"Claude is drafting the change to {effect.job}… (keys still work)"
            job, request = effect.job, effect.request
            self._submit(lambda: self._editor(job, request), self._proposal_done)
        elif isinstance(effect, DraftWorker):
            names = [job.name for job in board.all_jobs if job.project == effect.project]
            existing = board.jobs.get(worker_job(effect.project)) if board.jobs else None
            if existing is not None:
                draft = self._repairer(existing.name, existing.paused)
            else:
                draft = self._drafter(effect.project, names)
            draft.then_start = effect.task_id
            self._proposal_done(draft)
            if self._proposal is not None:
                board.message = (
                    f"{existing.name} needs a fix first: y fixes it and starts the card"
                    if existing is not None
                    else f"First card in {effect.project}: y sets up its runner and starts it"
                )
        elif isinstance(effect, ApplyChange):
            proposal = self._proposal
            if proposal is None or proposal.job != effect.job:
                board.message = "That change is gone; ask again with e"
                return
            board.message = f"Applying the change to {effect.job}…"
            self._submit(lambda: self._apply(proposal), self._applied)
        elif isinstance(effect, OpenChat):
            self.open_chat()
        elif isinstance(effect, OpenRuns):
            board.show_history(effect.job)
            self.request_history(effect.job)
        elif isinstance(effect, CancelRun):
            board.message = f"Cancelling {effect.run_id}…"
            run_id = effect.run_id
            self._submit(lambda: self.client.cancel(run_id), self._action_done)
