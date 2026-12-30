from __future__ import annotations

from pathlib import Path

from wttr.worker import allowed_tools, draft_worker

JOB = '''schedule = "23 9 * * *"
runner = "claude"
repo = "/src/shop"
prompt = """
Use the {skill} skill.

Before you start, run these, one per command:
  ln -s /src/shop/.env .env
  git fetch origin

While you work:
"""
args = [
  "--permission-mode", "acceptEdits",
  "--allowedTools", "Bash(wttr add *)",
  "--allowedTools", "Skill({skill})",
  "--allowedTools", "Bash(.claude/skills/{skill}/run.sh)",
  "--allowedTools", "Bash(git status *)", "--allowedTools", "Bash(make test)",
  {extra}
]
'''


def jobs(tmp_path: Path) -> dict[str, str]:
    folder = tmp_path / "cfg" / "jobs"
    folder.mkdir(parents=True)
    (folder / "shop-pulse.toml").write_text(
        JOB.format(skill="pulse", extra='"--allowedTools", "Bash(ssh box *)",')
    )
    (folder / "shop-seo.toml").write_text(JOB.format(skill="seo", extra=""))
    return {"AGENTCRON_CONFIG_DIR": str(tmp_path / "cfg")}


def test_allowed_tools() -> None:
    text = JOB.format(skill="x", extra="")
    assert allowed_tools(text) == [
        "Bash(wttr add *)", "Skill(x)", "Bash(.claude/skills/x/run.sh)",
        "Bash(git status *)", "Bash(make test)",
    ]  # fmt: skip
    assert allowed_tools("no args here") == []


def test_draft_takes_only_shared_permissions(tmp_path: Path) -> None:
    env = jobs(tmp_path)
    proposal = draft_worker("shop", ["shop-pulse", "shop-seo"], env)
    assert proposal.error == "" and proposal.job == "shop-tickets" and proposal.runner
    (change,) = proposal.changes
    assert change.path == tmp_path / "cfg" / "jobs" / "shop-tickets.toml" and change.old == ""
    text = change.new
    assert 'schedule = "0 0 31 2 *"' in text  # never fires; and never paused
    assert 'repo = "/src/shop"' in text and "memory = false" in text
    assert '"--output-format", "stream-json", "--verbose"' in text
    assert "Bash(wttr next *)" in text and "Bash(wttr comment *)" in text
    assert "Bash(make test)" in text and "Bash(git status *)" in text
    assert "ssh box" not in text  # only one of the two jobs has it
    assert "Skill(" not in text and ".claude/skills/" not in text
    assert "ln -s /src/shop/.env .env" in text  # the shared setup steps
    assert "skill-only ones left out" not in proposal.explanation  # differ per job
    assert not change.path.exists()  # a draft writes nothing


def test_draft_refuses_odd_projects(tmp_path: Path) -> None:
    env = jobs(tmp_path)
    assert draft_worker("", [], env).error == "a worker needs a project"
    assert "do not share one repo" in draft_worker("shop", [], env).error
    (tmp_path / "cfg" / "jobs" / "shop-tickets.toml").write_text("x")
    assert "already exists" in draft_worker("shop", ["shop-pulse"], env).error


def test_repair_gives_a_paused_runner_a_never_firing_schedule(tmp_path: Path) -> None:
    from wttr.worker import repair_runner

    env = jobs(tmp_path)
    path = tmp_path / "cfg" / "jobs" / "shop-tickets.toml"
    path.write_text(
        "# Created paused on purpose: it never fires on its own; S starts it.\n"
        'schedule = "0 9 1 1 *"\nrunner = "claude"\n'
    )
    proposal = repair_runner("shop-tickets", True, env)
    assert proposal.error == "" and proposal.runner
    (change,) = proposal.changes
    assert 'schedule = "0 0 31 2 *"' in change.new and "Do not pause it" in change.new
    assert 'runner = "claude"' in change.new and "0 9 1 1" in path.read_text()  # draft only
    path.write_text(change.new)
    assert repair_runner("shop-tickets", False, env).error == "shop-tickets looks fine already"
    assert repair_runner("shop-tickets", True, env).changes == []  # only needs resuming
    assert "cannot read" in repair_runner("nope-tickets", True, env).error
