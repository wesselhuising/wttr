"""wttr --remote: the board of another machine, through its wttr serve API.

RemoteStore and RemoteClient make the calls the board makes to its database and to agentcron,
over HTTP, so the board itself does not change. The server's wttr serve starts ticket runners
and keeps answers, so a remote board never does that itself.

The target is a URL (with WTTR_TOKEN set), or an SSH host: then wttr opens a tunnel
(ssh -L) to the host's API and reads the token over SSH, so it never crosses the network
in the clear and never appears in a process list.
"""

from __future__ import annotations

import dataclasses
import http.client
import json
import os
import socket
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from typing import Any, TypeVar
from urllib.parse import quote, urlencode

from .agentcron import (
    ActionResult,
    Job,
    JobDetail,
    JobsResult,
    LogResult,
    LogTail,
    Run,
    RunsResult,
    tail_of,
)
from .api import PORT
from .approval import asks_import
from .editing import Proposal
from .sanitize import clean_text
from .storage import (
    OWNER,
    AddResult,
    Chat,
    Comment,
    Deleted,
    Question,
    Sighting,
    StoreError,
    Task,
)

TIMEOUT = 15
T = TypeVar("T")


class RemoteError(StoreError):
    """The server could not be reached, or refused the request."""


def _make(cls: type[T], data: Mapping[str, Any]) -> T:
    """A dataclass from JSON: unknown keys dropped, lists back to tuples."""
    names = {f.name for f in dataclasses.fields(cls)}  # type: ignore[arg-type]
    kept = {k: tuple(v) if isinstance(v, list) else v for k, v in data.items() if k in names}
    return cls(**kept)


class Http:
    def __init__(self, base: str, token: str) -> None:
        self.base, self._token = base.rstrip("/"), token
        self.requests = 0  # made so far: tells whether anything happened in between

    def call(self, method: str, path: str, body: Mapping[str, Any] | None = None) -> Any:
        self.requests += 1
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)  # noqa: S310
        req.add_header("Authorization", f"Bearer {self._token}")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:  # noqa: S310 - http(s) only
                return json.loads(resp.read() or b"null")
        except urllib.error.HTTPError as err:
            try:
                message = json.loads(err.read()).get("error", "")
            except (ValueError, AttributeError):
                message = ""
            raise RemoteError(message or f"HTTP {err.code}") from None
        except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as exc:
            # HTTPException: a response cut off midway (IncompleteRead) or garbled
            reason = getattr(exc, "reason", exc)
            raise RemoteError(f"wttr serve at {self.base} did not answer: {reason}") from None


class RemoteStore:
    """The board's Store calls, over the API. Reads made in the background never raise."""

    def __init__(self, http: Http) -> None:
        self.http = http
        # The comment counts that came with the last whole /tickets, for the comment_counts()
        # the board makes right after tasks(): /tickets is big, so it is fetched once.
        self._counts: tuple[int, dict[int, int]] | None = None
        # The last ticket fetched: opening one asks get, sightings and comments in a row.
        self._last: tuple[int, int, dict[str, Any]] | None = None
        self._version = 0

    def data_version(self) -> int:
        """The API has no change counter: a new value on every call, so the board reloads."""
        self._version += 1
        return self._version

    def tasks(
        self, *, status: str | None = None, job: str | None = None, project: str | None = None
    ) -> list[Task]:
        query = {k: v for k, v in (("status", status), ("project", project)) if v is not None}
        rows = self.http.call("GET", "/tickets" + (f"?{urlencode(query)}" if query else ""))
        if not query:
            self._counts = (self.http.requests, self._count(rows))
        tasks = [_make(Task, row) for row in rows]
        return [t for t in tasks if job is None or t.job == job]

    @staticmethod
    def _count(rows: list[dict[str, Any]]) -> dict[int, int]:
        return {int(row["id"]): int(row.get("comments", 0)) for row in rows}

    def comment_counts(self) -> dict[int, int]:
        kept, self._counts = self._counts, None
        if kept is not None and kept[0] == self.http.requests:  # no request since, no write
            return kept[1]
        return self._count(self.http.call("GET", "/tickets"))

    def _one(self, task_id: int) -> dict[str, Any] | None:
        last = self._last
        if last is not None and last[:2] == (int(task_id), self.http.requests):
            return last[2]  # no request since, no write
        try:
            data = self.http.call("GET", f"/tickets/{int(task_id)}")
        except RemoteError:
            return None
        if not isinstance(data, dict):
            return None
        self._last = (int(task_id), self.http.requests, data)
        return data

    def get(self, task_id: int) -> Task | None:
        data = self._one(task_id)
        return _make(Task, data) if data else None

    def comments(self, task_id: int) -> list[Comment]:
        data = self._one(task_id) or {}
        return [_make(Comment, c) for c in data.get("comments", [])]

    def asks_import(self, task_id: int) -> bool:
        """Whether the ticket waits for the owner to approve importing wttr.json."""
        data = self._one(task_id) or {}
        if not data or data.get("status") == "done":
            return False
        others = [c.get("body", "") for c in data.get("comments", []) if c.get("author") != OWNER]
        return asks_import(str(data.get("title", "")), str(data.get("body", "")), others)

    def sightings(self, task_id: int) -> list[Sighting]:
        data = self._one(task_id) or {}
        return [_make(Sighting, s) for s in data.get("sightings", [])]

    def add(
        self, title: str, body: str = "", *, project: str = "", job: str = "", run_id: str = ""
    ) -> AddResult:
        data = self.http.call(
            "POST", "/tickets", {"title": title, "body": body, "project": project}
        )
        return AddResult(_make(Task, data), bool(data.get("created")))

    def move(self, task_id: int, status: str) -> Task:
        return _make(Task, self.http.call("PATCH", f"/tickets/{int(task_id)}", {"status": status}))

    def delete(self, task_id: int) -> bool:
        try:
            self.http.call("DELETE", f"/tickets/{int(task_id)}")
        except RemoteError as exc:
            if str(exc).startswith("no ticket"):
                return False
            raise
        return True

    def snapshot(self, task_id: int) -> Deleted | None:
        try:
            data = self.http.call("GET", f"/tickets/{int(task_id)}/snapshot")
        except RemoteError:
            return None
        return Deleted(data["task"], data["sightings"], data["comments"])

    def restore(self, deleted: Deleted) -> Task:
        return _make(Task, self.http.call("POST", "/tickets/restore", dataclasses.asdict(deleted)))

    def comment(self, task_id: int, body: str, **_: Any) -> Task:
        return _make(
            Task, self.http.call("POST", f"/tickets/{int(task_id)}/comments", {"body": body})
        )

    def reply(self, task_id: int, body: str, *, starts: bool = False) -> Task:
        # The server decides, as Store.reply does: the comments route is the owner's reply.
        return self.comment(task_id, body)

    def wake(self, today: str) -> list[Task]:
        return []  # the server's wttr serve brings Later tickets back

    def start(self, task_id: int) -> Task:
        # The board starts the runner itself right after, as it does locally.
        return _make(Task, self.http.call("POST", f"/tickets/{int(task_id)}/start", {"run": False}))

    def ask(self, question: str, chat: int = 0) -> Question:
        body = {"question": question, "chat": int(chat)}
        return _make(Question, self.http.call("POST", "/questions", body))

    def questions(self, limit: int = 20, chat: int = 0) -> list[Question]:
        path = f"/questions?chat={int(chat)}" if chat else "/questions"
        try:
            return [_make(Question, q) for q in self.http.call("GET", path)][-limit:]
        except RemoteError:
            return []

    def chats(self, limit: int = 100) -> list[Chat]:
        try:
            return [_make(Chat, c) for c in self.http.call("GET", "/chats")][:limit]
        except RemoteError:
            return []

    def open_questions(self) -> int:
        return sum(q.state in ("queued", "answering") for q in self.questions())

    def answer_question(self, question_id: int, answer: str, *, failed: bool = False) -> None:
        """The server's wttr serve keeps answers; a remote board leaves that to it."""

    def queued_projects(self) -> set[str]:
        return set()  # the server's wttr serve starts runners


class RemoteClient:
    """The board's agentcron calls, answered by the server's API. Never raises."""

    def __init__(self, http: Http) -> None:
        self.http = http

    def list_jobs(self) -> JobsResult:
        try:
            data = self.http.call("GET", "/jobs")
        except RemoteError as exc:
            return JobsResult(error=str(exc))
        return JobsResult(
            tuple(_make(Job, j) for j in data.get("jobs", [])),
            str(data.get("error", "")),
            tuple(_make(Run, r) for r in data.get("running", [])),
        )

    def logs(self, run_id: str) -> LogResult:
        try:
            data = self.http.call("GET", f"/runs/{quote(run_id, safe='')}/log")
        except RemoteError as exc:
            return LogResult(error=str(exc))
        return LogResult(text=str(data.get("text", "")), cut=data.get("cut") is True)

    def log_tail(self, run_id: str, since: int = 0) -> LogTail:
        """What the log gained after since. An older wttr serve ignores since and sends the
        whole log: then the offsets count its text, and the board still parses only what
        is new."""
        path = f"/runs/{quote(run_id, safe='')}/log?{urlencode({'since': max(0, since)})}"
        try:
            data = self.http.call("GET", path)
        except RemoteError as exc:
            return LogTail(error=str(exc))
        if not isinstance(data, dict):
            return LogTail(error="wttr serve sent an unexpected log")
        if "offset" not in data:
            return tail_of(str(data.get("text", "")), since)
        tail = _make(LogTail, data)
        if not (isinstance(tail.offset, int) and isinstance(tail.text, str)):
            return LogTail(error="wttr serve sent an unexpected log")
        # The server cleaned it; clean again here, as everything from the network is.
        return dataclasses.replace(
            tail,
            text=clean_text(tail.text),
            partial=clean_text(str(tail.partial)),
            restart=tail.restart is True,
            cut=tail.cut is True,
        )

    def show(self, name: str) -> JobDetail:
        try:
            return _make(JobDetail, self.http.call("GET", f"/schedules/{quote(name, safe='')}"))
        except RemoteError as exc:
            return JobDetail(name, error=str(exc))

    def runs(self, job: str = "", limit: int = 100) -> RunsResult:
        query = urlencode({k: v for k, v in (("job", job), ("limit", str(limit))) if v})
        try:
            return RunsResult(tuple(_make(Run, r) for r in self.http.call("GET", f"/runs?{query}")))
        except RemoteError as exc:
            return RunsResult(error=str(exc))

    def _action(self, path: str) -> ActionResult:
        try:
            return ActionResult(str(self.http.call("POST", path).get("message", "")))
        except RemoteError as exc:
            return ActionResult(error=str(exc))

    def run_now(self, name: str) -> ActionResult:
        return self._action(f"/schedules/{quote(name, safe='')}/run")

    def set_paused(self, name: str, paused: bool) -> ActionResult:
        return self._action(f"/schedules/{quote(name, safe='')}/{'pause' if paused else 'resume'}")

    def cancel(self, run_id: str) -> ActionResult:
        return self._action(f"/runs/{quote(run_id, safe='')}/cancel")

    def draft_job(self, name: str, **settings: Any) -> tuple[str, str]:
        return "", LOCAL_ONLY


class LocalApiClient(RemoteClient):
    """The board on the service's own machine: agentcron through the API, but job drafts
    (an agent CLI and job files) stay local, as they always were."""

    def draft_job(self, name: str, **settings: Any) -> tuple[str, str]:
        from .agentcron import Client

        return Client().draft_job(name, **settings)


def local(env: Mapping[str, str] | None = None) -> Http | None:
    """This machine's API when its wttr serve runs, else None (the board reads the database)."""
    from .api import port, token_path
    from .serve import service_alive

    path = token_path(env)
    if not service_alive(env) or not path.is_file():
        return None
    return Http(f"http://127.0.0.1:{port(env)}", path.read_text().strip())


LOCAL_ONLY = "not over --remote: run wttr on the server for this (it starts an agent CLI there)"


def local_only(*_: Any, **__: Any) -> Proposal:
    """Stands in for the board's agent-CLI drafts (e, runner set-up) on a remote board."""
    return Proposal("", "", error=LOCAL_ONLY)


# -- connecting -----------------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_for(port: int, proc: subprocess.Popen[bytes], seconds: float = 15) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if proc.poll() is not None:
            return False
        with socket.socket() as s:
            s.settimeout(0.5)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return True
        time.sleep(0.2)
    return False


class Connection:
    """An Http to the server, and the SSH tunnel behind it when there is one."""

    def __init__(self, http: Http, label: str, tunnel: subprocess.Popen[bytes] | None = None):
        self.http, self.label, self.tunnel = http, label, tunnel

    def close(self) -> None:
        if self.tunnel is not None and self.tunnel.poll() is None:
            self.tunnel.terminate()
            try:
                self.tunnel.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.tunnel.kill()


def connect(target: str, env: Mapping[str, str] | None = None) -> Connection:
    """A URL needs WTTR_TOKEN; anything else is an SSH host (as in ~/.ssh/config)."""
    env = os.environ if env is None else env
    if target.startswith(("http://", "https://")):
        token = env.get("WTTR_TOKEN", "").strip()
        if not token:
            raise RemoteError(f"set WTTR_TOKEN to the token of {target} (wttr service token there)")
        return Connection(Http(target, token), target)
    if target.startswith("-") or not target.strip():
        raise RemoteError(f"{target!r} is not an SSH host")
    remote_port = int(env.get("WTTR_REMOTE_PORT", PORT))
    read = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "--", target, "cat", ".config/wttr/token"],
        capture_output=True, text=True, timeout=30, check=False,
    )  # fmt: skip
    token = read.stdout.strip()
    if read.returncode != 0 or not token:
        why = read.stderr.strip() or "no token; is wttr serve running there?"
        raise RemoteError(f"could not read the token on {target}: {why}")
    port = _free_port()
    tunnel = subprocess.Popen(
        ["ssh", "-N", "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes",
         "-L", f"{port}:127.0.0.1:{remote_port}", "--", target],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )  # fmt: skip
    if not _wait_for(port, tunnel):
        Connection(Http("", ""), target, tunnel).close()
        raise RemoteError(f"could not open a tunnel to {target}:{remote_port}")
    return Connection(Http(f"http://127.0.0.1:{port}", token), target, tunnel)
