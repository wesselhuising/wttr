from __future__ import annotations

import datetime as dt
import http.client
from concurrent.futures import Executor, Future
from typing import Any, Callable, TypeVar

from wttr.agentcron import (
    ActionResult,
    Job,
    JobDetail,
    JobsResult,
    LogResult,
    Run,
    RunsResult,
)
from wttr.storage import Task

T = TypeVar("T")
NOW = dt.datetime(2026, 12, 28, 12, 0, tzinfo=dt.timezone.utc)


def task(
    id: int,
    title: str = "",
    status: str = "inbox",
    *,
    job: str = "",
    project: str = "",
    run_id: str = "",
    seen: int = 1,
    body: str = "",
) -> Task:
    return Task(
        id=id,
        title=title or f"task {id}",
        body=body,
        status=status,
        project=project,
        job=job,
        run_id=run_id,
        seen=seen,
        created_at="2026-12-28T10:00:00+00:00",
        updated_at="2026-12-28T11:00:00+00:00",
    )


class InlineExecutor(Executor):
    """Runs submitted work at once, so controller tests need no threads."""

    def submit(self, fn: Callable[..., T], /, *args: Any, **kwargs: Any) -> Future[T]:
        future: Future[T] = Future()
        try:
            future.set_result(fn(*args, **kwargs))
        except Exception as exc:
            future.set_exception(exc)
        return future


class PendingExecutor(Executor):
    """Never finishes anything: a hanging agentcron."""

    def submit(self, fn: Callable[..., T], /, *args: Any, **kwargs: Any) -> Future[T]:
        return Future()


class FakeClient:
    def __init__(
        self,
        jobs: JobsResult | None = None,
        logs: dict[str, LogResult] | None = None,
        boom: bool = False,
    ) -> None:
        self.jobs = jobs or JobsResult(
            (Job("shop-ci", next_fire="2026-12-28T13:00:00Z", last_state="succeeded"),)
        )
        self.log_results = logs or {}
        self.boom = boom
        self.calls: list[str] = []
        self.run_list = RunsResult(
            (
                Run("r_2", job="shop-ci", state="running", started_at="2026-12-28T11:50:00Z"),
                Run("r_1", job="shop-ci", state="succeeded", exit_code="0"),
            )
        )

    def list_jobs(self) -> JobsResult:
        self.calls.append("ls")
        if self.boom:
            raise RuntimeError("client exploded")
        return self.jobs

    def logs(self, run_id: str) -> LogResult:
        self.calls.append(f"logs {run_id}")
        return self.log_results.get(run_id, LogResult(error="run not found"))

    def show(self, name: str) -> JobDetail:
        self.calls.append(f"show {name}")
        return JobDetail(name, schedule="0 9 * * *", next=("2026-12-29T09:00:00Z",))

    def draft_job(self, name: str, **settings: Any) -> tuple[str, str]:
        self.calls.append(f"draft {name}")
        args = "".join(f'"{a}", ' for a in settings.get("args", ()))
        return f'schedule = "0 9 1 1 *"\nrunner = "claude"\nargs = [{args}]\n', ""

    def run_now(self, name: str) -> ActionResult:
        self.calls.append(f"run {name}")
        return ActionResult(f"Started {name} (r_new, queued)")

    def set_paused(self, name: str, paused: bool) -> ActionResult:
        self.calls.append(f"{'pause' if paused else 'resume'} {name}")
        return ActionResult(f"{'Paused' if paused else 'Resumed'} {name}")

    def cancel(self, run_id: str) -> ActionResult:
        self.calls.append(f"cancel {run_id}")
        return ActionResult(error="agentcron cancel failed (exit 1): not running")

    def runs(self, job: str = "", limit: int = 100) -> RunsResult:
        self.calls.append(f"runs {job}".strip())
        return self.run_list


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def post_headers(port: int, path: str, length: str, auth: str = "") -> int:
    """The answer to a POST whose body never comes: a server that waits for it times out."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.putrequest("POST", path)
        conn.putheader("Content-Length", length)
        if auth:
            conn.putheader("Authorization", auth)
        conn.endheaders()
        return conn.getresponse().status
    finally:
        conn.close()
