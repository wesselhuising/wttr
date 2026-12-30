from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from wttr.editing import (
    Proposal,
    apply,
    config_dir,
    job_file,
    proposal_page,
    propose,
    skill_dir,
)
from wttr.page import plain

JOB = '''schedule = "23 9 * * *"
runner = "claude"
repo = "{repo}"
prompt = """
Use the pulse skill.
"""
args = ["--permission-mode", "acceptEdits"]
'''


@pytest.fixture
def setup(tmp_path: Path) -> dict[str, Any]:
    repo = tmp_path / "repo"
    skill = repo / ".claude" / "skills" / "pulse"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("# Pulse\nReport revenue.\n")
    (skill / "run.sh").write_text("echo hi\n")
    jobs = tmp_path / "cfg" / "jobs"
    jobs.mkdir(parents=True)
    path = jobs / "shop-pulse.toml"
    path.write_text(JOB.format(repo=repo))
    env = {"AGENTCRON_CONFIG_DIR": str(tmp_path / "cfg")}
    return {"repo": repo, "skill": skill, "job": path, "env": env}


class FakeClaude:
    """Edits the copies in its working folder the way Claude would."""

    def __init__(self, edit: Any, reply: str = "Moved it to 10:00.", code: int = 0) -> None:
        self.edit, self.reply, self.code = edit, reply, code
        self.calls: list[list[str]] = []
        self.cwd: Path | None = None

    def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(args)
        self.cwd = Path(kwargs["cwd"])
        self.edit(self.cwd)
        out = json.dumps({"type": "result", "result": self.reply})
        return subprocess.CompletedProcess(args, self.code, out, "")


def which(name: str) -> str:
    return f"/bin/{name}"


def test_finds_job_file_and_skill(setup: dict[str, Any], tmp_path: Path) -> None:
    assert config_dir({"XDG_CONFIG_HOME": "/x"}) == Path("/x/agentcron")
    assert job_file("shop-pulse", setup["env"]) == setup["job"]
    assert job_file("--evil", setup["env"]) is None and job_file("nope", setup["env"]) is None
    assert skill_dir(setup["job"].read_text(), str(setup["repo"]), tmp_path) == setup["skill"]
    assert skill_dir("no skill named", str(setup["repo"]), tmp_path) is None


def test_propose_edits_copies_only(setup: dict[str, Any], tmp_path: Path) -> None:
    def edit(work: Path) -> None:
        job = work / "job.toml"
        job.write_text(job.read_text().replace("23 9", "0 10"))
        (work / "skill" / "SKILL.md").write_text("# Pulse\nReport revenue and churn.\n")
        (work / "skill" / "notes.md").write_text("new\n")

    claude = FakeClaude(edit)
    proposal = propose(
        "shop-pulse", "run at 10 and add churn", env=setup["env"], run=claude, which=which,
        home=tmp_path,
    )  # fmt: skip
    assert proposal.error == "" and proposal.explanation == "Moved it to 10:00."
    args = claude.calls[0]
    assert args[args.index("--tools") + 1] == "Read,Edit,Write,Glob"  # no shell for Claude
    assert "run at 10 and add churn" in args[2]
    assert claude.cwd is not None and not claude.cwd.exists()  # scratch folder removed
    assert "23 9" in setup["job"].read_text()  # the real files are untouched
    assert sorted(c.path.name for c in proposal.changes) == [
        "SKILL.md",
        "notes.md",
        "shop-pulse.toml",
    ]
    assert not proposal.touches_permissions
    page = "\n".join(line for s in proposal_page(proposal) for line in plain(s))
    assert '-schedule = "23 9 * * *"' in page and '+schedule = "0 10 * * *"' in page


def test_apply_writes_and_undoes_when_agentcron_rejects(
    setup: dict[str, Any], tmp_path: Path
) -> None:
    def edit(work: Path) -> None:
        (work / "job.toml").write_text("schedule = broken\n")
        (work / "skill" / "new.md").write_text("x\n")

    proposal = propose(
        "shop-pulse", "x", env=setup["env"], run=FakeClaude(edit), which=which, home=tmp_path
    )
    before = setup["job"].read_text()
    message = apply(proposal, check=lambda: "invalid schedule")
    assert message.startswith("agentcron rejected the change, so it was undone")
    assert setup["job"].read_text() == before and not (setup["skill"] / "new.md").exists()
    assert not list(setup["job"].parent.glob(".*.bak"))
    assert apply(proposal, check=lambda: "") == "Changed 2 file(s) of shop-pulse"
    assert setup["job"].read_text() == "schedule = broken\n"
    assert not list(setup["job"].parent.glob(".*.bak"))


def test_permission_changes_are_flagged(setup: dict[str, Any], tmp_path: Path) -> None:
    def edit(work: Path) -> None:
        job = work / "job.toml"
        job.write_text(
            job.read_text().replace('"acceptEdits"]', '"acceptEdits", "--allowedTools", "Bash(*)"]')
        )

    proposal = propose(
        "shop-pulse", "x", env=setup["env"], run=FakeClaude(edit), which=which, home=tmp_path
    )
    assert proposal.touches_permissions
    titles = [s.title for s in proposal_page(proposal)]
    assert "Careful" in titles


def test_errors(setup: dict[str, Any], tmp_path: Path) -> None:
    assert "no job file" in propose("nope", "x", env=setup["env"], which=which).error
    assert (
        "not installed" in propose("shop-pulse", "x", env=setup["env"], which=lambda n: None).error
    )
    failed = FakeClaude(lambda work: None, reply="", code=1)
    proposal = propose("shop-pulse", "x", env=setup["env"], run=failed, which=which, home=tmp_path)
    assert proposal.error == "claude failed (exit 1)"
    assert [s.title for s in proposal_page(proposal)] == ["Could not draft the change"]
    nothing = propose(
        "shop-pulse",
        "x",
        env=setup["env"],
        run=FakeClaude(lambda w: None),
        which=which,
        home=tmp_path,
    )
    assert nothing.changes == [] and apply(nothing, check=lambda: "") == "Nothing to change"
    assert isinstance(nothing, Proposal)


def test_dropping_live_output_is_flagged(setup: dict[str, Any], tmp_path: Path) -> None:
    job = setup["job"]
    job.write_text(
        job.read_text().replace(
            "args = [", 'args = ["--output-format", "stream-json", "--verbose",'
        )
    )

    def edit(work: Path) -> None:
        copy = work / "job.toml"
        copy.write_text(
            copy.read_text().replace('"--output-format", "stream-json", "--verbose",', "")
        )

    proposal = propose(
        "shop-pulse", "x", env=setup["env"], run=FakeClaude(edit), which=which, home=tmp_path
    )
    assert proposal.drops_live_output
    page = "\n".join(line for s in proposal_page(proposal) for line in plain(s))
    assert "removes live output" in page
