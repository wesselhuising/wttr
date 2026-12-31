from __future__ import annotations

import io
import json
import os
import random
import stat
import urllib.error
import urllib.request
from collections.abc import Iterator
from dataclasses import asdict
from http import HTTPStatus
from pathlib import Path
from typing import Any, cast

import pytest

from wttr import hub, hubsync, storage
from wttr.agentcron import Client, Job, JobsResult, Run
from wttr.board import is_hidden
from wttr.storage import Store

from helpers import Clock, FakeClient

BOARD = {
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


def old_board(store: Store, client: Client) -> dict[str, Any]:
    """hubsync.board() as it was before 0.11.1: every task, then 2 queries per kept ticket."""
    tickets = store.tasks()
    done = [t for t in tickets if t.status == "done"][: hubsync.DONE_KEPT]
    kept = [t for t in tickets if t.status != "done"] + done
    jobs = client.list_jobs()
    return {
        "tickets": [
            {
                **asdict(t),
                "comments": [asdict(c) for c in store.comments(t.id)],
                "sightings": [asdict(s) for s in store.sightings(t.id)],
            }
            for t in kept
        ],
        "schedules": [
            {**asdict(j), "project": j.project, "short": j.short}
            for j in jobs.jobs
            if not is_hidden(j.name)
        ],
        "running": [asdict(r) for r in jobs.running],
        "agentcron_error": jobs.error,
    }


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_snapshot_is_byte_identical_to_the_old_one(
    tmp_path: Path, seed: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(storage, "IDS_PER_QUERY", 7)  # many chunks
    rnd = random.Random(seed)  # noqa: S311 - test data
    stamps = [f"2026-01-0{d}T00:00:00+00:00" for d in range(1, 6)]  # few: ties on purpose
    with Store(tmp_path / "b.db") as s:
        db = s._db
        for i in range(1, 400):
            status = rnd.choice(["inbox", "todo", "doing", "done", "done", "done"])
            db.execute(
                "INSERT INTO tasks (id, title, body, status, project, job, run_id, seen,"
                " created_at, updated_at, agent, until) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (i, f"t{i} \u00e9\U0001f600", "b" * rnd.randint(0, 9), status, rnd.choice("ab"),
                 "j", f"r{i}", 1, rnd.choice(stamps), rnd.choice(stamps), "", ""),
            )  # fmt: skip
            for k in range(rnd.choice([0, 0, 1, 3, 12])):
                db.execute(
                    "INSERT INTO comments (task_id, author, body, run_id, created_at)"
                    " VALUES (?,?,?,?,?)",
                    (i, rnd.choice(["you", "worker"]), f"c{k}", "", rnd.choice(stamps)),
                )
            for k in range(rnd.randint(0, 4)):
                db.execute(
                    "INSERT INTO sightings (task_id, job, run_id, seen_at) VALUES (?,?,?,?)",
                    (i, "j", f"r{i}-{k}", rnd.choice(stamps)),
                )
        jobs = JobsResult(
            (Job("shop-ci", repo="/x/shop"), Job("wttr-ask")),
            running=(Run("r_1", job="shop-ci", state="running"),),
        )
        client = cast(Client, FakeClient(jobs))
        old, new = old_board(s, client), hubsync.board(s, client)
    assert len(new["tickets"]) > hubsync.DONE_KEPT  # open ones and the newest done ones
    assert json.dumps(new, sort_keys=True) == json.dumps(old, sort_keys=True)
    assert json.dumps(new) == json.dumps(old)  # key order too


def test_a_board_too_big_for_the_hub_is_said_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert hubsync.HUB_LIMIT == hub.MAX_SYNC
    env = {"XDG_CONFIG_HOME": str(tmp_path)}
    hubsync.connect("https://hub.example", "wttr_m_x", env)
    with Store(tmp_path / "b.db") as s:
        s.add("fix", "x" * 5000, project="shop")
    sent: list[Any] = []
    out = io.StringIO()
    sync = hubsync.Sync(
        tmp_path / "b.db", cast(Client, FakeClient()), out,
        send=lambda url, token, body: sent.append(body), env=env,
    )  # fmt: skip
    monkeypatch.setattr(hubsync, "HUB_LIMIT", 4096)
    assert sync.once() == "failed" and sync.once() == "failed"
    assert not sent
    assert out.getvalue().count("over the hub's") == 1
    monkeypatch.setattr(hubsync, "HUB_LIMIT", hub.MAX_SYNC)
    assert sync.once() == "full" and len(sent) == 1
    assert "syncing again" in out.getvalue()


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
