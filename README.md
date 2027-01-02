# wttr

Turn a repository's agent skills into scheduled work, and run all of it from one terminal
board.

You build a project the way you already do: skills that work as workflows, a `CLAUDE.md`
(or `AGENTS.md`) that says how the project works and how to test it, the permissions and MCP
servers it needs. When it is ready for agents to run on their own, `wttr init` puts it on
the board: the skills run on schedules, what they find lands as tickets, and a ticket you move
to **To do** is your go-ahead for an agent to do the work, from branch to pull request to
merge.

![The wttr board: running runs, schedules and the four ticket columns](docs/board.png)

wttr is an add-on to [agentcron](https://github.com/ContractorKeith/agentcron), which does
the scheduling: each run gets a fresh git worktree, a timeout and a place in agentcron's run
history. wttr adds the projects, the tickets, the live view of every run, and the setup that
writes agentcron's job files for you.

Python 3.9+, standard library only. macOS and Linux.

## How it works

- **Schedules** are your skills on a cron schedule. Each run starts from `origin/main` in its
  own worktree, follows the skill, and files what needs you as a ticket in **Inbox**
  (`wttr add`). Filing the same thing again counts it (×3) instead of adding a copy.
- **Tickets** move through Inbox → To do → Doing → Done. Comment on a ticket with `c`; that is
  how you give an agent feedback.
- **To do is the agents' queue.** Moving a ticket there starts the project's *ticket runner*, a
  job that works through To do one ticket at a time: a branch, the change, your checks, a
  pull request, and (if you allow it) the merge. It hands each ticket back as **done**, or as
  **needs you** with a question, and you answer with a comment.
- **Live output.** Every run streams what the agent says and does, so you can watch it work
  and see exactly which steps were refused.
- **Use it anywhere.** The board in your terminal, the board of another machine
  (`wttr --remote`), or in a browser and your own apps through an optional
  [hub](#in-the-browser-and-in-your-own-apps-the-hub), without opening a single port.
- **Your rules stay in charge.** You decide what each job may run. wttr adds the parts that
  every job gets and that no prompt can talk its way around (see [Safety](#safety)).

## Install

```sh
brew tap wesselhuising/tap && brew trust --tap wesselhuising/tap   # Homebrew asks you to trust a tap once
brew install wesselhuising/tap/wttr        # agentcron comes with it, pinned (below)
agentcron service install                  # runs the schedules
wttr service install                       # starts ticket runners, answers questions, serves the API
```

wttr's tap installs agentcron **frozen at the version wttr was audited against** (v0.1.0).
wttr hands your agents to agentcron, so that version was checked: its source was reviewed,
and all four release binaries were rebuilt from it, each identical byte for byte to the
published one. A newer agentcron reaches you only after a new audit. Already have agentcron
from `contractorkeith/tap`? Same binary; swap it once:
`brew uninstall contractorkeith/tap/agentcron && brew install wesselhuising/tap/agentcron`.

You also need at least one agent CLI, logged in once (run `claude` and follow the prompts)
so scheduled runs can use it: Claude Code; Codex and OpenCode are experimental, see
[Agents](#agents). Install both services **after** wttr and your agent CLI, from a shell
where they work: each keeps the PATH it was installed with, and runs must find `wttr` and
your agent.

The two services are the always-on part: agentcron fires the schedules, `wttr serve`
starts a project's ticket runner when tickets land in To do, answers questions to wttr and
serves [the API](#the-api). The board is a client of that API, like any other app: `wttr`
talks to this machine's `wttr serve`, and
[`wttr --remote`](#the-board-of-another-machine-wttr---remote) to another machine's. Until
the service runs, `wttr` reads the database directly and says so.

Update with `brew upgrade wttr`. Without Homebrew: `uv tool install
git+https://github.com/wesselhuising/wttr` (or `pipx install …`), next to agentcron from
its README.

## Quick start

In the repository you want to put on the board:

```sh
cd ~/projects/shop
wttr init
```

1. **It drafts `wttr.json`** from what the repo has:
   - every skill in `skills/`, `.claude/skills/`, `.agents/skills/` or `.opencode/skills/`,
     each switched off;
   - setup steps for a fresh worktree (links to `.env` and `node_modules`, `git fetch`);
   - your test, lint and build commands, from `package.json`, the `Makefile` or `uv.lock`;
   - the permission rules you already approved in `.claude/settings*.json` or
     `opencode.json` (it says which ones it left out, and why).
2. **It offers to move your skills to `skills/`**, with `.claude/skills`, `.agents/skills`
   and `.opencode/skills` linked to it. Scheduled runs can then improve the skills
   themselves (Claude Code never lets a run write inside `.claude/`), and every agent CLI
   finds the same skills.
3. **It opens an interactive session** in the agent CLI you have (`--harness` picks one:
   claude, codex, opencode or gemini). The agent reads each skill and asks you which ones to
   schedule and how often, what each may run, and how far a ticket in To do may go.
4. **When you leave that session, it shows every job file it would create** and writes them
   (with `WTTR_CONFIRM=1` it asks first). agentcron has to accept each one, or that file is undone.

Then open the board:

```sh
wttr                     # on this machine
wttr --remote homeserver # or from your laptop, when the services run on another machine
```

Commit `wttr.json`. From then on, **changes you merge to main are picked up by
themselves**: `wttr serve` checks each imported project every 5 minutes (see
[Auto-import](#auto-import-wttrjson-changes-on-main)). To import by hand, for example to
try a change before you merge it:

```sh
wttr import --check   # show what would change; writes nothing
wttr import           # show it and write it
```

No agent at hand? `wttr init --no-agent` writes the draft; edit it and run `wttr import`.

## The manifest: wttr.json

```json
{
  "version": 1,
  "project": "shop",
  "setup": ["ln -s {repo}/.env .env", "git fetch origin", "git rebase origin/main"],
  "allow": ["Bash(npm *)", "Bash(make tests)", "Bash(gh pr create *)"],
  "deny": ["Bash(rm -rf *)"],
  "agent": "claude",
  "schedules": {
    "findability": {
      "skill": "findability-weekly",
      "cron": "23 9 * * 1",
      "enabled": true,
      "timeout": "60m",
      "allow": ["Bash(python3 skills/findability-weekly/check.py)"],
      "notes": "Fix what lives in the code in one pull request; never merge."
    }
  },
  "runner": {
    "enabled": true,
    "ship": "pr-merge",
    "checks": ["make tests", "cd web && npm run test", "make build"],
    "allow": ["Bash(python3 *)"],
    "timeout": "90m"
  }
}
```

| Field | Meaning |
|---|---|
| `setup` | Commands every run does first, in its fresh worktree, after wttr's own `git fetch origin` and `git switch --detach origin/<base>` (every run starts from the newest base branch: others push too, and a ticket can wait before it starts). `{repo}` is the repository's path, so the file works on any machine. |
| `base` | The branch runs start from and tickets merge into. Default: origin's default branch. |
| `allow` / `deny` | Permission rules for every job of the project, in Claude Code's form: `Bash(npm *)`, `WebFetch(domain:example.com)`, `Skill(name)`. `deny` adds blocks. |
| `agent` | Which CLI runs the jobs: `claude` (default), `codex` or `opencode`. Also per schedule and for the runner. |
| `tickets` | Where runs put the tickets they file. `inbox` (default): you decide what goes to To do. `decide`: a ticket that needs nothing from you (clear, no decision, no secrets/production/billing, easy to undo) goes straight to To do, and the rest goes to the Inbox. `todo`: every ticket goes straight to To do. Also per schedule. The ticket runner starts on them as soon as the board sees them. In `inbox` projects, runs can't use `--todo`. |
| `permissions` | How runs are allowed to act (Claude only). `rules` (default): only what `allow` lists, everything else is refused. `auto`: Claude Code's auto mode. The `allow` rules still run without review, and a classifier reviews everything else, letting ordinary work through and refusing risky or destructive actions. wttr's block rules (no force-push, no `agentcron`, no writes in `~/.claude` or `~/.config`) and `deny` still apply. Also per schedule and in `runner`. Never `bypassPermissions`. |
| `compact` | when an ongoing session is shortened: `auto` (default, the CLI decides), `after` (after every run) or a size like `120k` (see [Ongoing sessions](#ongoing-sessions)). Also per schedule and in `runner`. |
| `session` | `new` (default): every run starts with a blank context. `project`: the project's runs continue **one ongoing session**, so each run sees what earlier runs did and learned, like a conversation you keep going by hand. `schedule`: **each job keeps its own session**, so a schedule sees only its own earlier runs (see [Ongoing sessions](#ongoing-sessions)). Also per schedule and in `runner`. |
| `notes` | Your instructions for every run of the project, schedules and ticket runner alike, such as how much the agent may do on its own. A schedule's own `notes` follow them. |
| `schedules.<name>` | A job called `<project>-<name>`: the `skill` it uses, a five-field `cron` line in local time, `enabled`, `timeout`, its own `allow`, and `notes` with extra instructions. |
| `runner` | The ticket runner, `<project>-tickets`. `ship` says how far a ticket goes: `pr` (open a pull request), `pr-merge` (merge it when the checks pass) or `push` (straight to main). `checks` are the commands that prove a change works. |

Every MCP server you have installed (user-scoped, or for this project in `.mcp.json` or
local scope) is available to every job; wttr collects the project's servers into a file
only you can read and passes it to the runs.

## Using the board

| Key | |
|---|---|
| `a` | **ask wttr**: a box to type in (paste a whole plan: its lines are kept) with your earlier chats under it. `tab` moves between the box and the chats: `enter` on a chat continues it, `n` starts a new one. wttr's own job answers live, without leaving the board (see below) |
| `A` | the same, with the chats chosen |
| `x` | close a ticket (to Done), like ticking it off |
| `dd` | delete a ticket, like deleting a line in vim |
| `u` | undo the last delete, close or move (a whole selection at once) |
| `V`, `J/K` | **select tickets**, like vim: `V` starts a selection, `J`/`K` (shift + `j`/`k`) start or extend it, `j`/`k` extend it. `H/L`, `x`, `dd` and `S` then act on every selected ticket (one question before a delete). `esc` clears it |
| `h/l`, `j/k` | column, ticket |
| `H/L` | move a ticket; into To do starts an agent on it |
| `enter` | the ticket: details, the conversation with the agent, who reported it |
| `enter` in a page | **links and copy**: a box with the page's links (`enter` opens one in your browser, `c` copies it) and each message (`enter` copies it to the clipboard), plus the whole page. `1`–`9` open a link straight away. Pasting into a box keeps a pasted text together and never sends it half-way |
| `c` | reply on the ticket: `done` (or close, fixed) closes it; anything else hands a ticket that waits for you back to its runner, with your answer |
| `S` | start an agent on the ticket |
| `n`, `/` | new ticket, filter |
| `tab` | the **Up next** box: the few schedules that run soonest (a failed one first, it needs you): `enter` details, `R` run now, `p` pause, `c` cancel a run, `o` last log |
| `s` | **all schedules**, grouped by project, soonest first, each with how often it runs (daily 09:13, weekly Mon 09:13, hourly :07, on demand): `h`/`l` fold a project, `zM`/`zR` fold all or none, `/` filter, and the same keys on the chosen one. The board stays the same size however many schedules you add |
| `e` | on a schedule: say what to change; an agent edits copies of the job and its skill, you see the diff, `y` applies |
| `v` | **all runs**, newest first: schedules, ticket runners and ask wttr together (on a schedule: only its runs); `enter` opens a run's log, live while it runs |
| `w` | **watch what is running now**: the agent's chat as it happens (with several runs going, pick one) |
| `P` | one project at a time |
| `?`, `q` | help, quit |

### Tickets that tidy up after themselves

- **Later.** A ticket runner whose work has to wait for a date (a measurement, a release)
  parks the ticket: `wttr comment 31 "built on the 28th" --until 2027-01-28`. It leaves the
  Inbox (the column title says `+1 later`), and on that day it goes back to To do and the
  runner picks it up again. You can park one yourself the same way. Search `later` (`/`) to
  see what is parked; moving a ticket by hand takes it out of Later.
- **Your reply decides.** `done` closes a ticket; any other reply to one that waits for you
  hands it back to its runner. The same goes for `wttr comment <id> "..."` from a terminal.
- **Reports close themselves.** When a schedule that repeats its reports (the prompt asks
  every schedule to) runs well three times without reporting a ticket again, wttr closes it
  with a comment saying why. Not tickets you commented on, that wait for you, are parked or
  being worked on. `H` moves one back. `WTTR_CLOSE_AFTER` sets the number; `0` turns it off.
- **Merged PRs close their ticket.** A ticket handed back with "PR ready for you to merge:
  <link>" closes by itself once you merge that PR (`wttr serve` asks `gh pr view`, read-only,
  every 10 minutes; without `gh` it skips this). Parked tickets stay parked.
- **Done stays short.** Done shows the last 7 days (`+N older` in its title). Older tickets
  stay in the database: `/` searches them and `wttr list --all` lists them.

`wttr serve` does this every round; an open board does it too while `wttr serve` is not
running.

### Ask wttr

Press `a`, type or paste a question and press enter. You stay on the board: the chat opens
and the answer comes in live.

- **Chats:** `a` opens the box for a new chat, with your earlier chats under it; `tab`
  moves to them and `enter` continues one. In a chat, `a` asks on in it, `n` starts
  another one and `c` goes to the list. Each
  run starts fresh and gets its chat's earlier questions and answers (up to 20), so
  follow-ups work and chats never mix.
- **Paste a whole plan or log:** a paste keeps its lines and never sends half of it. A
  question holds up to 20,000 characters.

- **Ask about anything wttr can see:** "why did last night's traffic-growth run fail?",
  "what is waiting on me?", "which schedules use Cogny?".
- **Or ask for a change.** It handles tickets itself (files, comments, closes, moves them),
  and starts a ticket only when you say so. It changes schedules, prompts, permissions and
  MCP by editing the project's `wttr.json`. It can't write agentcron jobs itself: the
  board shows the plan for the change, and you press `y` to import it.
- **For a new feature,** it files a ticket with what to build, for the ticket runner.

The answers come from `wttr-ask`, a job wttr makes for itself on first use. You see the
file and press `y` to create it (and again when wttr updates it). Like a ticket runner, it
never fires on its own: each question starts a run. It runs in Claude's **auto**
permission mode, so it can do what you ask: look anything up, change code in a project,
write a skill, set up a new project in the folders your projects live in, handle tickets.
Each action is checked by Claude's automatic review, never skipped. Every run is told
where things live: the schedules' job files, each project's folder, `wttr.json` and
skills, and wttr's settings. What stays out of reach: writing agentcron jobs (agentcron
refuses that inside a run: it edits `wttr.json` and you press `y` to import the plan),
running or pausing schedules (it tells you the key), your `~/.claude`, `sudo`, `rm -rf`
and force pushes. `↑` in the question box reopens the chat, and `o` opens the full log of
the run that is answering. From a terminal, `wttr ask "question"` queues a question the
same way (`--chat N` continues a chat).

`wttr chat` opens your agent CLI (claude, codex, opencode or gemini) as an ordinary
interactive session that starts with the same picture of the board. Use it for longer
back-and-forth.

The same work from a script or an agent:

```sh
wttr add "Flaky checkout test" --body "fails 1 in 5 on CI" [--todo]
wttr list [--json] [--status todo] [--project shop]
wttr show 12
wttr move 12 todo
wttr comment 12 "Use the staging key" [--done | --ask]
wttr next [--project shop]     # what a ticket runner calls: claim the oldest queued ticket
```

## Without the board: wttr serve

The board starts a ticket runner when tickets wait in To do, and wttr-ask when you ask
something, but only while it is open. `wttr serve` does the same without the board:
every 30 seconds it starts the runner of each project with queued tickets, starts
wttr-ask while questions wait, and keeps their answers.

**Failed runs.** When a run fails because the agent CLI could not reach its API (a
dropped connection, a proxy's certificate, an overloaded API, a rate limit), `wttr serve`
queues its tickets again and starts the job again after 1, 2, 4, 8 … minutes, never more
than an hour apart, up to 12 tries; a good run ends it. It keeps count across restarts.
Any other failure hands the run's tickets back to you with the reason (`S` starts them
again), instead of leaving them "working". A question whose run could not reach the API
is asked again.

```sh
wttr service install      # keep it running: a launchd agent (macOS) or systemd user unit
wttr service status
wttr service uninstall
```

Like agentcron's service, it keeps the PATH it was installed with, so install it from a
shell where `agentcron` and your agent CLI work. While it runs, an open board leaves these
starts to it; keys you press (`S`, `R`, `a`) still act at once. On macOS its log is
`~/.local/share/wttr/serve.log`.

## Ongoing sessions

By default every run starts blank: it knows the repository, its CLAUDE.md, the skills, the
prompt and the board, but nothing of earlier runs. Two kinds of ongoing session change that:

- `"session": "project"`: the project's runs continue **one** session. Every schedule (and
  the ticket runner, if it is on) sees what the others did.
- `"session": "schedule"`: **each job keeps its own** session. The daily SEO check sees its
  own earlier checks, not the revenue report's. Its context grows more slowly, and a job
  never overlaps with itself, so it never has to run in a session of its own.

Set it for the whole project, per schedule, or in `runner`; a schedule's own setting wins:

```json
{ "project": "shop", "session": "schedule",
  "schedules": { "seo": { … }, "pulse": { "session": "new", … } } }
```

wttr then starts each run itself (`wttr session run`, through agentcron), keeps the
session's id, and starts or resumes it the way the agent CLI does:

| Agent | First run | Later runs |
|---|---|---|
| Claude Code | `--session-id <id>` | `--resume <id>` |
| Codex (experimental) | `codex exec` (the session id comes from its JSON events) | `codex exec … resume <id>` |
| OpenCode (experimental) | `opencode run` (the session id comes from its JSON events) | `opencode run … --session <id>` |

The session changes what a run remembers, never what it may do: the permission rules,
blocks and MCP servers are the job's own, as without a session.

A session grows with every run. `"compact"` says when wttr shortens it (also per schedule
and in `runner`):

| `compact` | What happens |
|---|---|
| `auto` (default) | the agent CLI compacts on its own once the context nears its limit |
| `after` | after every good run, wttr runs Claude's `/compact` on the session |
| `120k` | after a good run whose context was past 120k tokens |

Compacting keeps the same session id and Claude's memory; its output stays out of the
run log. Codex and OpenCode compact by themselves, so for them every value means `auto`.

```sh
wttr session list               # every session: agent, runs, since when
wttr session reset shop         # forget the project's session: the next run starts fresh
wttr session reset shop-seo     # forget one schedule's own session
```

Good to know before you turn it on:

- **It grows.** Every run adds to the conversation, so runs read more and cost more over
  time, until the agent CLI compacts it (and compacting drops details). Reset now and then.
- **One run at a time.** Two runs at once cannot share one conversation: with a project
  session, a second run of the project runs in a session of its own and says so in its log.
- **What a run read stays.** A misleading instruction from a ticket, an issue or a web page
  stays in the context of later runs too. Each run is told to treat such text as
  information, not orders; `wttr session reset` clears it.
- **Lost sessions start over.** If the agent CLI no longer knows the session (its files were
  removed), the run starts a new one.

## Auto-import: wttr.json changes on main

Once a project is imported, you don't run `wttr import` again for everyday changes. Every 5
minutes `wttr serve` fetches each project and reads `wttr.json` **as it is on main**: only
merged changes count, never a file you are still editing.

- **Harmless changes go live by themselves:** a new time for a schedule, a time zone or
  timeout, a schedule switched off (paused) or on again (resumed), new `notes` or `tickets`,
  and a new schedule that needs no rules the project's schedules don't have already.
- **Anything that changes what a job may do waits for you:** new or changed `allow` and
  `deny` rules, `permissions`, `setup` commands, MCP servers, the runner's settings. These
  land on your board as one ticket per project, with the diff and the commit that made it.
  Look, then import exactly what is on main:

  ```sh
  wttr import --main ~/projects/shop
  ```

Why not import everything? Your agents can push to main. If every change were imported, an
agent could give itself new rights by editing `wttr.json` and merging. With `harmless`,
that always needs you.

The setting is per project and lives on your machine, never in the repository (so a
repository can't turn on its own imports):

```sh
wttr auto-import                       # every project's setting
wttr auto-import shop everything       # trust everything merged to shop's main
wttr auto-import blog off              # import blog by hand only
```

`harmless` is the default. Nothing is imported while one of the project's jobs runs, and a
`wttr.json` on main that doesn't import is filed as a ticket while the jobs keep running as
they were. Every automatic import is written to the service log.

## The API

`wttr serve` also serves the board as JSON at `http://127.0.0.1:7341`, for scripts, other
boards and apps built on wttr. Every request needs the token that `wttr service token` prints:

```sh
TOKEN=$(wttr service token)
curl -H "Authorization: Bearer $TOKEN" localhost:7341/tickets?status=todo
curl -H "Authorization: Bearer $TOKEN" -X POST -d '{"title": "Fix the footer", "project": "shop"}' localhost:7341/tickets
curl -H "Authorization: Bearer $TOKEN" localhost:7341/openapi.json      # every route
```

It covers tickets (list, file, move, comment, start, delete), projects, schedules (list,
show, run, pause, resume), runs (list, log with readable sections, cancel) and questions to
wttr. Schedules and runs come from agentcron's CLI, as in the board.

It listens on 127.0.0.1 only. To use it from another machine, tunnel to it
(`ssh -L 7341:127.0.0.1:7341 server`) or use Tailscale; don't open the port to the internet:
whoever has the token can start runs that spend your agent plan and push code. `WTTR_PORT`
changes the port, `WTTR_API=0` turns the API off.

## The board of another machine: wttr --remote

Run wttr, agentcron and the repositories on an always-on machine with `wttr service
install`, and open its board from any other computer:

```sh
wttr --remote homeserver               # an SSH host, as in ~/.ssh/config
WTTR_TOKEN=… wttr --remote http://127.0.0.1:7341   # or a URL you tunnel yourself
```

With an SSH host, wttr reads the API token over SSH and opens a tunnel (`ssh -L`) to the
server's API, so nothing listens on the network and the token never crosses it in the
clear. The server needs SSH access (on macOS: System Settings → General → Sharing → Remote
Login) and `wttr serve` running; `WTTR_REMOTE_PORT` if its API is not on 7341.

It is the same board as on the server itself, which talks to its own API the same way:
tickets, comments, starting tickets, schedules, runs and live logs, asking wttr. The server's `wttr serve` starts runners and keeps answers. Changing a
schedule with `e` and setting up runners start an agent CLI, so they run on the server:
over `--remote` the board says so.

## In the browser and in your own apps: the hub

Want your board in a browser, on your phone, or in an app you build yourself, without
opening a port on your machine? Run a **hub** on any small server (a VPS, a Raspberry Pi
with a public address, anything with HTTPS). Your machine **pushes** its board to the hub;
browsers and apps read the hub. Nothing ever connects *to* your machine.

```
 your machine                         a server you rent                 anywhere
┌───────────────────┐   pushes out   ┌─────────────────┐   reads    ┌────────────────┐
│ wttr serve        │ ─────────────▶ │ wttr hub serve  │ ◀───────── │ browser, apps, │
│ agentcron, repos, │                │ a copy of your  │            │ your iOS app…  │
│ agents, tickets   │                │ board, tokens   │            │                │
└───────────────────┘                └─────────────────┘            └────────────────┘
   the real board                       no agents, no code              JSON + OpenAPI
```

### Set it up: three steps

**1. On the server**, install wttr and start the hub:

```sh
brew install wesselhuising/tap/wttr       # or: uv tool install git+https://github.com/wesselhuising/wttr
wttr hub serve                            # listens on 127.0.0.1:7350
```

Put HTTPS in front of it. With [Caddy](https://caddyserver.com) that is one line in a
`Caddyfile`, and Caddy gets the certificate for you:

```
hub.example.com {
    reverse_proxy 127.0.0.1:7350
}
```

**2. Still on the server**, make a token for your machine and one for each app:

```sh
wttr hub machine add home                 # prints a token for your machine
wttr hub app add browser                  # prints a token for the web page
```

**3. On your machine**, connect it (paste the machine token when asked):

```sh
wttr hub connect https://hub.example.com
```

That's it. Within a minute your board is at `https://hub.example.com`: paste the app token
in the page and you see your tickets, their comments, your schedules and what is running.
`wttr serve` keeps it up to date (every 15 seconds) from then on.

### What goes up, what stays home

| Goes to the hub | Stays on your machine |
|---|---|
| tickets, comments, which runs saw them | run logs (they can contain code and secrets) |
| schedule names, cron, last state, next run | prompts, job files, permissions |
| the runs going on now | your repositories, `.env`, agent sign-ins |

Your machine stays the real board. If the hub is down or gone, nothing is lost: your board
keeps working, and the hub catches up when it is back.

### Build your own app on it

The hub speaks the same JSON as the [local API](#the-api), described at
`/openapi.json`, so any language can generate a client for it (Swift for an iOS app, say).
Give every app its own token with `wttr hub app add <name>`, and revoke it with
`wttr hub app revoke <name>`. A web page hosted on another site may call the hub when you
list its address: `WTTR_HUB_ORIGINS="https://my-ui.example.com" wttr hub serve`.

```sh
curl -H "Authorization: Bearer $APP_TOKEN" https://hub.example.com/tickets?status=todo
```

Several machines can push to one hub (`wttr hub machine add work`, then
`wttr hub connect` on that machine); every ticket and schedule then says which machine it
is on.

**This first version reads only.** Next: apps send commands (comment, move, start a
ticket) that your machine picks up and applies, within limits you set on your machine.

### Safety

- **Only outgoing connections.** Your machine calls the hub; the hub never calls it.
- **Tokens:** one per machine (it may only push) and one per app (it may only read). The hub
  keeps their SHA-256 hashes, never the tokens; `wttr hub tokens` shows when each was last
  used. Revoking a machine also deletes its board from the hub.
- **The web page** is three static files under a strict content security policy, and it
  shows every ticket's text as plain text, never as HTML.
- The hub listens on 127.0.0.1 unless you set `WTTR_HUB_HOST`; let your HTTPS proxy face
  the internet. On your machine, `wttr hub connect` accepts only `https://` addresses.
- `wttr hub disconnect` stops your machine pushing.

## Agents

| | Setup session (`init`) | Scheduled jobs | Permission rules | Live view |
|---|---|---|---|---|
| Claude Code | yes | yes | every allow and deny rule | full: steps, results, cost, refusals |
| Codex | yes | experimental | none per command: Codex's sandbox (writes in the worktree and `.git`, network on) | steps and results |
| OpenCode | yes | experimental | the `Bash(...)` rules become OpenCode's per-command permissions; everything else is denied | steps and results |
| Gemini CLI | yes | no (agentcron cannot run it yet) | | |

## Safety

Every job wttr writes gets, whatever the manifest or an agent says:

- live output, the worktree setup, and the instructions for filing tickets;
- blocks on force-pushing, `sudo`, `agentcron` itself, and editing `~/.config` or
  `~/.claude`, so a run cannot change its own permissions or another job's;
- for schedules, no pushing to `main` unless the manifest names such a push.

The manifest cannot allow `Bash`, `Bash(*)`, `sudo` or `agentcron`. Agents in `init` and `e`
only ever edit files you then see as a diff and approve. Ticket text and run output are
treated as untrusted: they are cleaned before they are shown, and the prompts tell agents
that quoted text is information, not orders. A runner that can run `npm` or `python` can run
any code inside its worktree: the blocks are guardrails, and what keeps that safe is that
only tickets you move to To do are ever worked on.

## Settings

Set them with `wttr settings <name> <value>` (for example `wttr settings reply-starts on`);
`wttr settings` shows them all. They are kept in `~/.config/wttr/settings.json`, so the board,
the CLI and `wttr serve` read the same. A `WTTR_*` variable in your shell still wins, and an
empty value removes a setting.

| Variable | Default |
|---|---|
| `WTTR_DB` | `$XDG_DATA_HOME/wttr/board.db`, else `~/.local/share/wttr/board.db` |
| `WTTR_AGENTCRON` | `agentcron` on PATH |
| `WTTR_COMMENTS` | newest first: a ticket's conversation starts with the latest message. Set to `oldest` to read it from the first message down. |
| `WTTR_DONE_DAYS` | `7`: Done shows tickets closed in the last 7 days; older ones stay searchable with `/` and `wttr list --all`. `0` shows them all. |
| `WTTR_CLOSE_AFTER` | `3`: a schedule's report closes after 3 good runs of that schedule that did not report it again. `0` never closes. |
| `WTTR_REPLY_STARTS` | off: a reply hands a ticket back to its runner only when it waits for you (or is parked). Set to `1` and every reply of yours (except `done`) sends the ticket straight to To do, where its runner picks it up. |
| `WTTR_CONFIRM` | off: wttr acts without asking. Set to `1` to answer y/N before a delete, a run, a cancel or starting a ticket in the board, and before `wttr init` and `wttr import` write anything. |

agentcron strips `AGENTCRON_*` variables from runs, so wttr uses its own prefix. Before a
database upgrade the old file is copied next to it (`board.db.v1-<time>-<pid>.bak`).

## Status

wttr is young. Claude Code jobs are what it is used with every day; Codex and OpenCode jobs
are generated and accepted by agentcron but have not had real runs yet. Planned next:
agents answering ticket comments in the thread, and a local API server so the board can live
on an always-on machine and be used from anywhere (see `docs/api-server.md`).

## Releasing

Bump `__version__` in `src/wttr/__init__.py` in a PR. After it is merged, tag main:

```sh
git tag v0.3.0 && git push origin v0.3.0
```

The `release` workflow checks that the tag matches the version, runs the checks and
publishes a GitHub release with notes from the merged pull requests. Within the hour the
[tap](https://github.com/wesselhuising/homebrew-tap) points its formula at it, after
installing and testing it; `gh workflow run bump -R wesselhuising/homebrew-tap` does it now.

## Develop

```sh
uv sync
uv run pytest && uv run ruff check . && uv run ruff format --check . && uv run mypy
```

`CLAUDE.md` describes the code layout and the rules for changes.

## Uninstall

```sh
wttr service uninstall          # stop the background service first
brew uninstall wttr             # or: uv tool uninstall wttr / pipx uninstall wttr
rm -r ~/.local/share/wttr       # the tickets
rm -r ~/.config/wttr            # the API token and collected MCP settings
```

Jobs wttr wrote stay in agentcron; remove them with `agentcron rm <name>`.

## License

MIT
