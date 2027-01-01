"""Read schedules and run logs from the agentcron command line.

Only agentcron's commands are used (ls, show, logs, and run, pause, resume and cancel
when the person asks for them), never its database. Every call has a timeout and returns
an error message instead of raising, so the board keeps working when agentcron is missing,
slow or broken.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import os
import re
import shutil
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Callable

from .sanitize import clean_line, clean_text

RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
JOB_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")  # never a flag
ACTIVE_STATES = frozenset({"queued", "running"})
NO_OUTPUT = "(this run printed nothing)"
MAX_OUTPUT = 2_000_000  # of a log: its end is kept, where the summary and answer are
MAX_JSON = 64_000_000  # of ls --json and other JSON: about 10 KB per job
FAILED_STATES = frozenset({"failed", "timed_out", "timeout", "error", "cancelled", "abandoned"})


@dataclass(frozen=True)
class Job:
    name: str
    schedule: str = ""
    repo: str = ""
    next_fire: str = ""
    paused: bool = False
    last_state: str = ""
    last_run_id: str = ""
    error: str = ""

    @property
    def project(self) -> str:
        """The folder the job runs in, named the way `add` names a git repository."""
        return project_of(self.repo)

    @property
    def short(self) -> str:
        """The name without its project prefix: <project>-<task> shows as <task>."""
        return short_name(self.name, self.project)


def project_of(repo: str) -> str:
    name = repo.rstrip("/").rsplit("/", 1)[-1]
    return name[: -len(".git")] if name.endswith(".git") and len(name) > 4 else name


def short_name(name: str, project: str) -> str:
    prefix = f"{project}-"
    return name[len(prefix) :] if project and name.startswith(prefix) and name != prefix else name


@dataclass(frozen=True)
class Run:
    id: str
    job: str = ""
    state: str = ""
    trigger: str = ""
    scheduled_for: str = ""
    started_at: str = ""
    ended_at: str = ""
    exit_code: str = ""
    error: str = ""
    worktree: str = ""


@dataclass(frozen=True)
class JobsResult:
    jobs: tuple[Job, ...] = ()
    error: str = ""
    running: tuple[Run, ...] = ()  # runs going on now, with their start times

    def get(self, name: str) -> Job | None:
        return next((job for job in self.jobs if job.name == name), None)

    def run(self, run_id: str) -> Run | None:
        return next((run for run in self.running if run.id == run_id), None)


@dataclass(frozen=True)
class LogResult:
    text: str = ""
    error: str = ""
    cut: bool = False  # longer than MAX_OUTPUT: the beginning was left out


@dataclass(frozen=True)
class LogTail:
    """What a run's log gained since an offset, for following a live log.

    text holds whole lines only, cleaned; partial is the line the run is still writing.
    Offsets count characters of agentcron's output, so the caller keeps no state but one
    number, and nor does wttr serve.
    """

    text: str = ""
    partial: str = ""
    offset: int = 0  # where the next call starts: the end of text
    restart: bool = False  # text is the log from its start (or its kept end): drop the old
    cut: bool = False  # the log's beginning was left out
    error: str = ""


def tail_of(raw: str, since: int = 0, limit: int = MAX_OUTPUT) -> LogTail:
    """The part of raw after since, cut at its last line break, at most limit characters.

    A log longer than limit starts over at a line break near its end, so the end (the
    summary and the final answer) is what stays.
    """
    restart = since <= 0 or since > len(raw)  # a shorter log is another log: start over
    start = 0 if restart else since
    cut = False
    if len(raw) - start > limit:
        start = raw.find("\n", len(raw) - limit) + 1 or len(raw) - limit
        restart = cut = True
    end = raw.rfind("\n", start) + 1 or start
    return LogTail(
        text=clean_text(raw[start:end]),
        partial=clean_text(raw[end:]),
        offset=end,
        restart=restart,
        cut=cut,
    )


@dataclass(frozen=True)
class RunsResult:
    runs: tuple[Run, ...] = ()
    error: str = ""


@dataclass(frozen=True)
class JobDetail:
    name: str
    schedule: str = ""
    timezone: str = ""
    runner: str = ""
    repo: str = ""
    timeout: str = ""
    catchup: str = ""
    paused: bool = False
    last_run_id: str = ""
    next: tuple[str, ...] = ()
    runs: tuple[Run, ...] = ()
    error: str = ""


@dataclass(frozen=True)
class ActionResult:
    message: str = ""
    error: str = ""


Runner = Callable[..., "subprocess.CompletedProcess[str]"]


def _text(value: Any) -> str:
    return clean_line(value) if isinstance(value, str) else ""


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _first_line(text: str) -> str:
    for line in text.splitlines():
        if line.strip():
            return clean_line(line.strip())[:300]
    return ""


def parse_run(item: Any) -> Run | None:
    item = _mapping(item)
    run_id = _text(item.get("id"))
    if not RUN_ID.fullmatch(run_id):
        return None
    code = item.get("exit_code")
    return Run(
        id=run_id,
        job=_text(item.get("job")),
        state=_text(item.get("state")),
        trigger=_text(item.get("trigger")),
        scheduled_for=_text(item.get("scheduled_for")),
        started_at=_text(item.get("started_at")),
        ended_at=_text(item.get("ended_at")),
        exit_code=str(code) if isinstance(code, int) and not isinstance(code, bool) else "",
        error=_text(item.get("error")),
        worktree=_text(item.get("worktree")),
    )


def parse_runs(raw: str) -> tuple[Run, ...]:
    try:
        data = json.loads(raw)
    except ValueError:
        return ()
    runs = [parse_run(item) for item in data] if isinstance(data, list) else []
    return tuple(run for run in runs if run is not None)


def parse_show(name: str, raw: str) -> JobDetail:
    try:
        data = json.loads(raw)
    except ValueError:
        return JobDetail(name, error="agentcron show --json did not return JSON")
    if not isinstance(data, dict):
        return JobDetail(name, error="agentcron show --json returned an unexpected shape")
    if data.get("status") == "invalid" or data.get("error"):
        # agentcron exits 0 for a job file it cannot load, and says so in the JSON.
        problem = _text(data.get("error")) or "agentcron cannot load this job"
        return JobDetail(name, error=f"invalid job file: {problem}")
    spec, state = _mapping(data.get("job")), _mapping(data.get("state"))
    fires, runs = data.get("next"), data.get("runs")
    fires = fires if isinstance(fires, list) else []
    runs = runs if isinstance(runs, list) else []
    parsed = [parse_run(item) for item in runs]
    return JobDetail(
        name=_text(spec.get("name")) or name,
        schedule=_text(spec.get("schedule")),
        timezone=_text(spec.get("timezone")),
        runner=_text(spec.get("runner")),
        repo=_text(spec.get("repo")),
        timeout=_text(spec.get("timeout")),
        catchup=_text(spec.get("catchup")),
        paused=state.get("paused") is True,
        last_run_id=_text(state.get("last_run_id")),
        next=tuple(_text(f) for f in fires[:5] if isinstance(f, str)),
        runs=tuple(run for run in parsed if run is not None),
    )


def parse_jobs(raw: str) -> JobsResult:
    try:
        data = json.loads(raw)
    except ValueError:
        return JobsResult(error="agentcron ls --json did not return JSON")
    if not isinstance(data, list):
        return JobsResult(error="agentcron ls --json returned an unexpected shape")
    jobs: list[Job] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        spec, state = _mapping(item.get("job")), _mapping(item.get("state"))
        if item.get("status") == "orphaned" or state.get("orphaned") is True:
            continue  # its job file was removed; agentcron only keeps the history
        name = _text(item.get("name")) or _text(spec.get("name"))
        if not name:
            continue
        jobs.append(
            Job(
                name=name,
                schedule=_text(spec.get("schedule")),
                repo=_text(spec.get("repo")),
                next_fire=_text(state.get("next_fire")),
                paused=state.get("paused") is True,
                last_state=_text(item.get("last_state")),
                last_run_id=_text(state.get("last_run_id")),
                error=_text(item.get("error")),
            )
        )
    return JobsResult(tuple(sorted(jobs, key=lambda job: job.name)))


class Client:
    def __init__(
        self,
        binary: str | None = None,
        *,
        timeout: float = 5.0,
        run: Runner = subprocess.run,
        which: Callable[[str], str | None] = shutil.which,
    ) -> None:
        self.binary = binary or os.environ.get("WTTR_AGENTCRON") or "agentcron"
        self.timeout = timeout
        self._run = run
        self._which = which

    def _call(self, args: Sequence[str], limit: int = MAX_JSON) -> tuple[str, str]:
        """Run agentcron with an argument list (never a shell); return (stdout, error).

        At most limit characters of stdout are kept: its start (0: all of it).
        """
        path = self._which(self.binary)
        if path is None:
            return "", f"{self.binary} is not installed or not on PATH"
        try:
            proc = self._run(
                [path, *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.timeout,
                stdin=subprocess.DEVNULL,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return "", f"agentcron did not answer within {self.timeout:g}s"
        except OSError as exc:
            return "", f"could not run agentcron: {exc.strerror or exc}"
        if proc.returncode != 0:
            detail = _first_line(proc.stderr or "") or _first_line(proc.stdout or "")
            message = f"agentcron {args[0]} failed (exit {proc.returncode})"
            return "", f"{message}: {detail}" if detail else message
        out = proc.stdout or ""
        return (out[:limit] if limit else out), ""

    def list_jobs(self) -> JobsResult:
        out, error = self._call(["ls", "--json"])
        if error:
            return JobsResult(error=error)
        result = parse_jobs(out)
        if any(job.last_state == "running" for job in result.jobs):
            # ls has no start times; without them the board only says "running".
            runs, _ = self._call(["runs", "--state", "running", "--json", "--limit", "100"])
            result = dataclasses.replace(result, running=parse_runs(runs))
        return result

    def logs(self, run_id: str) -> LogResult:
        if not RUN_ID.fullmatch(run_id):
            return LogResult(error=f"not a valid run id: {clean_line(run_id)[:80]!r}")
        tail = self.log_tail(run_id)
        if tail.error:
            return LogResult(error=tail.error)
        return LogResult(text=tail.text + tail.partial, cut=tail.cut)

    def log_tail(self, run_id: str, since: int = 0) -> LogTail:
        """What the run's log gained after offset since (0: all of it, or its end)."""
        if not RUN_ID.fullmatch(run_id):
            return LogTail(error=f"not a valid run id: {clean_line(run_id)[:80]!r}")
        out, error = self._call(["logs", run_id], limit=0)
        if error:
            return LogTail(error=error)
        if not out.strip():
            err, _ = self._call(["logs", "--stderr", run_id], limit=0)
            tail = tail_of(err or NO_OUTPUT)
            # Offset 0: the next call looks at the output again from its start.
            return dataclasses.replace(tail, text=tail.text + tail.partial, partial="", offset=0)
        return tail_of(out, since)

    def show(self, name: str) -> JobDetail:
        if not JOB_NAME.fullmatch(name):
            return JobDetail(name, error=f"not a valid job name: {clean_line(name)[:80]!r}")
        out, error = self._call(["show", name, "--json"])
        return JobDetail(name, error=error) if error else parse_show(name, out)

    def draft_job(
        self,
        name: str,
        *,
        schedule: str,
        prompt: str,
        args: Sequence[str],
        repo: str,
        timeout: str,
        catchup: str,
        timezone: str = "",
        runner: str = "claude",
        command: Sequence[str] = (),
    ) -> tuple[str, str]:
        """The job file agentcron would write for these settings (add --dry-run): (toml, error)."""
        if not JOB_NAME.fullmatch(name):
            return "", f"not a valid job name: {clean_line(name)[:80]!r}"
        # add --dry-run refuses names that exist; its output does not contain the name.
        argv = [
            "add", "wttr-draft", "--dry-run", f"--runner={runner}", f"--schedule={schedule}",
            *([f"--repo={repo}"] if repo else []), f"--prompt={prompt}", f"--timeout={timeout}",
            f"--catchup={catchup}", "--no-memory", *(f"--arg={arg}" for arg in args),
            *(f"--command={part}" for part in command),
        ]  # fmt: skip
        if timezone:
            argv.append(f"--timezone={timezone}")
        return self._call(argv)

    def run_now(self, name: str) -> ActionResult:
        """Queue a run for the agentcron service; it returns at once."""
        if not JOB_NAME.fullmatch(name):
            return ActionResult(error=f"not a valid job name: {clean_line(name)[:80]!r}")
        out, error = self._call(["run", name, "--json"])
        if error:
            return ActionResult(error=error)
        try:
            run = parse_run(json.loads(out))
        except ValueError:
            run = None
        state = f", {run.state}" if run and run.state else ""
        return ActionResult(f"Started {name} ({run.id}{state})" if run else f"Started {name}")

    def set_paused(self, name: str, paused: bool) -> ActionResult:
        if not JOB_NAME.fullmatch(name):
            return ActionResult(error=f"not a valid job name: {clean_line(name)[:80]!r}")
        _, error = self._call(["pause" if paused else "resume", name])
        if error:
            return ActionResult(error=error)
        return ActionResult(f"{'Paused' if paused else 'Resumed'} {name}")

    def cancel(self, run_id: str) -> ActionResult:
        if not RUN_ID.fullmatch(run_id):
            return ActionResult(error=f"not a valid run id: {clean_line(run_id)[:80]!r}")
        _, error = self._call(["cancel", run_id])
        return ActionResult(error=error) if error else ActionResult(f"Cancelled {run_id}")

    def runs(self, job: str = "", limit: int = 100) -> RunsResult:
        """Recent runs, newest first; of one job, or of all of them."""
        if job and not JOB_NAME.fullmatch(job):
            return RunsResult(error=f"not a valid job name: {clean_line(job)[:80]!r}")
        out, error = self._call(["runs", *([job] if job else []), "--json", "--limit", str(limit)])
        if error:
            return RunsResult(error=error)
        try:
            json.loads(out)
        except ValueError:
            return RunsResult(error="agentcron runs --json did not return JSON")
        return RunsResult(parse_runs(out))


def parse_time(value: str) -> dt.datetime | None:
    """Parse agentcron and board timestamps (Python 3.9 cannot read 'Z' or nanoseconds)."""
    value = value.strip()
    if not value:
        return None
    value = value[:-1] + "+00:00" if value.endswith("Z") else value
    value = re.sub(r"\.(\d{1,6})\d*", lambda m: "." + m.group(1).ljust(6, "0"), value)
    try:
        parsed = dt.datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)
