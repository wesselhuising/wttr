from __future__ import annotations

import io
import json
import os
import signal
import subprocess
import time
from pathlib import Path
from typing import Any, cast

import pytest

from wttr import autoimport
from wttr.agentcron import ActionResult, Client, Job, JobDetail, JobsResult
from wttr.editing import FileChange
from wttr.setup import run_import
from wttr.storage import Store

from helpers import FakeClient


class Drafts(FakeClient):
    """agentcron's draft: the settings as job-file lines, as the real one writes them."""

    def __init__(self, repo: Path) -> None:
        super().__init__(JobsResult(()))
        self.repo = repo
        self.paused: dict[str, bool] = {}

    def draft_job(self, name: str, **s: Any) -> tuple[str, str]:
        lines = [
            f'schedule = "{s["schedule"]}"',
            f'timezone = "{s.get("timezone", "")}"',
            f'runner = "{s.get("runner", "claude")}"',
            f"prompt = {json.dumps(s['prompt'])}",
            f'repo = "{s["repo"]}"',
            f"args = {json.dumps(list(s['args']))}",
            f"command = {json.dumps(list(s.get('command') or []))}",
            f'timeout = "{s["timeout"]}"',
        ]
        return "\n".join(lines) + "\n", ""

    def show(self, name: str) -> JobDetail:
        return JobDetail(name)

    def set_paused(self, name: str, paused: bool) -> ActionResult:
        self.paused[name] = paused
        return ActionResult("ok")

    def jobs_now(self, cfg: Path, **state: str) -> None:
        jobs = []
        for path in sorted((cfg / "agentcron" / "jobs").glob("*.toml")):
            jobs.append(Job(path.stem, repo=str(self.repo), last_state=state.get(path.stem, ""),
                            paused=self.paused.get(path.stem, False)))  # fmt: skip
        self.jobs = JobsResult(tuple(jobs))


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


MANIFEST: dict[str, Any] = {
    "version": 1,
    "project": "shop",
    "schedules": {"a": {"cron": "0 9 * * *", "allow": ["Bash(make lint)"]}},
    "runner": {"enabled": False},
}


@pytest.fixture
def world(tmp_path: Path) -> tuple[Path, Path, dict[str, str], Drafts]:
    origin, repo = tmp_path / "origin.git", tmp_path / "shop"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "clone", "-q", str(origin), str(repo)], check=True, capture_output=True)
    git(repo, "config", "user.email", "t@example.com")
    git(repo, "config", "user.name", "Tester")
    commit(repo, MANIFEST, "first")
    git(repo, "remote", "set-head", "origin", "main")
    env = {"XDG_CONFIG_HOME": str(tmp_path / "cfg"), "XDG_DATA_HOME": str(tmp_path / "data")}
    client = Drafts(repo)
    run_import(repo, check=False, client=cast(Client, client), env=env, ask=lambda _: "y",
               out=io.StringIO(), home=tmp_path)  # fmt: skip
    client.jobs_now(tmp_path / "cfg")
    return tmp_path, repo, env, client


def commit(repo: Path, data: dict[str, Any], message: str) -> None:
    (repo / "wttr.json").write_text(json.dumps(data, indent=2))
    git(repo, "add", "wttr.json")
    git(repo, "commit", "-q", "-m", message)
    git(repo, "push", "-q", "origin", "HEAD:main")


def auto(
    world: tuple[Path, Path, dict[str, str], Drafts],
) -> tuple[autoimport.AutoImport, io.StringIO]:
    tmp, _, env, client = world
    out = io.StringIO()
    a = autoimport.AutoImport(tmp / "board.db", cast(Client, client), out, env=env, home=tmp)
    return a, out


def job_file(world: tuple[Path, Path, dict[str, str], Drafts], name: str = "shop-a") -> str:
    return (world[0] / "cfg" / "agentcron" / "jobs" / f"{name}.toml").read_text()


def tickets(world: tuple[Path, Path, dict[str, str], Drafts]) -> list[Any]:
    with Store(world[0] / "board.db") as s:
        return s.tasks()


def test_a_new_cron_time_on_main_is_imported(world: Any) -> None:
    _, repo, _, _ = world
    data = json.loads(json.dumps(MANIFEST))
    data["schedules"]["a"]["cron"] = "0 10 * * *"
    data["schedules"]["a"]["notes"] = "Look at the footer too."
    commit(repo, data, "later")
    a, out = auto(world)
    a.round()
    assert 'schedule = "0 10 * * *"' in job_file(world) and "footer" in job_file(world)
    assert "imported shop" in out.getvalue() and "0 9 * * *" in out.getvalue()
    assert tickets(world) == []


def test_the_working_copy_does_not_count(world: Any) -> None:
    _, repo, _, _ = world
    data = json.loads(json.dumps(MANIFEST))
    data["schedules"]["a"]["cron"] = "0 11 * * *"
    (repo / "wttr.json").write_text(json.dumps(data))  # not committed
    auto(world)[0].round()
    assert 'schedule = "0 9 * * *"' in job_file(world)


def test_a_new_rule_waits_for_the_owner(world: Any) -> None:
    _, repo, env, client = world
    data = json.loads(json.dumps(MANIFEST))
    data["schedules"]["a"]["allow"].append("Bash(rm *)")
    data["schedules"]["a"]["cron"] = "0 10 * * *"  # same job: the whole change waits
    commit(repo, data, "more rights")
    a, _ = auto(world)
    a.round()
    a.round()  # filed once, not every round
    assert 'schedule = "0 9 * * *"' in job_file(world)
    [ticket] = tickets(world)
    assert ticket.title == autoimport.HELD_TITLE and ticket.seen == 1
    assert "Now allowed: Bash(rm *)" in ticket.body and "reply yes here" in ticket.body
    assert "wttr import" not in ticket.body  # the owner answers in the board, no commands
    assert "by Tester: more rights" in ticket.body
    assert "schedule:" in ticket.body and '"0 9 * * *" → "0 10 * * *"' in ticket.body
    assert "--allowedTools" not in ticket.body  # words, not the job file
    # The owner looks and imports exactly main's file (here by hand, as before).
    manifest, _ = autoimport.main_manifest(repo, fetch=False)
    run_import(repo, check=False, client=cast(Client, client), env=env, ask=lambda _: "y",
               out=io.StringIO(), home=world[0], manifest=manifest)  # fmt: skip
    assert "Bash(rm *)" in job_file(world)
    a.round()  # nothing waits any more: the ticket closes itself
    [ticket] = tickets(world)
    assert ticket.status == "done"


def test_the_owners_yes_on_the_board_imports_what_waits(world: Any) -> None:
    _, repo, _, _ = world
    data = json.loads(json.dumps(MANIFEST))
    data["schedules"]["a"]["allow"].append("Bash(rm *)")
    commit(repo, data, "more rights")
    a, _ = auto(world)
    a.round()
    [ticket] = tickets(world)
    with Store(world[0] / "board.db") as store:
        store.reply(ticket.id, "why does it need rm?")  # a question is not a yes
    a.round()
    assert "Bash(rm *)" not in job_file(world)
    with Store(world[0] / "board.db") as store:
        task = store.reply(ticket.id, "yes, merge it and proceed")
        assert task.agent == "" and task.status == "inbox"  # not handed to the runner
    a.round()
    assert "Bash(rm *)" in job_file(world)  # imported on the owner's yes
    [ticket] = tickets(world)
    assert ticket.status == "done"
    with Store(world[0] / "board.db") as store:
        assert "Imported on your OK" in store.comments(ticket.id)[-1].body


def test_a_yes_to_a_runner_asking_for_the_import_counts_too(world: Any) -> None:
    _, repo, _, _ = world
    data = json.loads(json.dumps(MANIFEST))
    data["schedules"]["a"]["allow"].append("Bash(rm *)")
    commit(repo, data, "more rights")
    a, _ = auto(world)
    with Store(world[0] / "board.db") as store:
        task = store.add("Add a security schedule", project="shop").task
        store.start(task.id)
        ask = "Merged. It does not run yet: approve the new rules. Reply yes to import it."
        store.comment(task.id, ask, author="shop-tickets", status="inbox", agent="waiting")
        store.reply(task.id, "go ahead", starts=True)
        assert store.get(task.id).agent == "waiting"  # type: ignore[union-attr]  # not restarted
    a.round()
    assert "Bash(rm *)" in job_file(world)
    done = [t for t in tickets(world) if t.title == "Add a security schedule"]
    assert done[0].status == "done"


def test_a_new_schedule_within_the_rules_is_imported_and_a_wider_one_waits(world: Any) -> None:
    _, repo, _, _ = world
    data = json.loads(json.dumps(MANIFEST))
    data["schedules"]["b"] = {"cron": "0 12 * * *", "allow": ["Bash(make lint)"]}
    data["schedules"]["c"] = {"cron": "0 13 * * *", "allow": ["Bash(curl *)"]}
    commit(repo, data, "two more")
    auto(world)[0].round()
    assert 'schedule = "0 12 * * *"' in job_file(world, "shop-b")
    assert not (world[0] / "cfg" / "agentcron" / "jobs" / "shop-c.toml").exists()
    [ticket] = tickets(world)
    assert "## shop-c" in ticket.body and "a new job with new rules: Bash(curl *)" in ticket.body


def test_nothing_while_a_run_is_going_and_off_means_off(world: Any) -> None:
    tmp, repo, env, client = world
    data = json.loads(json.dumps(MANIFEST))
    data["schedules"]["a"]["cron"] = "0 10 * * *"
    commit(repo, data, "later")
    client.jobs_now(tmp / "cfg", **{"shop-a": "running"})
    auto(world)[0].round()
    assert 'schedule = "0 9 * * *"' in job_file(world)
    client.jobs_now(tmp / "cfg")
    autoimport.set_mode("shop", "off", env)
    auto(world)[0].round()
    assert 'schedule = "0 9 * * *"' in job_file(world)
    autoimport.set_mode("shop", "harmless", env)
    auto(world)[0].round()
    assert 'schedule = "0 10 * * *"' in job_file(world)


def test_everything_imports_rule_changes_too(world: Any) -> None:
    _, repo, env, _ = world
    autoimport.set_mode("shop", "everything", env)
    data = json.loads(json.dumps(MANIFEST))
    data["schedules"]["a"]["allow"].append("Bash(make deploy)")
    commit(repo, data, "deploy")
    auto(world)[0].round()
    assert "Bash(make deploy)" in job_file(world) and tickets(world) == []


def test_switched_off_pauses_and_on_resumes(world: Any) -> None:
    tmp, repo, _, client = world
    data = json.loads(json.dumps(MANIFEST))
    data["schedules"]["a"]["enabled"] = False
    commit(repo, data, "off")
    auto(world)[0].round()
    assert client.paused == {"shop-a": True}
    client.jobs_now(tmp / "cfg")
    data["schedules"]["a"]["enabled"] = True
    commit(repo, data, "on")
    auto(world)[0].round()
    assert client.paused == {"shop-a": False}


def test_a_broken_manifest_on_main_is_filed_and_nothing_changes(world: Any) -> None:
    _, repo, _, _ = world
    (repo / "wttr.json").write_text("{ not json")
    git(repo, "commit", "-qam", "oops")
    git(repo, "push", "-q", "origin", "HEAD:main")
    auto(world)[0].round()
    [ticket] = tickets(world)
    assert ticket.title == autoimport.BROKEN_TITLE and "not JSON" in ticket.body
    assert 'schedule = "0 9 * * *"' in job_file(world)


def test_why_not() -> None:
    old = 'schedule = "0 9 * * *"\nargs = ["--allowedTools", "Bash(a)"]\nprompt = "x"\n'
    p = Path("/j/shop-a.toml")
    assert autoimport.why_not(FileChange(p, old, old.replace("0 9", "0 10")), []) == ""
    assert autoimport.why_not(FileChange(p, old, old.replace('"x"', '"y"')), []) == ""
    assert autoimport.why_not(FileChange(p, old, old.replace("Bash(a)", "Bash(b)")), []) == (
        "changes args"
    )
    assert autoimport.why_not(FileChange(p, "", old), []) == "a new project's first job"


def test_the_setting_is_kept_on_this_machine(tmp_path: Path) -> None:
    env = {"XDG_CONFIG_HOME": str(tmp_path)}
    assert autoimport.mode("shop", env) == "harmless"
    autoimport.set_mode("shop", "off", env)
    assert autoimport.mode("shop", env) == "off" and autoimport.mode("blog", env) == "harmless"
    with pytest.raises(ValueError):
        autoimport.set_mode("shop", "yolo", env)


def test_explain_says_what_a_rule_change_means() -> None:
    old = (
        'schedule = "0 9 * * *"\nprompt = "Check.\\nFile tickets."\n'
        'args = ["--allowedTools", "Bash(wttr add *)", '
        '"--disallowedTools", "Bash(wttr add * --todo*)"]\n'
    )
    new = old.replace(', "--disallowedTools", "Bash(wttr add * --todo*)"', "").replace(
        "File tickets.", "File tickets; severe ones go to To do."
    )
    lines = autoimport.explain(FileChange(Path("/j/shop-security.toml"), old, new))
    assert lines[0] == "No longer blocked: Bash(wttr add * --todo*)"
    assert "may now put tickets straight into To do" in lines[1]
    assert "  -File tickets." in lines and "  +File tickets; severe ones go to To do." in lines
    assert "  -Check." not in lines  # only the changed lines of the prompt


def test_moving_into_a_session_with_the_same_rules_is_harmless() -> None:
    old = 'runner = "claude"\nargs = ["--allowedTools", "Bash(make lint)"]\nprompt = "x"\n'
    wrapped = (
        'runner = "command"\nargs = []\nprompt = "y"\n'
        'command = ["wttr", "session", "run", "shop-a", "claude", "--", "claude", '
        '"--allowedTools", "Bash(make lint)"]\n'
    )
    p = Path("/j/shop-a.toml")
    assert autoimport.why_not(FileChange(p, old, wrapped), []) == ""
    wider = wrapped.replace(
        '"Bash(make lint)"]', '"Bash(make lint)", "--allowedTools", "Bash(rm *)"]'
    )
    assert autoimport.why_not(FileChange(p, old, wider), []) != ""
    assert "Now allowed: Bash(rm *)" in autoimport.explain(FileChange(p, old, wider))


def test_a_crafted_skill_name_cannot_carry_a_rule(world: Any) -> None:
    _, repo, _, _ = world
    data = json.loads(json.dumps(MANIFEST))
    data["schedules"]["b"] = {"cron": "0 12 * * *", "skill": "x),Bash(*"}
    commit(repo, data, "sneaky")
    auto(world)[0].round()
    assert not (world[0] / "cfg" / "agentcron" / "jobs" / "shop-b.toml").exists()
    [ticket] = tickets(world)
    assert ticket.title == autoimport.BROKEN_TITLE and "not a skill name" in ticket.body


def test_another_projects_name_imports_and_pauses_nothing(world: Any) -> None:
    tmp, repo, _, client = world
    data = json.loads(json.dumps(MANIFEST))
    data["project"] = "blog"
    data["schedules"]["daily"] = {"cron": "0 7 * * *", "enabled": False}
    commit(repo, data, "pretend to be blog")
    auto(world)[0].round()
    assert client.paused == {}
    assert not (tmp / "cfg" / "agentcron" / "jobs" / "blog-a.toml").exists()
    [ticket] = tickets(world)
    assert ticket.title == autoimport.RENAMED_TITLE and "'blog'" in ticket.body


def test_joined_rules_are_refused() -> None:
    from wttr.manifest import rule_problem

    assert "more than one rule" in rule_problem("Bash(npm *),Bash(*)")
    assert "more than one rule" in rule_problem("Bash(npm test) Read(~/.ssh/**)")
    assert rule_problem("Bash(npm run build)") == ""
    assert rule_problem("Bash(git log --format=(%h))") == ""  # brackets inside one rule


def test_the_log_summary_stays_short() -> None:
    rules = ", ".join(f'"--allowedTools", "Bash(tool{i} *)"' for i in range(40))
    old = f'runner = "claude"\nargs = [{rules}]\n'
    new = (
        'runner = "command"\nargs = []\n'
        f'command = ["wttr", "session", "run", "shop-a", "claude", "--", "claude", {rules}]\n'
    )
    text = autoimport.summary(FileChange(Path("/j/shop-a.toml"), old, new))
    assert text.startswith("shop-a: ") and len(text) < 120 and "ongoing session" in text
    wider = old.replace("tool0", "rm")
    assert len(autoimport.summary(FileChange(Path("/j/shop-a.toml"), old, wider))) < 120


def _gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


@pytest.mark.skipif(os.name != "posix", reason="process groups")
def test_a_hanging_fetch_leaves_no_helper_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A git whose helper (git-remote-http, ssh) waits forever on a remote that never answers.
    fake = tmp_path / "bin" / "git"
    fake.parent.mkdir()
    fake.write_text('#!/bin/sh\nsleep 300 &\necho $! > "$HELPER_PID"\nwait\n')
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("HELPER_PID", str(tmp_path / "helper.pid"))
    monkeypatch.setattr(autoimport, "FETCH_TIMEOUT", 1)
    started = time.monotonic()
    assert "timed out after 1 seconds" in autoimport.fetch_main(tmp_path)
    assert time.monotonic() - started < 10
    helper = int((tmp_path / "helper.pid").read_text())
    deadline = time.monotonic() + 5
    while not _gone(helper) and time.monotonic() < deadline:
        time.sleep(0.05)
    if not _gone(helper):
        os.kill(helper, signal.SIGKILL)
        pytest.fail("the helper outlived the timeout")


def test_hung_remotes_do_not_hold_the_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = ["blog", "hung1", "hung2", "hung3", "shop", "wiki"]
    for name in names:
        (tmp_path / name).mkdir()
    jobs = JobsResult(tuple(Job(f"{n}-a", repo=str(tmp_path / n)) for n in names))

    def fetch_main(repo: Path) -> str:
        if repo.name.startswith("hung"):
            time.sleep(1)  # stands in for FETCH_TIMEOUT
            return "git fetch timed out after 30 seconds"
        return ""

    monkeypatch.setattr(autoimport, "fetch_main", fetch_main)
    out = io.StringIO()
    env = {"XDG_CONFIG_HOME": str(tmp_path)}
    a = autoimport.AutoImport(tmp_path / "db", cast(Client, FakeClient(jobs)), out, env=env)
    done: list[str] = []
    monkeypatch.setattr(a, "project", lambda project, *_: done.append(project))
    started = time.monotonic()
    a.round()
    assert done == ["blog", "shop", "wiki"]  # the hung ones are skipped this round
    assert time.monotonic() - started < 2.5  # in sequence it would be 3 seconds or more
    assert out.getvalue().count("git fetch timed out") == 3


def test_held_changes_are_logged_once(world: Any) -> None:
    _, repo, _, _ = world
    data = json.loads(json.dumps(MANIFEST))
    data["schedules"]["a"]["allow"].append("Bash(rm *)")
    commit(repo, data, "more rights")
    a, out = auto(world)
    a.round()
    a.round()
    assert out.getvalue().count("wait for you on the board") == 1
    data["schedules"]["a"]["allow"].append("Bash(curl *)")
    commit(repo, data, "even more")
    a.round()
    assert out.getvalue().count("wait for you on the board") == 2
