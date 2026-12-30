"""Change a schedule (its agentcron job file and its skill) by asking Claude, safely.

Claude never edits the real files. It gets copies in a scratch folder, with only the Read,
Edit and Write tools, and the board shows the person a diff. Only when they press y are
the changed files written back, the job file first checked by agentcron itself and restored
when agentcron no longer accepts it.
"""

from __future__ import annotations

import difflib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .agentcron import JOB_NAME
from .page import Line, Section
from .sanitize import clean_line, clean_text

SKILL_REF = re.compile(r"Use the ([A-Za-z0-9][A-Za-z0-9_.-]{0,80}) skill")
TIMEOUT = 600.0  # seconds Claude may take to draft a change
MAX_FILE = 1_000_000
Runner = Callable[..., "subprocess.CompletedProcess[str]"]


def config_dir(env: Mapping[str, str] | None = None) -> Path:
    """agentcron's config folder, found the way agentcron finds it."""
    env = os.environ if env is None else env
    if env.get("AGENTCRON_CONFIG_DIR"):
        return Path(env["AGENTCRON_CONFIG_DIR"])
    base = env.get("XDG_CONFIG_HOME", "")
    root = Path(base) if base and os.path.isabs(base) else Path.home() / ".config"
    return root / "agentcron"


def job_file(name: str, env: Mapping[str, str] | None = None) -> Path | None:
    if not JOB_NAME.fullmatch(name):
        return None
    path = config_dir(env) / "jobs" / f"{name}.toml"
    return path if path.is_file() else None


def skill_dir(job_text: str, repo: str, home: Path | None = None) -> Path | None:
    """The folder of the skill the job's prompt names ("Use the X skill.")."""
    match = SKILL_REF.search(job_text)
    if match is None:
        return None
    name = match.group(1)
    places = [Path(repo) / ".claude" / "skills" / name] if repo else []
    places.append((home or Path.home()) / ".claude" / "skills" / name)
    return next((place for place in places if (place / "SKILL.md").is_file()), None)


@dataclass
class FileChange:
    path: Path  # the real file
    old: str  # "" for a new file
    new: str

    @property
    def diff(self) -> list[str]:
        return list(
            difflib.unified_diff(
                self.old.splitlines(),
                self.new.splitlines(),
                fromfile="before",
                tofile="after",
                lineterm="",
                n=2,
            )
        )[2:]


@dataclass
class Proposal:
    job: str
    request: str
    changes: list[FileChange] = field(default_factory=list)
    explanation: str = ""
    error: str = ""
    runner: bool = False  # a ticket runner: make sure it is not paused once written
    then_start: int = 0  # the ticket to start once the runner exists

    @property
    def touches_permissions(self) -> bool:
        return any(
            ("allowedTools" in line or "permission-mode" in line or "--tools" in line)
            for change in self.changes
            if change.path.suffix == ".toml"
            for line in change.diff
            if line[:1] in "+-"
        )

    @property
    def drops_live_output(self) -> bool:
        """The job file loses stream-json, so its runs could no longer be watched live."""
        return any(
            change.path.suffix == ".toml" and LIVE in change.old and LIVE not in change.new
            for change in self.changes
        )


def _read(path: Path) -> str:
    if path.stat().st_size > MAX_FILE:
        raise OSError(f"{path} is too large to edit here")
    return path.read_text(encoding="utf-8")


def _files(folder: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for path in sorted(folder.rglob("*")):
        if path.is_file() and not path.is_symlink():
            try:
                out[str(path.relative_to(folder))] = _read(path)
            except (OSError, UnicodeDecodeError):
                continue  # binaries and huge files are left alone
    return out


LIVE = '"stream-json"'

PROMPT = """The owner of a scheduled agent job wants this change:

{request}

The job's agentcron definition is job.toml in this folder (TOML: schedule is a 5-field cron
line, prompt is what the agent is told, args are its Claude Code flags and permissions).
{skill_note}
Make the change by editing these files. Keep everything else as it is: no reformatting,
no unrelated edits. Do not add permissions (--allowedTools) unless the change needs them.
Always keep "--output-format", "stream-json", "--verbose" in args: the owner watches runs live.
Then reply with two or three sentences saying what you changed and why, for the owner.
"""


def propose(
    name: str,
    request: str,
    *,
    env: Mapping[str, str] | None = None,
    run: Runner = subprocess.run,
    which: Callable[[str], str | None] = shutil.which,
    home: Path | None = None,
) -> Proposal:
    """Ask Claude to draft the change on copies; nothing real is touched."""
    proposal = Proposal(name, request)
    job_path = job_file(name, env)
    if job_path is None:
        proposal.error = f"no job file for {clean_line(name)[:80]} in {config_dir(env)}/jobs"
        return proposal
    claude = which("claude")
    if claude is None:
        proposal.error = "claude is not installed or not on PATH"
        return proposal
    job_text = _read(job_path)
    repo_match = re.search(r'^repo\s*=\s*"([^"]*)"', job_text, re.MULTILINE)
    skill = skill_dir(job_text, repo_match.group(1) if repo_match else "", home)
    with tempfile.TemporaryDirectory(prefix="acboard-change-") as tmp:
        work = Path(tmp)
        (work / "job.toml").write_text(job_text, encoding="utf-8")
        before = {"job.toml": job_text}
        note = "There is no skill folder for this job."
        if skill is not None:
            shutil.copytree(skill, work / "skill", symlinks=True)
            before.update({f"skill/{k}": v for k, v in _files(work / "skill").items()})
            note = "The skill the job uses is in skill/ (SKILL.md and any files next to it)."
        prompt = PROMPT.format(request=request.strip(), skill_note=note)
        try:
            proc = run(
                [
                    claude, "-p", prompt, "--output-format", "json",
                    "--permission-mode", "acceptEdits", "--tools", "Read,Edit,Write,Glob",
                ],
                cwd=work, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=TIMEOUT, stdin=subprocess.DEVNULL, check=False,
            )  # fmt: skip
        except subprocess.TimeoutExpired:
            proposal.error = f"Claude did not finish within {TIMEOUT / 60:g} minutes"
            return proposal
        except OSError as exc:
            proposal.error = f"could not run claude: {exc.strerror or exc}"
            return proposal
        try:
            reply = json.loads(proc.stdout or "{}")
        except ValueError:
            reply = {}
        result = reply.get("result") if isinstance(reply, dict) else None
        proposal.explanation = clean_text(result).strip() if isinstance(result, str) else ""
        if proc.returncode != 0 and not proposal.explanation:
            proposal.error = f"claude failed (exit {proc.returncode})"
            return proposal
        after = {"job.toml": _read(work / "job.toml")}
        if skill is not None:
            after.update({f"skill/{k}": v for k, v in _files(work / "skill").items()})
    for key, new in after.items():
        old = before.get(key, "")
        if new == old:
            continue
        real = job_path if key == "job.toml" else skill / key[len("skill/") :]  # type: ignore[operator]
        proposal.changes.append(FileChange(real, old, new))
    return proposal


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def apply(proposal: Proposal, check: Callable[[], str]) -> str:
    """Write the changes; check() returns an error when agentcron rejects the job file."""
    if not proposal.changes:
        return "Nothing to change"
    stamp = time.strftime("%Y%m%dT%H%M%S")
    backups: list[tuple[Path, Path | None]] = []
    for change in proposal.changes:
        backup = None
        if change.path.exists():
            backup = change.path.with_name(f".{change.path.name}.{stamp}.bak")
            shutil.copy2(change.path, backup)
        backups.append((change.path, backup))
        _write(change.path, change.new)
    error = check()
    if error:
        for path, backup in backups:
            if backup is not None:
                os.replace(backup, path)
            else:
                path.unlink(missing_ok=True)
        return f"agentcron rejected the change, so it was undone: {error}"
    for _, backup in backups:
        if backup is not None:
            backup.unlink(missing_ok=True)
    return f"Changed {len(proposal.changes)} file(s) of {proposal.job}"


def proposal_page(proposal: Proposal) -> list[Section]:
    """The diff, framed: what Claude says, then each file with + and - lines coloured."""
    if proposal.error:
        return [Section("Could not draft the change", [[(proposal.error, "error")]], on=True)]
    said = proposal.explanation or "(Claude said nothing)"
    sections = [
        Section("You asked", [[(line, "normal")] for line in proposal.request.splitlines()]),
        Section("Claude", [[(line, "normal")] for line in said.splitlines()]),
    ]
    if not proposal.changes:
        sections.append(Section("Changes", [[("Claude changed no files.", "warn")]]))
        return sections
    if proposal.drops_live_output:
        lost: Line = [
            ("This removes live output (stream-json): you could not watch its runs.", "error")
        ]
        sections.append(Section("Careful", [lost], on=True))
    if proposal.touches_permissions:
        warning: Line = [("This changes the job's permissions: read the args lines.", "warn")]
        sections.append(Section("Careful", [warning], on=True))
    for change in proposal.changes:
        lines: list[Line] = []
        for line in change.diff:
            style = "ok" if line.startswith("+") else "error" if line.startswith("-") else "dim"
            if line.startswith("@@"):
                style = "heading"
            lines.append([(line, style)])
        label = "new file" if not change.old else f"{len(change.diff)} diff lines"
        sections.append(Section(f"{change.path}  ·  {label}", lines))
    return sections
