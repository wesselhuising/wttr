from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from wttr.agentcron import MAX_OUTPUT, Client, parse_jobs, parse_show, tail_of

# Captured from `agentcron ls --json` on agentcron v0.1.0.
REAL_LS = (
    '[{"status":"active","name":"probe","job":{"name":"probe","schedule":"every 1h",'
    '"timezone":"","runner":"command","prompt":"unused","repo":"/tmp/repo","args":[],'
    '"command":["sh"],"timeout":"30m","memory":false,"catchup":"one","created_by":"cli"},'
    '"state":{"name":"probe","paused":false,"approved":true,"next_fire":"2026-12-28T14:03:10Z",'
    '"last_run_id":"r_20261228T130310Z_J3R3UPIU","updated_at":"2026-12-28T13:03:10Z",'
    '"anchor_at":"2026-12-28T13:03:10Z","orphaned":false},"last_state":"succeeded"}]'
)


class FakeRun:
    def __init__(self, *, stdout: str = "", stderr: str = "", code: int = 0, exc: Any = None):
        self.stdout, self.stderr, self.code, self.exc = stdout, stderr, code, exc
        self.calls: list[list[str]] = []
        self.kwargs: list[dict[str, Any]] = []

    def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(args)
        self.kwargs.append(kwargs)
        if self.exc is not None:
            raise self.exc
        return subprocess.CompletedProcess(args, self.code, self.stdout, self.stderr)


def client(run: FakeRun) -> Client:
    return Client("agentcron", run=run, which=lambda name: f"/bin/{name}")


def test_parses_real_output() -> None:
    result = client(FakeRun(stdout=REAL_LS)).list_jobs()
    assert result.error == ""
    (job,) = result.jobs
    assert job.name == "probe"
    assert job.schedule == "every 1h"
    assert job.next_fire == "2026-12-28T14:03:10Z"
    assert job.last_state == "succeeded"
    assert job.last_run_id == "r_20261228T130310Z_J3R3UPIU"
    assert not job.paused
    assert result.get("probe") == job
    assert result.get("nope") is None


def test_uses_argument_list_without_shell() -> None:
    run = FakeRun(stdout="[]")
    client(run).list_jobs()
    assert run.calls == [["/bin/agentcron", "ls", "--json"]]
    assert "shell" not in run.kwargs[0]
    assert run.kwargs[0]["timeout"] == 5.0
    assert run.kwargs[0]["stdin"] == subprocess.DEVNULL


def test_missing_binary() -> None:
    result = Client("agentcron", which=lambda _: None).list_jobs()
    assert result.jobs == ()
    assert "not installed" in result.error


def test_binary_override_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WTTR_AGENTCRON", "/opt/ac")
    assert Client().binary == "/opt/ac"


@pytest.mark.parametrize(
    ("run", "message"),
    [
        (FakeRun(exc=subprocess.TimeoutExpired(["x"], 5)), "did not answer within 5s"),
        (FakeRun(exc=PermissionError(13, "Permission denied")), "Permission denied"),
        (FakeRun(code=2, stderr="\n\x1b[31mboom\x1b[0m\n"), "failed (exit 2): boom"),
        (FakeRun(code=1), "failed (exit 1)"),
        (FakeRun(stdout="not json"), "did not return JSON"),
        (FakeRun(stdout='{"a": 1}'), "unexpected shape"),
    ],
)
def test_failures_become_messages(run: FakeRun, message: str) -> None:
    result = client(run).list_jobs()
    assert result.jobs == ()
    assert message in result.error
    assert "\x1b" not in result.error


def test_malformed_items_are_skipped_and_text_cleaned() -> None:
    raw = (
        '[1, "x", {"name": ""}, {"job": {"name": "from-spec"}},'
        ' {"name": "b\\u001b[2Jad", "state": {"paused": true, "next_fire": 5},'
        ' "last_state": "failed", "error": "bad\\u0007 thing"}]'
    )
    jobs = parse_jobs(raw).jobs
    assert [j.name for j in jobs] == ["bad", "from-spec"]
    assert jobs[0].paused
    assert jobs[0].next_fire == ""
    assert jobs[0].error == "bad thing"


def test_logs() -> None:
    run = FakeRun(stdout="hello\n\x1b[1mworld\x1b[0m\x07\n")
    result = client(run).logs("r_20261228T130310Z_J3R3UPIU")
    assert result.text == "hello\nworld\n"
    assert run.calls == [["/bin/agentcron", "logs", "r_20261228T130310Z_J3R3UPIU"]]


def test_logs_fall_back_to_stderr() -> None:
    class Run(FakeRun):
        def __call__(self, args: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
            self.calls.append(args)
            out = "from stderr" if "--stderr" in args else ""
            return subprocess.CompletedProcess(args, 0, out, "")

    run = Run()
    assert client(run).logs("r1").text == "from stderr"
    assert run.calls[1] == ["/bin/agentcron", "logs", "--stderr", "r1"]


def test_tail_of_gives_whole_new_lines_and_the_unfinished_one() -> None:
    raw = "one\ntwo\nthr"
    first = tail_of(raw)
    assert (first.text, first.partial, first.offset, first.restart) == (
        "one\ntwo\n",
        "thr",
        8,
        True,
    )
    raw += "ee\n\x1b[31mfour\x1b[0m\n"
    more = tail_of(raw, first.offset)
    assert (more.text, more.partial, more.restart) == ("three\nfour\n", "", False)
    assert tail_of(raw, more.offset).text == ""
    assert tail_of("short\n", 999).restart  # shorter than the offset: another log, start over


def test_a_long_log_keeps_its_end_and_says_it_was_cut() -> None:
    lines = [f'{{"type":"assistant","n":{i}}}' for i in range(200_000)]
    raw = "\n".join([*lines, '{"type":"result","result":"Final."}']) + "\n"
    assert len(raw) > MAX_OUTPUT
    run = FakeRun(stdout=raw)
    result = client(run).logs("r1")
    assert result.cut and result.text.endswith('{"type":"result","result":"Final."}\n')
    assert len(result.text) <= MAX_OUTPUT
    assert result.text.split("\n", 1)[0] in lines  # it starts at a whole line
    tail = client(run).log_tail("r1", 10)  # far behind: start over from the kept end
    assert tail.restart and tail.cut and tail.text == result.text


def test_ls_json_is_not_cut_at_the_log_cap() -> None:
    job = '{"name": "job-%d", "job": {"name": "job-%d", "prompt": "%s"}}'
    raw = "[" + ",".join(job % (i, i, "x" * 10_000) for i in range(400)) + "]"
    assert len(raw) > 3_200_000
    result = client(FakeRun(stdout=raw)).list_jobs()
    assert not result.error and len(result.jobs) == 400


def test_log_tail_calls_agentcron_once_and_falls_back_to_stderr() -> None:
    run = FakeRun(stdout="a\nb\n")
    tail = client(run).log_tail("r1", 2)
    assert tail.text == "b\n" and tail.offset == 4
    assert run.calls == [["/bin/agentcron", "logs", "r1"]]
    assert "not a valid run id" in client(run).log_tail("--x").error

    class Run(FakeRun):
        def __call__(self, args: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
            out = "oops" if "--stderr" in args else ""
            return subprocess.CompletedProcess(args, 0, out, "")

    empty = client(Run()).log_tail("r1", 0)
    assert (empty.text, empty.offset, empty.restart) == ("oops", 0, True)


@pytest.mark.parametrize("bad", ["", "--help", "-x", "a b", "r1;rm -rf /", "$(id)", "x" * 200])
def test_logs_reject_odd_run_ids_without_calling(bad: str) -> None:
    run = FakeRun()
    assert "not a valid run id" in client(run).logs(bad).error
    assert run.calls == []


def test_logs_failure() -> None:
    result = client(FakeRun(code=2, stderr="agentcron: run not found: r9")).logs("r9")
    assert result.text == ""
    assert "run not found" in result.error


# Real processes: a fake agentcron that is slow, or prints its arguments.


def _script(tmp_path: Path, body: str) -> str:
    path = tmp_path / "agentcron"
    path.write_text(f"#!{sys.executable}\nimport sys, time\n{body}\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


@pytest.mark.skipif(os.name != "posix", reason="needs a shebang script")
def test_real_slow_agentcron_times_out(tmp_path: Path) -> None:
    binary = _script(tmp_path, "time.sleep(10)")
    result = Client(binary, timeout=0.5).list_jobs()
    assert "did not answer" in result.error


@pytest.mark.skipif(os.name != "posix", reason="needs a shebang script")
def test_real_agentcron_process(tmp_path: Path) -> None:
    binary = _script(tmp_path, f"print({REAL_LS!r})")
    assert [j.name for j in Client(binary).list_jobs().jobs] == ["probe"]


def test_removed_jobs_are_hidden() -> None:
    # What `agentcron ls --json` shows after `agentcron rm` (v0.1.0): no "job" key.
    raw = (
        '[{"status": "orphaned", "name": "gone", "state": {"name": "gone", "orphaned": true}},'
        ' {"status": "active", "name": "flagged", "state": {"orphaned": true}},'
        ' {"status": "active", "name": "kept", "state": {"orphaned": false}}]'
    )
    assert [j.name for j in parse_jobs(raw).jobs] == ["kept"]


# Captured from `agentcron show probe --json` and `agentcron run probe --json` on v0.1.0.
REAL_SHOW = (
    '{"status":"active","job":{"name":"probe","schedule":"every 1h","timezone":"",'
    '"runner":"command","prompt":"unused","repo":"/tmp/repo","args":[],"command":["sh"],'
    '"timeout":"30m","memory":false,"catchup":"one","created_by":"cli"},"state":{"name":"probe",'
    '"paused":false,"approved":true,"next_fire":"2026-12-28T14:03:10Z",'
    '"last_run_id":"r_20261228T130310Z_J3R3UPIU","orphaned":false},'
    '"next":["2026-12-29T08:03:10Z","2026-12-29T09:03:10Z"],"runs":[{"id":'
    '"r_20261228T130310Z_J3R3UPIU","job":"probe","trigger":"manual","scheduled_for":'
    '"2026-12-28T13:03:10.421084Z","state":"succeeded","pid":74760,"exit_code":0,'
    '"started_at":"2026-12-28T13:03:10.587456Z","ended_at":"2026-12-28T13:03:10.786977Z",'
    '"worktree":"/tmp/w","kept":false,"error":""}]}'
)
REAL_RUN = (
    '{"id":"r_20261229T073500Z_2NU5L24D","job":"probe","trigger":"manual","scheduled_for":'
    '"2026-12-29T07:35:00.046231Z","state":"queued","pid":null,"exit_code":null,'
    '"started_at":null,"ended_at":null,"worktree":"","kept":false,"error":""}'
)


def test_show_parses_real_output() -> None:
    run = FakeRun(stdout=REAL_SHOW)
    detail = client(run).show("probe")
    assert run.calls == [["/bin/agentcron", "show", "probe", "--json"]]
    assert detail.error == "" and detail.schedule == "every 1h" and detail.catchup == "one"
    assert detail.next == ("2026-12-29T08:03:10Z", "2026-12-29T09:03:10Z")
    (only,) = detail.runs
    assert only.state == "succeeded" and only.exit_code == "0" and only.trigger == "manual"
    assert detail.last_run_id == only.id


def test_show_survives_odd_output() -> None:
    assert parse_show("x", "nope").error
    assert parse_show("x", "[]").error
    odd = parse_show(
        "x", '{"job":3,"next":"soon","runs":[1,{"id":"-rf"},{"id":"r_ok","exit_code":true}]}'
    )
    assert odd.name == "x" and odd.next == ()
    assert [r.id for r in odd.runs] == ["r_ok"] and odd.runs[0].exit_code == ""


def test_run_now_queues_for_the_service() -> None:
    run = FakeRun(stdout=REAL_RUN)
    result = client(run).run_now("probe")
    assert run.calls == [["/bin/agentcron", "run", "probe", "--json"]]  # no --now: never blocks
    assert result.message == "Started probe (r_20261229T073500Z_2NU5L24D, queued)"
    assert client(FakeRun(stdout="not json")).run_now("probe").message == "Started probe"


def test_pause_resume_and_cancel() -> None:
    run = FakeRun(stdout="")
    c = client(run)
    assert c.set_paused("probe", True).message == "Paused probe"
    assert c.set_paused("probe", False).message == "Resumed probe"
    assert c.cancel("r_1").message == "Cancelled r_1"
    assert [call[1:] for call in run.calls] == [
        ["pause", "probe"],
        ["resume", "probe"],
        ["cancel", "r_1"],
    ]
    failing = client(FakeRun(code=1, stderr="Error: job not found\n"))
    assert failing.run_now("probe").error == "agentcron run failed (exit 1): Error: job not found"


@pytest.mark.parametrize("name", ["--now", "-x", "", "a b", "a;rm -rf ~", "x" * 200, "a/b"])
def test_bad_job_names_never_reach_agentcron(name: str) -> None:
    run = FakeRun(stdout="{}")
    c = client(run)
    assert c.show(name).error and c.run_now(name).error and c.set_paused(name, True).error
    assert c.cancel(name).error
    assert run.calls == []


def test_runs_lists_history() -> None:
    run = FakeRun(stdout="[" + REAL_RUN + "]")
    c = client(run)
    result = c.runs()
    assert run.calls == [["/bin/agentcron", "runs", "--json", "--limit", "100"]]
    (only,) = result.runs
    assert only.job == "probe" and only.state == "queued" and only.exit_code == ""
    c.runs("probe", limit=5)
    assert run.calls[-1] == ["/bin/agentcron", "runs", "probe", "--json", "--limit", "5"]
    assert client(FakeRun(stdout="nope")).runs().error
    assert c.runs("--all").error and len(run.calls) == 2


def test_list_jobs_fetches_start_times_only_while_running() -> None:
    running_ls = REAL_LS.replace('"last_state":"succeeded"', '"last_state":"running"')
    started = REAL_RUN.replace('"state":"queued"', '"state":"running"').replace(
        '"started_at":null', '"started_at":"2026-12-29T07:35:10Z"'
    )

    class Two(FakeRun):
        def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            self.calls.append(args)
            out = running_ls if args[1] == "ls" else "[" + started + "]"
            return subprocess.CompletedProcess(args, 0, out, "")

    two = Two()
    result = client(two).list_jobs()
    assert [call[1] for call in two.calls] == ["ls", "runs"]
    assert result.run("r_20261229T073500Z_2NU5L24D") is not None
    idle = FakeRun(stdout=REAL_LS)
    client(idle).list_jobs()
    assert len(idle.calls) == 1


def test_show_reports_an_invalid_job_file() -> None:
    # Captured from agentcron v0.1.0: exit 0, but the job cannot be loaded.
    raw = (
        '{"status":"invalid","error":"schedule: expected five cron fields","job":{"name":'
        '"bad-tickets","schedule":""},"state":{"name":"bad-tickets"},"next":[],"runs":[]}'
    )
    detail = client(FakeRun(stdout=raw)).show("bad-tickets")
    assert detail.error == "invalid job file: schedule: expected five cron fields"
