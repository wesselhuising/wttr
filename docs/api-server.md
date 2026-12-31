# Plan: a local API server for wttr

Status: first version built (2026-12-30): `src/wttr/api.py`, served by `wttr serve`; see the
README's API section. Routes use `/tickets` (not `/tasks`). `wttr --remote` (the TUI over the
API, `remote.py`) followed the same day. Next: live log streaming, webhooks.

## Why

One owner of the board's data with a stable, documented contract (OpenAPI), so that the TUI,
the CLI, scripts and any future board (web, mobile, another TUI) build on the same API; and
webhooks, so outside events can start a schedule.

And the board need not live on the computer you sit at: schedules, Claude, the repositories
and the database can run on an always-on machine at home, while the TUI on your laptop (or
any terminal) talks to it over the API. See "Remote use" below.

## What it owns, and what it does not

- **Owns:** tickets (tickets), their comments and agent state, projects, webhook definitions.
  Storage stays the SQLite database in `storage.py` (migrations, `BEGIN IMMEDIATE`, busy
  timeout).
- **Does not own:** schedules and runs. agentcron already has the scheduler and the run
  ledger. The server passes those through to agentcron's CLI (`ls`, `show`, `runs`, `logs`,
  `run`, `pause`, `resume`, `cancel`), exactly as `agentcron.py` does now, and never reads
  agentcron's database. One source of truth for what ran.

## Shape

- Standard library only: `http.server.ThreadingHTTPServer` and `json`. No framework.
- Listens on `127.0.0.1` only (default port 7341, `WTTR_PORT`). Never `0.0.0.0`.
- Auth: a random token created on first start in `$XDG_CONFIG_HOME/wttr/token`
  (mode 600), sent as `Authorization: Bearer …`. Every endpoint needs it, reads included.
- `wttr serve` runs it; a launchd agent (like agentcron's) keeps it running.
  `wttr service install|uninstall` writes or removes that plist.
- The spec lives in the repo as `src/wttr/openapi.json` and is served at
  `GET /openapi.json`. A test checks every route in the server is in the spec and back.

## Endpoints (first version)

| Method | Path | What |
|---|---|---|
| GET | `/openapi.json` | the spec |
| GET | `/tasks?status=&project=&job=` | list tickets |
| POST | `/tasks` | add (same dedup as `add`: title + schedule + project while open) |
| GET | `/tasks/{id}` | one ticket with comments and sightings |
| PATCH | `/tasks/{id}` | move (`status`), change title/body |
| DELETE | `/tasks/{id}` | delete |
| POST | `/tasks/{id}/comments` | add a comment (`author`, `body`) |
| POST | `/tasks/{id}/start` | queue the ticket for its project's worker job and start it |
| POST | `/tasks/claim` | atomically claim the next queued ticket (what `next` does) |
| GET | `/projects` | projects with open counts |
| GET | `/schedules` | `agentcron ls --json`, with project and short name added |
| GET | `/schedules/{name}` | `agentcron show` |
| POST | `/schedules/{name}/run` | `agentcron run <name>` |
| POST | `/schedules/{name}/pause`, `/resume` | pause / resume |
| GET | `/runs?job=` | `agentcron runs --json` |
| GET | `/runs/{id}/log` | `agentcron logs`, parsed by `transcript.py` when it is stream-json; `?since=<offset>`: only the whole lines after it |
| POST | `/runs/{id}/cancel` | `agentcron cancel` |
| POST | `/hooks/{name}` | webhook: start the job this hook is bound to |

Errors: JSON `{"error": "...", "code": "not_found"}` with the right status code. Same
sanitising as now: clean every string from tasks, logs and agentcron before it is returned
in a form meant for display; JSON stays JSON.

## Webhooks: the risky part

A webhook that starts a run spends the owner's Claude plan, and the run can push to `main`
and deploy. Rules:

- A hook is bound to **one existing agentcron job** by name, in
  `$XDG_CONFIG_HOME/wttr/hooks.toml`; it can never carry a prompt. Payloads are
  never passed into a prompt (that would let whoever can send the hook steer Claude).
  At most the payload is saved as a ticket body, marked as untrusted, for a person to read.
- Each hook has its own secret; requests must carry an HMAC-SHA256 signature of the body
  (GitHub's `X-Hub-Signature-256` format), compared in constant time. Replays: reject
  timestamps older than 5 minutes when the sender provides one.
- Rate limit per hook (default: one run per 10 minutes); a run already going is not
  started twice.
- Reaching it from the internet needs a tunnel (Cloudflare Tunnel, Tailscale Funnel). Not
  part of the first version: document it, do not set it up by default.

## Remote use: everything on a home server, the TUI anywhere

The goal: a machine at home (a mini PC, an old Mac, a Linux box) runs agentcron, Claude Code,
the repositories, the board's database and `wttr serve`. From the main computer,
`wttr --server homebox` opens the same board, with the same keys, schedules, runs
and live output, without anything of the board installed or stored locally besides the TUI.

How it reaches the server, safest first:

1. **SSH tunnel (the default).** The server keeps listening on 127.0.0.1 only. The TUI runs
   `ssh -N -L <free port>:127.0.0.1:7341 homebox` itself (argument list, no shell) when given
   `--server homebox` or `WTTR_SERVER=homebox`, and closes it on exit. Nothing new is
   exposed on the network; SSH keys already decide who gets in. The token is read once over
   that same SSH connection (`ssh homebox cat ~/.config/wttr/token`) and kept in
   the local config, mode 600.
2. **Tailscale or WireGuard.** `serve --listen <tailnet address>`: reachable only from your
   own devices, still with the token. For phones or a web board later.
3. **Plain LAN.** Only with TLS (a self-signed certificate whose fingerprint the TUI pins on
   first connect) and the token. Never on a port forwarded to the internet.

What remote use changes in the design:

- **Everything goes through the API, no fallback.** A remote TUI has no local database or
  agentcron, so when the server does not answer it says so and shows nothing stale.
- **Live output comes in pieces.** `GET /runs/{id}/log?since=<offset>` returns only the whole
  lines after the offset (`text`), the line still being written (`partial`) and the offset to
  ask from next. The offset counts characters of agentcron's output, so the server keeps
  nothing per client; the board parses and lays out only the new lines, the same as the
  local live view. A log longer than 2 MB keeps its end (`cut`), where the answer is.
- **Work that touches files runs on the server.** Changing a schedule with `e`, drafting a
  ticket runner, and Claude's replies to comments all run there, where the job files, skills
  and repositories are. The TUI only sends the request and shows the diff it gets back;
  `y` posts the approval. (`POST /jobs/{name}/proposals`, `POST /proposals/{id}/apply`.)
- **The server machine needs** Claude Code logged in once, agentcron's service (`agentcron
  service install`, launchd on macOS, a systemd user unit on Linux), and the board's own
  service next to it (`wttr service install`, both platforms).
- **The header shows where you are:** `● homebox` for a remote board, so you never mistake
  it for a local one.

## Clients

- The TUI reads and writes through the API when the server answers, else falls back to the
  database and agentcron directly (as now), and says which in the header.
- `wttr add/next/comment` inside a run post to the API, and write straight to
  SQLite when the server is down, so a run never loses a ticket.

## Stages

1. Server, token, spec, task endpoints, `serve`; tests that start it on a random port.
2. Schedule/run pass-through endpoints; the TUI switches to the API with fallback.
3. Webhooks (hooks.toml, HMAC, rate limit), `service install`.
4. Remote use over SSH: `--server`, the tunnel, token fetch, log offsets and the event
   stream, proposals and replies run server-side, the `● homebox` header.
5. Only on request: listening beyond 127.0.0.1 (Tailscale address, or LAN with TLS).

## Open questions for the owner

- Port, and whether the TUI should refuse to start without the server or keep the fallback.
- Which outside events should start which jobs (decides the first hooks).
- Which machine becomes the home server, macOS or Linux, and is Tailscale already in use
  (decides stage 5 and the service files).
