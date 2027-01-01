"""Runs that failed because the API was unreachable: tried again with backoff."""

from __future__ import annotations

import io
import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from wttr.agentcron import Job, JobsResult, LogResult
from wttr.retry import MAX_TRIES, delay, reason
from wttr.serve import Service
from wttr.storage import Store

from helpers import Clock, FakeClient

SSL = json.dumps({"type": "result", "is_error": True, "result": (
    "API Error: Unable to connect to API: SSL certificate verification failed "
    "(UNABLE_TO_GET_ISSUER_CERT_LOCALLY). The certificates the server sent don't lead to a "
    "trusted authority.")})  # fmt: skip


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    with Store(tmp_path / "board.db") as s:
        yield s


def test_reason_knows_a_network_failure_from_a_real_one() -> None:
    assert reason("...\n" + SSL).startswith("API Error: Unable to connect to API: SSL")
    assert "overloaded" in reason('{"result":"API Error: 529 {\\"type\\":\\"overloaded_error\\"}"}')
    assert reason("Error: connect ECONNRESET 1.2.3.4:443")
    assert reason("make: *** [test] Error 2\nFAILED tests/test_x.py") == ""
    assert reason("") == ""


def test_backoff() -> None:
    assert [delay(n) / 60 for n in (1, 2, 3, 4)] == [1, 2, 4, 8]
    assert delay(20) == 3600  # never more than an hour apart


def failing(run: str) -> FakeClient:
    job = Job("shop-tickets", schedule="0 0 31 2 *", last_state="failed", last_run_id=run)
    return FakeClient(JobsResult((job,)), logs={run: LogResult(text=SSL)})


def test_a_network_failure_is_tried_again_and_its_ticket_queued(
    store: Store, tmp_path: Path
) -> None:
    task = store.add("fix the login", project="shop").task
    store.start(task.id)
    store.claim(project="shop", job="shop-tickets", run_id="r_1")  # the run that then failed
    client, clock = failing("r_1"), Clock()
    state = tmp_path / "retries.json"
    s = Service(store, client, out=io.StringIO(), clock=clock, retries_file=state)  # type: ignore[arg-type]
    s.round()
    ticket = store.get(task.id)
    assert ticket is not None and (ticket.status, ticket.agent) == ("todo", "queued")
    assert "wttr tries again at" in store.comments(task.id)[-1].body
    assert "run shop-tickets" not in client.calls  # not at once: after a minute
    clock.t += 61
    s.round()
    assert client.calls.count("run shop-tickets") == 1
    s.round()
    clock.t += 600
    s.round()
    assert client.calls.count("run shop-tickets") == 1  # once per failed run
    # It failed again (a new run): the next try waits twice as long.
    client.jobs = failing("r_2").jobs
    client.log_results["r_2"] = LogResult(text=SSL)
    s.round()
    assert s.retries["shop-tickets"].attempt == 2
    assert s.retries["shop-tickets"].due == clock.t + 120
    # Kept across a restart of wttr serve.
    again = Service(store, client, out=io.StringIO(), clock=clock, retries_file=state)  # type: ignore[arg-type]
    assert again.retries["shop-tickets"].attempt == 2
    # A good run ends the chain.
    client.jobs = JobsResult((Job("shop-tickets", last_state="succeeded", last_run_id="r_3"),))
    s.round()
    assert "shop-tickets" not in s.retries


def test_a_real_failure_hands_the_ticket_back_instead_of_leaving_it_working(
    store: Store,
) -> None:
    task = store.add("fix the login", project="shop").task
    store.start(task.id)
    store.claim(project="shop", job="shop-tickets", run_id="r_1")
    job = Job("shop-tickets", schedule="0 0 31 2 *", last_state="failed", last_run_id="r_1")
    client = FakeClient(JobsResult((job,)), logs={"r_1": LogResult(text="Error: tests fail")})
    s = Service(store, client, out=io.StringIO(), clock=Clock())  # type: ignore[arg-type]
    s.round()
    s.round()
    ticket = store.get(task.id)
    assert ticket is not None and (ticket.status, ticket.agent) == ("inbox", "waiting")
    assert "S starts it again" in store.comments(task.id)[-1].body
    assert "run shop-tickets" not in client.calls


def test_it_gives_up_after_max_tries(store: Store) -> None:
    client, clock = failing("r_0"), Clock()
    s = Service(store, client, out=io.StringIO(), clock=clock)  # type: ignore[arg-type]
    for n in range(MAX_TRIES + 1):
        run = f"r_{n}"
        client.jobs = failing(run).jobs
        client.log_results[run] = LogResult(text=SSL)
        s.round()
        clock.t += 3601
        s.round()
    assert s.retries["shop-tickets"].gave_up
    assert client.calls.count("run shop-tickets") == MAX_TRIES


def test_a_question_whose_run_could_not_reach_the_api_is_asked_again(store: Store) -> None:
    q = store.ask("what failed?")
    store.claim_question("r_1")
    job = Job("wttr-ask", schedule="0 0 31 2 *", last_state="failed", last_run_id="r_1")
    client = FakeClient(JobsResult((job,)), logs={"r_1": LogResult(text=SSL)})
    Service(store, client, out=io.StringIO(), clock=Clock()).round()  # type: ignore[arg-type]
    [again] = store.questions()
    assert again.id == q.id and again.state == "queued"
