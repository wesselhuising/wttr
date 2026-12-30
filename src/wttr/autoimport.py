"""Keep imported projects in step with the wttr.json on their main branch (wttr serve).

Every EVERY seconds, for each project you imported: git fetch, read wttr.json from origin's
main branch (never the working copy: only merged changes count), and plan the import.

- Harmless changes are imported: a job's schedule, time zone, timeout, catch-up or prompt
  (its notes and tickets setting), and a new job whose rules are no wider than the
  project's jobs have now. A schedule switched off is paused; switched on again, resumed.
- Everything else waits for you: any change to a job's arguments (its permission rules,
  permission mode, MCP servers, setup commands) or runner. It is filed as one ticket per
  project with the diff and the commit; `wttr import --main <repo>` imports exactly that.

The setting is per project and lives on this machine, never in the repository (a repository
must not be able to switch on its own imports): `wttr auto-import <project> off|harmless|
everything`. harmless is the default. Nothing is imported while one of the project's jobs
runs, so a job file never changes in the middle of a run.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, TextIO

from .agentcron import ACTIVE_STATES, Client, JobsResult
from .board import is_runner
from .chat import project_dirs
from .editing import FileChange
from .manifest import FILE, ManifestError, default_branch, parse
from .paths import config_dir, data_dir
from .sanitize import clean_line
from .setup import import_plan, write_changes
from .storage import Store

EVERY = 300  # seconds between checks
MODES = ("off", "harmless", "everything")
DEFAULT = "harmless"
HARMLESS = {"schedule", "timezone", "timeout", "catchup", "prompt"}
FIELD = re.compile(r"^([a-z_]+) = (.*)$")
AUTHOR = "wttr serve"
HELD_TITLE = "wttr.json on main has changes that need you"
BROKEN_TITLE = "wttr.json on main does not import"


# -- the setting --------------------------------------------------------------------------------


def settings_path(env: Mapping[str, str] | None = None) -> Path:
    return config_dir(env) / "auto-import.json"


def modes(env: Mapping[str, str] | None = None) -> dict[str, str]:
    try:
        data = json.loads(settings_path(env).read_text())
        return {str(k): str(v) for k, v in data.get("projects", {}).items() if v in MODES}
    except (OSError, ValueError, AttributeError):
        return {}


def mode(project: str, env: Mapping[str, str] | None = None) -> str:
    return modes(env).get(project, DEFAULT)


def set_mode(project: str, value: str, env: Mapping[str, str] | None = None) -> None:
    if value not in MODES:
        raise ValueError(f"one of {', '.join(MODES)}")
    current = modes(env)
    current[project] = value
    path = settings_path(env)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"projects": current}, indent=2) + "\n")


# -- telling harmless from not ------------------------------------------------------------------


def fields(text: str) -> dict[str, str]:
    """A job file's top-level `key = value` lines (agentcron's files: one line each)."""
    out = {}
    for line in text.splitlines():
        match = FIELD.match(line)
        if match:
            out[match.group(1)] = match.group(2)
    return out


def _args(raw: str) -> list[str] | None:
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    return value if isinstance(value, list) and all(isinstance(v, str) for v in value) else None


def _flags(args: list[str], flag: str) -> list[str]:
    return [args[i + 1] for i, a in enumerate(args[:-1]) if a == flag]


def why_not(change: FileChange, existing: list[str]) -> str:
    """'' when the change is harmless, else what makes it need the owner."""
    new = fields(change.new)
    if change.old:
        old = fields(change.old)
        risky = sorted(
            k for k in set(old) | set(new) if old.get(k) != new.get(k) and k not in HARMLESS
        )
        return f"changes {', '.join(risky)}" if risky else ""
    # A new job: no wider than the project's jobs are now.
    if not existing:
        return "a new project's first job"
    olds = [fields(text) for text in existing]
    args = _args(new.get("args", ""))
    old_args = [_args(o.get("args", "")) for o in olds]
    if args is None or any(a is None for a in old_args):
        return "arguments wttr cannot read"
    known = [a for a in old_args if a is not None]
    for key in ("runner", "repo", "command"):
        if new.get(key) not in {o.get(key) for o in olds}:
            return f"a new job with another {key}"
    # Its own skill is no new right: what a skill may run is still the allow rules.
    rules = {r for r in _flags(args, "--allowedTools") if not r.startswith("Skill(")}
    allowed = set().union(*(_flags(a, "--allowedTools") for a in known))
    if not rules <= allowed:
        extra = sorted(rules - allowed)
        return f"a new job with new rules: {', '.join(extra[:5])}"
    blocked = set.intersection(*(set(_flags(a, "--disallowedTools")) for a in known))
    if not blocked <= set(_flags(args, "--disallowedTools")):
        return "a new job with fewer blocks"
    for flag in ("--permission-mode", "--mcp-config"):
        if set(_flags(args, flag)) - set().union(*(_flags(a, flag) for a in known)):
            return f"a new job with another {flag.lstrip('-')}"
    return ""


def summary(change: FileChange) -> str:
    """What changed, in a few words, for the log and the board."""
    if not change.old:
        return f"{change.path.stem}: new"
    old, new = fields(change.old), fields(change.new)
    parts = []
    for key in sorted(set(old) | set(new)):
        if old.get(key) == new.get(key):
            continue
        if key == "prompt":
            parts.append("prompt")
        else:
            parts.append(f"{key} {old.get(key, '-')} → {new.get(key, '-')}")
    return f"{change.path.stem}: {', '.join(parts)}"


# -- git ------------------------------------------------------------------------------------------


def _git(repo: Path, *args: str, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
        check=False, env=env,
    )  # fmt: skip


def main_manifest(repo: Path, fetch: bool = True) -> tuple[dict[str, Any] | None, str]:
    """(wttr.json on origin's main branch, the commit that last changed it).

    (None, "") when main has no wttr.json. Raises ManifestError when it does not parse.
    """
    base = default_branch(repo)
    if fetch:
        _git(repo, "fetch", "--quiet", "origin", base)
    shown = _git(repo, "show", f"origin/{base}:{FILE}", timeout=15)
    if shown.returncode != 0:
        return None, ""
    data = parse(shown.stdout, f"origin/{base}:{FILE}")
    log = _git(repo, "log", "-1", "--format=%h by %an: %s", f"origin/{base}", "--", FILE)
    return data, clean_line(log.stdout.strip())


# -- the loop -------------------------------------------------------------------------------------


@dataclass
class AutoImport:
    db: Path
    client: Client
    out: TextIO
    env: Mapping[str, str] | None = None
    fetch: bool = True
    clock: Callable[[], float] = time.time
    home: Path | None = None  # where ~/.claude.json is (tests)
    _held: dict[str, str] = field(default_factory=dict)  # project: fingerprint already filed

    def say(self, text: str) -> None:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.clock()))
        print(f"{stamp} {clean_line(text)}", file=self.out, flush=True)

    def _paused_path(self) -> Path:
        return data_dir(self.env) / "auto-paused.json"

    def _paused(self) -> set[str]:
        try:
            return set(json.loads(self._paused_path().read_text()))
        except (OSError, ValueError, TypeError):
            return set()

    def _save_paused(self, names: set[str]) -> None:
        path = self._paused_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(sorted(names)))

    def _file(self, project: str, title: str, body: str, key: str) -> None:
        if self._held.get(project + title) == key:
            return  # already on the board
        with Store(self.db) as store:
            store.add(title, body, project=project, job=AUTHOR)
        self._held[project + title] = key

    def round(self) -> None:
        jobs = self.client.list_jobs()
        if jobs.error and not jobs.jobs:
            return
        for project, folder in sorted(project_dirs(jobs).items()):
            setting = mode(project, self.env)
            if setting == "off":
                continue
            try:
                self.project(project, Path(folder), jobs, setting)
            except Exception as exc:
                self.say(f"auto-import {project}: {exc}")

    def project(self, project: str, repo: Path, jobs: JobsResult, setting: str) -> None:
        if any(j.project == project and j.last_state in ACTIVE_STATES for j in jobs.jobs):
            return  # a run is going: try again next round
        try:
            data, commit = main_manifest(repo, self.fetch)
        except ManifestError as exc:
            self._file(
                project, BROKEN_TITLE, f"{exc}\n\nThe jobs keep running as they are.", str(exc)
            )
            return
        if data is None:
            return  # not committed on main: imports stay by hand
        p = import_plan(repo, self.client, self.env, self.home, manifest=data)
        if p.result.errors:
            text = "\n".join(p.result.errors)
            self._file(project, BROKEN_TITLE, f"{commit}\n\n{text}\n\nThe jobs keep running.", text)
            return
        mine = {j.name for j in jobs.jobs if j.project == project}
        files = {
            path.stem: path.read_text(encoding="utf-8")
            for path in sorted(p.jobs_dir.glob("*.toml"))
            if path.stem in mine
        }
        harmless: list[tuple[FileChange, str]] = []
        held: list[tuple[FileChange, str]] = []
        for change in p.result.changes:
            # A new schedule is measured against schedules, a runner against runners: a
            # schedule must not borrow the ticket runner's wider rules (commit, push, merge).
            runner = is_runner(change.path.stem)
            alike = [text for name, text in files.items() if is_runner(name) == runner]
            reason = "" if setting == "everything" else why_not(change, alike)
            (held if reason else harmless).append((change, reason))
        if harmless:
            for name, ok, message in write_changes([c for c, _ in harmless], self.client):
                if not ok:
                    self.say(f"auto-import {project}: {name}: {message}")
            done = "; ".join(summary(c) for c, _ in harmless)
            self.say(f"imported {project} ({commit}): {done}")
        self._switches(project, p.result.leftover, [c.path.stem for c in p.result.changes]
                       + p.result.unchanged, jobs)  # fmt: skip
        if held:
            key = hashlib.sha256("".join(c.new for c, _ in held).encode()).hexdigest()
            lines = [f"Commit {commit} changed {FILE} on main in ways that need your OK:", ""]
            for change, reason in held:
                lines += [f"{change.path.stem}: {reason}", *change.diff[:60], ""]
            lines += ["Look at it, then import exactly this:", f"  wttr import --main {repo}"]
            self._file(project, HELD_TITLE, "\n".join(lines), key)
            self.say(f"auto-import {project}: {len(held)} change(s) wait for you on the board")

    def _switches(self, project: str, off: list[str], wanted: list[str], jobs: JobsResult) -> None:
        paused = self._paused()
        for name in off:
            job = jobs.get(name)
            if job is not None and not job.paused and not self.client.set_paused(name, True).error:
                paused.add(name)
                self.say(f"{project}: {name} is switched off on main: paused")
        for name in wanted:
            job = jobs.get(name)
            back = name in paused and job is not None and job.paused
            if back and not self.client.set_paused(name, False).error:
                paused.discard(name)
                self.say(f"{project}: {name} is switched on again on main: resumed")
        self._save_paused(paused)

    def run(self, sleep: Callable[[float], None] = time.sleep) -> None:
        while True:
            try:
                self.round()
            except Exception as exc:
                self.say(f"auto-import failed: {exc}")
            sleep(EVERY)
