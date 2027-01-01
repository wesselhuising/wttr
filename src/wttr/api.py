"""The wttr API: the board's data and actions as JSON over HTTP, served by wttr serve.

- Listens on 127.0.0.1 only (port WTTR_PORT, default 7341). From another machine, reach it
  through an SSH tunnel or Tailscale; it is never opened to the network by wttr.
- Every request needs `Authorization: Bearer <token>`. The token is created on first start in
  the config folder (mode 600); `wttr service token` prints it.
- Tickets live in wttr's database. Schedules and runs are passed through to agentcron's CLI,
  as the board does: agentcron stays the one record of what ran.
- JSON carries the stored text as is: a client cleans it before display, like the board does.
- GET /openapi.json describes every route; it is built from ROUTES, so it cannot drift.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import threading
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit

from . import __version__
from .agentcron import ACTIVE_STATES, RUN_ID, Client
from .board import is_hidden, worker_job
from .paths import config_dir, reply_starts
from .storage import MAX_QUESTION, STATUSES, Deleted, Store, StoreError
from .transcript import transcript

PORT = 7341
MAX_BODY = 64 * 1024
JOB_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")


class ApiError(Exception):
    def __init__(self, status: HTTPStatus, message: str) -> None:
        super().__init__(message)
        self.status = status


def port(env: Mapping[str, str] | None = None) -> int:
    env = os.environ if env is None else env
    try:
        return int(env.get("WTTR_PORT", PORT))
    except ValueError:
        return PORT


def token_path(env: Mapping[str, str] | None = None) -> Path:
    return config_dir(env) / "token"


def token(env: Mapping[str, str] | None = None) -> str:
    """The API token, created on first use (only the owner can read it)."""
    path = token_path(env)
    if path.is_file():
        return path.read_text().strip()
    path.parent.mkdir(parents=True, exist_ok=True)
    value = secrets.token_urlsafe(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(value + "\n")
    return value


@dataclass
class Request:
    params: dict[str, str]  # from the path
    query: dict[str, str]
    body: dict[str, Any]


@dataclass(frozen=True)
class Route:
    method: str
    path: str  # with {name} parts
    summary: str
    handler: str  # Api method name
    body: tuple[str, ...] = ()  # JSON fields it reads
    query: tuple[str, ...] = ()

    @property
    def pattern(self) -> re.Pattern[str]:
        return re.compile("^" + re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", self.path) + "$")


ROUTES = (
    Route("GET", "/status", "wttr version, and whether agentcron answers", "status"),
    Route("GET", "/tickets", "Tickets, newest first", "tickets", query=("status", "project")),
    Route("POST", "/tickets", "File a ticket (an open one with the same title counts again)",
          "add_ticket", body=("title", "body", "project", "todo")),
    Route("GET", "/tickets/{id}", "One ticket with its comments and sightings", "ticket"),
    Route("PATCH", "/tickets/{id}", "Move a ticket to another column (start queues it)",
          "move_ticket",
          body=("status",)),
    Route("DELETE", "/tickets/{id}", "Delete a ticket", "delete_ticket"),
    Route("POST", "/tickets/{id}/comments", "Reply as the owner ('done' closes)", "comment",
          body=("body",)),
    Route("POST", "/tickets/{id}/start", "Put a ticket in To do and start its project's runner",
          "start_ticket"),
    Route("POST", "/tickets/restore", "Bring back a deleted ticket from its snapshot",
          "restore_ticket", body=("task", "sightings", "comments")),
    Route("GET", "/tickets/{id}/snapshot", "A ticket's rows, to restore it after a delete",
          "snapshot_ticket"),
    Route("GET", "/jobs", "agentcron's view as the board uses it: every job and the runs going on",
          "jobs"),
    Route("GET", "/projects", "Projects with their open tickets and schedules", "projects"),
    Route("GET", "/schedules", "agentcron jobs, without ticket runners and wttr-ask",
          "schedules", query=("all",)),
    Route("GET", "/schedules/{name}", "One schedule: settings and next fire times", "schedule"),
    Route("POST", "/schedules/{name}/run", "Start a run now", "run_schedule"),
    Route("POST", "/schedules/{name}/pause", "Pause a schedule", "pause_schedule"),
    Route("POST", "/schedules/{name}/resume", "Resume a schedule", "resume_schedule"),
    Route("GET", "/runs", "Runs, newest first", "runs", query=("job", "limit")),
    Route("GET", "/runs/{id}/log",
          "A run's log, and readable sections when it is stream-json; with since=<offset>, "
          "only the whole lines after it (text, partial, offset, restart, cut)",
          "run_log", query=("since",)),
    Route("POST", "/runs/{id}/cancel", "Cancel a run", "cancel_run"),
    Route("GET", "/questions", "Questions asked to wttr and their answers", "questions",
          query=("chat",)),
    Route("POST", "/questions", "Ask wttr something (chat: continue that chat; none starts "
          "a new one); wttr-ask answers it", "ask", body=("question", "chat")),
    Route("GET", "/chats", "Chats with wttr, the latest first", "chats"),
)  # fmt: skip


def openapi() -> dict[str, Any]:
    paths: dict[str, Any] = {}
    for route in ROUTES:
        op: dict[str, Any] = {"summary": route.summary, "operationId": route.handler}
        params = [
            {"name": name, "in": "path", "required": True, "schema": {"type": "string"}}
            for name in re.findall(r"\{(\w+)\}", route.path)
        ] + [{"name": q, "in": "query", "schema": {"type": "string"}} for q in route.query]
        if params:
            op["parameters"] = params
        if route.body:
            props = {field: {"type": "string"} for field in route.body}
            if "todo" in props:
                props["todo"] = {"type": "boolean"}
            op["requestBody"] = {
                "content": {"application/json": {"schema": {"type": "object", "properties": props}}}
            }
        op["responses"] = {"200": {"description": "JSON"}, "default": {"description": "error"}}
        paths.setdefault(route.path, {})[route.method.lower()] = op
    return {
        "openapi": "3.1.0",
        "info": {"title": "wttr", "version": __version__},
        "servers": [{"url": f"http://127.0.0.1:{PORT}"}],
        "components": {"securitySchemes": {"token": {"type": "http", "scheme": "bearer"}}},
        "security": [{"token": []}],
        "paths": paths,
    }


def _id(value: str) -> int:
    if not value.isdigit():
        raise ApiError(HTTPStatus.NOT_FOUND, f"no ticket {value!r}")
    return int(value)


def _job(value: str) -> str:
    if not JOB_NAME.fullmatch(value):
        raise ApiError(HTTPStatus.NOT_FOUND, f"no schedule {value!r}")
    return value


def _run_id(value: str) -> str:
    if not RUN_ID.fullmatch(value):
        raise ApiError(HTTPStatus.NOT_FOUND, f"no run {value!r}")
    return value


def _text(body: Mapping[str, Any], field: str, required: bool = False) -> str:
    value = body.get(field, "")
    if not isinstance(value, str):
        raise ApiError(HTTPStatus.BAD_REQUEST, f"{field}: expected a string")
    if required and not value.strip():
        raise ApiError(HTTPStatus.BAD_REQUEST, f"{field} is required")
    return value


def _action(result: Any) -> dict[str, Any]:
    if result.error:
        raise ApiError(HTTPStatus.BAD_GATEWAY, result.error)
    return {"ok": True, "message": result.message}


class Api:
    """The handlers; each opens the database for its own request (threads)."""

    def __init__(self, db: Path, client: Client) -> None:
        self.db, self.client = db, client

    def _store(self) -> Store:
        return Store(self.db)

    def _ticket(self, store: Store, task_id: int) -> dict[str, Any]:
        task = store.get(task_id)
        if task is None:
            raise ApiError(HTTPStatus.NOT_FOUND, f"no ticket #{task_id}")
        return {
            **asdict(task),
            "comments": [asdict(c) for c in store.comments(task_id)],
            "sightings": [asdict(s) for s in store.sightings(task_id)],
        }

    def status(self, r: Request) -> Any:
        jobs = self.client.list_jobs()
        return {"version": __version__, "agentcron": not (jobs.error and not jobs.jobs)}

    def tickets(self, r: Request) -> Any:
        status = r.query.get("status")
        if status is not None and status not in STATUSES:
            raise ApiError(HTTPStatus.BAD_REQUEST, f"status: one of {', '.join(STATUSES)}")
        with self._store() as store:
            tasks = store.tasks(status=status, project=r.query.get("project"))
            counts = store.comment_counts()
            return [{**asdict(t), "comments": counts.get(t.id, 0)} for t in tasks]

    def add_ticket(self, r: Request) -> Any:
        title = _text(r.body, "title", required=True)
        body, project = _text(r.body, "body"), _text(r.body, "project")
        with self._store() as store:
            added = store.add(title, body, project=project)
            if r.body.get("todo") is True and project:
                store.start(added.task.id)
            return {**self._ticket(store, added.task.id), "created": added.created}

    def ticket(self, r: Request) -> Any:
        with self._store() as store:
            return self._ticket(store, _id(r.params["id"]))

    def move_ticket(self, r: Request) -> Any:
        status = _text(r.body, "status", required=True)
        if status not in STATUSES:
            raise ApiError(HTTPStatus.BAD_REQUEST, f"status: one of {', '.join(STATUSES)}")
        with self._store() as store:
            task_id = _id(r.params["id"])
            self._ticket(store, task_id)
            store.move(task_id, status)  # only the column: POST .../start queues it
            return self._ticket(store, task_id)

    def delete_ticket(self, r: Request) -> Any:
        with self._store() as store:
            if not store.delete(_id(r.params["id"])):
                raise ApiError(HTTPStatus.NOT_FOUND, f"no ticket #{r.params['id']}")
            return {"ok": True}

    def comment(self, r: Request) -> Any:
        body = _text(r.body, "body", required=True)
        with self._store() as store:
            task_id = _id(r.params["id"])
            self._ticket(store, task_id)
            store.reply(
                task_id, body, starts=reply_starts()
            )  # the owner's reply: "done" closes, others hand back
            return self._ticket(store, task_id)

    def _start(self, store: Store, task_id: int, run: bool = True) -> Any:
        task = store.start(task_id)
        started = ""
        if task.project and run:
            jobs = self.client.list_jobs()
            runner = jobs.get(worker_job(task.project, jobs))
            if runner is not None and not runner.paused and runner.last_state not in ACTIVE_STATES:
                result = self.client.run_now(runner.name)
                started = "" if result.error else runner.name
        return {**self._ticket(store, task_id), "started": started}

    def start_ticket(self, r: Request) -> Any:
        with self._store() as store:
            task_id = _id(r.params["id"])
            self._ticket(store, task_id)
            return self._start(store, task_id, run=r.body.get("run", True) is not False)

    def snapshot_ticket(self, r: Request) -> Any:
        with self._store() as store:
            kept = store.snapshot(_id(r.params["id"]))
            if kept is None:
                raise ApiError(HTTPStatus.NOT_FOUND, f"no ticket #{r.params['id']}")
            return asdict(kept)

    def restore_ticket(self, r: Request) -> Any:
        task, sightings, comments = (r.body.get(k) for k in ("task", "sightings", "comments"))
        if (
            not isinstance(task, dict)
            or not isinstance(sightings, list)
            or not isinstance(comments, list)
        ):
            raise ApiError(HTTPStatus.BAD_REQUEST, "expected task, sightings and comments")
        if (
            not all(isinstance(row, dict) for row in [*sightings, *comments])
            or not str(task.get("id", "")).isdigit()
        ):
            raise ApiError(HTTPStatus.BAD_REQUEST, "rows must be objects; the task needs its id")
        with self._store() as store:
            if store.get(int(task["id"])) is not None:
                raise ApiError(HTTPStatus.CONFLICT, f"#{task['id']} exists already")
            restored = store.restore(Deleted(task, sightings, comments))
            return self._ticket(store, restored.id)

    def jobs(self, r: Request) -> Any:
        result = self.client.list_jobs()
        return {
            "jobs": [asdict(j) for j in result.jobs],
            "running": [asdict(run) for run in result.running],
            "error": result.error,
        }

    def projects(self, r: Request) -> Any:
        jobs = self.client.list_jobs()
        with self._store() as store:
            tasks = store.tasks()
        out: dict[str, dict[str, Any]] = {}
        for t in tasks:
            if t.project and t.status != "done":
                out.setdefault(t.project, {"open": 0, "schedules": 0})["open"] += 1
        for job in jobs.jobs:
            if job.project and not is_hidden(job.name):
                out.setdefault(job.project, {"open": 0, "schedules": 0})["schedules"] += 1
        return [{"name": name, **counts} for name, counts in sorted(out.items())]

    def schedules(self, r: Request) -> Any:
        jobs = self.client.list_jobs()
        if jobs.error and not jobs.jobs:
            raise ApiError(HTTPStatus.BAD_GATEWAY, jobs.error)
        show_all = r.query.get("all") in ("1", "true")
        return [
            {**asdict(job), "project": job.project, "short": job.short}
            for job in jobs.jobs
            if show_all or not is_hidden(job.name)
        ]

    def schedule(self, r: Request) -> Any:
        detail = self.client.show(_job(r.params["name"]))
        if getattr(detail, "error", ""):
            raise ApiError(HTTPStatus.NOT_FOUND, detail.error)
        return asdict(detail)

    def run_schedule(self, r: Request) -> Any:
        return _action(self.client.run_now(_job(r.params["name"])))

    def pause_schedule(self, r: Request) -> Any:
        return _action(self.client.set_paused(_job(r.params["name"]), True))

    def resume_schedule(self, r: Request) -> Any:
        return _action(self.client.set_paused(_job(r.params["name"]), False))

    def runs(self, r: Request) -> Any:
        job = r.query.get("job", "")
        if job:
            _job(job)
        limit = r.query.get("limit", "100")
        result = self.client.runs(job, int(limit) if limit.isdigit() else 100)
        if result.error and not result.runs:
            raise ApiError(HTTPStatus.BAD_GATEWAY, result.error)
        return [asdict(run) for run in result.runs]

    def run_log(self, r: Request) -> Any:
        run_id = _run_id(r.params["id"])
        since = r.query.get("since")
        if since is not None:
            # Following a live log: only what it gained. Nothing is kept per client, and
            # no transcript or job list is made: the board has both.
            if not since.isdigit() or len(since) > 12:
                raise ApiError(HTTPStatus.BAD_REQUEST, "since: a character offset")
            tail = self.client.log_tail(run_id, int(since))
            if tail.error:
                raise ApiError(HTTPStatus.NOT_FOUND, tail.error)
            return {"id": run_id, **asdict(tail)}
        log = self.client.logs(run_id)
        if log.error:
            raise ApiError(HTTPStatus.NOT_FOUND, log.error)
        jobs = self.client.list_jobs()
        live = jobs.run(run_id) is not None
        sections = transcript(log.text, live, log.cut)
        return {
            "id": run_id,
            "live": live,
            "text": log.text,
            "cut": log.cut,
            "sections": [asdict(s) for s in sections] if sections else None,
        }

    def cancel_run(self, r: Request) -> Any:
        return _action(self.client.cancel(_run_id(r.params["id"])))

    def questions(self, r: Request) -> Any:
        chat = r.query.get("chat", "0")
        if not chat.isdigit():
            raise ApiError(HTTPStatus.BAD_REQUEST, "chat: a number")
        with self._store() as store:
            return [asdict(q) for q in store.questions(chat=int(chat))]

    def chats(self, r: Request) -> Any:
        with self._store() as store:
            return [asdict(c) for c in store.chats()]

    def ask(self, r: Request) -> Any:
        question = _text(r.body, "question", required=True)
        if len(question) > MAX_QUESTION:
            raise ApiError(HTTPStatus.BAD_REQUEST, f"question: at most {MAX_QUESTION} characters")
        chat = r.body.get("chat", 0)
        if not isinstance(chat, int) or isinstance(chat, bool) or chat < 0:
            raise ApiError(HTTPStatus.BAD_REQUEST, "chat: a number")
        with self._store() as store:
            return asdict(store.ask(question, chat))

    # -- dispatch -------------------------------------------------------------------------------

    def handle(self, method: str, raw_path: str, body: dict[str, Any]) -> tuple[HTTPStatus, Any]:
        url = urlsplit(raw_path)
        if method == "GET" and url.path == "/openapi.json":
            return HTTPStatus.OK, openapi()
        query = {k: v[-1] for k, v in parse_qs(url.query).items()}
        allowed = False
        for route in ROUTES:
            match = route.pattern.match(url.path)
            if not match:
                continue
            allowed = True
            if route.method != method:
                continue
            handler: Callable[[Request], Any] = getattr(self, route.handler)
            try:
                return HTTPStatus.OK, handler(Request(match.groupdict(), query, body))
            except ApiError as exc:
                return exc.status, {"error": str(exc)}
            except StoreError as exc:
                return HTTPStatus.CONFLICT, {"error": str(exc)}
        if allowed:
            return HTTPStatus.METHOD_NOT_ALLOWED, {"error": f"{method} is not allowed here"}
        return HTTPStatus.NOT_FOUND, {"error": f"no route {url.path}"}


def make_handler(api: Api, secret: str) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = f"wttr/{__version__}"

        def log_message(self, format: str, *args: Any) -> None:
            pass  # requests are not logged: paths can carry ticket ids, nothing else useful

        def _send(self, status: HTTPStatus, payload: Any) -> None:
            data = json.dumps(payload, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _serve(self, method: str) -> None:
            given = self.headers.get("Authorization", "")
            if not hmac.compare_digest(given.encode(), f"Bearer {secret}".encode()):
                self._send(HTTPStatus.UNAUTHORIZED, {"error": "missing or wrong token"})
                return
            body: dict[str, Any] = {}
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                self._send(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "body too large"})
                return
            if length:
                try:
                    parsed = json.loads(self.rfile.read(length))
                except ValueError:
                    self._send(HTTPStatus.BAD_REQUEST, {"error": "the body is not JSON"})
                    return
                if not isinstance(parsed, dict):
                    self._send(HTTPStatus.BAD_REQUEST, {"error": "expected a JSON object"})
                    return
                body = parsed
            try:
                status, payload = api.handle(method, self.path, body)
            except Exception as exc:
                status, payload = HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)}
            self._send(status, payload)

        def do_GET(self) -> None:
            self._serve("GET")

        def do_POST(self) -> None:
            self._serve("POST")

        def do_PATCH(self) -> None:
            self._serve("PATCH")

        def do_DELETE(self) -> None:
            self._serve("DELETE")

    return Handler


def start(api: Api, secret: str, at: int = PORT) -> ThreadingHTTPServer:
    """Serve the API on 127.0.0.1 in a background thread; returns the server."""
    server = ThreadingHTTPServer(("127.0.0.1", at), make_handler(api, secret))
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, name="wttr-api", daemon=True).start()
    return server
