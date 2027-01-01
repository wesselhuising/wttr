from __future__ import annotations

import json
import os
import stat
import urllib.error
import urllib.request
from http import HTTPStatus
from pathlib import Path
from typing import Any, cast

import pytest

from wttr import api
from wttr.agentcron import Client, Job, JobsResult, LogResult
from wttr.storage import Store

from helpers import FakeClient

EVENTS = "\n".join(
    json.dumps(e)
    for e in (
        {"type": "system", "subtype": "init", "model": "m"},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Done."}]}},
        {"type": "result", "result": "Done."},
    )
)


@pytest.fixture
def setup(tmp_path: Path) -> tuple[api.Api, FakeClient, Path]:
    db = tmp_path / "board.db"
    with Store(db) as s:
        s.add("older", project="shop", job="shop-ci")
        s.add("newer", body="details", project="shop", job="shop-ci")
    jobs = JobsResult(
        (
            Job("shop-ci", "0 9 * * *", repo="/x/shop", last_state="succeeded"),
            Job("shop-tickets", "0 0 31 2 *", repo="/x/shop", last_state="succeeded"),
            Job("wttr-ask", "0 0 31 2 *"),
        )
    )
    client = FakeClient(jobs, logs={"r_1": LogResult(text=EVENTS)})
    return api.Api(db, cast(Client, client)), client, db


def call(a: api.Api, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
    status, payload = a.handle(method, path, body or {})
    return status, payload


def test_tickets_list_add_show_comment(setup: tuple[api.Api, FakeClient, Path]) -> None:
    a, _, _ = setup
    status, tickets = call(a, "GET", "/tickets?status=inbox&project=shop")
    assert status == HTTPStatus.OK and [t["title"] for t in tickets] == ["newer", "older"]
    _, added = call(a, "POST", "/tickets", {"title": "fix it", "project": "shop"})
    assert added["created"] is True and added["status"] == "inbox"
    _, again = call(a, "POST", "/tickets", {"title": "fix it", "project": "shop"})
    assert again["created"] is False and again["seen"] == 2
    _, one = call(a, "POST", f"/tickets/{added['id']}/comments", {"body": "please"})
    assert [c["body"] for c in one["comments"]] == ["please"]
    assert call(a, "GET", "/tickets/99")[0] == HTTPStatus.NOT_FOUND
    assert call(a, "GET", "/tickets?status=nope")[0] == HTTPStatus.BAD_REQUEST
    assert call(a, "POST", "/tickets", {"title": " "})[0] == HTTPStatus.BAD_REQUEST


def test_start_moves_to_todo_and_starts_the_runner(
    setup: tuple[api.Api, FakeClient, Path],
) -> None:
    a, client, _ = setup
    _, t = call(a, "POST", "/tickets/2/start")
    assert t["status"] == "todo" and t["agent"] == "queued" and t["started"] == "shop-tickets"
    assert "run shop-tickets" in client.calls
    _, t = call(a, "PATCH", "/tickets/1", {"status": "todo"})
    assert t["status"] == "todo"
    _, t = call(a, "PATCH", "/tickets/1", {"status": "done"})
    assert t["status"] == "done"
    assert call(a, "DELETE", "/tickets/1") == (HTTPStatus.OK, {"ok": True})
    assert call(a, "DELETE", "/tickets/1")[0] == HTTPStatus.NOT_FOUND


def test_add_with_todo(setup: tuple[api.Api, FakeClient, Path]) -> None:
    a, _, _ = setup
    _, t = call(a, "POST", "/tickets", {"title": "obvious", "project": "shop", "todo": True})
    assert t["status"] == "todo" and t["agent"] == "queued"


def test_schedules_projects_and_runs(setup: tuple[api.Api, FakeClient, Path]) -> None:
    a, client, _ = setup
    _, schedules = call(a, "GET", "/schedules")
    assert [s["name"] for s in schedules] == ["shop-ci"] and schedules[0]["project"] == "shop"
    _, everything = call(a, "GET", "/schedules?all=1")
    assert len(everything) == 3
    assert call(a, "GET", "/projects")[1] == [{"name": "shop", "open": 2, "schedules": 1}]
    assert call(a, "POST", "/schedules/shop-ci/run")[1]["ok"] is True
    assert call(a, "POST", "/schedules/shop-ci/pause")[0] == HTTPStatus.OK
    assert call(a, "POST", "/schedules/shop-ci/resume")[0] == HTTPStatus.OK
    assert client.calls[-3:] == ["run shop-ci", "pause shop-ci", "resume shop-ci"]
    assert call(a, "POST", "/runs/r_2/cancel")[0] == HTTPStatus.BAD_GATEWAY
    assert call(a, "POST", "/schedules/..%2Fx/run")[0] == HTTPStatus.NOT_FOUND
    _, runs = call(a, "GET", "/runs?job=shop-ci&limit=5")
    assert [r["id"] for r in runs] == ["r_2", "r_1"]


def test_run_log_has_sections(setup: tuple[api.Api, FakeClient, Path]) -> None:
    a, _, _ = setup
    _, log = call(a, "GET", "/runs/r_1/log")
    assert log["live"] is False and log["text"] == EVENTS and log["sections"]
    assert call(a, "GET", "/runs/r_9/log")[0] == HTTPStatus.NOT_FOUND
    assert call(a, "GET", "/runs/bad%20id/log")[0] == HTTPStatus.NOT_FOUND


def test_run_log_since_gives_only_the_new_lines(setup: tuple[api.Api, FakeClient, Path]) -> None:
    a, client, _ = setup
    first_two = EVENTS.index("\n", EVENTS.index("\n") + 1) + 1
    client.calls.clear()
    status, tail = call(a, "GET", f"/runs/r_1/log?since={first_two}")
    assert status == HTTPStatus.OK
    assert tail["text"] == "" and tail["partial"] == EVENTS[first_two:]
    assert tail["offset"] == first_two and tail["restart"] is False and tail["cut"] is False
    assert "sections" not in tail and "ls" not in client.calls  # no transcript, no job list
    _, whole = call(a, "GET", "/runs/r_1/log?since=0")
    assert whole["restart"] is True and whole["text"] + whole["partial"] == EVENTS
    assert call(a, "GET", "/runs/r_1/log?since=-1")[0] == HTTPStatus.BAD_REQUEST
    assert call(a, "GET", "/runs/r_1/log?since=x")[0] == HTTPStatus.BAD_REQUEST
    assert call(a, "GET", "/runs/r_9/log?since=0")[0] == HTTPStatus.NOT_FOUND
    assert call(a, "GET", "/runs/bad%20id/log?since=0")[0] == HTTPStatus.NOT_FOUND


def test_questions(setup: tuple[api.Api, FakeClient, Path]) -> None:
    a, _, _ = setup
    _, q = call(a, "POST", "/questions", {"question": "what ran today?"})
    assert q["state"] == "queued"
    assert [x["question"] for x in call(a, "GET", "/questions")[1]] == ["what ran today?"]
    assert call(a, "POST", "/questions", {"question": "x" * 20_001})[0] == HTTPStatus.BAD_REQUEST


def test_errors_and_spec(setup: tuple[api.Api, FakeClient, Path]) -> None:
    a, _, _ = setup
    assert call(a, "GET", "/nope")[0] == HTTPStatus.NOT_FOUND
    assert call(a, "PUT", "/tickets")[0] == HTTPStatus.METHOD_NOT_ALLOWED
    spec = call(a, "GET", "/openapi.json")[1]
    ops = {(m.upper(), p) for p, item in spec["paths"].items() for m in item}
    assert ops == {(r.method, r.path) for r in api.ROUTES}
    assert all(hasattr(a, r.handler) for r in api.ROUTES)


def test_token_is_private_and_stable(tmp_path: Path) -> None:
    env = {"XDG_CONFIG_HOME": str(tmp_path)}
    first = api.token(env)
    assert api.token(env) == first and len(first) > 30
    assert stat.S_IMODE(os.stat(api.token_path(env)).st_mode) == 0o600


def test_over_http_the_token_is_required(setup: tuple[api.Api, FakeClient, Path]) -> None:
    a, _, _ = setup
    server = api.start(a, "s3cret", 0)
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:

        def get(path: str, auth: str = "", data: bytes | None = None) -> tuple[int, Any]:
            req = urllib.request.Request(base + path, data=data, method="POST" if data else "GET")  # noqa: S310
            if auth:
                req.add_header("Authorization", auth)
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310 - local test
                    return resp.status, json.loads(resp.read())
            except urllib.error.HTTPError as err:
                return err.code, json.loads(err.read())

        assert get("/tickets")[0] == 401
        assert get("/tickets", "Bearer wrong")[0] == 401
        status, tickets = get("/tickets", "Bearer s3cret")
        assert status == 200 and len(tickets) == 2
        assert get("/tickets", "Bearer s3cret", b"[1]")[0] == 400
        assert get("/tickets", "Bearer s3cret", b"not json")[0] == 400
        assert server.server_address[0] == "127.0.0.1"
    finally:
        server.shutdown()
