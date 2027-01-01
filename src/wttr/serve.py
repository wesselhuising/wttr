"""wttr serve: the always-on part of wttr, so nothing waits for the board to be open.

Every EVERY seconds it does what an open board does on its own:
- starts a project's ticket runner while that project has tickets queued in To do;
- starts wttr-ask while questions wait, and keeps each answer when its run ends.

It writes a heartbeat (serve.json in the data folder). While that is fresh, an open board
leaves these starts to the service, so a runner is never started twice.

`wttr service install` keeps it running in the background: a launchd agent on macOS, a
systemd user unit on Linux. It saves the PATH it was installed with, so agentcron and the
agent CLIs are found, the same way agentcron's own service does.
"""

from __future__ import annotations

import json
import os
import plistlib
import shutil
import subprocess
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, TextIO

from .agentcron import ACTIVE_STATES, FAILED_STATES, Client, JobsResult
from .ask import JOB as ASK_JOB
from .ask import final_answer, runner_ready
from .board import worker_job
from .paths import close_after, data_dir
from .retry import MAX_TRIES, Retry
from .retry import delay as retry_delay
from .retry import load as load_retries
from .retry import reason as retry_reason
from .retry import save as save_retries
from .sanitize import clean_line
from .storage import Store
from .tidy import EVERY as TIDY_EVERY
from .tidy import close_quiet, merged_prs, wake

EVERY = 30  # seconds between rounds
KICK_AGAIN = 120  # seconds before the same job is started again (the service needs a moment)
FRESH = 3 * EVERY  # a heartbeat older than this means the service is not running
LABEL = "wttr.serve"


def heartbeat_path(env: Mapping[str, str] | None = None) -> Path:
    return data_dir(env) / "serve.json"


def service_alive(
    env: Mapping[str, str] | None = None, now: Callable[[], float] = time.time
) -> bool:
    """Whether a wttr serve wrote its heartbeat recently."""
    try:
        beat = json.loads(heartbeat_path(env).read_text())
        return now() - float(beat["at"]) < FRESH
    except (OSError, ValueError, KeyError, TypeError):
        return False


@dataclass
class Service:
    store: Store
    client: Client
    out: TextIO = sys.stdout
    clock: Callable[[], float] = time.time
    beat: Path | None = None
    kicked: dict[str, float] = field(default_factory=dict)
    tidied: float = -TIDY_EVERY
    retries_file: Path | None = None  # kept across restarts when set
    retries: dict[str, Retry] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.retries_file is not None:
            self.retries = load_retries(self.retries_file)

    def say(self, text: str) -> None:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.clock()))
        print(f"{stamp} {clean_line(text)}", file=self.out, flush=True)

    def round(self) -> None:
        """One pass: look at agentcron once, then start what is waiting."""
        if self.beat is not None:
            self.beat.parent.mkdir(parents=True, exist_ok=True)
            self.beat.write_text(json.dumps({"pid": os.getpid(), "at": self.clock()}))
        jobs = self.client.list_jobs()
        if jobs.error and not jobs.jobs:
            self.say(f"agentcron: {jobs.error}")
            return
        self.tidy(jobs)
        self.retry(jobs)
        self.queues(jobs)
        self.questions(jobs)

    def tidy(self, jobs: JobsResult) -> None:
        """Later tickets whose day has come; reports their schedule stopped making."""
        for task in wake(self.store):
            self.say(f"#{task.id} is back from Later")
        if self.clock() - self.tidied < TIDY_EVERY:
            return
        self.tidied = self.clock()
        for task in close_quiet(self.store, self.client, jobs, close_after()):
            self.say(f"closed #{task.id}: {task.job} stopped reporting it")
        for task in merged_prs(self.store):
            self.say(f"closed #{task.id}: its pull request is merged")

    def _kick(self, name: str, why: str) -> bool:
        """Start the job; True when agentcron took it."""
        now = self.clock()
        if now - self.kicked.get(name, -KICK_AGAIN) < KICK_AGAIN:
            return False
        self.kicked[name] = now
        result = self.client.run_now(name)
        self.say(f"{why}: {result.error or 'started ' + name}")
        return not result.error

    def retry(self, jobs: JobsResult) -> None:
        """Jobs whose last run failed because the API could not be reached: start them
        again with backoff, their tickets queued again. Real failures: the tickets go back
        to the owner instead of staying "working" for ever."""
        now, changed = self.clock(), False
        for job in jobs.jobs:
            if job.name == ASK_JOB or job.paused or job.last_state in ACTIVE_STATES:
                continue
            state = self.retries.get(job.name)
            if job.last_state in ("", "succeeded"):
                if state is not None:
                    del self.retries[job.name]
                    changed = True
                continue
            if job.last_state not in FAILED_STATES or not job.last_run_id:
                continue
            if state is not None and state.run == job.last_run_id:
                if not (state.gave_up or state.started) and now >= state.due:
                    why = f"try {state.attempt} of {MAX_TRIES} ({state.why})"
                    if self._kick(job.name, why):
                        state.started = changed = True
                continue
            # A failure not seen before.
            log = self.client.logs(job.last_run_id)
            why = retry_reason(log.text) if job.last_state == "failed" else ""
            attempt = state.attempt + 1 if state is not None and why else 1
            if not why or attempt > MAX_TRIES:
                note = (
                    f"The run failed {MAX_TRIES} times, the last time with: {why}. wttr stopped "
                    "trying; S starts it again."
                    if why
                    else f"The run ended {job.last_state}: o opens its log, S starts it again."
                )
                for task in self.store.release_run(job.last_run_id, note, again=False):
                    self.say(f"#{task.id} is back with you: {job.name} {job.last_state}")
                self.retries[job.name] = Retry(job.last_run_id, attempt, now, why, gave_up=True)
                changed = True
                continue
            wait = retry_delay(attempt)
            self.retries[job.name] = Retry(job.last_run_id, attempt, now + wait, why)
            changed = True
            at = time.strftime("%H:%M", time.localtime(now + wait))
            note = f"The run failed: {why}. wttr tries again at {at} (try {attempt})."
            for task in self.store.release_run(job.last_run_id, note, again=True):
                self.say(f"#{task.id} queued again after {job.name} failed")
            self.say(f"{job.name} failed ({why}): try {attempt} at {at}")
        if changed and self.retries_file is not None:
            save_retries(self.retries_file, self.retries)

    def queues(self, jobs: JobsResult) -> None:
        """Start the ticket runner of every project with queued tickets.

        Not after a failed run: it would only fail again. The board shows it and S retries.
        """
        for project in sorted(self.store.queued_projects()):
            runner = jobs.get(worker_job(project, jobs))
            if runner is None or runner.paused or runner.last_state in ACTIVE_STATES:
                continue
            if runner.last_state not in ("", "succeeded"):
                continue
            self._kick(runner.name, f"tickets queued in {project}")

    def questions(self, jobs: JobsResult) -> None:
        """Keep finished answers; start wttr-ask while questions wait."""
        job = jobs.get(ASK_JOB)
        questions = self.store.questions()
        for q in questions:
            if q.state != "answering" or not q.run_id or job is None:
                continue
            if job.last_run_id == q.run_id and job.last_state in ACTIVE_STATES:
                continue  # still answering
            log = self.client.logs(q.run_id)
            answer = final_answer(log.text) if not log.error else ""
            failed = job.last_run_id == q.run_id and job.last_state == "failed"
            if failed and retry_reason(log.text):
                self.store.requeue_question(q.id)  # the API was not reachable: ask again
                self.say(f"question #{q.id}: {retry_reason(log.text)}; asked again")
            elif answer:
                self.store.answer_question(q.id, answer)
                self.say(f"answered question #{q.id}")
            elif (
                job.last_run_id == q.run_id
                and job.last_state == "failed"
                and (retry_reason(log.text))
            ):
                self.store.requeue_question(q.id)  # the API was not reachable: ask again
                self.say(f"question #{q.id}: {retry_reason(log.text)}; asked again")
            elif job.last_run_id == q.run_id and (
                job.last_state in FAILED_STATES or job.last_state == "succeeded"
            ):
                note = f"The run ended without an answer ({job.last_state}). o opens its log."
                self.store.answer_question(q.id, note, failed=True)
                self.say(f"question #{q.id}: run ended without an answer")
        waiting = any(q.state == "queued" for q in questions)
        if (
            waiting
            and job is not None
            and runner_ready(job)
            and job.last_state not in ACTIVE_STATES
        ):
            self._kick(ASK_JOB, "questions waiting")

    def run(self, rounds: int | None = None, sleep: Callable[[float], None] = time.sleep) -> None:
        self.say(f"wttr serve: every {EVERY}s, starting ticket runners and wttr-ask")
        done = 0
        while rounds is None or done < rounds:
            try:
                self.round()
            except Exception as exc:
                self.say(f"round failed: {exc}")
            done += 1
            if rounds is None or done < rounds:
                sleep(EVERY)


# -- keeping it running ---------------------------------------------------------------------


def _command() -> list[str]:
    wttr = shutil.which("wttr")
    return [wttr, "serve"] if wttr else [sys.executable, "-m", "wttr", "serve"]


def plist_path(home: Path | None = None) -> Path:
    return (home or Path.home()) / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def unit_path(home: Path | None = None) -> Path:
    return (home or Path.home()) / ".config" / "systemd" / "user" / "wttr.service"


def launchd_plist(command: list[str], path_env: str, log: Path) -> bytes:
    return plistlib.dumps(
        {
            "Label": LABEL,
            "ProgramArguments": command,
            "EnvironmentVariables": {"PATH": path_env},
            "RunAtLoad": True,
            "KeepAlive": True,
            "StandardOutPath": str(log),
            "StandardErrorPath": str(log),
        }
    )


def systemd_unit(command: list[str], path_env: str) -> str:
    quoted = " ".join(json.dumps(part) for part in command)
    return (
        "[Unit]\nDescription=wttr: starts ticket runners and answers questions\n\n"
        f'[Service]\nExecStart={quoted}\nEnvironment="PATH={path_env}"\n'
        "Restart=always\nRestartSec=10\n\n[Install]\nWantedBy=default.target\n"
    )


Runner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]


def _run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def install(
    out: TextIO = sys.stdout,
    run: Runner = _run,
    platform: str = sys.platform,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    env = os.environ if env is None else env
    command, path_env = _command(), env.get("PATH", "/usr/bin:/bin")
    if platform == "darwin":
        log = data_dir(env) / "serve.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        target = plist_path(home)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(launchd_plist(command, path_env, log))
        domain = f"gui/{os.getuid()}"
        run(["launchctl", "bootout", f"{domain}/{LABEL}"])  # an older copy, if loaded
        done = run(["launchctl", "bootstrap", domain, str(target)])
        if done.returncode != 0:
            print(f"launchctl: {done.stderr.strip()}", file=out)
            return 1
        print(f"Installed {target}; it runs now and at every login. Log: {log}", file=out)
        return 0
    if platform.startswith("linux"):
        target = unit_path(home)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(systemd_unit(command, path_env))
        for cmd in (["systemctl", "--user", "daemon-reload"],
                    ["systemctl", "--user", "enable", "--now", "wttr.service"]):  # fmt: skip
            done = run(cmd)
            if done.returncode != 0:
                print(f"{' '.join(cmd)}: {done.stderr.strip()}", file=out)
                return 1
        print(f"Installed {target}; logs: journalctl --user -u wttr", file=out)
        return 0
    print(f"wttr service: {platform} is not supported; run wttr serve yourself", file=out)
    return 1


def uninstall(
    out: TextIO = sys.stdout,
    run: Runner = _run,
    platform: str = sys.platform,
    home: Path | None = None,
) -> int:
    if platform == "darwin":
        run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"])
        plist_path(home).unlink(missing_ok=True)
    elif platform.startswith("linux"):
        run(["systemctl", "--user", "disable", "--now", "wttr.service"])
        unit_path(home).unlink(missing_ok=True)
    print("Removed the wttr service.", file=out)
    return 0
