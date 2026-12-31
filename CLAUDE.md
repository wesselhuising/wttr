# wttr

A terminal kanban board for tasks filed by scheduled agentcron runs. Read README.md for usage.

## Commands

```sh
uv sync                          # dev environment (.venv)
uv run pytest                    # tests
uv run ruff check . && uv run ruff format --check .
uv run mypy                      # strict
uv run wttr           # run from source; set WTTR_DB to a scratch file first
```

All four checks must pass before a commit. Small commits; never push or add a remote unless asked.

## Layout (src/wttr)

| Module | Job | Imports curses? |
|---|---|---|
| `sanitize.py` | strip control/escape/bidi characters; cell widths, fit, pad, wrap | no |
| `storage.py` | SQLite, migrations, dedup, transactions | no |
| `paths.py` | database location | no |
| `agentcron.py` | `agentcron ls --json` and `agentcron logs` via subprocess | no |
| `project.py` | project name via `git rev-parse --git-common-dir` | no |
| `board.py` | view state and key handling; returns Effects | no |
| `page.py` | framed sections: the one look every screen uses (`layout`, `box`, `kv`) | no |
| `editing.py` | change a schedule by asking Claude: copies, diff, apply on y | no |
| `manifest.py` | wttr.json → job specs with the standard parts; plan vs job files | no |
| `setup.py` | `init` (scan, agent CLI session) and `import` (show, ask, write) | no |
| `chat.py` | board snapshot for agents; `wttr chat`: interactive agent CLI session | no |
| `ask.py` | `a`: questions answered by wttr's own never-firing job, wttr-ask | no |
| `worker.py` | draft or repair a project's ticket runner from its jobs | no |
| `transcript.py` | stream-json run logs → readable sections | no |
| `render.py` | Board → rows of (text, style) segments | no |
| `serve.py` | `wttr serve`: starts queued runners and wttr-ask without the board; `wttr service` | no |
| `api.py` | the JSON API in `wttr serve`: routes, token, OpenAPI built from the routes | no |
| `remote.py` | the board's Store and agentcron calls over the API: local `wttr` (while `wttr serve` runs) and `--remote`; SSH tunnel | no |
| `hub.py` | `wttr hub serve`: a copy of machines' boards for web pages and apps; tokens | no |
| `hub_page/` | the hub's read-only page: static HTML, CSS, JS (textContent only, strict CSP) | no |
| `hubsync.py` | `wttr serve` pushing this machine's board to a hub (outgoing only) | no |
| `session.py` | `wttr session run`: one ongoing agent session per project, for each agent CLI | no |
| `tidy.py` | Later tickets back on their day; reports their schedule stopped making closed | no |
| `autoimport.py` | `wttr serve` importing main's wttr.json: harmless changes, the rest waits | no |
| `app.py` | Controller: applies Effects to store/agentcron, background calls | no |
| `ui.py` | curses drawing and key translation only | yes |
| `cli.py` | argparse commands; no arguments opens the board | no (lazy) |

## Rules

- Standard library only at runtime. Python 3.9 syntax (`from __future__ import annotations`;
  no `match`, no runtime `X | Y`). mypy targets 3.10 (its oldest); CI runs tests on 3.9.
- Every screen uses `page.py`'s framed sections, like the main board; no plain text pages.
- Keep logic out of `ui.py`. New keys go in `board.py` with a test in `tests/test_board.py`.
- Task text and agentcron output are untrusted: clean with `sanitize` before display or
  print; parameterised SQL only; subprocess with argument lists, never `shell=True`;
  validate run ids before passing them to agentcron.
- Talk to agentcron only through its CLI, never its database. Every call has a timeout and
  returns an error string instead of raising; the board must work without agentcron.
- Never use the `AGENTCRON_` prefix for our settings (agentcron strips it). Ours is `WTTR_`.
- Schema changes: append to `MIGRATIONS` in `storage.py`, never edit a released one; add a
  test that migrates an old database without losing tasks.
- Writes go through `Store._tx()` (BEGIN IMMEDIATE); several runs may write at once.
- Keep it small: no plugins. The one background process is `wttr serve`: it does what an
  open board would do on its own, serves the API on 127.0.0.1 only, and pushes to a hub.
  The only web UI is the hub's page (`hub_page/`): plain files, no build step, no framework.
- Nothing on a user's machine listens on the network: the hub is reached by pushing out.
