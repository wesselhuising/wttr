"""`wttr init` and `import`: put a project's schedules on the board in one go.

init drafts wttr.json from what the repo has (skills, checks, setup steps), then
opens an interactive session in whichever agent CLI is installed (Claude Code, Codex,
OpenCode, Gemini) to decide the details with the owner and finish the file. When that
session ends, the import shows every job file it would write and asks before writing any.

The agent only ever edits the manifest in the repo. Job files are written by this module,
from manifest.py's templates, after the owner's y; agentcron must accept each one or it is
rolled back.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, TextIO

from . import manifest as manifest_module
from .agentcron import Client
from .editing import FileChange, Proposal, apply, config_dir
from .manifest import FILE, NEVER, PLACEHOLDER, JobSpec, Mcp, Plan, plan, rule_problem
from .paths import config_dir as wttr_config_dir
from .sanitize import clean_line, clean_text

# skills/ first: the harness-neutral home, linked from the harness folders (see link_skills).
SKILL_DIRS = ("skills", ".claude/skills", ".agents/skills", ".opencode/skills", ".opencode/skill")
LINKS = (".claude/skills", ".agents/skills", ".opencode/skills")


@dataclass(frozen=True)
class Harness:
    name: str
    binary: str
    argv: Callable[[str, str, str], list[str]]  # (binary path, repo, first message)


HARNESSES = (
    Harness("claude", "claude", lambda b, repo, msg: [b, msg]),
    Harness("codex", "codex", lambda b, repo, msg: [b, msg]),
    Harness("opencode", "opencode", lambda b, repo, msg: [b, repo, "--prompt", msg]),
    Harness("gemini", "gemini", lambda b, repo, msg: [b, "-i", msg]),
)


def find_harness(
    wanted: str = "", which: Callable[[str], str | None] = shutil.which
) -> tuple[Harness, str] | None:
    """The agent CLI to use: the one asked for, else the first installed (claude first)."""
    for harness in HARNESSES:
        if wanted and harness.name != wanted:
            continue
        path = which(harness.binary)
        if path:
            return harness, path
    return None


# -- scan --------------------------------------------------------------------------------


def _description(skill_md: Path) -> str:
    try:
        text = skill_md.read_text(encoding="utf-8", errors="replace")[:4000]
    except OSError:
        return ""
    for line in text.splitlines():
        if line.startswith("description:"):
            return clean_line(line.partition(":")[2].strip().strip("\"'"))[:200]
    return ""


def skills(repo: Path) -> dict[str, str]:
    """Skill name -> where it is and its description, for every project-scoped skill."""
    found: dict[str, str] = {}
    for folder in SKILL_DIRS:
        base = repo / folder
        if not base.is_dir():
            continue
        for skill_md in sorted(base.glob("*/SKILL.md")):
            name = skill_md.parent.name
            found.setdefault(name, f"{folder}/{name}: {_description(skill_md)}".rstrip(": "))
    return found


def _package_checks(repo: Path) -> list[str]:
    checks = []
    for package in [*sorted(repo.glob("*/package.json")), repo / "package.json"]:
        if not package.is_file() or "node_modules" in package.parts:
            continue
        try:
            scripts = json.loads(package.read_text(encoding="utf-8")).get("scripts") or {}
        except (OSError, ValueError, AttributeError):
            continue
        where = "" if package.parent == repo else f"cd {package.parent.name} && "
        checks += [f"{where}npm run {s}" for s in ("test", "lint", "build") if s in scripts]
    return checks


def _make_targets(repo: Path) -> list[str]:
    try:
        text = (repo / "Makefile").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    targets = {
        line.split(":")[0] for line in text.splitlines() if line[:1].isalpha() and ":" in line
    }
    return [f"make {t}" for t in ("test", "lint", "check") if t in targets]


@dataclass
class Permissions:
    """Rules the owner already approved in the repo's agent settings, made usable in runs."""

    allow: list[str]
    deny: list[str]
    skipped: list[tuple[str, str]]  # (rule, why it was left out)
    sources: list[str]


LEGACY_PREFIX = re.compile(r"^Bash\((.*):\*\)$")  # Bash(npm run:*) -> Bash(npm run *)
ABSOLUTE = re.compile(r"(?<![\w.])/(?:Users|home|tmp|private|var)/")


def _claude_rules(settings: dict[str, Any]) -> tuple[list[str], list[str]]:
    perms = settings.get("permissions")
    if not isinstance(perms, dict):
        return [], []

    def strings(key: str) -> list[str]:
        value = perms.get(key)
        return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []

    return strings("allow"), strings("deny")


def _opencode_rules(config: dict[str, Any]) -> tuple[list[str], list[str]]:
    """OpenCode: permission.bash {"git *": "allow"}, permission.edit/webfetch "allow"."""
    perms = config.get("permission")
    allow: list[str] = []
    deny: list[str] = []
    if not isinstance(perms, dict):
        return allow, deny
    bash = perms.get("bash")
    if isinstance(bash, dict):
        for pattern, verdict in bash.items():
            if isinstance(pattern, str) and verdict in ("allow", "deny"):
                (allow if verdict == "allow" else deny).append(
                    "Bash" if pattern == "*" else f"Bash({pattern})"
                )
    elif bash in ("allow", "deny"):
        (allow if bash == "allow" else deny).append("Bash")
    for key, tool in (("webfetch", "WebFetch"), ("edit", "Edit")):
        if perms.get(key) == "deny":
            deny.append(tool)
    return allow, deny


def _normal(rule: str, repo: Path) -> str:
    rule = rule.strip().replace(str(repo), "{repo}")
    legacy = LEGACY_PREFIX.match(rule)
    return f"Bash({legacy.group(1)} *)" if legacy else rule


def existing_permissions(repo: Path) -> Permissions:
    """The allow and deny rules in the repo's Claude Code and OpenCode settings."""
    found = Permissions([], [], [], [])
    sources: list[tuple[Path, Callable[[dict[str, Any]], tuple[list[str], list[str]]]]] = [
        (repo / ".claude" / "settings.json", _claude_rules),
        (repo / ".claude" / "settings.local.json", _claude_rules),
        (repo / "opencode.json", _opencode_rules),
        (repo / ".opencode" / "opencode.json", _opencode_rules),
    ]
    for path, read in sources:
        data = _json(path)
        if not data:
            continue
        allow, deny = read(data)
        if allow or deny:
            found.sources.append(str(path.relative_to(repo)))
        for raw in allow:
            rule = _normal(raw, repo)
            if ABSOLUTE.search(rule):
                found.skipped.append((raw, "names a path outside the repo"))
            elif rule.endswith("(domain:)"):
                found.skipped.append((raw, "has no domain"))
            elif rule.startswith("mcp__"):
                continue  # every installed MCP server is allowed already
            elif rule_problem(rule):
                found.skipped.append((raw, rule_problem(rule)))
            elif rule not in found.allow:
                found.allow.append(rule)
        for raw in deny:
            rule = _normal(raw, repo)
            if rule not in found.deny:
                found.deny.append(rule)
    return found


def skills_to_link(repo: Path) -> Path | None:
    """The harness folder whose skills should move to skills/, or None when nothing to do."""
    if (repo / "skills").exists():
        return None
    for folder in LINKS:
        path = repo / folder
        if path.is_dir() and not path.is_symlink() and any(path.glob("*/SKILL.md")):
            return path
    return None


def link_skills(repo: Path, source: Path) -> list[str]:
    """Move source's skills to skills/ and link every harness folder to it.

    Scheduled runs cannot write in .claude/ (Claude Code protects it), but can edit skills/;
    and one folder serves Claude Code (.claude/skills), Codex (.agents/skills) and OpenCode
    (.opencode/skills) alike. Folders that hold other skills are left alone.
    """
    target = repo / "skills"
    # Relative links inside (a skill installed elsewhere and linked in) point from the old
    # depth: point them at the same place from the new one.
    relinks = {}
    for entry in source.iterdir():
        if entry.is_symlink() and not os.path.isabs(os.readlink(entry)):
            aim = os.path.normpath(os.path.join(source, os.readlink(entry)))
            relinks[entry.name] = os.path.relpath(aim, target)
    source.rename(target)
    for name, aim in relinks.items():
        (target / name).unlink()
        (target / name).symlink_to(aim)
    done = [f"moved {source.relative_to(repo)} to skills/"]
    for folder in LINKS:
        link = repo / folder
        if link.exists() or link.is_symlink():
            continue
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(Path("..") / "skills", target_is_directory=True)
        done.append(f"linked {folder} -> skills")
    return done


def draft(repo: Path) -> dict[str, Any]:
    """A first manifest from what the repo has. Every schedule starts switched off."""
    setup = []
    if (repo / ".env").exists():
        setup.append("ln -s {repo}/.env .env")
    for modules in [*sorted(repo.glob("*/node_modules")), repo / "node_modules"]:
        if modules.is_dir():
            rel = modules.relative_to(repo).as_posix()
            setup.append(f"ln -s {{repo}}/{rel} {rel}")
    setup += ["git fetch origin", "git rebase origin/main"]
    checks = _package_checks(repo) + _make_targets(repo)
    if (repo / "uv.lock").exists():
        checks.append("uv run pytest")
    allow = []
    if any("npm" in c for c in checks):
        allow += ["Bash(npm *)", "Bash(npx *)", "Bash(node *)"]
    if any(c.startswith("make") for c in checks):
        allow.append("Bash(make *)")
    if (repo / "uv.lock").exists():
        allow.append("Bash(uv *)")
    approved = existing_permissions(repo)
    allow += [rule for rule in approved.allow if rule not in allow]
    schedules = {
        name: {"skill": name, "cron": "", "enabled": False, "timeout": "30m", "about": about}
        for name, about in skills(repo).items()
    }
    result: dict[str, Any] = {
        "version": 1,
        "project": repo.name.lower(),
        "setup": setup,
        "allow": allow,
        "deny": approved.deny,
        "schedules": schedules,
        "runner": {"enabled": True, "ship": "pr", "checks": checks, "allow": [], "timeout": "90m"},
    }
    return result


SETUP_PROMPT = """Set up this repository's scheduled agent work on wttr.

{file} in this folder is a first draft I made from the repo: the project's skills (all
switched off), setup steps for a fresh git worktree, the checks I found, and the "ticket
runner" that works on board tickets the owner moves to To do. The format:
{format}
Every job also gets, from the board itself: live output, the worktree setup steps, filing
tasks with wttr add, read-only shell tools, and blocks on force-push, sudo,
agentcron and editing ~/.config or ~/.claude. Do not add those.

Do this with the owner, one short question at a time:
1. Read each skill (its SKILL.md and scripts) and the repo's CLAUDE.md or AGENTS.md. For each
   skill say in one line what it does, and propose whether to schedule it and how often
   (a five-field cron line, local time), and a timeout. Ask which to switch on.
2. For each schedule that is on, list the commands its skill runs and put them in its
   "allow" as permission rules, as narrow as works: Bash(./script.sh), Bash(npm run build),
   Bash(curl * https://example.com/*). Never Bash, Bash(*), sudo or agentcron.
3. Check the setup steps and the runner's checks against how this repo is really built and
   tested. Ask how far a ticket may go once it is in To do: open a PR (pr), merge it
   when the checks pass (pr-merge), or push straight to main (push).
4. Write {file}, then run: wttr import --check
   and fix anything it reports until it says the plan is fine.
5. Tell the owner to exit this session; the import then shows every job and asks before
   creating them.

Edit only {file}. Do not create or change agentcron jobs, skills or other files.
"""


# -- import ------------------------------------------------------------------------------


def drafter(client: Client) -> Callable[[JobSpec, str], tuple[str, str]]:
    def make(job: JobSpec, repo: str) -> tuple[str, str]:
        return client.draft_job(
            job.name,
            schedule=PLACEHOLDER if job.schedule == NEVER else job.schedule,
            prompt=job.prompt,
            args=job.args,
            repo=repo,
            timeout=job.timeout,
            catchup=job.catchup,
            timezone=job.timezone,
            runner=job.runner,
            command=job.command,
        )

    return make


def _json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def installed_mcp(repo: Path, home: Path) -> tuple[dict[str, Any], list[str]]:
    """(the project's servers: .mcp.json plus local scope, every server name incl. user's)."""
    claude = _json(home / ".claude.json")
    project: dict[str, Any] = {}
    servers = _json(repo / ".mcp.json").get("mcpServers")
    if isinstance(servers, dict):
        project.update(servers)
    local = (claude.get("projects") or {}).get(str(repo)) or {}
    if isinstance(local, dict) and isinstance(local.get("mcpServers"), dict):
        project.update(local["mcpServers"])
    user = claude.get("mcpServers")
    names = [*project, *(user if isinstance(user, dict) else {})]
    return project, list(dict.fromkeys(names))


def write_private(path: Path, text: str) -> None:
    """Write a file only the owner can read (it may hold MCP tokens)."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def describe(result: Plan, out: TextIO) -> None:
    for error in result.errors:
        print(f"error: {clean_line(error)}", file=out)
    for change in result.changes:
        verb = "create" if not change.old else "update"
        print(f"\n== {verb} {change.path}", file=out)
        for line in change.diff:
            print(clean_line(line), file=out)
    for name in result.unchanged:
        print(f"unchanged: {name}", file=out)
    for name in result.leftover:
        print(
            f"no longer in the manifest but still there: {name} "
            f"(remove it with: agentcron rm {name})",
            file=out,
        )


def _accepted(client: Client, name: str) -> Callable[[], str]:
    """agentcron's verdict on a job file just written: "" when it loads."""
    return lambda: client.show(name).error


@dataclass
class ImportPlan:
    """An import's plan, and the project's MCP file when that has to be (re)written."""

    result: Plan
    jobs_dir: Path
    mcp_path: Path
    mcp_text: str
    mcp_stale: bool
    mcp_names: list[str]


def import_plan(
    repo: Path,
    client: Client,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    manifest: Mapping[str, Any] | None = None,
) -> ImportPlan:
    """What an import of this repository would write. Writes nothing."""
    jobs_dir = config_dir(env) / "jobs"
    project_servers, names = installed_mcp(repo.resolve(), home or Path.home())
    mcp_dir = wttr_config_dir(env) / "mcp"
    mcp_text = json.dumps({"mcpServers": project_servers}, indent=2) + "\n"

    def mcp(project: str) -> Mcp:
        path = str(mcp_dir / f"{project}.json") if project_servers else ""
        return Mcp(path, tuple(names))

    result = plan(repo, jobs_dir, drafter(client), mcp, data=manifest)
    mcp_path = mcp_dir / f"{result.project}.json"
    mcp_stale = bool(project_servers) and (
        not mcp_path.exists() or mcp_path.read_text(encoding="utf-8") != mcp_text
    )
    return ImportPlan(result, jobs_dir, mcp_path, mcp_text, mcp_stale, list(names))


def write_changes(changes: list[FileChange], client: Client) -> list[tuple[str, bool, str]]:
    """Write job files, each accepted by agentcron or undone: (name, ok, message)."""
    done = []
    for change in changes:
        change.path.parent.mkdir(parents=True, exist_ok=True)
        name = change.path.stem
        message = apply(Proposal(name, "import", [change]), _accepted(client, name))
        done.append((name, message.startswith("Changed"), message))
    return done


def run_import(
    repo: Path,
    *,
    check: bool,
    client: Client,
    env: Mapping[str, str] | None = None,
    ask: Callable[[str], str] = input,
    out: TextIO,
    home: Path | None = None,
    manifest: Mapping[str, Any] | None = None,
) -> int:
    """Show the plan; with the owner's y, write the job files. 0 when all is well.

    manifest: the wttr.json to import instead of the working copy's (main's, for --main).
    """
    p = import_plan(repo, client, env, home, manifest)
    result = p.result
    if p.mcp_names:
        names = ", ".join(clean_line(n) for n in p.mcp_names)
        print(f"MCP servers every job may use: {names}", file=out)
    describe(result, out)
    if result.errors:
        print(f"\nNothing written: fix {FILE} and import again.", file=out)
        return 1
    if not result.changes and not p.mcp_stale:
        print("\nThe jobs already match the manifest.", file=out)
        return 0
    if p.mcp_stale:
        print(
            f"\n== write {p.mcp_path} (the project's MCP servers, readable only by you)", file=out
        )
    if check:
        print(f"\nThe plan is fine: {len(result.changes)} job file(s) to write.", file=out)
        return 0
    answer = ask(f"\nWrite these {len(result.changes)} job file(s) to {p.jobs_dir}? [y/N] ")
    if answer.strip().lower() not in ("y", "yes"):
        print("Nothing written.", file=out)
        return 1
    if p.mcp_stale:
        write_private(p.mcp_path, p.mcp_text)
    failed = 0
    for name, ok, message in write_changes(result.changes, client):
        failed += not ok
        print(f"{'ok' if ok else 'FAILED'}: {name}: {clean_line(message)}", file=out)
    if not failed:
        print(
            f"\nDone. Open the board (wttr) to see {result.project}'s schedules.",
            file=out,
        )
    return 1 if failed else 0


def merge_permissions(manifest: Path, approved: Permissions) -> int:
    """Add approved rules the manifest does not have yet; returns how many."""
    data = _json(manifest)
    if not data:
        return 0
    added = 0
    for key, rules in (("allow", approved.allow), ("deny", approved.deny)):
        value = data.get(key)
        have: list[Any] = value if isinstance(value, list) else []
        new = [rule for rule in rules if rule not in have]
        if new:
            data[key] = [*have, *new]
            added += len(new)
    if added:
        manifest.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return added


def report_permissions(approved: Permissions, out: TextIO) -> None:
    if not approved.sources:
        return
    print(
        f"Permissions from {', '.join(approved.sources)}: {len(approved.allow)} allowed, "
        f"{len(approved.deny)} blocked, {len(approved.skipped)} left out:",
        file=out,
    )
    for rule, why in approved.skipped:
        print(f"  left out {clean_line(rule)[:90]}: {why}", file=out)


def run_init(
    repo: Path,
    *,
    harness: str = "",
    agent: bool = True,
    client: Client,
    env: Mapping[str, str] | None = None,
    run: Callable[..., Any] = subprocess.run,
    which: Callable[[str], str | None] = shutil.which,
    ask: Callable[[str], str] = input,
    out: TextIO,
    home: Path | None = None,
) -> int:
    manifest = repo / FILE
    source = skills_to_link(repo)
    if source is not None:
        question = (
            f"Move {source.relative_to(repo)} to skills/ and link .claude/skills, .agents/skills "
            "and .opencode/skills to it? Scheduled runs cannot edit skills under .claude/, and "
            "one folder works for every agent CLI. Commit the move afterwards. [y/N] "
        )
        if ask(question).strip().lower() in ("y", "yes"):
            for line in link_skills(repo, source):
                print(line, file=out)
    approved = existing_permissions(repo)
    if manifest.exists():
        print(f"{manifest} exists: the session will change it.", file=out)
        added = merge_permissions(manifest, approved)
        if added:
            print(f"Added {added} rule(s) from your agent settings to its allow/deny.", file=out)
    else:
        manifest.write_text(json.dumps(draft(repo), indent=2) + "\n", encoding="utf-8")
        print(f"Wrote a first draft: {manifest}", file=out)
    report_permissions(approved, out)
    if agent:
        found = find_harness(harness, which)
        if found is None:
            wanted = harness or "claude, codex, opencode or gemini"
            print(f"No agent CLI found ({wanted}); edit {FILE} yourself, then import.", file=out)
        else:
            chosen, path = found
            print(f"Opening {chosen.name} to finish {FILE} with you…\n", file=out)
            message = SETUP_PROMPT.format(file=FILE, format=manifest_module.__doc__ or "")
            run(chosen.argv(path, str(repo), message), cwd=repo, check=False)
    else:
        print(f"Edit {FILE}, then import.", file=out)
    return run_import(repo, check=False, client=client, env=env, ask=ask, out=out, home=home)


def repo_root(path: str, run: Callable[..., Any] = subprocess.run) -> Path | None:
    """The top folder of the git repository at path (the main checkout, not a worktree)."""
    try:
        proc = run(
            ["git", "rev-parse", "--show-toplevel"], cwd=path or os.getcwd(),
            capture_output=True, text=True, timeout=5, stdin=subprocess.DEVNULL, check=False,
        )  # fmt: skip
    except (OSError, subprocess.TimeoutExpired):
        return None
    top = clean_text(proc.stdout or "").strip()
    return Path(top) if proc.returncode == 0 and top else None
