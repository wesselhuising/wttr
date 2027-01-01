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

import contextlib
import difflib
import hashlib
import json
import os
import re
import signal
import subprocess
import time
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, TextIO

from .agentcron import ACTIVE_STATES, Client, JobsResult
from .approval import HELD_TITLE as HELD_TITLE
from .board import is_runner
from .chat import project_dirs
from .editing import FileChange
from .manifest import FILE, SKILL, ManifestError, default_branch, parse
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
BROKEN_TITLE = "wttr.json on main does not import"
RENAMED_TITLE = "wttr.json on main names another project"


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


def _list(raw: str | None) -> list[str] | None:
    return _args(raw) if raw else []


def effective(job: dict[str, str]) -> tuple[str, list[str]] | None:
    """What a job file really runs, (agent CLI, its arguments), with or without wttr's
    session launcher around it; None when it cannot be read."""
    runner = job.get("runner", "").strip('"')
    args, command = _list(job.get("args")), _list(job.get("command"))
    if args is None or command is None:
        return None
    if runner == "command" and command[:3] == ["wttr", "session", "run"] and "--" in command:
        base = command[command.index("--") + 1 :]
        agent = command[4] if len(command) > 4 else ""
        if agent == "claude" and base[:1] == ["claude"]:
            return "claude", base[1:] + args
        if agent == "codex" and base[:2] == ["codex", "exec"]:
            return "codex", base[2:] + args
        return agent, base + args
    if runner in ("claude", "codex", ""):
        return runner or "claude", args
    return "opencode" if "opencode" in command else "command", command + args


def why_not(change: FileChange, existing: list[str]) -> str:
    """'' when the change is harmless, else what makes it need the owner."""
    new = fields(change.new)
    if change.old:
        old = fields(change.old)
        risky = sorted(
            k for k in set(old) | set(new) if old.get(k) != new.get(k) and k not in HARMLESS
        )
        # Into or out of an ongoing session: the same CLI, same arguments, is harmless.
        same = effective(old) is not None and effective(old) == effective(new)
        if same and set(risky) <= {"runner", "args", "command"}:
            risky = []
        return f"changes {', '.join(risky)}" if risky else ""
    # A new job: no wider than the project's jobs are now.
    if not existing:
        return "a new project's first job"
    olds = [fields(text) for text in existing]
    mine, theirs = effective(new), [effective(o) for o in olds]
    if mine is None or any(t is None for t in theirs):
        return "arguments wttr cannot read"
    known = [t[1] for t in theirs if t is not None and t[0] == mine[0]]
    if not known:
        return f"a new job with another agent ({mine[0]})"
    if new.get("repo") not in {o.get("repo") for o in olds}:
        return "a new job in another folder"
    args = mine[1]
    if mine[0] not in ("claude", "codex") and args not in known:
        return "a new job with other settings"  # OpenCode: its rules live in its config
    # Its own skill is no new right: what a skill may run is still the allow rules. Only a
    # plain skill name counts as one (a crafted name could carry another rule along).
    rules = {
        r for r in _flags(args, "--allowedTools")
        if not (r.startswith("Skill(") and r.endswith(")") and SKILL.fullmatch(r[6:-1]))
    }  # fmt: skip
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


# What a rule means, for the owner reading a held change: (pattern in the rule, plain words).
MEANINGS = (
    ("--todo", "put tickets straight into To do, where the ticket runner starts on them"),
    ("git push", "push to the repository"),
    ("gh pr merge", "merge pull requests"),
    ("WebFetch", "read web pages"),
    ("mcp__", "use an MCP server"),
)


def _meaning(rule: str) -> str:
    return next((words for pattern, words in MEANINGS if pattern in rule), "")


def _prompt(raw: str | None) -> list[str]:
    try:
        value = json.loads(raw) if raw else ""
    except ValueError:
        value = raw or ""
    return value.splitlines() if isinstance(value, str) else []


def explain(change: FileChange) -> list[str]:
    """What a change to a job file does, in words: rules allowed or blocked, other settings,
    and the prompt's changed lines only. No whole files: a one-rule change must stand out."""
    new = fields(change.new)
    if not change.old:
        found = effective(new)
        rules = _flags(found[1] if found else [], "--allowedTools")
        head = [f"A new job, {new.get('schedule', '-')}, allowed to run:"]
        return head + [f"  {rule}" for rule in rules]
    old = fields(change.old)
    lines: list[str] = []
    was, now = effective(old), effective(new)
    before, after = (was[1] if was else []), (now[1] if now else [])
    for flag, gained, lost in (
        ("--allowedTools", "Now allowed", "No longer allowed"),
        ("--disallowedTools", "Now blocked", "No longer blocked"),
    ):
        had, has = set(_flags(before, flag)), set(_flags(after, flag))
        for title, changed in ((gained, has - had), (lost, had - has)):
            for rule in sorted(changed):
                lines.append(f"{title}: {rule}")
                words = _meaning(rule)
                if words:
                    verb = (
                        "may now"
                        if title in ("Now allowed", "No longer blocked")
                        else "may no longer"
                    )
                    lines.append(f"  so it {verb} {words}")
    for flag in ("--permission-mode", "--mcp-config"):
        old_values, new_values = _flags(before, flag), _flags(after, flag)
        if old_values != new_values:
            shown = f"{', '.join(old_values) or '-'} → {', '.join(new_values) or '-'}"
            lines.append(f"{flag.lstrip('-')}: {shown}")
    same_cli = was is not None and was[0] == (now[0] if now else None)
    for key in sorted(set(old) | set(new)):
        if key in ("args", "prompt") or old.get(key) == new.get(key):
            continue
        if key in ("runner", "command") and same_cli:
            continue  # the rules above say what changed; the launcher is wttr's
        lines.append(f"{key}: {old.get(key, '-')} → {new.get(key, '-')}")
    if old.get("prompt") != new.get("prompt"):
        diff = [
            line for line in difflib.unified_diff(
                _prompt(old.get("prompt")), _prompt(new.get("prompt")), lineterm="", n=0
            )
            if line[:1] in "+-" and not line.startswith(("+++", "---"))
        ]  # fmt: skip
        lines.append("Its instructions (prompt) change:")
        lines += [f"  {line}" for line in diff[:40]]
        if len(diff) > 40:
            lines.append(f"  … and {len(diff) - 40} more changed lines")
    return lines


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
        elif key in ("args", "command", "runner") and effective(old) == effective(new):
            parts.append("ongoing session" if "session" in new.get("command", "") else key)
        elif len(f"{old.get(key, '')}{new.get(key, '')}") > 120:
            parts.append(key)  # argument lists: the job file has them, the log needs a word
        else:
            parts.append(f"{key} {old.get(key, '-')} → {new.get(key, '-')}")
    return f"{change.path.stem}: {', '.join(parts)}"


# -- git ------------------------------------------------------------------------------------------


FETCH_TIMEOUT = 30  # seconds: a remote that accepts and never answers holds only itself
FETCHERS = 4  # projects fetched at once


def _git(repo: Path, *args: str, timeout: float = 60) -> subprocess.CompletedProcess[str]:
    """git with a timeout that stops git and its helpers (git-remote-http, ssh) too.

    subprocess.run's timeout kills only git; its helpers would live on, orphaned, for as long
    as the remote hangs. So on POSIX git starts its own process group and the whole group goes.
    """
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    posix = os.name == "posix"
    with subprocess.Popen(
        ["git", "-C", str(repo), *args],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, text=True,
        env=env, start_new_session=posix,
    ) as proc:  # fmt: skip
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            if posix:
                with contextlib.suppress(OSError):  # the group is gone already
                    os.killpg(proc.pid, signal.SIGKILL)
            proc.kill()
            proc.communicate()
            raise subprocess.TimeoutExpired(proc.args, timeout) from None
    return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)


def fetch_main(repo: Path) -> str:
    """git fetch origin's main branch: '' when done, else why not (never raises).

    A fetch git refuses (offline, no rights) is '': the main fetched last time still counts.
    """
    try:
        _git(repo, "fetch", "--quiet", "origin", default_branch(repo), timeout=FETCH_TIMEOUT)
    except subprocess.TimeoutExpired:
        return f"git fetch timed out after {FETCH_TIMEOUT} seconds"
    except OSError as exc:
        return f"git fetch: {exc}"
    return ""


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

    def _file(self, project: str, title: str, body: str, key: str) -> bool:
        """File a ticket; False when this one is on the board already."""
        if self._held.get(project + title) == key:
            return False
        with Store(self.db) as store:
            store.add(title, body, project=project, job=AUTHOR)
        self._held[project + title] = key
        return True

    def round(self) -> None:
        jobs = self.client.list_jobs()
        if jobs.error and not jobs.jobs:
            return
        dirs = project_dirs(jobs)
        settings = {p: mode(p, self.env) for p in dirs}
        todo = {p: f for p, f in dirs.items() if settings[p] != "off"}
        # Fetches only touch each repository's own refs, so they run side by side: a remote
        # that hangs holds up only itself. Everything after them runs one project at a time.
        failed: dict[str, str] = {}
        if self.fetch and todo:
            folders = sorted(set(todo.values()))
            with ThreadPoolExecutor(min(FETCHERS, len(folders))) as pool:
                failed = dict(zip(folders, pool.map(lambda f: fetch_main(Path(f)), folders)))
        for project, folder in sorted(todo.items()):
            if failed.get(folder):
                self.say(f"auto-import {project}: {failed[folder]}")
                continue
            try:
                self.project(project, Path(folder), jobs, settings[project])
            except Exception as exc:
                self.say(f"auto-import {project}: {exc}")

    def project(self, project: str, repo: Path, jobs: JobsResult, setting: str) -> None:
        if any(j.project == project and j.last_state in ACTIVE_STATES for j in jobs.jobs):
            return  # a run is going: try again next round
        try:
            data, commit = main_manifest(repo, fetch=False)  # round() fetched it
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
        # The manifest's project names the jobs. A repository may only change jobs under the
        # name its own imported jobs already have, never another project's.
        named = p.result.project
        if mine and not any(name.startswith(f"{named}-") for name in mine):
            text = (
                f"{commit}\n\nwttr.json on main names the project {named!r}, but this "
                f"repository's jobs are {', '.join(sorted(mine))}. Nothing was imported or "
                "paused. If the new name is right, import it by hand: "
                f"wttr import --main {repo}"
            )
            self._file(project, RENAMED_TITLE, text, named)
            return
        others = {j.name for j in jobs.jobs} - mine
        planned = [c.path.stem for c in p.result.changes] + p.result.unchanged
        taken = sorted(name for name in planned if name in others)
        if taken:
            where = ", ".join(taken)
            text = f"{commit}\n\nwttr.json on main would change jobs of another folder: {where}."
            self._file(project, RENAMED_TITLE, text, where)
            return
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
        self._switches(
            project,
            [n for n in p.result.leftover if n in mine],
            [n for n in [c.path.stem for c in p.result.changes] + p.result.unchanged if n in mine],
            jobs,
        )
        approved = self._approval(project, repo) if held else None
        if held and approved is not None:
            for name, ok, message in write_changes([c for c, _ in held], self.client):
                if not ok:
                    self.say(f"auto-import {project}: {name}: {message}")
                    return
            done = "; ".join(summary(c) for c, _ in held)
            with Store(self.db) as store:
                store.comment(approved, f"Imported on your OK ({commit}): {done}", author=AUTHOR,
                              status="done", agent="")  # fmt: skip
            self.say(f"imported {project} on the owner's OK (#{approved}): {done}")
            held = []
        if not held:
            self._settled(project)
        if held:
            key = hashlib.sha256("".join(c.new for c, _ in held).encode()).hexdigest()
            lines = [
                f"{FILE} changed on main ({commit}). Part of it changes what a job may do, so",
                "wttr serve did not import that by itself. The jobs keep running as they were.",
                "",
            ]
            for change, reason in held:
                lines += [f"## {change.path.stem}", "", f"Why it waits: {reason}", ""]
                lines += [*explain(change), ""]
            lines += [
                "## What you can do",
                "",
                "- Fine with it: reply yes here (or press y on this ticket in the board): wttr",
                "  imports exactly what is on main.",
                "- Not fine: change wttr.json on main; the next change asks again. Close this",
                "  ticket meanwhile.",
            ]
            if self._file(project, HELD_TITLE, "\n".join(lines), key):  # said once, not each round
                self.say(f"auto-import {project}: {len(held)} change(s) wait for you on the board")

    def _approval(self, project: str, repo: Path) -> int | None:
        """The ticket of this project where the owner approved the import, if any (tickets
        name the project by its folder, jobs by wttr.json's name: either counts)."""
        names = {project, repo.name}
        with Store(self.db) as store:
            for task in store.tasks():
                open_here = task.project in names and task.status != "done"
                if open_here and store.import_approved(task.id):
                    return task.id
        return None

    def _settled(self, project: str) -> None:
        """Nothing waits any more (imported by hand, or changed back): close the old ticket."""
        self._held.pop(project + HELD_TITLE, None)
        with Store(self.db) as store:
            for task in store.tasks():
                if task.project == project and task.title == HELD_TITLE and task.status != "done":
                    store.comment(
                        task.id, "Nothing waits any more: the jobs match main.", author=AUTHOR
                    )
                    store.move(task.id, "done")
                    self.say(f"auto-import {project}: nothing waits any more, closed #{task.id}")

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
