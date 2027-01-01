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

    def _kick(self, name: str, why: str) -> None:
        now = self.clock()
        if now - self.kicked.get(name, -KICK_AGAIN) < KICK_AGAIN:
            return
        self.kicked[name] = now
        result = self.client.run_now(name)
        self.say(f"{why}: {result.error or 'started ' + name}")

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
            if answer:
                self.store.answer_question(q.id, answer)
                self.say(f"answered question #{q.id}")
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
