from __future__ import annotations

import io
import json
import os
import stat
import urllib.error
import urllib.request
from collections.abc import Iterator
from http import HTTPStatus
from pathlib import Path
from typing import Any, cast

import pytest

from wttr import hub, hubsync
from wttr.agentcron import Client, Job, JobsResult, Run
from wttr.storage import Store

from helpers import Clock, FakeClient

BOARD: dict[str, Any] = {
    "tickets": [
        {"id": 1, "title": "fix", "status": "todo", "project": "shop", "updated_at": "2",
         "comments": [{"author": "you", "body": "go"}], "sightings": []},
        {"id": 2, "title": "old", "status": "done", "project": "shop", "updated_at": "1",
         "comments": [], "sightings": []},
    ],
    "schedules": [{"name": "shop-ci", "project": "shop"}],
    "running": [{"id": "r_1", "job": "shop-ci"}],
}  # fmt: skip


@pytest.fixture
def store(tmp_path: Path) -> Iterator[hub.HubStore]:
    with hub.HubStore(tmp_path / "hub.db") as s:
        yield s


def test_tokens_are_kept_as_hashes_and_revocable(store: hub.HubStore, tmp_path: Path) -> None:
    m = store.add_token("machine", "home")
    a = store.add_token("app", "phone", ("read",))
    assert m.startswith("wttr_m_") and a.startswith("wttr_a_")
    raw = (tmp_path / "hub.db").read_bytes()
    assert m.encode() not in raw and a.encode() not in raw
    assert store.who(m) == ("machine", "home", ("sync",))
    assert store.who(a) == ("app", "phone", ("read",))
    assert store.who("wttr_a_nope") is None
    with pytest.raises(ValueError, match="exists"):
        store.add_token("app", "phone", ("read",))
    with pytest.raises(ValueError, match="lowercase"):
        store.add_token("app", "Bad Name")
    assert store.revoke("app", "phone") and store.who(a) is None
    assert [t["name"] for t in store.tokens()] == ["home"]


def test_who_may_do_what(store: hub.HubStore) -> None:
    h = hub.Hub(store)
    m, a = store.add_token("machine", "home"), store.add_token("app", "web", ("read",))
    assert h.handle("GET", "/tickets", "", {})[0] == HTTPStatus.UNAUTHORIZED
    assert h.handle("GET", "/tickets", f"Bearer {m}", {})[0] == HTTPStatus.FORBIDDEN
    assert h.handle("POST", "/sync", f"Bearer {a}", {"board": BOARD})[0] == HTTPStatus.FORBIDDEN
    assert h.handle("POST", "/sync", f"Bearer {m}", {"board": {"tickets": "x"}})[0] == 400
    assert h.handle("POST", "/sync", f"Bearer {m}", {"board": BOARD, "version": "9"})[0] == 200
    status, tickets = h.handle("GET", "/tickets?status=todo", f"Bearer {a}", {})
    assert status == 200 and tickets == [
        {"id": 1, "title": "fix", "status": "todo", "project": "shop", "updated_at": "2",
         "comments": 1, "machine": "home"}
    ]  # fmt: skip
    one = h.handle("GET", "/tickets/1", f"Bearer {a}", {})[1]
    assert one["comments"][0]["body"] == "go" and one["machine"] == "home"
    assert h.handle("GET", "/schedules", f"Bearer {a}", {})[1][0]["machine"] == "home"
    assert h.handle("GET", "/runs", f"Bearer {a}", {})[1][0]["id"] == "r_1"
    assert h.handle("GET", "/projects", f"Bearer {a}", {})[1] == [
        {"machine": "home", "name": "shop", "open": 1, "schedules": 1}
    ]
    assert h.handle("GET", "/machines", f"Bearer {a}", {})[1][0]["version"] == "9"
    spec = h.handle("GET", "/openapi.json", f"Bearer {a}", {})[1]
    assert set(spec["paths"]) == {r.path for r in (*hub.ROUTES, hub.SYNC)}
    assert h.handle("GET", "/nope", f"Bearer {a}", {})[0] == HTTPStatus.NOT_FOUND
    assert h.handle("GET", "/tickets?machine=work", f"Bearer {a}", {})[0] == 404


def test_several_machines(store: hub.HubStore) -> None:
    h = hub.Hub(store)
    a = store.add_token("app", "web", ("read",))
    for name in ("home", "work"):
        m = store.add_token("machine", name)
        h.handle("POST", "/sync", f"Bearer {m}", {"board": BOARD})
    assert len(h.handle("GET", "/tickets", f"Bearer {a}", {})[1]) == 4
    assert h.handle("GET", "/tickets/1", f"Bearer {a}", {})[0] == HTTPStatus.CONFLICT
    assert h.handle("GET", "/tickets/1?machine=work", f"Bearer {a}", {})[1]["machine"] == "work"
    store.revoke("machine", "work")  # its board goes with it
    assert len(h.handle("GET", "/tickets", f"Bearer {a}", {})[1]) == 2


TICKET: dict[str, Any] = BOARD["tickets"][0]


@pytest.mark.parametrize(
    ("bad", "where"),
    [
        ({"tickets": ["x"]}, "tickets[0]"),
        ({"tickets": [TICKET, None]}, "tickets[1]"),
        ({"tickets": [{**TICKET, "id": "1"}]}, "tickets[0].id"),
        ({"tickets": [{**TICKET, "id": True}]}, "tickets[0].id"),
        ({"tickets": [{**TICKET, "title": None}]}, "tickets[0].title"),
        ({"tickets": [{**TICKET, "status": 1}]}, "tickets[0].status"),
        ({"tickets": [{**TICKET, "project": ["shop"]}]}, "tickets[0].project"),
        ({"tickets": [{**TICKET, "updated_at": 2}]}, "tickets[0].updated_at"),
        ({"tickets": [{**TICKET, "comments": 3}]}, "tickets[0].comments"),
        ({"tickets": [{**TICKET, "comments": [None]}]}, "tickets[0].comments"),
        ({"tickets": [{**TICKET, "body": "\ud800"}]}, "not valid JSON"),
        ({"tickets": [{**TICKET, "seen": float("nan")}]}, "not valid JSON"),
        ({"schedules": ["x"]}, "schedules[0]"),
        ({"schedules": [{"name": "ci", "project": {}}]}, "schedules[0].project"),
        ({"running": [1]}, "running[0]"),
    ],
)
def test_a_bad_board_is_refused_and_the_others_stay_readable(
    store: hub.HubStore, bad: dict[str, Any], where: str
) -> None:
    h = hub.Hub(store)
    a = store.add_token("app", "web", ("read",))
    good, evil = store.add_token("machine", "home"), store.add_token("machine", "work")
    assert h.handle("POST", "/sync", f"Bearer {good}", {"board": BOARD})[0] == 200
    status, answer = h.handle("POST", "/sync", f"Bearer {evil}", {"board": bad})
    assert status == HTTPStatus.BAD_REQUEST and where in answer["error"]
    for path, count in (("/tickets", 2), ("/schedules", 1), ("/runs", 1), ("/projects", 1)):
        status, rows = h.handle("GET", path, f"Bearer {a}", {})
        assert status == 200 and len(rows) == count
    assert h.handle("GET", "/tickets/1", f"Bearer {a}", {})[0] == 200


def test_a_real_snapshot_is_accepted(tmp_path: Path) -> None:
    with Store(tmp_path / "b.db") as s:
        t = s.add("fix", project="shop", job="shop-ci", run_id="r_1").task
        s.comment(t.id, "go")
        s.add("no project")
        jobs = JobsResult((Job("shop-ci", repo="/x/shop"), Job("loose")), running=(Run("r_1"),))
        snap = hubsync.board(s, cast(Client, FakeClient(jobs)))
    assert hub.board_problem(json.loads(json.dumps(snap))) == ""


def test_connect_saves_a_private_file(tmp_path: Path) -> None:
    env = {"XDG_CONFIG_HOME": str(tmp_path)}
    with pytest.raises(ValueError, match="https"):
        hubsync.connect("http://hub.example", "wttr_m_x", env)
    with pytest.raises(ValueError, match="machine token"):
        hubsync.connect("https://hub.example", "wttr_a_x", env)
    path = hubsync.connect("https://hub.example/", "wttr_m_x", env)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert hubsync.connected(env) == {"url": "https://hub.example", "token": "wttr_m_x"}


def test_the_snapshot_has_no_logs(tmp_path: Path) -> None:
    with Store(tmp_path / "b.db") as s:
        t = s.add("fix", project="shop", job="shop-ci", run_id="r_1").task
        s.comment(t.id, "go")
        jobs = JobsResult(
            (Job("shop-ci", repo="/x/shop"), Job("shop-tickets"), Job("wttr-ask")),
            running=(Run("r_1", job="shop-ci", state="running"),),
        )
        snap = hubsync.board(s, cast(Client, FakeClient(jobs)))
    assert [x["name"] for x in snap["schedules"]] == ["shop-ci"]
    assert snap["tickets"][0]["comments"][0]["body"] == "go"
    assert snap["running"][0]["id"] == "r_1"
    assert "log" not in json.dumps(snap).lower().replace("blog", "")


def test_sync_sends_full_then_unchanged(tmp_path: Path) -> None:
    env = {"XDG_CONFIG_HOME": str(tmp_path)}
    with Store(tmp_path / "b.db") as s:
        s.add("fix", project="shop")
    sent: list[dict[str, Any]] = []
    clock = Clock()
    sync = hubsync.Sync(
        tmp_path / "b.db", cast(Client, FakeClient()), io.StringIO(), clock=clock,
        send=lambda url, token, body: sent.append(dict(body)), env=env,
    )  # fmt: skip
    assert sync.once() == "off"
    hubsync.connect("https://hub.example", "wttr_m_x", env)
    assert sync.once() == "full" and "board" in sent[-1]
    assert sync.once() == "unchanged" and sent[-1].get("unchanged") is True
    clock.t += hubsync.FULL_EVERY
    assert sync.once() == "full"

    def down(url: str, token: str, body: Any) -> None:
        raise urllib.error.URLError("refused")

    out = io.StringIO()
    sync.send, sync.out = down, out
    assert sync.once() == "failed" and sync.once() == "failed"
    assert out.getvalue().count("refused") == 1  # said once, not every 15 seconds


def test_end_to_end_machine_pushes_app_reads(tmp_path: Path, store: hub.HubStore) -> None:
    machine, app = store.add_token("machine", "home"), store.add_token("app", "web", ("read",))
    server = hub.serve(store, "127.0.0.1", 0, origins=("https://ui.example",))
    import threading

    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        env = {"XDG_CONFIG_HOME": str(tmp_path / "c")}
        with Store(tmp_path / "b.db") as s:
            s.add("from the machine", project="shop")
        hubsync.connect(base, machine, env)
        sync = hubsync.Sync(tmp_path / "b.db", cast(Client, FakeClient()), io.StringIO(), env=env)
        assert sync.once() == "full"

        def get(path: str, headers: dict[str, str]) -> tuple[int, Any, Any]:
            req = urllib.request.Request(base + path, headers=headers)  # noqa: S310
            try:
                with urllib.request.urlopen(req, timeout=5) as r:  # noqa: S310
                    body = r.read()
                    return r.status, r.headers, body
            except urllib.error.HTTPError as e:
                return e.code, e.headers, e.read()

        status, _, body = get("/tickets", {"Authorization": f"Bearer {app}"})
        assert status == 200 and json.loads(body)[0]["title"] == "from the machine"
        status, headers, page = get("/", {})
        assert status == 200 and b"<title>wttr</title>" in page
        assert "script-src 'self'" in headers["Content-Security-Policy"]
        _, headers, _ = get(
            "/status", {"Authorization": f"Bearer {app}", "Origin": "https://ui.example"}
        )
        assert headers["Access-Control-Allow-Origin"] == "https://ui.example"
        _, headers, _ = get(
            "/status", {"Authorization": f"Bearer {app}", "Origin": "https://evil.example"}
        )
        assert headers.get("Access-Control-Allow-Origin") is None
    finally:
        server.shutdown()
