"""Keeping the board tidy on its own, in `wttr serve` and in an open board alike.

- Later: a ticket parked until a date comes back on that date (Store.wake).
- Merged pull requests: a ticket handed back with "PR ready for you to merge: <link>"
  closes once that PR is merged (asked with `gh pr view`, read-only; skipped without gh).
- Quiet reports: a schedule's report closes when that schedule has run well a few times
  since without reporting it again. Only for schedules that repeat their reports (one of
  their tickets was seen twice or more). Only plain reports: not one waiting for the owner, being
  worked on, parked, or that the owner has commented on.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import shutil
import subprocess

from .agentcron import Client, JobsResult, parse_time
from .board import ASK_JOB, LEGACY_SUFFIX, WORKER_SUFFIX
from .storage import OWNER, Store, Task

EVERY = 600.0  # seconds between looks at quiet reports: one agentcron call per schedule


def today(now: dt.datetime | None = None) -> str:
    return (now or dt.datetime.now().astimezone()).date().isoformat()


def wake(store: Store, now: dt.datetime | None = None) -> list[Task]:
    return store.wake(today(now))


def _candidate(task: Task, jobs: JobsResult) -> bool:
    if task.status != "inbox" or task.agent or task.until or not task.job:
        return False
    if task.job == ASK_JOB or task.job.endswith((WORKER_SUFFIX, LEGACY_SUFFIX)):
        return False
    return jobs.get(task.job) is not None  # a schedule agentcron still has


def quiet_candidates(store: Store, jobs: JobsResult) -> list[tuple[Task, dt.datetime]]:
    """Plain reports with the time their schedule last reported them."""
    found: list[tuple[Task, dt.datetime]] = []
    everything = store.tasks()
    # Only schedules that do repeat their reports: silence from one that never does (it
    # checks the board and skips what is filed) says nothing about whether it is solved.
    repeating = {t.job for t in everything if t.seen > 1 and t.job}
    for task in everything:
        if task.job not in repeating or not _candidate(task, jobs):
            continue
        if any(c.author == OWNER for c in store.comments(task.id)):
            continue  # the owner is talking about it: theirs to close
        seen = [parse_time(s.seen_at) for s in store.sightings(task.id) if s.job == task.job]
        last = max([t for t in seen if t is not None], default=parse_time(task.created_at))
        if last is not None:
            found.append((task, last))
    return found


def good_runs(client: Client, names: set[str]) -> dict[str, list[dt.datetime]]:
    """Start times of each schedule's recent successful runs (one agentcron call each)."""
    starts: dict[str, list[dt.datetime]] = {}
    for name in sorted(names):
        result = client.runs(name, 20)
        if result.error:
            continue
        starts[name] = [
            t for r in result.runs if r.state == "succeeded"
            for t in [parse_time(r.started_at)] if t is not None
        ]  # fmt: skip
    return starts


def close(
    store: Store,
    found: list[tuple[Task, dt.datetime]],
    starts: dict[str, list[dt.datetime]],
    after: int,
) -> list[Task]:
    """Close the reports whose schedule ran well `after` times since without reporting them."""
    closed: list[Task] = []
    for task, last in found:
        current = store.get(task.id)
        if current is None or current.updated_at != task.updated_at:
            continue  # changed meanwhile: look again next time
        quiet = sum(started > last for started in starts.get(task.job, []))
        if after > 0 and quiet >= after:
            text = (
                f"Closed by wttr: {task.job} ran {quiet} times since its last report without "
                "reporting this again, so it looks solved. If it still holds, the schedule "
                "files it again; H moves it back."
            )
            closed.append(store.comment(task.id, text, author="wttr", status="done", agent=""))
    return closed


def close_quiet(store: Store, client: Client, jobs: JobsResult, after: int) -> list[Task]:
    """All three steps at once, for `wttr serve`."""
    if after <= 0:
        return []
    found = quiet_candidates(store, jobs)
    if not found:
        return []
    return close(store, found, good_runs(client, {t.job for t, _ in found}), after)


PR_LINK = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/pull/\d+")


def open_prs(store: Store) -> list[tuple[Task, str]]:
    """Tickets that wait for the owner with a pull request link in the latest comment of the
    runner (or anyone but the owner): the link of the PR that decides them."""
    found: list[tuple[Task, str]] = []
    for task in store.tasks():
        if task.status == "done" or task.agent != "waiting" or task.until:
            continue  # only tickets handed back to the owner; a parked one still has work
        comments = [c for c in store.comments(task.id) if c.author != OWNER]
        links = PR_LINK.findall(comments[-1].body) if comments else []
        if links:
            found.append((task, links[-1]))
    return found


def pr_state(link: str, timeout: float = 15.0) -> str:
    """MERGED, OPEN or CLOSED, as GitHub says; '' when gh is missing or cannot tell."""
    gh = shutil.which("gh")
    if gh is None or not PR_LINK.fullmatch(link):
        return ""
    try:
        proc = subprocess.run(
            [gh, "pr", "view", link, "--json", "state"],
            capture_output=True, text=True, timeout=timeout, check=False,
        )  # fmt: skip
        state = json.loads(proc.stdout).get("state", "") if proc.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError, ValueError, AttributeError):
        return ""
    return state if state in ("MERGED", "OPEN", "CLOSED") else ""


def close_merged(store: Store, found: list[tuple[Task, str]], states: dict[str, str]) -> list[Task]:
    closed: list[Task] = []
    for task, link in found:
        current = store.get(task.id)
        if current is None or current.updated_at != task.updated_at:
            continue
        if states.get(link) == "MERGED":
            text = f"Closed by wttr: {link} is merged."
            closed.append(store.comment(task.id, text, author="wttr", status="done", agent=""))
    return closed


def merged_prs(store: Store) -> list[Task]:
    """All steps at once, for `wttr serve`."""
    found = open_prs(store)
    states = {link: pr_state(link) for link in {link for _, link in found}}
    return close_merged(store, found, states)


def done_cutoff(days: int, now: dt.datetime | None = None) -> str:
    """The oldest updated_at Done still shows, as a board timestamp; '' shows all."""
    if days <= 0:
        return ""
    now = now or dt.datetime.now(dt.timezone.utc)
    return (now.astimezone(dt.timezone.utc) - dt.timedelta(days=days)).isoformat()
