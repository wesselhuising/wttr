from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest

from wttr import manifest, session

# A stand-in for the three agent CLIs: it records each call and answers like the real one.
FAKE = r"""
import json, sys, pathlib
log = pathlib.Path(sys.argv[1]); kind = sys.argv[2]; args = sys.argv[3:]
known = json.loads(log.read_text()) if log.exists() else {"calls": [], "sessions": []}
known["calls"].append(args)
def flag(name):
    return args[args.index(name) + 1] if name in args else ""
def done(code=0):
    log.write_text(json.dumps(known)); sys.exit(code)
if kind == "claude":
    if flag("--resume") and flag("--resume") not in known["sessions"]:
        print("No conversation found with session ID: " + flag("--resume")); done(1)
    if flag("--session-id"):
        known["sessions"].append(flag("--session-id"))
    usage = {"input_tokens": 50000, "cache_read_input_tokens": 100000}
    print(json.dumps({"type": "assistant", "message": {"usage": usage}}))
    print(json.dumps({"type": "result", "session_id": flag("--session-id") or flag("--resume")}))
elif kind == "codex":
    if "resume" in args:
        sid = args[args.index("resume") + 1]
        if sid not in known["sessions"]:
            print("Error: session not found"); done(1)
    else:
        sid = "th_%06d" % len(known["calls"]); known["sessions"].append(sid)
    print(json.dumps({"type": "thread.started", "thread_id": sid}))
else:
    sid = flag("--session") or "ses_%06d" % len(known["calls"])
    if flag("--session") and sid not in known["sessions"]:
        print(json.dumps({"type": "error", "error": "session not found"})); done(1)
    known["sessions"].append(sid)
    print(json.dumps({"type": "text", "sessionID": sid}))
done()
"""


@pytest.fixture
def fake(tmp_path: Path) -> tuple[Path, Path, dict[str, str]]:
    script = tmp_path / "fake.py"
    script.write_text(FAKE)
    return script, tmp_path / "calls.json", {"XDG_DATA_HOME": str(tmp_path / "data")}


def calls(log: Path) -> list[list[str]]:
    return list(json.loads(log.read_text())["calls"])


def go(
    fake: tuple[Path, Path, dict[str, str]],
    agent: str,
    base: list[str],
    prompt: str,
    compact: str = "auto",
) -> int:
    script, log, env = fake
    out = io.StringIO()
    code = session.run("shop", agent, [sys.executable, str(script), str(log), agent, *base],
                       prompt, out=out, err=io.StringIO(), env=env, compact=compact)  # fmt: skip
    assert out.getvalue().startswith("{") or "No conversation" in out.getvalue()  # passed through
    return code


def test_claude_starts_with_its_own_id_then_resumes(
    fake: tuple[Path, Path, dict[str, str]],
) -> None:
    _, log, env = fake
    assert go(fake, "claude", ["--allowedTools", "Bash(make lint)"], "first") == 0
    assert go(fake, "claude", ["--allowedTools", "Bash(make lint)"], "second") == 0
    first, second = calls(log)
    sid = session.load("shop", env)["claude"]["id"]
    assert first[-2:] == ["--session-id", sid] and second[-2:] == ["--resume", sid]
    assert first[:2] == ["--allowedTools", "Bash(make lint)"]  # the rules pass through
    assert "-p" in first and first[first.index("-p") + 1] == "first"
    assert session.load("shop", env)["claude"]["runs"] == 2


@pytest.mark.parametrize(("agent", "prefix"), [("codex", "th_"), ("opencode", "ses_")])
def test_codex_and_opencode_learn_the_id_from_their_output(
    fake: tuple[Path, Path, dict[str, str]], agent: str, prefix: str
) -> None:
    _, log, env = fake
    go(fake, agent, ["--json"], "first")
    sid = session.load("shop", env)[agent]["id"]
    assert sid.startswith(prefix)
    go(fake, agent, ["--json"], "second")
    second = calls(log)[1]
    if agent == "codex":
        assert second == ["--json", "resume", sid, "second"]
    else:
        assert second == ["--json", "--session", sid, "second"]


def test_a_session_the_cli_forgot_starts_a_new_one(fake: tuple[Path, Path, dict[str, str]]) -> None:
    _, log, env = fake
    session.save("shop", {"claude": {"id": "11111111-2222-3333-4444-555555555555", "runs": 9}}, env)
    assert go(fake, "claude", [], "hello") == 0
    tried, fresh = calls(log)
    assert tried[-2] == "--resume" and fresh[-2] == "--session-id"
    record = session.load("shop", env)["claude"]
    assert record["runs"] == 1 and record["id"] == fresh[-1]


def test_a_second_run_at_the_same_time_gets_a_session_of_its_own(
    fake: tuple[Path, Path, dict[str, str]],
) -> None:
    _, log, env = fake
    go(fake, "claude", [], "first")
    with session._lock("shop", env) as mine:
        assert mine
        go(fake, "claude", [], "meanwhile")
    meanwhile = calls(log)[1]
    assert "--resume" not in meanwhile and "--session-id" not in meanwhile
    assert session.load("shop", env)["claude"]["runs"] == 1  # the shared one is untouched


def test_reset_forgets(fake: tuple[Path, Path, dict[str, str]]) -> None:
    _, _, env = fake
    go(fake, "claude", [], "first")
    assert session.reset("shop", env=env) and session.load("shop", env) == {}
    assert not session.reset("shop", env=env)
    with pytest.raises(ValueError):
        session.load("../etc", env)


def test_manifest_session_project_runs_jobs_through_wttr_session(tmp_path: Path) -> None:
    data = {
        "version": 1,
        "project": "shop",
        "session": "project",
        "schedules": {
            "lint": {"cron": "0 9 * * *", "allow": ["Bash(make lint)"]},
            "seo": {"cron": "0 10 * * *", "session": "new"},
            "scan": {"cron": "0 11 * * *", "agent": "opencode"},
        },
        "runner": {"session": "new"},
    }
    _, jobs, _ = manifest.specs(data, tmp_path)
    by = {job.name: job for job in jobs}
    lint = by["shop-lint"]
    assert lint.runner == "command" and lint.args == []
    assert lint.command[:6] == ["wttr", "session", "run", "shop", "claude", "--"]
    assert lint.command[6] == "claude" and "Bash(make lint)" in lint.command
    assert "continues the project's shared session" in lint.prompt
    assert by["shop-seo"].runner == "claude" and "shared session" not in by["shop-seo"].prompt
    assert by["shop-scan"].command[4:8] == ["opencode", "--", "env", by["shop-scan"].command[7]]
    assert by["shop-tickets"].runner == "claude"
    with pytest.raises(manifest.ManifestError):
        manifest.specs({**data, "session": "forever"}, tmp_path)


def test_manifest_session_schedule_gives_each_job_its_own(tmp_path: Path) -> None:
    data = {
        "version": 1,
        "project": "shop",
        "session": "schedule",
        "schedules": {"lint": {"cron": "0 9 * * *"}, "seo": {"cron": "0 10 * * *"}},
        "runner": {"session": "project"},
    }
    _, jobs, _ = manifest.specs(data, tmp_path)
    by = {job.name: job for job in jobs}
    assert by["shop-lint"].command[3] == "shop-lint" and by["shop-seo"].command[3] == "shop-seo"
    assert "this schedule's own session" in by["shop-lint"].prompt
    assert by["shop-tickets"].command[3] == "shop"  # the runner joins the project's
    assert "the project's shared session" in by["shop-tickets"].prompt


@pytest.mark.parametrize(
    ("compact", "compacted"), [("auto", False), ("after", True), ("100k", True), ("200k", False)]
)
def test_compact_after_a_run_when_the_setting_asks(
    fake: tuple[Path, Path, dict[str, str]], compact: str, compacted: bool
) -> None:
    _, log, env = fake
    assert go(fake, "claude", [], "work", compact) == 0  # the fake's context: 150k tokens
    made = calls(log)
    sid = session.load("shop", env)["claude"]["id"]
    assert (["-p", "/compact", "--resume", sid] == made[-1][-4:]) is compacted
    assert ("compacted" in session.load("shop", env)["claude"]) is compacted


def test_compact_limits_and_context_size() -> None:
    assert session.compact_limit("auto") is None and session.compact_limit("after") == 0
    assert session.compact_limit("120k") == session.compact_limit("120") == 120_000
    with pytest.raises(ValueError):
        session.compact_limit("sometimes")
    line = json.dumps(
        {
            "type": "assistant",
            "message": {
                "usage": {
                    "input_tokens": 3,
                    "cache_read_input_tokens": 90000,
                    "cache_creation_input_tokens": 7,
                }
            },
        }
    )
    assert session.context_size(line) == 90010 and session.context_size('{"type":"x"}') == 0


def test_the_manifest_passes_compact_to_the_launcher(tmp_path: Path) -> None:
    data = {
        "project": "shop",
        "compact": "after",
        "schedules": {
            "pulse": {"cron": "0 9 * * *"},
            "quiet": {"cron": "0 8 * * *", "compact": "auto"},
        },
    }
    _, jobs, _ = manifest.specs(data, tmp_path)
    pulse, quiet, runner = jobs
    assert pulse.command[5:8] == ["--compact", "after", "--"]
    assert "--compact" not in quiet.command and "--compact" in runner.command
    with pytest.raises(manifest.ManifestError, match="compact"):
        manifest.specs({**data, "compact": "often"}, tmp_path)
