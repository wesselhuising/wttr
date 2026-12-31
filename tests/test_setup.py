from __future__ import annotations

import io
import json
import os
from pathlib import Path
from typing import Any, cast

import pytest

from wttr.agentcron import Client, JobDetail
from wttr.manifest import FILE, NEVER, ManifestError, plan, specs
from wttr.setup import draft, drafter, find_harness, run_import, run_init, skills


def make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "shop"
    for folder, name in [(".claude/skills", "pulse"), (".agents/skills", "seo")]:
        skill = repo / folder / name
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(f"---\nname: {name}\ndescription: Does {name}.\n---\n")
    (repo / "web" / "node_modules").mkdir(parents=True)
    (repo / "web" / "package.json").write_text(json.dumps({"scripts": {"test": "x", "dev": "y"}}))
    (repo / "Makefile").write_text("test:\n\techo\nrun:\n\techo\n")
    (repo / ".env").write_text("")
    return repo


def manifest(repo: Path, **changes: Any) -> dict[str, Any]:
    data = draft(repo)
    data["schedules"]["pulse"].update(enabled=True, cron="23 9 * * *", allow=["Bash(./x.sh)"])
    data.update(changes)
    (repo / FILE).write_text(json.dumps(data))
    return data


class FakeAgentcron:
    """draft_job like `agentcron add --dry-run`, show reporting a chosen error."""

    def __init__(self, rejected: str = "") -> None:
        self.rejected = rejected
        self.drafts: list[dict[str, Any]] = []

    def draft_job(self, name: str, **settings: Any) -> tuple[str, str]:
        self.drafts.append({"name": name, **settings})
        text = f'schedule = "{settings["schedule"]}"\nprompt = {json.dumps(settings["prompt"])}\n'
        text += f"command = {json.dumps(list(settings.get('command') or []))}\n"
        return text + f"args = {json.dumps(list(settings['args']))}\n", ""

    def show(self, name: str) -> JobDetail:
        return JobDetail(name, error=self.rejected)


def test_draft_finds_skills_checks_and_setup(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    assert set(skills(repo)) == {"pulse", "seo"}
    assert skills(repo)["seo"] == ".agents/skills/seo: Does seo."
    data = draft(repo)
    assert data["setup"] == [
        "ln -s {repo}/.env .env", "ln -s {repo}/web/node_modules web/node_modules",
        "git fetch origin", "git rebase origin/main",
    ]  # fmt: skip
    assert data["runner"]["checks"] == ["cd web && npm run test", "make test"]
    assert data["runner"]["ship"] == "pr"  # the safest until the owner says more
    assert all(not s["enabled"] for s in data["schedules"].values())  # nothing on by surprise
    assert "Bash(npm *)" in data["allow"] and "Bash(make *)" in data["allow"]


def test_specs_add_the_standard_parts(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    project, jobs, off = specs(manifest(repo), repo)
    assert project == "shop" and off == ["shop-seo", "shop-cards"]  # the runner's old name
    pulse, runner = jobs
    assert pulse.name == "shop-pulse" and runner.name == "shop-tickets"
    assert pulse.cli_args[:3] == ["--output-format", "stream-json", "--verbose"]  # always live
    allowed = [pulse.cli_args[i + 1] for i, a in enumerate(pulse.cli_args) if a == "--allowedTools"]
    blocked = [
        pulse.cli_args[i + 1] for i, a in enumerate(pulse.cli_args) if a == "--disallowedTools"
    ]
    assert "Skill(pulse)" in allowed and "Bash(./x.sh)" in allowed
    assert f"Bash(ln -s {repo}/.env .env)" in allowed  # {repo} filled in
    assert "Bash(git push *)" not in allowed and "Bash(sudo *)" in blocked
    assert "Use the pulse skill." in pulse.prompt and "wttr add" in pulse.prompt
    assert runner.schedule == NEVER and runner.catchup == "none"
    runner_blocked = [
        runner.cli_args[i + 1] for i, a in enumerate(runner.cli_args) if a == "--disallowedTools"
    ]
    assert "Bash(git push origin HEAD:main*)" in runner_blocked  # ship "pr": never to main
    assert "gh pr create" in runner.prompt and "gh pr merge" not in runner.prompt


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"allow": ["Bash(*)"]}, "allows everything"),
        ({"allow": ["Bash(sudo rm)"]}, "never allowed"),
        ({"allow": ["Bash(agentcron rm x)"]}, "never allowed"),
        ({"allow": ["rm -rf"]}, "not a permission rule"),
        ({"project": "Bad Name!"}, "lowercase"),
        ({"version": 2}, "version 1"),
        ({"runner": {"ship": "yolo"}}, "runner.ship"),
        ({"schedules": {"x": {"cron": "daily"}}}, "five-field"),
        ({"schedules": {"x": {"cron": "* * * * *", "timeout": "forever"}}}, "duration"),
        ({"schedules": {"tickets": {"cron": "* * * * *"}}}, "names are"),
    ],
)
def test_specs_refuse(tmp_path: Path, change: dict[str, Any], message: str) -> None:
    repo = make_repo(tmp_path)
    with pytest.raises(ManifestError, match=message):
        specs(manifest(repo, **change), repo)


def test_plan_compares_with_the_job_files(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    manifest(repo)
    jobs = tmp_path / "jobs"
    jobs.mkdir()
    fake = FakeAgentcron()
    first = plan(repo, jobs, drafter(cast(Client, fake)))
    assert first.errors == [] and [c.path.name for c in first.changes] == [
        "shop-pulse.toml",
        "shop-tickets.toml",
    ]
    assert fake.drafts[1]["schedule"] == "0 9 1 1 *"  # add --dry-run refuses never-firing ones
    assert 'schedule = "0 0 31 2 *"' in first.changes[1].new  # ...so it is swapped back in
    for change in first.changes:
        change.path.write_text(change.new)
    (jobs / "shop-seo.toml").write_text("# Made by `wttr import` from x\n")
    again = plan(repo, jobs, drafter(cast(Client, fake)))
    assert again.changes == [] and again.unchanged == ["shop-pulse", "shop-tickets"]
    assert again.leftover == ["shop-seo"]  # switched off, still there: the owner removes it
    assert plan(tmp_path, jobs, drafter(cast(Client, fake))).errors[0].startswith("no wttr.json")


def test_import_asks_writes_and_rolls_back(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    manifest(repo)
    env = {"AGENTCRON_CONFIG_DIR": str(tmp_path / "cfg")}
    out = io.StringIO()
    client = cast(Client, FakeAgentcron())
    assert run_import(repo, check=True, client=client, env=env, out=out, home=tmp_path) == 0
    assert not (tmp_path / "cfg" / "jobs").exists()  # --check writes nothing
    assert (
        run_import(
            repo, check=False, client=client, env=env, ask=lambda q: "n", out=out, home=tmp_path
        )
        == 1
    )
    assert (
        run_import(
            repo, check=False, client=client, env=env, ask=lambda q: "y", out=out, home=tmp_path
        )
        == 0
    )
    assert (tmp_path / "cfg" / "jobs" / "shop-pulse.toml").read_text().startswith("# Made by")
    manifest(repo, allow=["Bash(uv *)"])
    bad = cast(Client, FakeAgentcron(rejected="invalid job file: nope"))
    assert (
        run_import(
            repo, check=False, client=bad, env=env, ask=lambda q: "y", out=out, home=tmp_path
        )
        == 1
    )
    assert "uv" not in (tmp_path / "cfg" / "jobs" / "shop-pulse.toml").read_text()  # undone


def test_init_drafts_opens_the_agent_then_imports(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    env = {"AGENTCRON_CONFIG_DIR": str(tmp_path / "cfg")}
    calls: list[tuple[list[str], Path]] = []

    def agent(argv: list[str], cwd: Path, check: bool) -> None:
        calls.append((argv, cwd))
        data = json.loads((repo / FILE).read_text())  # the session finishes the draft
        data["schedules"]["pulse"].update(enabled=True, cron="0 8 * * *")
        (repo / FILE).write_text(json.dumps(data))

    out = io.StringIO()
    code = run_init(
        repo, client=cast(Client, FakeAgentcron()), env=env, run=agent,
        which=lambda name: f"/bin/{name}" if name == "opencode" else None,
        ask=lambda q: "y", out=out, home=tmp_path,
    )  # fmt: skip
    assert code == 0
    ((argv, cwd),) = calls
    assert argv[:3] == ["/bin/opencode", str(repo), "--prompt"] and cwd == repo
    assert "wttr import --check" in argv[3] and "Edit only wttr.json" in argv[3]
    assert (tmp_path / "cfg" / "jobs" / "shop-pulse.toml").exists()
    assert "Opening opencode" in out.getvalue()


def test_harness_choice() -> None:
    def everything(name: str) -> str:
        return f"/bin/{name}"

    found = find_harness("", everything)
    assert found is not None and found[0].name == "claude"  # claude first
    found = find_harness("gemini", everything)
    assert found is not None and found[0].argv("/bin/gemini", "/r", "hi") == [
        "/bin/gemini",
        "-i",
        "hi",
    ]
    assert find_harness("", lambda name: None) is None


def test_every_installed_mcp_server_is_usable(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    manifest(repo)
    (repo / ".mcp.json").write_text(json.dumps({"mcpServers": {"cogny": {"url": "https://c"}}}))
    home = tmp_path / "home"
    home.mkdir()
    (home / ".claude.json").write_text(json.dumps({
        "mcpServers": {"pangram": {"command": "p"}},
        "projects": {
            str(repo.resolve()): {"mcpServers": {"open panel": {"headers": {"k": "s3cret"}}}}
        },
    }))  # fmt: skip
    env = {"AGENTCRON_CONFIG_DIR": str(tmp_path / "cfg"), "XDG_CONFIG_HOME": str(tmp_path / "xdg")}
    out = io.StringIO()
    fake = FakeAgentcron()
    code = run_import(
        repo, check=False, client=cast(Client, fake), env=env, ask=lambda q: "y", out=out, home=home
    )
    assert code == 0
    private = tmp_path / "xdg" / "wttr" / "mcp" / "shop.json"
    assert json.loads(private.read_text())["mcpServers"].keys() == {"cogny", "open panel"}
    assert oct(private.stat().st_mode & 0o777) == "0o600"
    assert "s3cret" not in out.getvalue()  # never printed
    args = [*fake.drafts[0]["command"], *fake.drafts[0]["args"]]
    assert args[args.index("--mcp-config") + 1] == str(private)
    allowed = {args[i + 1] for i, a in enumerate(args) if a == "--allowedTools"}
    assert {"mcp__cogny", "mcp__open_panel", "mcp__pangram"} <= allowed
    again = io.StringIO()
    run_import(repo, check=True, client=cast(Client, fake), env=env, out=again, home=home)
    assert "already match" in again.getvalue()


def test_schedules_do_not_push_to_main_unless_allowed(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    (pulse, _), main = specs(manifest(repo), repo)[1], "Bash(git push origin HEAD:main*)"
    assert pulse.cli_args[pulse.cli_args.index(main) - 1] == "--disallowedTools"
    data = manifest(repo)
    data["schedules"]["pulse"]["allow"] = ["Bash(git push origin HEAD:main)"]
    (repo / FILE).write_text(json.dumps(data))
    pulse = specs(data, repo)[1][0]
    assert main not in pulse.cli_args


def test_init_imports_approved_permissions(tmp_path: Path) -> None:
    from wttr.setup import existing_permissions

    repo = make_repo(tmp_path)
    (repo / ".claude" / "settings.local.json").write_text(json.dumps({"permissions": {
        "allow": [
            "Bash(npm run:*)", "Bash(git *)", "Bash(cp /tmp/x.ts nextjs/x.ts)", "WebFetch(domain:)",
            "Bash(*)", "Bash(sudo ls)", "mcp__cogny__list", f"Bash(git -C {repo} status)",
            "WebFetch(domain:example.com)",
        ],
        "deny": ["Bash(rm -rf:*)"],
    }}))  # fmt: skip
    (repo / "opencode.json").write_text(
        json.dumps({"permission": {"bash": {"make *": "allow", "dd *": "deny"}}})
    )
    found = existing_permissions(repo)
    assert found.allow == [
        "Bash(npm run *)", "Bash(git *)", "Bash(git -C {repo} status)",
        "WebFetch(domain:example.com)", "Bash(make *)",
    ]  # fmt: skip
    assert found.deny == ["Bash(rm -rf *)", "Bash(dd *)"]
    reasons = dict(found.skipped)
    assert reasons["Bash(cp /tmp/x.ts nextjs/x.ts)"] == "names a path outside the repo"
    assert (
        reasons["Bash(*)"].startswith("allows everything") and "never" in reasons["Bash(sudo ls)"]
    )
    assert "mcp__cogny__list" not in reasons  # MCP servers are all allowed anyway
    data = draft(repo)
    assert "Bash(npm run *)" in data["allow"] and data["deny"] == found.deny
    _, jobs, _ = specs(manifest(repo, allow=data["allow"], deny=data["deny"]), repo)
    pulse = jobs[0]
    assert pulse.cli_args[pulse.cli_args.index("Bash(dd *)") - 1] == "--disallowedTools"
    assert f"Bash(git -C {repo} status)" in pulse.cli_args  # {repo} filled back in


def test_init_offers_to_move_skills_and_link_them(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    env = {"AGENTCRON_CONFIG_DIR": str(tmp_path / "cfg"), "XDG_CONFIG_HOME": str(tmp_path / "x")}
    answers = iter(["y", "n"])  # move the skills, then decline writing jobs
    out = io.StringIO()
    run_init(
        repo, agent=False, client=cast(Client, FakeAgentcron()), env=env,
        ask=lambda q: next(answers), out=out, home=tmp_path,
    )  # fmt: skip
    assert (repo / "skills" / "pulse" / "SKILL.md").is_file()
    for folder in (".claude/skills", ".opencode/skills"):
        assert (repo / folder).is_symlink() and (repo / folder / "pulse" / "SKILL.md").is_file()
    assert not (repo / ".agents" / "skills").is_symlink()  # it holds its own skills (seo)
    assert set(skills(repo)) == {"pulse", "seo"}
    assert "moved .claude/skills to skills/" in out.getvalue()


def test_import_refuses_rules_that_run_anything(tmp_path: Path) -> None:
    from wttr.manifest import rule_problem

    for rule in ["Bash(bash -i *)", "Bash(bash -c *)", "Bash(sh *)", "Bash(source *)",
                 "Bash(eval *)", "Bash(env *)"]:  # fmt: skip
        assert "shell" in rule_problem(rule), rule
    assert "own agent setup" in rule_problem("Bash(claude mcp add *)")
    for fine in [
        "Bash(source .env)",
        "Bash(bash --version)",
        "Bash(make test)",
        "Bash(envsubst *)",
    ]:
        assert rule_problem(fine) == "", fine


def test_moving_skills_keeps_relative_links_working(tmp_path: Path) -> None:
    from wttr.setup import link_skills

    repo = make_repo(tmp_path)
    shared = repo / ".agents" / "skills" / "seo"
    (repo / ".claude" / "skills" / "seo").symlink_to(Path("../../.agents/skills/seo"))
    link_skills(repo, repo / ".claude" / "skills")
    assert (repo / "skills" / "seo" / "SKILL.md").read_text() == (shared / "SKILL.md").read_text()
    assert os.readlink(repo / "skills" / "seo") == "../.agents/skills/seo"


def test_every_run_starts_from_the_newest_base_branch(tmp_path: Path) -> None:
    data = {
        "project": "shop",
        "setup": ["git fetch origin", "ln -s {repo}/.env .env"],
        "schedules": {"pulse": {"cron": "0 9 * * *"}},
        "runner": {"ship": "push"},
    }
    _, jobs, _ = specs(data, tmp_path, base="trunk")
    pulse, tickets = jobs
    steps = pulse.prompt.split("run these, one per command:\n", 1)[1].splitlines()[:3]
    assert [s.strip() for s in steps] == [
        "git fetch origin",
        "git switch --detach origin/trunk",
        f"ln -s {tmp_path}/.env .env",
    ]  # fetch is not repeated
    assert "Bash(git switch --detach origin/trunk)" in pulse.cli_args
    assert "git switch -c ticket-<id> origin/trunk" in tickets.prompt
    assert "git rebase origin/trunk" in tickets.prompt and "origin/main" not in tickets.prompt
    _, jobs, _ = specs({**data, "base": "release"}, tmp_path, base="trunk")
    assert "origin/release" in jobs[0].prompt
    with pytest.raises(ManifestError, match="not a branch name"):
        specs({**data, "base": "-x; rm"}, tmp_path)


def test_tickets_setting_steers_where_runs_file(tmp_path: Path) -> None:
    data: dict[str, Any] = {
        "project": "shop",
        "tickets": "decide",
        "schedules": {"a": {"cron": "0 9 * * *"}, "b": {"cron": "0 9 * * *", "tickets": "inbox"},
                      "c": {"cron": "0 9 * * *", "tickets": "todo"}},
    }  # fmt: skip
    _, jobs, _ = specs(data, tmp_path)
    decide, inbox, todo = jobs[:3]
    assert "Add --todo to wttr add when" in decide.prompt
    assert "Bash(wttr add * --todo*)" not in decide.cli_args
    assert "--todo" not in inbox.prompt and "Bash(wttr add * --todo*)" in inbox.cli_args
    assert "always add --todo" in todo.prompt
    assert (
        "Bash(wttr add * --todo*)"
        in specs({"project": "shop", "schedules": {"a": {"cron": "0 9 * * *"}}}, tmp_path)[1][
            0
        ].cli_args
    )  # inbox is the default
    with pytest.raises(ManifestError, match="one of inbox, decide, todo"):
        specs({**data, "tickets": "yolo"}, tmp_path)


def test_every_run_may_read_the_board(tmp_path: Path) -> None:
    data = {"project": "shop", "schedules": {"a": {"cron": "0 9 * * *"}}}
    for job in specs(data, tmp_path)[1]:
        assert {"Bash(wttr list)", "Bash(wttr show *)", "Bash(wttr --help)"} <= set(job.cli_args)


def test_schedules_are_told_the_exact_checks(tmp_path: Path) -> None:
    data = {
        "project": "shop",
        "schedules": {"a": {"cron": "0 9 * * *"}},
        "runner": {"checks": ["cd web && npm run test", "make lint"]},
    }
    prompt = specs(data, tmp_path)[1][0].prompt
    assert "each run exactly like this:\n    cd web && npm run test\n    make lint" in prompt
    assert "run it with python3" not in prompt


def test_auto_permissions_use_claude_auto_mode(tmp_path: Path) -> None:
    data = {
        "project": "shop",
        "permissions": "auto",
        "schedules": {
            "a": {"cron": "0 9 * * *"},
            "b": {"cron": "0 9 * * *", "permissions": "rules"},
        },
        "runner": {"checks": ["make test"]},
    }
    a, b, runner = specs(data, tmp_path)[1]
    for job in (a, runner):
        assert job.cli_args[job.cli_args.index("--permission-mode") + 1] == "auto"
        assert "Bash(git push --force*)" in job.cli_args  # block rules still apply
        assert "an automatic check reviews each action" in job.prompt
        assert "One simple command per call" not in job.prompt
        assert "Rules:" in job.prompt
    assert b.cli_args[b.cli_args.index("--permission-mode") + 1] == "acceptEdits"
    assert "One simple command per call" in b.prompt


def test_permissions_must_be_rules_or_auto(tmp_path: Path) -> None:
    with pytest.raises(ManifestError, match="permissions: one of rules, auto"):
        specs({"project": "shop", "permissions": "bypassPermissions", "schedules": {}}, tmp_path)


def test_project_notes_reach_every_run(tmp_path: Path) -> None:
    data = {
        "project": "shop",
        "notes": "Ship improvements yourself.",
        "schedules": {"a": {"cron": "0 9 * * *", "notes": "Measure first."}},
        "runner": {},
    }
    a, runner = specs(data, tmp_path)[1]
    assert "Ship improvements yourself.\nMeasure first." in a.prompt
    assert "Ship improvements yourself." in runner.prompt


def test_with_ship_pr_an_open_pull_request_is_handed_back_to_the_owner(tmp_path: Path) -> None:
    data = {"project": "shop", "schedules": {}, "runner": {"ship": "pr"}}
    _, [tickets], _ = specs(data, tmp_path)
    assert "--ask" in tickets.prompt and "PR ready for you to merge" in tickets.prompt
    assert "Never --done\n   while the PR is open" in tickets.prompt
    assert "gh pr merge" not in tickets.prompt
