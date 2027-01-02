from __future__ import annotations

import json
import socketserver
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest

from wttr import api
from wttr.agentcron import Client, Job, JobsResult, LogResult, Run
from wttr.app import RELOAD_EVERY, Controller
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


def test_log_tail_over_http_and_from_an_older_server(
    server: tuple[Http, FakeClient, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    http, fake, _ = server
    client = RemoteClient(http)
    text = "a\n\x1b[2Jb\nc"
    fake.log_results["r_1"] = LogResult(text=text)
    first = client.log_tail("r_1")
    assert (first.text, first.partial, first.restart) == ("a\nb\n", "c", True)
    fake.log_results["r_1"] = LogResult(text=text + "d\ne\n")
    more = client.log_tail("r_1", first.offset)
    assert (more.text, more.partial, more.restart) == ("cd\ne\n", "", False)
    assert client.log_tail("bad id").error  # refused by the server

    real = http.call  # a wttr serve from before since: it sends the whole log every time

    def old(method: str, path: str, body: Any = None) -> Any:
        data = real(method, path.split("?")[0], body)
        return {k: v for k, v in data.items() if k in ("id", "live", "text", "sections")}

    monkeypatch.setattr(http, "call", old)
    whole = client.log_tail("r_1")
    assert whole.text == "a\nb\ncd\ne\n" and whole.restart
    assert client.log_tail("r_1", whole.offset).text == ""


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
    c.handle("d")  # dd: delete the selected ticket, then bring it back
    c.handle("d")
    assert c.board.message.startswith("Deleted #2")
    c.handle("u")
    assert c.board.message == "Brought back #2"
    c.handle("S")  # start it: queued on the server, the runner started once
    c.poll()
    assert fake.calls.count("run shop-tickets") == 1
    with Store(db) as local:
        task = local.get(2)
        assert task is not None and task.status == "todo" and task.agent == "queued"


def test_a_remote_board_reloads_every_time(server: tuple[Http, FakeClient, Path]) -> None:
    http, _, db = server
    c = board(http)
    with Store(db) as local:  # the API has no change counter: every periodic reload reads
        local.add("filed on the server")
    clock = cast(Clock, c._clock)
    clock.t += RELOAD_EVERY
    c.tick()
    assert "filed on the server" in [t.title for t in c.board.tasks]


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


def test_comment_counts_come_with_the_same_tickets_call(
    server: tuple[Http, FakeClient, Path],
) -> None:
    http, _, _ = server
    paths: list[str] = []
    real = http.call

    def call(method: str, path: str, body: Any = None) -> Any:
        paths.append(f"{method} {path}")
        return real(method, path, body)

    http.call = call  # type: ignore[method-assign]
    store = RemoteStore(http)
    c = board(http)  # its first reload: one /tickets for the tickets and their counts
    assert paths.count("GET /tickets") == 1
    c.store.comment(2, "hi")
    c.reload()
    assert paths.count("GET /tickets") == 2 and c.board.comment_counts == {1: 0, 2: 1}
    # Anything in between (here a comment) means the counts are fetched again, fresh.
    store.tasks()
    store.comment(1, "also")
    assert store.comment_counts() == {1: 1, 2: 1}
    assert store.comment_counts() == {1: 1, 2: 1}  # used once, then fetched
    assert paths.count("GET /tickets") == 5


class CutOff(socketserver.BaseRequestHandler):
    """Promises a long body and closes halfway: a dropped connection."""

    def handle(self) -> None:
        self.request.recv(65536)
        self.request.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n[{"id": 1')


def test_a_response_cut_off_midway_is_an_error_not_a_crash() -> None:
    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), CutOff)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        http = Http(f"http://127.0.0.1:{srv.server_address[1]}", "tok")
        store = RemoteStore(http)
        with pytest.raises(RemoteError, match="did not answer"):
            store.tasks()
        assert store.questions() == [] and store.get(1) is None and store.comments(1) == []
        assert RemoteClient(http).list_jobs().error
        c = board(http)  # the board starts and says so instead of crashing
        assert c.board.message.startswith("Tickets unavailable")
        c.tick()
    finally:
        srv.shutdown()
        srv.server_close()


def test_opening_a_ticket_fetches_it_once(server: tuple[Http, FakeClient, Path]) -> None:
    http, _, _ = server
    paths: list[str] = []
    real = http.call

    def call(method: str, path: str, body: Any = None) -> Any:
        paths.append(f"{method} {path}")
        return real(method, path, body)

    http.call = call  # type: ignore[method-assign]
    c = board(http)
    c.handle("enter")
    assert paths.count("GET /tickets/2") == 1
    assert c.board.pager is not None and c.board.pager.task_id == 2
    c.store.comment(2, "new")  # a request in between: the next look fetches again
    assert [x.body for x in c.store.comments(2)] == ["new"]
    assert paths.count("GET /tickets/2") == 2
