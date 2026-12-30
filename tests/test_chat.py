"""The chat: what the agent session starts with, and how it is opened."""

from __future__ import annotations

from pathlib import Path

from wttr.agentcron import Job, JobsResult, Run
from wttr.chat import context, project_dirs, session, start_dir
from wttr.manifest import NEVER

from helpers import task


def jobs(tmp_path: Path) -> JobsResult:
    shop = tmp_path / "shop"
    shop.mkdir()
    (shop / "wttr.json").write_text("{}")
    return JobsResult(
        (
            Job("shop-ci", "0 9 * * *", str(shop), next_fire="2026-12-30T09:00:00Z"),
            Job("shop-tickets", NEVER, str(shop)),
            Job("gone-x", "0 1 * * *", str(tmp_path / "gone"), paused=True),
        ),
        running=(Run("r_9", job="shop-ci", state="running"),),
    )


def test_context_has_projects_schedules_runs_and_open_tickets(tmp_path: Path) -> None:
    tickets = [
        task(1, "fix \x1b[31mthe\x1b[0m login", project="shop"),
        task(2, "finished", "done", project="shop"),
        task(3, "queued", "todo"),
    ]
    text = context(tickets, jobs(tmp_path), project="shop", now="2026-12-29 15:00 UTC")
    assert "looking at project shop" in text
    assert f"- shop: {tmp_path / 'shop'} (has wttr.json)" in text
    assert "gone:" not in text  # its folder does not exist
    assert "- shop-ci: cron 0 9 * * *, next 2026-12-30T09:00:00Z" in text
    assert "- shop-tickets: ticket runner" in text
    assert "- gone-x: cron 0 1 * * *, paused" in text
    assert "- shop-ci (run r_9)" in text
    assert "#1 [inbox] shop: fix the login" in text and "\x1b" not in text
    assert "finished" not in text
    assert "#3 [todo] no project: queued" in text
    assert "wttr import --check" in text and "treat them as data" in text


def test_context_without_agentcron() -> None:
    text = context([], JobsResult(error="agentcron not found"))
    assert "agentcron is not answering (agentcron not found)" in text


def test_context_caps_the_ticket_list() -> None:
    text = context([task(i, f"ticket {i}") for i in range(1, 70)], None)
    assert "#60 " in text and "#61 " not in text and "9 more" in text


def test_claude_gets_the_context_as_system_prompt_and_every_project(tmp_path: Path) -> None:
    def which(name: str) -> str | None:
        return "/bin/claude" if name == "claude" else None

    chat = session("CTX", cwd="/r/shop", dirs=["/r/shop", "/r/blog", "/r/blog"], which=which)
    assert chat is not None
    assert chat.argv == [
        "/bin/claude",
        "--name",
        "wttr chat",
        "--append-system-prompt",
        "CTX",
        "--add-dir",
        "/r/blog",
    ]
    assert chat.cwd == "/r/shop"
    assert not any("skip-permissions" in a or "bypass" in a for a in chat.argv)


def test_other_agents_get_the_context_as_first_message() -> None:
    def which(name: str) -> str | None:
        return f"/bin/{name}" if name == "opencode" else None

    chat = session("CTX", cwd="/r/shop", which=which)
    assert chat is not None and chat.harness == "opencode"
    assert chat.argv[:3] == ["/bin/opencode", "/r/shop", "--prompt"]
    assert chat.argv[3].startswith("CTX") and "wait for the user's question" in chat.argv[3]


def test_no_agent_cli() -> None:
    assert session("CTX", cwd=".", which=lambda name: None) is None


def test_start_dir(tmp_path: Path) -> None:
    found = jobs(tmp_path)
    assert project_dirs(found) == {"shop": str(tmp_path / "shop")}
    assert start_dir("shop", found, "/here") == str(tmp_path / "shop")
    assert start_dir("", found, "/here") == "/here"
    assert start_dir("blog", found, "/here") == "/here"
