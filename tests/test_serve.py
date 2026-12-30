from __future__ import annotations

import io
import json
import plistlib
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

from wttr.agentcron import Job, JobsResult, LogResult
from wttr.serve import (
    KICK_AGAIN,
    Service,
    install,
    launchd_plist,
    service_alive,
    systemd_unit,
    uninstall,
)
from wttr.storage import Store

from helpers import Clock, FakeClient, InlineExecutor


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    with Store(tmp_path / "board.db") as s:
        yield s


RESULT = json.dumps({"type": "result", "result": "Forty-two."})


def service(store: Store, client: FakeClient, clock: Clock | None = None) -> Service:
    return Service(store, client, out=io.StringIO(), clock=clock or Clock())  # type: ignore[arg-type]


def test_starts_the_runner_of_a_project_with_queued_tickets(store: Store) -> None:
    store.start(store.add("fix", project="shop").task.id)
    client = FakeClient(JobsResult((Job("shop-tickets", last_state="succeeded"),)))
    clock = Clock()
    s = service(store, client, clock)
    s.round()
    s.round()  # within KICK_AGAIN: not started twice
    assert client.calls.count("run shop-tickets") == 1
    clock.t += KICK_AGAIN
    s.round()
    assert client.calls.count("run shop-tickets") == 2


def test_leaves_busy_failed_and_paused_runners_alone(store: Store) -> None:
    for project in ("a", "b", "c"):
        store.start(store.add("fix", project=project).task.id)
    jobs = JobsResult(
        (
            Job("a-tickets", last_state="running"),
            Job("b-tickets", last_state="failed"),
            Job("c-tickets", paused=True),
        )
    )
    client = FakeClient(jobs)
    service(store, client).round()
    assert not [c for c in client.calls if c.startswith("run")]


def test_starts_wttr_ask_and_keeps_its_answer(store: Store) -> None:
    q = store.ask("what runs today?")
    ask_job = Job("wttr-ask", "0 0 31 2 *", last_state="succeeded")
    client = FakeClient(JobsResult((ask_job,)))
    s = service(store, client)
    s.round()
    assert "run wttr-ask" in client.calls
    store.claim_question("r_ask1")
    client.jobs = JobsResult((Job("wttr-ask", last_state="succeeded", last_run_id="r_ask1"),))
    client.log_results = {"r_ask1": LogResult(text=RESULT)}
    s.round()
    answered = store.questions()[-1]
    assert answered.id == q.id and answered.state == "answered" and answered.answer == "Forty-two."


def test_heartbeat(tmp_path: Path, store: Store) -> None:
    env = {"XDG_DATA_HOME": str(tmp_path)}
    from wttr.serve import heartbeat_path

    beat = heartbeat_path(env)
    assert not service_alive(env)
    s = Service(store, FakeClient(), out=io.StringIO(), beat=beat)  # type: ignore[arg-type]
    s.round()
    assert service_alive(env)
    assert not service_alive(env, now=lambda: json.loads(beat.read_text())["at"] + 1000)


def test_a_failing_round_does_not_stop_it(store: Store) -> None:
    out = io.StringIO()
    s = Service(store, FakeClient(boom=True), out=out)  # type: ignore[arg-type]
    s.run(rounds=2, sleep=lambda _: None)
    assert out.getvalue().count("round failed: client exploded") == 2


def test_unit_files_keep_the_path() -> None:
    plist = plistlib.loads(launchd_plist(["/bin/wttr", "serve"], "/opt/bin:/usr/bin", Path("/l")))
    assert plist["ProgramArguments"] == ["/bin/wttr", "serve"] and plist["KeepAlive"] is True
    assert plist["EnvironmentVariables"] == {"PATH": "/opt/bin:/usr/bin"}
    unit = systemd_unit(["/bin/wttr", "serve"], "/opt/bin")
    assert 'ExecStart="/bin/wttr" "serve"' in unit and 'Environment="PATH=/opt/bin"' in unit


def test_install_and_uninstall_on_macos(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    env = {"PATH": "/x", "XDG_DATA_HOME": str(tmp_path / "d")}
    out = io.StringIO()
    assert install(out, run, "darwin", tmp_path, env) == 0
    plist = tmp_path / "Library/LaunchAgents/wttr.serve.plist"
    assert plist.is_file() and calls[-1][:2] == ["launchctl", "bootstrap"]
    assert uninstall(out, run, "darwin", tmp_path) == 0
    assert not plist.exists()


def test_board_leaves_starts_to_the_service(store: Store) -> None:
    from wttr.app import Controller

    store.start(store.add("fix", project="shop").task.id)
    client = FakeClient(JobsResult((Job("shop-tickets", last_state="succeeded"),)))
    kwargs = {"executor": InlineExecutor(), "clock": Clock()}
    c = Controller(store, client, service=lambda: True, **kwargs)  # type: ignore[arg-type]
    c.request_jobs()
    c.poll()
    assert "ls" in client.calls and "run shop-tickets" not in client.calls
    c = Controller(store, client, service=lambda: False, **kwargs)  # type: ignore[arg-type]
    c.request_jobs()
    c.poll()
    assert "run shop-tickets" in client.calls
