"""wttr hub: a copy of your boards on a server, for web pages and apps. Optional.

Your machines stay the real boards. Each one's wttr serve connects out to the hub and pushes
its board (tickets, comments, schedules, run states; never logs), so nothing on the machine
listens on the network. Web pages and apps read the hub with the same JSON shapes as the local
API. This first version only reads; commands from apps follow in the next step.

- Tokens: one per machine (it may only sync) and one per app (read only for now). The hub
  keeps only their SHA-256 hashes. `wttr hub machine add` / `wttr hub app add` print them once.
- It listens on 127.0.0.1 by default: put it behind an HTTPS reverse proxy (Caddy, nginx).
  WTTR_HUB_HOST / WTTR_HUB_PORT change that; WTTR_HUB_ORIGINS lists the browser origins
  (other sites) allowed to call it.
- GET / is a small read-only board page; it asks for an app token and keeps it in the browser.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
from collections.abc import Mapping
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit

from . import __version__
from .api import ApiError, Route
from .paths import data_dir

PORT = 7350
MAX_SYNC = 8 * 1024 * 1024  # a board's snapshot
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
SCOPES = ("read",)  # apps; machines have "sync"

SCHEMA = """
CREATE TABLE IF NOT EXISTS tokens (
    name TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('machine', 'app')),
    hash TEXT NOT NULL UNIQUE,
    scopes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    last_used TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (kind, name)
);
CREATE TABLE IF NOT EXISTS boards (
    machine TEXT PRIMARY KEY,
    snapshot TEXT NOT NULL,
    version TEXT NOT NULL DEFAULT '',
    synced_at TEXT NOT NULL
);
"""


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def hub_db(env: Mapping[str, str] | None = None) -> Path:
    env = os.environ if env is None else env
    return Path(env["WTTR_HUB_DB"]) if env.get("WTTR_HUB_DB") else data_dir(env) / "hub.db"


class HubStore:
    """The hub's database: tokens and the latest board of each machine."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        # One connection for all request threads: Hub.handle takes a lock around every use.
        self._db = sqlite3.connect(path, timeout=10, isolation_level=None, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode = WAL")
        self._db.executescript(SCHEMA)

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> HubStore:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def add_token(self, kind: str, name: str, scopes: tuple[str, ...] = ()) -> str:
        if not NAME.fullmatch(name):
            raise ValueError(f"{name!r}: use lowercase letters, digits and dashes")
        if kind == "app" and not set(scopes) <= set(SCOPES):
            raise ValueError(f"scopes: {', '.join(SCOPES)}")
        token = f"wttr_{kind[0]}_" + secrets.token_urlsafe(32)
        try:
            self._db.execute(
                "INSERT INTO tokens (name, kind, hash, scopes, created_at) VALUES (?, ?, ?, ?, ?)",
                (name, kind, _hash(token), " ".join(scopes or ("sync",)), _now()),
            )
        except sqlite3.IntegrityError:
            raise ValueError(f"a {kind} called {name} exists; revoke it first") from None
        return token

    def revoke(self, kind: str, name: str) -> bool:
        cur = self._db.execute("DELETE FROM tokens WHERE kind = ? AND name = ?", (kind, name))
        if kind == "machine":
            self._db.execute("DELETE FROM boards WHERE machine = ?", (name,))
        return cur.rowcount > 0

    def tokens(self) -> list[dict[str, str]]:
        rows = self._db.execute(
            "SELECT name, kind, scopes, created_at, last_used FROM tokens ORDER BY kind, name"
        )
        return [dict(r) for r in rows]

    def who(self, token: str) -> tuple[str, str, tuple[str, ...]] | None:
        """(kind, name, scopes) of a token, or None. The lookup is by hash."""
        row = self._db.execute(
            "SELECT name, kind, scopes, hash FROM tokens WHERE hash = ?", (_hash(token),)
        ).fetchone()
        if row is None or not hmac.compare_digest(row["hash"], _hash(token)):
            return None
        self._db.execute(
            "UPDATE tokens SET last_used = ? WHERE kind = ? AND name = ?",
            (_now(), row["kind"], row["name"]),
        )
        return row["kind"], row["name"], tuple(row["scopes"].split())

    def save_board(self, machine: str, snapshot: dict[str, Any], version: str) -> None:
        self._db.execute(
            "INSERT INTO boards (machine, snapshot, version, synced_at) VALUES (?, ?, ?, ?)"
            " ON CONFLICT (machine) DO UPDATE SET snapshot = excluded.snapshot,"
            " version = excluded.version, synced_at = excluded.synced_at",
            (machine, json.dumps(snapshot), version, _now()),
        )

    def touch(self, machine: str) -> None:
        self._db.execute("UPDATE boards SET synced_at = ? WHERE machine = ?", (_now(), machine))

    def boards(self) -> dict[str, dict[str, Any]]:
        out = {}
        for row in self._db.execute("SELECT * FROM boards ORDER BY machine"):
            out[row["machine"]] = {
                "snapshot": json.loads(row["snapshot"]),
                "version": row["version"],
                "synced_at": row["synced_at"],
            }
        return out


# -- what apps read ---------------------------------------------------------------------------

ROUTES = (
    Route("GET", "/status", "The hub's version and every machine's last sync", "status"),
    Route("GET", "/machines", "The machines that sync to this hub", "machines"),
    Route("GET", "/tickets", "Tickets of every machine (or ?machine=), newest first", "tickets",
          query=("status", "project", "machine")),
    Route("GET", "/tickets/{id}", "One ticket with comments and sightings", "ticket",
          query=("machine",)),
    Route("GET", "/projects", "Projects with their open tickets and schedules", "projects",
          query=("machine",)),
    Route("GET", "/schedules", "Schedules, without ticket runners and wttr-ask", "schedules",
          query=("machine",)),
    Route("GET", "/runs", "Runs going on now", "runs", query=("machine",)),
)  # fmt: skip

SYNC = Route("POST", "/sync", "A machine pushes its board (machine tokens only)", "sync")


def openapi() -> dict[str, Any]:
    from .api import openapi as local_spec

    spec = local_spec()
    paths: dict[str, Any] = {}
    for route in (*ROUTES, SYNC):
        op: dict[str, Any] = {"summary": route.summary, "operationId": route.handler}
        params = [
            {"name": n, "in": "path", "required": True, "schema": {"type": "string"}}
            for n in re.findall(r"\{(\w+)\}", route.path)
        ] + [{"name": q, "in": "query", "schema": {"type": "string"}} for q in route.query]
        if params:
            op["parameters"] = params
        op["responses"] = {"200": {"description": "JSON"}, "default": {"description": "error"}}
        paths.setdefault(route.path, {})[route.method.lower()] = op
    spec["info"] = {"title": "wttr hub", "version": __version__}
    spec["servers"] = [{"url": "/"}]
    spec["paths"] = paths
    return spec


# The fields of a pushed row that the readers and the page rely on. Other fields pass through.
ROWS: dict[str, dict[str, type]] = {
    "tickets": {"id": int, "title": str, "status": str, "project": str, "updated_at": str,
                "comments": list, "sightings": list},
    "schedules": {"name": str, "project": str},
    "running": {"id": str, "job": str},
}  # fmt: skip


def board_problem(board: Any) -> str:
    """Why a pushed board is refused, or "". Reads mix all machines: one bad row breaks them all."""
    if not isinstance(board, dict):
        return "expected board: {tickets, schedules, running}"
    for key, fields in ROWS.items():
        rows = board.get(key, [])
        if not isinstance(rows, list):
            return f"{key}: expected a list"
        for i, row in enumerate(rows):
            if not isinstance(row, dict):
                return f"{key}[{i}]: expected an object"
            for field, kind in fields.items():
                value = row.get(field)
                if not isinstance(value, kind) or isinstance(value, bool):
                    return f"{key}[{i}].{field}: expected {kind.__name__}"
                if isinstance(value, list) and not all(isinstance(v, dict) for v in value):
                    return f"{key}[{i}].{field}: expected objects"
    try:  # NaN and lone surrogates get through json.loads, but cannot be sent to a reader
        json.dumps(board, ensure_ascii=False, allow_nan=False).encode()
    except ValueError:
        return "board: has text or numbers that are not valid JSON"
    return ""


class Hub:
    def __init__(self, store: HubStore) -> None:
        self.store = store
        self.lock = threading.Lock()  # one sqlite connection, many request threads

    def _boards(self, query: Mapping[str, str]) -> dict[str, dict[str, Any]]:
        boards = self.store.boards()
        machine = query.get("machine")
        if machine is not None:
            if machine not in boards:
                raise ApiError(HTTPStatus.NOT_FOUND, f"no machine {machine!r}")
            return {machine: boards[machine]}
        return boards

    def status(self, q: Mapping[str, str], p: Mapping[str, str]) -> Any:
        return {"version": __version__, "machines": self.machines(q, p)}

    def machines(self, q: Mapping[str, str], p: Mapping[str, str]) -> Any:
        return [
            {"name": m, "version": b["version"], "synced_at": b["synced_at"]}
            for m, b in self.store.boards().items()
        ]

    def tickets(self, q: Mapping[str, str], p: Mapping[str, str]) -> Any:
        out = []
        for machine, board in self._boards(q).items():
            for t in board["snapshot"].get("tickets", []):
                if q.get("status") not in (None, t.get("status")):
                    continue
                if q.get("project") not in (None, t.get("project")):
                    continue
                row = {k: v for k, v in t.items() if k not in ("comments", "sightings")}
                out.append({**row, "comments": len(t.get("comments", [])), "machine": machine})
        return sorted(out, key=lambda t: (t.get("updated_at", ""), t.get("id", 0)), reverse=True)

    def ticket(self, q: Mapping[str, str], p: Mapping[str, str]) -> Any:
        if not p["id"].isdigit():
            raise ApiError(HTTPStatus.NOT_FOUND, f"no ticket {p['id']!r}")
        found = [
            {**t, "machine": m}
            for m, board in self._boards(q).items()
            for t in board["snapshot"].get("tickets", [])
            if t.get("id") == int(p["id"])
        ]
        if not found:
            raise ApiError(HTTPStatus.NOT_FOUND, f"no ticket #{p['id']}")
        if len(found) > 1:
            raise ApiError(HTTPStatus.CONFLICT, f"#{p['id']} is on several machines: add ?machine=")
        return found[0]

    def schedules(self, q: Mapping[str, str], p: Mapping[str, str]) -> Any:
        return [
            {**job, "machine": m}
            for m, board in self._boards(q).items()
            for job in board["snapshot"].get("schedules", [])
        ]

    def runs(self, q: Mapping[str, str], p: Mapping[str, str]) -> Any:
        return [
            {**run, "machine": m}
            for m, board in self._boards(q).items()
            for run in board["snapshot"].get("running", [])
        ]

    def projects(self, q: Mapping[str, str], p: Mapping[str, str]) -> Any:
        out: dict[tuple[str, str], dict[str, int]] = {}
        for t in self.tickets(q, p):
            if t.get("project") and t.get("status") != "done":
                out.setdefault((t["machine"], t["project"]), {"open": 0, "schedules": 0})[
                    "open"
                ] += 1
        for s in self.schedules(q, p):
            if s.get("project"):
                key = (s["machine"], s["project"])
                out.setdefault(key, {"open": 0, "schedules": 0})["schedules"] += 1
        return [{"machine": m, "name": n, **c} for (m, n), c in sorted(out.items())]

    def sync(self, machine: str, body: Mapping[str, Any]) -> Any:
        if body.get("unchanged") is True:
            self.store.touch(machine)
            return {"ok": True}
        snapshot: Any = body.get("board")
        problem = board_problem(snapshot)
        if problem:
            raise ApiError(HTTPStatus.BAD_REQUEST, problem)
        self.store.save_board(machine, snapshot, str(body.get("version", "")))
        return {"ok": True}

    def handle(
        self, method: str, raw: str, auth: str, body: Mapping[str, Any]
    ) -> tuple[HTTPStatus, Any]:
        url = urlsplit(raw)
        token = auth[7:] if auth.startswith("Bearer ") else ""
        with self.lock:
            who = self.store.who(token) if token else None
            if who is None:
                return HTTPStatus.UNAUTHORIZED, {"error": "missing or wrong token"}
            kind, name, scopes = who
            try:
                if url.path == "/sync" and method == "POST":
                    if kind != "machine":
                        return HTTPStatus.FORBIDDEN, {"error": "only machine tokens sync"}
                    return HTTPStatus.OK, self.sync(name, body)
                if kind != "app" or "read" not in scopes:
                    return HTTPStatus.FORBIDDEN, {"error": "this token may not read"}
                if method == "GET" and url.path == "/openapi.json":
                    return HTTPStatus.OK, openapi()
                query = {k: v[-1] for k, v in parse_qs(url.query).items()}
                for route in ROUTES:
                    match = route.pattern.match(url.path)
                    if match and route.method == method:
                        handler: Callable[..., Any] = getattr(self, route.handler)
                        return HTTPStatus.OK, handler(query, match.groupdict())
            except ApiError as exc:
                return exc.status, {"error": str(exc)}
        return HTTPStatus.NOT_FOUND, {"error": f"no route {method} {url.path}"}


# -- the page ---------------------------------------------------------------------------------

PAGE = Path(__file__).with_name("hub_page")


def make_handler(hub: Hub, origins: tuple[str, ...]) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = f"wttr-hub/{__version__}"

        def log_message(self, format: str, *args: Any) -> None:
            pass

        def _cors(self) -> None:
            origin = self.headers.get("Origin", "")
            if origin and origin in origins:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
                self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

        def _send(self, status: HTTPStatus, data: bytes, kind: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self._cors()
            if kind.startswith("text/html"):
                self.send_header(
                    "Content-Security-Policy",
                    "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self';"
                    " base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
                )
            self.end_headers()
            self.wfile.write(data)

        def _json(self, status: HTTPStatus, payload: Any) -> None:
            self._send(status, json.dumps(payload, ensure_ascii=False).encode(), "application/json")

        def do_OPTIONS(self) -> None:
            self._send(HTTPStatus.NO_CONTENT, b"", "text/plain")

        def do_GET(self) -> None:
            files = {"/": ("index.html", "text/html; charset=utf-8"),
                     "/app.js": ("app.js", "text/javascript; charset=utf-8"),
                     "/app.css": ("app.css", "text/css; charset=utf-8")}  # fmt: skip
            path = urlsplit(self.path).path
            if path in files:
                name, kind = files[path]
                self._send(HTTPStatus.OK, (PAGE / name).read_bytes(), kind)
                return
            self._json(*hub.handle("GET", self.path, self.headers.get("Authorization", ""), {}))

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_SYNC:
                self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "body too large"})
                return
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                self._json(HTTPStatus.BAD_REQUEST, {"error": "the body is not JSON"})
                return
            if not isinstance(body, dict):
                self._json(HTTPStatus.BAD_REQUEST, {"error": "expected a JSON object"})
                return
            auth = self.headers.get("Authorization", "")
            self._json(*hub.handle("POST", self.path, auth, body))

    return Handler


def serve(store: HubStore, host: str = "127.0.0.1", port: int = PORT,
          origins: tuple[str, ...] = ()) -> ThreadingHTTPServer:  # fmt: skip
    server = ThreadingHTTPServer((host, port), make_handler(Hub(store), origins))
    server.daemon_threads = True
    return server
