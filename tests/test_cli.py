from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from wttr.cli import main


@pytest.fixture(autouse=True)
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db = tmp_path / "data" / "board.db"
    monkeypatch.setenv("WTTR_DB", str(db))
    monkeypatch.delenv("AGENTCRON_JOB", raising=False)
    monkeypatch.delenv("AGENTCRON_RUN_ID", raising=False)
    monkeypatch.chdir(tmp_path)  # not a git repository: no project
    return db


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


def test_add_inside_an_agentcron_run(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTCRON_JOB", "shop-ci")
    monkeypatch.setenv("AGENTCRON_RUN_ID", "r_1")
    code, out, _ = run(capsys, "add", "Flaky test", "--body", "fails 1 in 5", "--project", "shop")
    assert code == 0 and out == "Filed #1 in Inbox: Flaky test\n"
    monkeypatch.setenv("AGENTCRON_RUN_ID", "r_2")
    code, out, _ = run(capsys, "add", "Flaky test", "--project", "shop")
    assert out == "Already on the board as #1 (Inbox), now seen 2 times: Flaky test\n"
    code, out, _ = run(capsys, "show", "1", "--json")
    data = json.loads(out)
    assert (data["job"], data["run_id"], data["project"], data["seen"]) == (
        "shop-ci",
        "r_2",
        "shop",
        2,
    )
    assert [s["run_id"] for s in data["sightings"]] == ["r_1", "r_2"]


def test_add_without_run_or_repo(capsys: pytest.CaptureFixture[str]) -> None:
    run(capsys, "add", "by hand")
    _, out, _ = run(capsys, "list", "--json")
    (item,) = json.loads(out)
    assert (item["job"], item["run_id"], item["project"]) == ("", "", "")


def test_add_detects_project_from_git(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    repo = tmp_path / "myshop"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    os.chdir(repo)
    run(capsys, "add", "in repo")
    _, out, _ = run(capsys, "list", "--json")
    assert json.loads(out)[0]["project"] == "myshop"


def test_list_text_filters_and_order(capsys: pytest.CaptureFixture[str]) -> None:
    run(capsys, "add", "a", "--job", "j1")
    run(capsys, "add", "b", "--job", "j2")
    run(capsys, "add", "日本語 c", "--job", "j1")
    run(capsys, "move", "1", "doing")
    _, out, _ = run(capsys, "list")
    lines = out.splitlines()
    assert lines[0].split() == ["ID", "STATUS", "PROJECT", "SCHEDULE", "SEEN", "TITLE"]
    assert [line.split()[0] for line in lines[1:]] == ["#3", "#2", "#1"]
    _, out, _ = run(capsys, "list", "--job", "j1", "--json")
    assert [t["id"] for t in json.loads(out)] == [3, 1]
    _, out, _ = run(capsys, "list", "--status", "Doing", "--json")
    assert [t["id"] for t in json.loads(out)] == [1]
    _, out, _ = run(capsys, "list", "--status", "done")
    assert out == "No tasks.\n"


def test_list_strips_control_characters(capsys: pytest.CaptureFixture[str]) -> None:
    run(capsys, "add", "x", "--body", "b", "--job", "j\x1b[31m")
    _, out, _ = run(capsys, "list")
    assert "\x1b" not in out


def test_show_text(capsys: pytest.CaptureFixture[str]) -> None:
    run(capsys, "add", "t", "--body", "line 1\nline 2", "--job", "j", "--run-id", "r_9")
    code, out, _ = run(capsys, "show", "1")
    assert code == 0
    assert "#1 t" in out and "line 1\nline 2" in out and "agentcron logs r_9" in out


def test_move_and_rm(capsys: pytest.CaptureFixture[str]) -> None:
    run(capsys, "add", "t")
    assert run(capsys, "move", "1", "to do")[1] == "Moved #1 to To do\n"
    assert run(capsys, "rm", "1")[1] == "Deleted #1\n"


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["show", "9"], "no task #9"),
        (["rm", "9"], "no task #9"),
        (["move", "9", "done"], "no task #9"),
        (["add", "   "], "the title is empty"),
    ],
)
def test_errors_exit_1(capsys: pytest.CaptureFixture[str], argv: list[str], message: str) -> None:
    code, out, err = run(capsys, *argv)
    assert code == 1 and out == "" and message in err


def test_bad_status_is_a_usage_error(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["move", "1", "later"])
    assert exc.value.code == 2
    assert "unknown status" in capsys.readouterr().err


def test_board_needs_a_terminal(capsys: pytest.CaptureFixture[str]) -> None:
    code, _, err = run(capsys)
    assert code == 2 and "needs a terminal" in err


def test_database_error_is_reported(capsys: pytest.CaptureFixture[str], env: Path) -> None:
    env.parent.mkdir(parents=True)
    env.write_text("this is not a database")
    code, _, err = run(capsys, "list")
    assert code == 1 and "database error" in err


def test_entry_point_runs_as_module(env: Path) -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "wttr", "add", "via module"],
        capture_output=True,
        text=True,
        env={**os.environ, "WTTR_DB": str(env)},
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "Filed #1" in proc.stdout


def test_comment_start_next_workflow(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    run(capsys, "add", "Fix sitemap", "--body", "lastmod is stale", "--project", "site")
    code, out, _ = run(capsys, "comment", "1", "Use the build date")
    assert code == 0 and out == "Commented on #1\n"
    code, out, _ = run(capsys, "start", "1")
    assert "Queued #1 in To do" in out and "agentcron run site-tickets" in out
    monkeypatch.setenv("AGENTCRON_JOB", "site-tickets")
    monkeypatch.setenv("AGENTCRON_RUN_ID", "r_w")
    code, out, _ = run(capsys, "next", "--project", "other")
    assert out == "No queued tasks.\n"
    code, out, _ = run(capsys, "next", "--project", "site")
    assert "#1 Fix sitemap" in out and "lastmod is stale" in out
    assert "you:" in out and "Use the build date" in out
    assert 'comment 1 "what you did" --done' in out
    code, out, _ = run(capsys, "comment", "1", "Which date format?", "--ask")
    assert out == "Commented on #1; moved to Inbox and marked 'needs you'\n"
    data = json.loads(run(capsys, "show", "1", "--json")[1])
    assert (data["status"], data["agent"]) == ("inbox", "waiting")
    assert [c["author"] for c in data["comments"]] == ["you", "site-tickets", "site-tickets"]
    run(capsys, "start", "1")
    data = json.loads(run(capsys, "next", "--project", "site", "--json")[1])
    assert data["id"] == 1 and data["status"] == "doing"
    code, out, _ = run(capsys, "comment", "1", "Done", "--done")
    assert out == "Commented on #1; moved to Done\n"
    assert json.loads(run(capsys, "next", "--project", "site", "--json")[1]) is None
    with pytest.raises(SystemExit):  # --done and --ask together is a usage error
        run(capsys, "comment", "1", "x", "--done", "--ask")


def test_add_todo_queues_it_for_the_ticket_runner(capsys: pytest.CaptureFixture[str]) -> None:
    code, out, _ = run(capsys, "add", "Fix the typo", "--project", "shop", "--job", "shop-seo",
                       "--todo")  # fmt: skip
    assert code == 0 and "in To do for shop's ticket runner" in out
    code, out, _ = run(capsys, "show", "1", "--json")
    shown = json.loads(out)
    assert shown["status"] == "todo" and shown["agent"] == "queued"
    assert "needs nothing from you" in shown["comments"][0]["body"]
    code, out, _ = run(capsys, "add", "No project", "--project", "", "--todo")
    assert "in Inbox" in out  # no project, no runner: it stays with the owner
