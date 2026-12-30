"""Make docs/board.png: the board as render() draws it, from demo tickets and schedules.

    uv run python docs/screenshot.py && rsvg-convert -z 2 docs/board.svg -o docs/board.png

Colours are the 256-colour palette ui.py gives curses; one cell per character, like a
terminal. Nothing touches the real database or agentcron.
"""

from __future__ import annotations

import datetime as dt
from html import escape
from pathlib import Path

from wttr.agentcron import Job, JobsResult, Run
from wttr.board import Board
from wttr.render import render
from wttr.sanitize import text_width
from wttr.storage import Task
from wttr.ui import BASE, PALETTE

WIDTH, HEIGHT = 118, 30
CELL_W, CELL_H, FONT = 8.4, 18, 14
NOW = dt.datetime(2026, 12, 30, 9, 41, tzinfo=dt.timezone.utc)


def xterm(n: int) -> str:
    if n >= 232:
        v = 8 + 10 * (n - 232)
        return f"#{v:02x}{v:02x}{v:02x}"
    n -= 16
    levels = (0, 95, 135, 175, 215, 255)
    r, g, b = levels[n // 36], levels[n // 6 % 6], levels[n % 6]
    return f"#{r:02x}{g:02x}{b:02x}"


def ago(minutes: int) -> str:
    return (NOW - dt.timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


def ahead(minutes: int) -> str:
    return (NOW + dt.timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


def ticket(id: int, title: str, status: str, project: str, job: str, agent: str = "",
         seen: int = 1) -> Task:  # fmt: skip
    return Task(id, title, "", status, project, job, "r_1" if job else "", seen,
                ago(600), ago(60 - id), agent)  # fmt: skip


def board() -> Board:
    b = Board()
    b.set_size(WIDTH, HEIGHT)
    b.set_tasks([
        ticket(12, "Soft 404 on /pricing/old", "inbox", "shop", "shop-seo-scan", seen=3),
        ticket(11, "Product images have no alt text", "inbox", "shop", "shop-seo-scan"),
        ticket(9, "Checkout test flaky on CI", "inbox", "blog", "blog-pulse", "waiting"),
        ticket(8, "Fix duplicate H1s on category pages", "todo", "shop", "shop-seo-scan",
             "queued"),
        ticket(7, "Compress hero images", "doing", "shop", "shop-findability", "working"),
        ticket(5, "Add sitemap for /guides", "done", "shop", "shop-findability"),
        ticket(4, "Weekly revenue note", "done", "blog", "blog-pulse"),
    ])  # fmt: skip
    b.set_jobs(JobsResult(
        (
            Job("shop-seo-scan", "13 9 * * 1", "/src/shop", ahead(60 * 24 * 6),
                last_state="running", last_run_id="r_9"),
            Job("shop-findability", "23 9 * * 1", "/src/shop", ahead(60 * 24 * 6 + 10),
                last_state="succeeded"),
            Job("shop-tickets", "0 0 31 2 *", "/src/shop", last_state="running", last_run_id="r_8"),
            Job("blog-pulse", "23 9 * * *", "/src/blog", ahead(46), last_state="failed"),
        ),
        running=(
            Run("r_9", job="shop-seo-scan", state="running", started_at=ago(3)),
            Run("r_8", job="shop-tickets", state="running", started_at=ago(11)),
        ),
    ))  # fmt: skip
    return b


def svg(rows: list[list[tuple[str, str]]]) -> str:
    w, h = WIDTH * CELL_W, HEIGHT * CELL_H
    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" '
        f'font-family="Menlo, DejaVu Sans Mono, monospace" font-size="{FONT}">',
        f'<rect width="100%" height="100%" fill="{xterm(BASE)}"/>',
    ]
    for y, row in enumerate(rows[:HEIGHT]):
        x = 0
        for text, style in row:
            fg, bg, extra = PALETTE.get(style, PALETTE["normal"])
            cells = text_width(text)
            if bg != BASE:
                out.append(
                    f'<rect x="{x * CELL_W}" y="{y * CELL_H}" width="{cells * CELL_W}" '
                    f'height="{CELL_H}" fill="{xterm(bg)}"/>'
                )
            weight = ' font-weight="bold"' if extra else ""
            for ch in text:
                if ch != " ":
                    out.append(
                        f'<text x="{x * CELL_W}" y="{y * CELL_H + CELL_H * 0.75}" '
                        f'fill="{xterm(fg)}"{weight}>{escape(ch)}</text>'
                    )
                x += text_width(ch)
    out.append("</svg>")
    return "\n".join(out)


if __name__ == "__main__":
    target = Path(__file__).with_name("board.svg")
    target.write_text(svg(render(board(), NOW)), encoding="utf-8")
    print(target)
