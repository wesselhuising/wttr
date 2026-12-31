"""Ongoing agent sessions: `wttr session run`, the launcher of session jobs.

A session belongs to one job ("session": "schedule", the default: named after the job) or
to a project ("session": "project": all its jobs share it). Such a job runs through this
command (agentcron's command runner: the prompt arrives on stdin). It keeps the session's id
per agent CLI and starts or resumes it the way each CLI does, so every run sees the earlier
runs, like one conversation you keep going by hand:

    claude    first --session-id <uuid> (chosen here), then --resume <uuid>
    codex     first codex exec (its thread.started event names the session),
              then codex exec ... resume <id>                                  (experimental)
    opencode  first opencode run (its JSON events carry sessionID),
              then opencode run ... --session <id>                             (experimental)

Each CLI's own arguments (permission rules, blocks, MCP config) are passed through as the
job file has them: the session changes what the agent remembers, never what it may do.

Two runs of one project at the same time cannot share a conversation: the second one runs in
a session of its own and says so. A resume that the CLI no longer knows (its session files
were removed) starts a new session. `wttr session reset <project>` forgets the session, for
a clean start, e.g. when a bad instruction from a ticket or a web page lingers in it.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import IO, Any

from .paths import data_dir
from .sanitize import clean_line

AGENTS = ("claude", "codex", "opencode")
MISSING = re.compile(
    r"No conversation found|session not found|no session|not found: ses_|Session .* not found",
    re.IGNORECASE,
)
SESSION_KEYS = ("thread_id", "sessionID", "session_id")


def folder(env: Mapping[str, str] | None = None) -> Path:
    return data_dir(env) / "sessions"


def _path(project: str, env: Mapping[str, str] | None) -> Path:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", project):
        raise ValueError(f"project {project!r}: lowercase letters, digits and dashes")
    return folder(env) / f"{project}.json"


def load(project: str, env: Mapping[str, str] | None = None) -> dict[str, Any]:
    path = _path(project, env)  # refuses a name that is not a project's
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save(project: str, data: dict[str, Any], env: Mapping[str, str] | None = None) -> None:
    path = _path(project, env)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def sessions(env: Mapping[str, str] | None = None) -> dict[str, dict[str, Any]]:
    """Every project's sessions: {project: {agent: {id, runs, last}}}."""
    out = {}
    for path in sorted(folder(env).glob("*.json")) if folder(env).is_dir() else []:
        with contextlib.suppress(ValueError):
            out[path.stem] = load(path.stem, env)
    return out


def reset(project: str, agent: str = "", env: Mapping[str, str] | None = None) -> bool:
    """Forget the project's session (one agent's, or all): the next run starts fresh."""
    data = load(project, env)
    if not data:
        return False
    if agent:
        if data.pop(agent, None) is None:
            return False
        save(project, data, env)
    else:
        _path(project, env).unlink()
    return True


@contextlib.contextmanager
def _lock(project: str, env: Mapping[str, str] | None) -> Iterator[bool]:
    """True when this run holds the project's session; False when another run is in it."""
    path = _path(project, env).with_suffix(".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def command(agent: str, base: list[str], prompt: str, session: str, new: bool) -> list[str]:
    """The CLI's command line: start (new) or resume the session, prompt last."""
    if agent == "claude":
        flag = "--session-id" if new else "--resume"
        return [*base, "-p", prompt, *([flag, session] if session else [])]
    if agent == "codex":
        return [*base, "resume", session, prompt] if session and not new else [*base, prompt]
    if agent == "opencode":
        return [*base, "--session", session, prompt] if session and not new else [*base, prompt]
    raise ValueError(f"agent {agent!r}: one of {', '.join(AGENTS)}")


def found_id(line: str) -> str:
    """A session id in one line of a CLI's JSON output ("" when none)."""
    try:
        event = json.loads(line)
    except ValueError:
        return ""
    if not isinstance(event, dict):
        return ""
    for key in SESSION_KEYS:
        value = event.get(key)
        if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.-]{6,100}", value):
            return value
    return ""


def _run(argv: list[str], out: IO[str]) -> tuple[int, str, str]:
    """Run the CLI, passing its output through line by line: (exit code, id seen, tail)."""
    proc = subprocess.Popen(
        argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
        text=True, bufsize=1,
    )  # fmt: skip
    seen, tail = "", []  # type: tuple[str, list[str]]
    for line in proc.stdout or ():
        out.write(line)
        out.flush()
        seen = seen or found_id(line)
        tail = [*tail[-20:], line]
    return proc.wait(), seen, "".join(tail)


def run(
    project: str,
    agent: str,
    base: list[str],
    prompt: str,
    *,
    out: IO[str] | None = None,
    err: IO[str] | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    """Run one job in the project's session; the CLI's exit code."""
    out, err = out or sys.stdout, err or sys.stderr
    if agent not in AGENTS:
        print(f"wttr session: agent {agent!r}: one of {', '.join(AGENTS)}", file=err)
        return 2
    with _lock(project, env) as mine:
        if not mine:
            print(
                f"wttr session: another run of {project} is in its session; this one runs in "
                "a session of its own",
                file=err,
            )
            code, _, _ = _run(command(agent, base, prompt, "", True), out)
            return code
        data = load(project, env)
        known = data.get(agent, {}).get("id", "")
        attempts = [known, ""] if known else [""]
        code = 1
        for session in attempts:
            new = not session
            if new and agent == "claude":
                session = str(uuid.uuid4())  # Claude takes the id we choose
            code, seen, tail = _run(command(agent, base, prompt, session, new), out)
            if not new and code != 0 and MISSING.search(tail):
                print(f"wttr session: {agent} no longer knows the session: a new one", file=err)
                continue
            session = session if agent == "claude" else (seen or session)
            if session:
                record = data.get(agent, {}) if not new else {}
                data[agent] = {
                    "id": session,
                    "runs": int(record.get("runs", 0)) + 1,
                    "since": record.get("since") or time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                    "last": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                }
                save(project, data, env)
            break
        return code


def describe(env: Mapping[str, str] | None = None) -> list[str]:
    """Lines for `wttr session list`."""
    lines = []
    for project, agents in sessions(env).items():
        for agent, record in agents.items():
            if isinstance(record, dict):
                since = clean_line(str(record.get("since", "-")))[:16]
                ident = clean_line(str(record.get("id", "")))
                runs = record.get("runs", 0)
                lines.append(f"{project:24} {agent:9} {runs:>4} runs since {since}  {ident}")
    return lines
