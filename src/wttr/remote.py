"""wttr --remote: the board of another machine, through its wttr serve API.

RemoteStore and RemoteClient make the calls the board makes to its database and to agentcron,
over HTTP, so the board itself does not change. The server's wttr serve starts ticket runners
and keeps answers, so a remote board never does that itself.

The target is a URL (with WTTR_TOKEN set), or an SSH host: then wttr opens a tunnel
(ssh -L) to the host's API and reads the token over SSH, so it never crosses the network
in the clear and never appears in a process list. This end of the tunnel is a unix socket in
a private folder, not a port: another user here could take a port before ssh binds it.
"""

from __future__ import annotations

import dataclasses
import http.client
import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from typing import Any, Callable, TypeVar
from urllib.parse import quote, urlencode

from .agentcron import (
    ActionResult,
    Job,
    JobDetail,
    JobsResult,
    LogResult,
    Run,
    RunsResult,
)
from .api import PORT
from .editing import Proposal
from .storage import (
    AddResult,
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


class _UnixHandler(urllib.request.HTTPHandler):
    """Every http request goes to one unix socket, whatever host the URL names."""

    def __init__(self, path: str) -> None:
        super().__init__()
        self._path = path

    def http_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        path = self._path

        class UnixConnection(http.client.HTTPConnection):
            def connect(self) -> None:
                self.sock = socket.socket(socket.AF_UNIX)
                self.sock.settimeout(self.timeout)
                self.sock.connect(path)

        return self.do_open(UnixConnection, req)


class Http:
    def __init__(self, base: str, token: str, unix: str = "") -> None:
        self.base, self._token = base.rstrip("/"), token
        self._open: Callable[..., Any] = urllib.request.urlopen
        if unix:  # no proxy: it would get the token instead of the socket
            self._open = urllib.request.build_opener(
                urllib.request.ProxyHandler({}), _UnixHandler(unix)
            ).open

    def call(self, method: str, path: str, body: Mapping[str, Any] | None = None) -> Any:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)  # noqa: S310
        req.add_header("Authorization", f"Bearer {self._token}")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with self._open(req, timeout=TIMEOUT) as resp:
                return json.loads(resp.read() or b"null")
        except urllib.error.HTTPError as err:
            try:
                message = json.loads(err.read()).get("error", "")
            except (ValueError, AttributeError):
                message = ""
            raise RemoteError(message or f"HTTP {err.code}") from None
        except (urllib.error.URLError, OSError, ValueError) as exc:
            reason = getattr(exc, "reason", exc)
            raise RemoteError(f"wttr serve at {self.base} did not answer: {reason}") from None


class RemoteStore:
    """The board's Store calls, over the API. Reads made in the background never raise."""

    def __init__(self, http: Http) -> None:
        self.http = http

    def tasks(
        self, *, status: str | None = None, job: str | None = None, project: str | None = None
    ) -> list[Task]:
        query = {k: v for k, v in (("status", status), ("project", project)) if v is not None}
        rows = self.http.call("GET", "/tickets" + (f"?{urlencode(query)}" if query else ""))
        tasks = [_make(Task, row) for row in rows]
        return [t for t in tasks if job is None or t.job == job]

    def comment_counts(self) -> dict[int, int]:
        return {
            int(row["id"]): int(row.get("comments", 0)) for row in self.http.call("GET", "/tickets")
        }

    def _one(self, task_id: int) -> dict[str, Any] | None:
        try:
            data = self.http.call("GET", f"/tickets/{int(task_id)}")
        except RemoteError:
            return None
        return data if isinstance(data, dict) else None

    def get(self, task_id: int) -> Task | None:
        data = self._one(task_id)
        return _make(Task, data) if data else None

    def comments(self, task_id: int) -> list[Comment]:
        data = self._one(task_id) or {}
        return [_make(Comment, c) for c in data.get("comments", [])]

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

    def start(self, task_id: int) -> Task:
        # The board starts the runner itself right after, as it does locally.
        return _make(Task, self.http.call("POST", f"/tickets/{int(task_id)}/start", {"run": False}))

    def ask(self, question: str) -> Question:
        return _make(Question, self.http.call("POST", "/questions", {"question": question}))

    def questions(self, limit: int = 20) -> list[Question]:
        try:
            return [_make(Question, q) for q in self.http.call("GET", "/questions")][-limit:]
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
            return LogResult(
                text=self.http.call("GET", f"/runs/{quote(run_id, safe='')}/log")["text"]
            )
        except RemoteError as exc:
            return LogResult(error=str(exc))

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


MAX_SOCKET = 90  # macOS allows 104 bytes for a socket's path; stay well under it


def _private_dir() -> str:
    """A new folder only this user can enter (mkdtemp makes it 0700), with a short path."""
    folder = tempfile.mkdtemp(prefix="wttr-")
    if len(os.fsencode(f"{folder}/api")) <= MAX_SOCKET:
        return folder
    os.rmdir(folder)
    return tempfile.mkdtemp(prefix="wttr-", dir="/tmp")


def _wait_for(path: str, proc: subprocess.Popen[bytes], seconds: float = 15) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if proc.poll() is not None:
            return False
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(0.5)
            if s.connect_ex(path) == 0:
                return True
        time.sleep(0.2)
    return False


class Connection:
    """An Http to the server, and the SSH tunnel behind it when there is one."""

    def __init__(
        self,
        http: Http,
        label: str,
        tunnel: subprocess.Popen[bytes] | None = None,
        folder: str = "",
    ) -> None:
        self.http, self.label, self.tunnel, self.folder = http, label, tunnel, folder

    def close(self) -> None:
        if self.tunnel is not None and self.tunnel.poll() is None:
            self.tunnel.terminate()
            try:
                self.tunnel.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.tunnel.kill()
        if self.folder:
            shutil.rmtree(self.folder, ignore_errors=True)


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
    folder = _private_dir()
    path = f"{folder}/api"
    tunnel = subprocess.Popen(
        ["ssh", "-N", "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes",
         "-L", f"{path}:127.0.0.1:{remote_port}", "--", target],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )  # fmt: skip
    api = Http(f"http://127.0.0.1:{remote_port}", token, unix=path)
    conn = Connection(api, target, tunnel, folder)
    if not _wait_for(path, tunnel):
        conn.close()
        raise RemoteError(f"could not open a tunnel to {target}:{remote_port}")
    return conn
