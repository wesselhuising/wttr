from __future__ import annotations

import json
import threading
import urllib.error
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import cast

import pytest

from wttr import api, hubsync
from wttr.agentcron import Client, Job, JobsResult, LogResult, Run
from wttr.app import Controller
from wttr.remote import Http, RemoteClient, RemoteError, RemoteStore, connect, local_only
from wttr.storage import Store

from helpers import Clock, FakeClient, InlineExecutor

EVENTS = json.dumps({"type": "result", "result": "Done."})


@pytest.fixture
def server(tmp_path: Path) -> Iterator[tuple[Http, FakeClient, Path]]:
    db = tmp_path / "board.db"
    with Store(db) as s:
        s.add("older", project="shop", job="shop-ci", run_id="r_1")
        s.add("newer", body="details", project="shop", job="shop-ci")
    jobs = JobsResult(
        (
            Job("shop-ci", "0 9 * * *", repo="/x/shop", last_state="running", last_run_id="r_2"),
            Job("shop-tickets", "0 0 31 2 *", repo="/x/shop", last_state="succeeded"),
        ),
        running=(Run("r_2", job="shop-ci", state="running", started_at="2026-12-30T10:00:00Z"),),
    )
    client = FakeClient(jobs, logs={"r_1": LogResult(text=EVENTS)})
    srv = api.start(api.Api(db, cast(Client, client)), "tok", 0)
    try:
        yield Http(f"http://127.0.0.1:{srv.server_address[1]}", "tok"), client, db
    finally:
        srv.shutdown()


def test_store_calls_over_http(server: tuple[Http, FakeClient, Path]) -> None:
    http, _, db = server
    store = RemoteStore(http)
    assert [t.title for t in store.tasks()] == ["newer", "older"]
    assert [t.title for t in store.tasks(job="shop-ci", status="inbox")] == ["newer", "older"]
    added = store.add("third", project="shop")
    assert added.created and store.add("third", project="shop").task.seen == 2
    store.comment(added.task.id, "go")
    assert [c.body for c in store.comments(added.task.id)] == ["go"]
    assert store.comment_counts()[added.task.id] == 1
    assert [s.run_id for s in store.sightings(1)] == ["r_1"]
    assert store.move(1, "done").status == "done"
    kept = store.snapshot(added.task.id)
    assert kept is not None and store.delete(added.task.id) and not store.delete(added.task.id)
    back = store.restore(kept)
    assert back.id == added.task.id and [c.body for c in store.comments(back.id)] == ["go"]
    assert store.start(2).agent == "queued"
    store.ask("why?")
    assert store.open_questions() == 1 and store.questions()[0].question == "why?"
    assert store.get(99) is None and store.snapshot(99) is None
    with Store(db) as local:
        assert local.get(back.id) is not None  # it really is on the server


def test_client_calls_over_http(server: tuple[Http, FakeClient, Path]) -> None:
    http, fake, _ = server
    client = RemoteClient(http)
    jobs = client.list_jobs()
    assert [j.name for j in jobs.jobs] == ["shop-ci", "shop-tickets"]
    assert jobs.running[0].id == "r_2" and jobs.run("r_2") is not None
    assert client.logs("r_1").text == EVENTS and client.logs("r_9").error
    assert client.show("shop-ci").next == ("2026-12-29T09:00:00Z",)
    assert [r.id for r in client.runs("shop-ci").runs] == ["r_2", "r_1"]
    assert client.run_now("shop-ci").message.startswith("Started shop-ci")
    assert client.set_paused("shop-ci", True).message == "Paused shop-ci"
    assert "not running" in client.cancel("r_2").error
    assert client.draft_job("x")[1].startswith("not over --remote")
    assert fake.calls[-3:] == ["run shop-ci", "pause shop-ci", "cancel r_2"]


def test_unreachable_server_gives_errors_not_crashes() -> None:
    http = Http("http://127.0.0.1:9", "tok")
    assert "did not answer" in RemoteClient(http).list_jobs().error
    assert RemoteStore(http).questions() == []
    with pytest.raises(RemoteError):
        RemoteStore(http).tasks()


def test_wrong_token_is_refused(server: tuple[Http, FakeClient, Path]) -> None:
    http, _, _ = server
    with pytest.raises(RemoteError, match="wrong token"):
        RemoteStore(Http(http.base, "nope")).tasks()


@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
def test_a_redirect_never_gets_the_token(code: int) -> None:
    seen: list[str] = []

    class Elsewhere(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen.append(self.headers.get("Authorization", ""))
            self.send_response(200)
            self.end_headers()

        do_POST = do_GET

        def log_message(self, *_: object) -> None:
            pass

    elsewhere = ThreadingHTTPServer(("127.0.0.1", 0), Elsewhere)

    class Redirects(Elsewhere):
        def do_GET(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(code)
            self.send_header("Location", f"http://localhost:{elsewhere.server_address[1]}/")
            self.end_headers()

        do_POST = do_GET

    configured = ThreadingHTTPServer(("127.0.0.1", 0), Redirects)
    servers = (elsewhere, configured)
    for srv in servers:
        threading.Thread(target=srv.serve_forever, args=(0.05,), daemon=True).start()
    base = f"http://127.0.0.1:{configured.server_address[1]}"
    try:
        with pytest.raises(RemoteError, match=r"redirect|HTTP 308"):
            RemoteStore(Http(base, "tok")).tasks()
        with pytest.raises(urllib.error.URLError):
            hubsync.post(base, "wttr_m_x", {"unchanged": True})
    finally:
        for srv in servers:
            srv.shutdown()
            srv.server_close()
    assert seen == []


def board(http: Http) -> Controller:
    return Controller(
        cast(Store, RemoteStore(http)),
        cast(Client, RemoteClient(http)),
        executor=InlineExecutor(),
        clock=Clock(),
        service=lambda: True,
        editor=local_only,
        drafter=local_only,
        repairer=local_only,
    )


def test_the_board_works_over_the_api(server: tuple[Http, FakeClient, Path]) -> None:
    http, fake, db = server
    c = board(http)
    c.request_jobs()
    c.poll()
    assert [t.title for t in c.board.tasks] == ["newer", "older"]
    assert c.board.jobs is not None and c.board.jobs.get("shop-ci") is not None
    c.handle("x")  # delete the selected ticket, then bring it back
    assert c.board.message.startswith("Deleted #2")
    c.handle("u")
    assert c.board.message == "Brought back #2"
    c.handle("S")  # start it: queued on the server, the runner started once
    c.poll()
    assert fake.calls.count("run shop-tickets") == 1
    with Store(db) as local:
        task = local.get(2)
        assert task is not None and task.status == "todo" and task.agent == "queued"


def test_a_board_that_loses_its_server_keeps_running(server: tuple[Http, FakeClient, Path]) -> None:
    http, _, _ = server
    c = board(http)
    shown = list(c.board.tasks)
    c.store.http = Http("http://127.0.0.1:9", "tok")  # type: ignore[attr-defined]
    c.reload()
    assert c.board.tasks == shown and c.board.message.startswith("Tickets unavailable")


def test_connect_needs_a_token_for_urls() -> None:
    with pytest.raises(RemoteError, match="WTTR_TOKEN"):
        connect("http://server:7341", env={})
    conn = connect("http://server:7341", env={"WTTR_TOKEN": "t"})
    assert conn.http.base == "http://server:7341" and conn.tunnel is None
    with pytest.raises(RemoteError, match="not an SSH host"):
        connect("-oProxyCommand=evil", env={})


def test_local_uses_this_machines_api_only_while_the_service_runs(tmp_path: Path) -> None:
    from wttr.remote import local
    from wttr.serve import heartbeat_path

    env = {"XDG_DATA_HOME": str(tmp_path / "d"), "XDG_CONFIG_HOME": str(tmp_path / "c")}
    assert local(env) is None
    token = api.token(env)
    assert local(env) is None  # a token, but no service
    beat = heartbeat_path(env)
    beat.parent.mkdir(parents=True)
    beat.write_text(json.dumps({"pid": 1, "at": __import__("time").time()}))
    http = local(env)
    assert http is not None and http.base == "http://127.0.0.1:7341"
    assert http._token == token


def test_local_api_client_drafts_jobs_locally(monkeypatch: pytest.MonkeyPatch) -> None:
    from wttr.remote import LocalApiClient

    monkeypatch.setattr(Client, "draft_job", lambda self, name, **kw: (f"drafted {name}", ""))
    assert LocalApiClient(Http("http://127.0.0.1:9", "t")).draft_job("wttr-ask") == (
        "drafted wttr-ask",
        "",
    )
