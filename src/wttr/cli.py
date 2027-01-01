"""Command line: add, list, show, move, rm, comment, start, next; no arguments opens the board."""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import sqlite3
import sys
from collections.abc import Sequence
from typing import Any, Callable

from . import __version__
from .paths import confirming, db_path, move_legacy, reply_starts
from .project import detect_project
from .sanitize import clean_line, clean_text, pad, text_width
from .storage import (
    AGENT_LABELS,
    OWNER,
    STATUS_LABELS,
    STATUSES,
    Comment,
    Store,
    StoreError,
    Task,
    parse_status,
)

PROG = "wttr"


def _status(value: str) -> str:
    try:
        return parse_status(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROG,
        description="A kanban board for work found by scheduled agentcron runs. "
        "Run without a command to open the board.",
    )
    parser.add_argument("--version", action="version", version=f"{PROG} {__version__}")
    parser.add_argument(
        "--remote",
        metavar="HOST",
        help="open the board of another machine through its wttr serve: an SSH host "
        "(wttr tunnels to it), or a URL with WTTR_TOKEN set",
    )
    sub = parser.add_subparsers(dest="command", metavar="command")

    init = sub.add_parser(
        "init",
        help="put this repository's schedules on the board (asks before creating jobs)",
        description="Draft wttr.json from the repo (skills, checks, setup), open "
        "an interactive session in the installed agent CLI (claude, codex, opencode or gemini) "
        "to finish it with you, then show every agentcron job it would create and ask.",
    )
    init.add_argument("path", nargs="?", default="", help="a folder in the repo (default: here)")
    init.add_argument("--harness", choices=["claude", "codex", "opencode", "gemini"])
    init.add_argument("--no-agent", action="store_true", help="only draft the file and import")
    ask = sub.add_parser(
        "ask",
        help="ask wttr a question (a in the board); --next is for the wttr-ask job",
        description="Queue a question for wttr's own job (wttr-ask, which never fires on its "
        "own) and start it; the answer shows in the board (a). The job itself runs "
        "'wttr ask --next' to claim the question and see the board's state.",
    )
    ask.add_argument("question", nargs="?", default="")
    ask.add_argument("--next", action="store_true", help="claim the oldest queued question")
    ask.add_argument(
        "--chat", type=int, default=0, metavar="N", help="continue chat N (default: a new chat)"
    )
    chat = sub.add_parser(
        "chat",
        help="ask wttr: an agent session that knows the board (a in the board)",
        description="Open the installed agent CLI (claude, codex, opencode or gemini) in an "
        "interactive session that starts with the projects, schedules, running runs and open "
        "tickets. Ask anything, or change schedules, permissions and tickets with it; it asks "
        "before each change, as the CLI always does.",
    )
    chat.add_argument("--harness", choices=["claude", "codex", "opencode", "gemini"])
    chat.add_argument("--project", help="focus on this project (default: the git repository)")
    imp = sub.add_parser(
        "import",
        help="create or update the agentcron jobs wttr.json describes",
        description="Show the job files wttr.json asks for, compared with the ones "
        "there now, and write them after you answer y. agentcron must accept each one.",
    )
    imp.add_argument("path", nargs="?", default="", help="a folder in the repo (default: here)")
    imp.add_argument("--check", action="store_true", help="check and show the plan; write nothing")
    imp.add_argument(
        "--main",
        action="store_true",
        help="import wttr.json as it is on origin's main branch, not the working copy",
    )
    sess = sub.add_parser(
        "session",
        help='one ongoing agent session per project ("session": "project" in wttr.json)',
        description='Jobs with "session": "project" run through `wttr session run`, which '
        "starts or resumes the project's session for its agent CLI, so each run sees the "
        "earlier ones.",
    )
    sess_sub = sess.add_subparsers(dest="action", metavar="action", required=True)
    sess_run = sess_sub.add_parser("run", help="run a job in its project's session (jobs use this)")
    sess_run.add_argument("project")
    sess_run.add_argument("agent", choices=["claude", "codex", "opencode"])
    sess_run.add_argument(
        "argv",
        nargs=argparse.REMAINDER,
        help="[--compact auto|after|120k] -- the CLI and its arguments",
    )
    sess_sub.add_parser("list", help="each project's session: agent, runs, since when")
    sess_reset = sess_sub.add_parser("reset", help="forget a session: a fresh start")
    sess_reset.add_argument("project", help="a project, or a job for a per-schedule session")
    sess_reset.add_argument("agent", nargs="?", default="")
    sets = sub.add_parser(
        "settings",
        help="your settings: show them, or set one (wttr settings reply-starts on)",
        description="Kept in ~/.config/wttr/settings.json, so the board, the CLI and wttr "
        "serve read the same; a WTTR_* variable in your shell still wins. An empty value "
        "removes a setting.",
    )
    sets.add_argument("name", nargs="?")
    sets.add_argument("value", nargs="?")
    auto = sub.add_parser(
        "auto-import",
        help="what wttr serve imports by itself when wttr.json changes on main",
        description="Per project: off, harmless (the default: schedules, timeouts and "
        "notes; rule changes wait for you) or everything. Kept on this machine, never in the "
        "repository. Without arguments: show every project's setting.",
    )
    auto.add_argument("project", nargs="?")
    auto.add_argument("mode", nargs="?", choices=["off", "harmless", "everything"])
    add = sub.add_parser(
        "add",
        help="file a task in Inbox (or count a repeat)",
        description="File a task in Inbox. Inside an agentcron run the schedule and run are "
        "taken from AGENTCRON_JOB and AGENTCRON_RUN_ID, and the project from git. Filing the "
        "same title again for the same schedule and project raises its seen counter.",
    )
    add.add_argument("title")
    add.add_argument("--body", default="", help="details")
    add.add_argument("--project", help="project name (default: the git repository)")
    add.add_argument("--job", help="schedule name (default: $AGENTCRON_JOB)")
    add.add_argument("--run-id", help="run id (default: $AGENTCRON_RUN_ID)")
    add.add_argument(
        "--todo",
        action="store_true",
        help="straight into To do for the project's ticket runner (when it needs nothing "
        "from the owner and the project's wttr.json allows it)",
    )

    ls = sub.add_parser(
        "list",
        help="list tasks",
        description="Tickets parked in Later and Done tickets older than WTTR_DONE_DAYS "
        "(default 7) are left out, as on the board; --all lists them too.",
    )
    ls.add_argument("--all", action="store_true", help="also Later and older Done tickets")
    ls.add_argument("--status", type=_status, help=f"one of: {', '.join(STATUSES)}")
    ls.add_argument("--job", help="only tasks from this schedule")
    ls.add_argument("--project", help="only tasks from this project")
    ls.add_argument("--json", action="store_true", help="print JSON")

    show = sub.add_parser("show", help="show one task and the runs that reported it")
    show.add_argument("id", type=int)
    show.add_argument("--json", action="store_true", help="print JSON")

    move = sub.add_parser("move", help="move a task to another column")
    move.add_argument("id", type=int)
    move.add_argument("status", type=_status, help=f"one of: {', '.join(STATUSES)}")

    rm = sub.add_parser("rm", help="delete a task")
    rm.add_argument("id", type=int)

    comment = sub.add_parser(
        "comment",
        help="add a comment to a task (--done, --ask or --until to hand it back)",
        description="Add a comment. Inside an agentcron run it is signed with the schedule's "
        "name. --done moves the task to Done; --ask moves it back to Inbox marked 'needs you'; "
        "--until parks it in Later till that day, when it goes back to To do by itself. "
        "Your own comment (outside a run, without these) decides like a reply on the board: "
        "'done' closes the ticket, anything else hands a ticket waiting for you back to its "
        "ticket runner.",
    )
    comment.add_argument("id", type=int)
    comment.add_argument("text")
    hand_back = comment.add_mutually_exclusive_group()
    hand_back.add_argument("--done", action="store_true", help="the work is finished")
    hand_back.add_argument("--ask", action="store_true", help="the owner must answer first")
    hand_back.add_argument(
        "--until", metavar="YYYY-MM-DD", help="the rest waits for that day; nothing for the owner"
    )

    start = sub.add_parser(
        "start", help="queue a task for its project's worker job (press S in the board)"
    )
    start.add_argument("id", type=int)

    sub.add_parser(
        "serve",
        help="start ticket runners and answer questions without the board (always on)",
        description="Every 30 seconds: start a project's ticket runner while it has tickets "
        "in To do, start wttr-ask while questions wait, and keep their answers. Runs until "
        "stopped; 'wttr service install' keeps it running in the background.",
    )
    hub = sub.add_parser(
        "hub",
        help="a copy of your boards on a server, for web pages and apps (optional)",
        description="Run a hub (serve), make its tokens, or connect this machine to one. "
        "Machines push to the hub; nothing on them listens on the network.",
    )
    hub_sub = hub.add_subparsers(dest="hub_command", metavar="action", required=True)
    hub_sub.add_parser("serve", help="run the hub (behind an HTTPS reverse proxy)")
    for kind in ("machine", "app"):
        k = hub_sub.add_parser(kind, help=f"{kind} tokens on this hub")
        k.add_argument("verb", choices=["add", "revoke"])
        k.add_argument("name", help="lowercase letters, digits and dashes")
    hub_sub.add_parser("tokens", help="list this hub's machines and apps")
    conn = hub_sub.add_parser(
        "connect", help="push this machine's board to a hub (asks for the machine token)"
    )
    conn.add_argument("url", help="the hub's https:// address")
    hub_sub.add_parser("disconnect", help="stop pushing this machine's board to a hub")

    service = sub.add_parser("service", help="keep wttr serve running in the background")
    service.add_argument("action", choices=["install", "uninstall", "status", "token"])

    nxt = sub.add_parser(
        "next",
        help="claim the oldest queued task (for worker jobs)",
        description="Claim the oldest queued task of this project: it moves to Doing and is "
        "printed with its details and comments. Prints 'No queued tasks.' when there are none.",
    )
    nxt.add_argument("--project", help="project name (default: the git repository)")
    nxt.add_argument("--json", action="store_true", help="print JSON (null when none)")
    return parser


def _say(text: str) -> None:
    print(clean_line(text))


def cmd_add(args: argparse.Namespace, store: Store) -> int:
    job = args.job if args.job is not None else os.environ.get("AGENTCRON_JOB", "")
    run_id = args.run_id if args.run_id is not None else os.environ.get("AGENTCRON_RUN_ID", "")
    project = args.project if args.project is not None else detect_project()
    result = store.add(args.title, args.body, project=project, job=job, run_id=run_id)
    task = result.task
    if args.todo and task.status == "inbox" and task.agent == "" and project:
        store.comment(
            task.id,
            "Put straight into To do: it needs nothing from you.",
            author=job or "wttr",
            run_id=run_id,
        )
        task = store.start(task.id)
        _say(f"Filed #{task.id} in To do for {project}'s ticket runner: {task.title}")
    elif result.created:
        _say(f"Filed #{task.id} in Inbox: {task.title}")
    else:
        _say(
            f"Already on the board as #{task.id} ({STATUS_LABELS[task.status]}), "
            f"now seen {task.seen} times: {task.title}"
        )
    return 0


def _task_json(task: Task) -> dict[str, Any]:
    return dataclasses.asdict(task)


def cmd_list(args: argparse.Namespace, store: Store) -> int:
    tasks = store.tasks(status=args.status, job=args.job, project=args.project)
    if not args.all:
        from . import tidy
        from .board import Board
        from .paths import done_days

        board = Board(today=tidy.today(), done_since=tidy.done_cutoff(done_days()), filter="")
        tasks = [t for t in tasks if not board.folded(t)]
    order = {status: i for i, status in enumerate(STATUSES)}
    tasks.sort(key=lambda t: order[t.status])  # stable: newest first within a column
    if args.json:
        print(json.dumps([_task_json(t) for t in tasks], indent=2, ensure_ascii=False))
        return 0
    if not tasks:
        print("No tasks.")
        return 0
    head = ("ID", "STATUS", "PROJECT", "SCHEDULE", "SEEN", "TITLE")
    rows = [
        (f"#{t.id}", STATUS_LABELS[t.status], t.project or "-", t.job or "-", str(t.seen), t.title)
        for t in tasks
    ]
    widths = [
        min(30, max(text_width(clean_line(row[i])) for row in [head, *rows])) for i in range(5)
    ]
    for row in [head, *rows]:
        cells = [pad(clean_line(row[i]), widths[i]) for i in range(5)]
        print("  ".join([*cells, clean_line(row[5])]).rstrip())
    return 0


def _print_comments(comments: list[Comment]) -> None:
    if not comments:
        return
    print()
    print("Comments:")
    for c in comments:
        _say(f"  {c.created_at[:16].replace('T', ' ')}  {c.author}:")
        for line in clean_text(c.body).splitlines():
            print(f"    {line}")


def cmd_show(args: argparse.Namespace, store: Store) -> int:
    task = store.get(args.id)
    if task is None:
        raise StoreError(f"no task #{args.id}")
    sightings = store.sightings(task.id)
    comments = store.comments(task.id)
    if args.json:
        data = _task_json(task)
        data["sightings"] = [dataclasses.asdict(s) for s in sightings]
        data["comments"] = [dataclasses.asdict(c) for c in comments]
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return 0
    _say(f"#{task.id} {task.title}")
    for label, value in (
        ("Status", STATUS_LABELS[task.status]),
        ("Agent", AGENT_LABELS.get(task.agent, "-")),
        *([("Later", f"until {task.until}")] if task.until else []),
        ("Project", task.project or "-"),
        ("Schedule", task.job or "-"),
        ("Last run", task.run_id or "-"),
        ("Seen", str(task.seen)),
        ("Created", task.created_at),
        ("Updated", task.updated_at),
    ):
        _say(f"  {label:<9} {value}")
    if task.body:
        print()
        print(clean_text(task.body))
    runs = [s for s in sightings if s.run_id]
    if runs:
        print()
        print("Reported by:")
        for s in runs:
            _say(f"  {s.seen_at}  {s.job or '-'}  {s.run_id}   (agentcron logs {s.run_id})")
    _print_comments(comments)
    return 0


def cmd_move(args: argparse.Namespace, store: Store) -> int:
    task = store.move(args.id, args.status)
    _say(f"Moved #{task.id} to {STATUS_LABELS[task.status]}")
    return 0


def cmd_comment(args: argparse.Namespace, store: Store) -> int:
    author = os.environ.get("AGENTCRON_JOB", "") or OWNER
    run_id = os.environ.get("AGENTCRON_RUN_ID", "")
    if author == OWNER and not run_id and not (args.done or args.ask or args.until):
        task = store.reply(args.id, args.text, starts=reply_starts())
        what = {"done": "; closed it", "todo": "; handed it back to its ticket runner"}
        _say(
            f"Commented on #{task.id}{what.get(task.status, '') if task.agent != 'working' else ''}"
        )
        return 0
    status, agent = (
        ("done", "") if args.done else ("inbox", "waiting") if args.ask else (None, None)
    )
    task = store.comment(
        args.id, args.text, author=author, run_id=run_id, status=status, agent=agent,
        until=args.until,
    )  # fmt: skip
    where = f"; moved to {STATUS_LABELS[task.status]}" if status else ""
    asked = " and marked 'needs you'" if args.ask else ""
    later = f"; in Later until {task.until}" if task.until else ""
    _say(f"Commented on #{task.id}{where}{asked}{later}")
    return 0


def cmd_settings(args: argparse.Namespace, store: Store) -> int:
    from .paths import SETTINGS, save_setting, saved_settings, setting_name

    if args.name and args.value is not None:
        try:
            key = save_setting(args.name, args.value)
        except ValueError as exc:
            raise StoreError(str(exc)) from None
        now = saved_settings().get(key, "")
        _say(f"{key} = {now}" if now else f"{key} removed")
        if key == "WTTR_REPLY_STARTS" or key == "WTTR_CLOSE_AFTER":
            _say("wttr serve reads it at its next round; an open board after a restart.")
        return 0
    saved = saved_settings()
    names = [setting_name(args.name)] if args.name else sorted(SETTINGS)
    for key in names:
        shell = os.environ.get(key, "").strip()
        value = shell or saved.get(key, "")
        where = " (from your shell)" if shell else ""
        _say(f"{key:<18} {value or '-':<8}{where}  {SETTINGS[key]}")
    return 0


def cmd_start(args: argparse.Namespace, store: Store) -> int:
    task = store.start(args.id)
    worker = f"{task.project}-tickets" if task.project else "<project>-tickets"
    _say(f"Queued #{task.id} in To do. Start the worker: agentcron run {worker}")
    return 0


def cmd_next(args: argparse.Namespace, store: Store) -> int:
    project = args.project if args.project is not None else detect_project()
    task = store.claim(
        project=project,
        job=os.environ.get("AGENTCRON_JOB", ""),
        run_id=os.environ.get("AGENTCRON_RUN_ID", ""),
    )
    if args.json:
        data = None
        if task is not None:
            data = _task_json(task)
            data["comments"] = [dataclasses.asdict(c) for c in store.comments(task.id)]
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return 0
    if task is None:
        print("No queued tasks.")
        return 0
    _say(f"#{task.id} {task.title}")
    _say(f"  Project   {task.project or '-'}")
    if task.job:
        _say(f"  Found by  {task.job}")
    print()
    print(clean_text(task.body) if task.body else "(no details)")
    _print_comments(store.comments(task.id))
    print()
    print("When you are done:      " + f'{PROG} comment {task.id} "what you did" --done')
    print("If the owner must decide: " + f'{PROG} comment {task.id} "your question" --ask')
    return 0


def cmd_rm(args: argparse.Namespace, store: Store) -> int:
    if not store.delete(args.id):
        raise StoreError(f"no task #{args.id}")
    print(f"Deleted #{args.id}")
    return 0


def cmd_ask(args: argparse.Namespace, store: Store) -> int:
    import datetime as dt

    from .agentcron import Client
    from .ask import JOB, next_text

    client = Client()
    if args.next:
        question = store.claim_question(os.environ.get("AGENTCRON_RUN_ID", ""))
        if question is None:
            print("No questions waiting.")
            return 0
        now = dt.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M, UTC%z")
        history = store.questions(limit=50, chat=question.chat)
        text = next_text(store.tasks(), client.list_jobs(), history, question, now)
        sys.stdout.write(text)
        return 0
    if not args.question.strip():
        print(f"{PROG}: say what you want to ask, or use --next", file=sys.stderr)
        return 2
    question = store.ask(args.question, args.chat)
    started = client.run_now(JOB)
    if started.error:
        print(f"Asked #{question.id}, but {JOB} did not start ({clean_line(started.error)}).")
        print("Press a in the board once to set it up.")
        return 1
    print(f"Asked #{question.id} in chat {question.chat}; the answer shows in the board (A).")
    return 0


def cmd_chat(args: argparse.Namespace, store: Store) -> int:
    import datetime as dt
    import subprocess

    from .agentcron import Client
    from .chat import context, project_dirs, session, start_dir

    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print(f"{PROG}: the chat needs a terminal", file=sys.stderr)
        return 2
    jobs = Client().list_jobs()
    project = args.project or ""
    if not project:
        here = detect_project()
        project = here if here in project_dirs(jobs) else ""
    now = dt.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M, UTC%z")
    text = context(store.tasks(), jobs, project=project, now=now)
    chat = session(
        text,
        cwd=start_dir(project, jobs, os.getcwd()),
        dirs=list(project_dirs(jobs).values()),
        wanted=args.harness or "",
    )
    if chat is None:
        print(f"{PROG}: no agent CLI found; install claude, codex or opencode", file=sys.stderr)
        return 1
    return subprocess.run(chat.argv, cwd=chat.cwd, check=False).returncode


def cmd_serve(args: argparse.Namespace, store: Store) -> int:
    from . import api
    from .agentcron import Client
    from .serve import Service, heartbeat_path

    client = Client()
    if os.environ.get("WTTR_API", "1") not in ("0", "false", "off"):
        at = api.port()
        try:
            api.start(api.Api(db_path(), client), api.token(), at)
            print(f"API on http://127.0.0.1:{at} (token: wttr service token)", flush=True)
        except OSError as exc:
            print(f"{PROG}: no API, port {at}: {exc}", file=sys.stderr, flush=True)
    import threading

    from .autoimport import AutoImport
    from .hubsync import Sync

    sync = Sync(db_path(), client, sys.stdout)
    threading.Thread(target=sync.run, name="wttr-hub-sync", daemon=True).start()
    imports = AutoImport(db_path(), client, sys.stdout)
    threading.Thread(target=imports.run, name="wttr-auto-import", daemon=True).start()
    try:
        beat = heartbeat_path()
        Service(store, client, beat=beat, retries_file=beat.with_name("retries.json")).run()
    except KeyboardInterrupt:
        print("stopped")
    return 0


def cmd_session(args: argparse.Namespace) -> int:
    from . import session

    if args.action == "run":
        argv, compact = list(args.argv), "auto"
        if argv[:1] == ["--compact"] and len(argv) > 1:
            compact, argv = argv[1], argv[2:]  # before the --: wttr's, not the CLI's
        argv = argv[1:] if argv[:1] == ["--"] else argv
        if not argv:
            print(f"{PROG} session run: the CLI to run goes after --", file=sys.stderr)
            return 2
        return session.run(args.project, args.agent, argv, sys.stdin.read(), compact=compact)
    if args.action == "reset":
        if session.reset(args.project, args.agent):
            print(f"{args.project}: the next run starts a new session")
            return 0
        print(f"{args.project}: no session to forget")
        return 1
    lines = session.describe()
    print("\n".join(lines) if lines else "No project sessions yet")
    return 0


def cmd_auto_import(args: argparse.Namespace) -> int:
    from . import autoimport
    from .agentcron import Client
    from .chat import project_dirs

    if args.project and args.mode:
        autoimport.set_mode(args.project, args.mode)
        print(f"{args.project}: {args.mode}")
        return 0
    projects = sorted(project_dirs(Client().list_jobs()))
    settings = autoimport.modes()
    for name in sorted(set(projects) | set(settings)):
        if args.project in (None, name):
            print(f"{name:24} {settings.get(name, autoimport.DEFAULT)}")
    return 0


def cmd_hub(args: argparse.Namespace) -> int:
    from . import hub, hubsync

    action = args.hub_command
    if action == "connect":
        import getpass

        prompt = "Machine token (from wttr hub machine add on the hub): "
        token = getpass.getpass(prompt) if sys.stdin.isatty() else sys.stdin.readline()
        path = hubsync.connect(args.url, token.strip())
        print(f"Saved {path}. wttr serve pushes this board to {args.url} within a minute.")
        return 0
    if action == "disconnect":
        hubsync.config_path().unlink(missing_ok=True)
        print("This machine no longer pushes to a hub.")
        return 0
    with hub.HubStore(hub.hub_db()) as store:
        if action in ("machine", "app"):
            if args.verb == "revoke":
                found = store.revoke(action, args.name)
                print(f"Revoked {args.name}" if found else f"No {action} called {args.name}")
                return 0 if found else 1
            scopes = ("read",) if action == "app" else ()
            token = store.add_token(action, args.name, scopes)
            print(f"{action} {args.name}: {token}")
            print("Shown once; the hub keeps only its hash.")
            if action == "machine":
                print("On that machine: wttr hub connect https://<this hub>  (paste it there)")
            return 0
        if action == "tokens":
            for row in store.tokens():
                used = row["last_used"] or "never"
                print(f"{row['kind']:8} {row['name']:24} {row['scopes']:6} last used {used}")
            return 0
        host = os.environ.get("WTTR_HUB_HOST", "127.0.0.1")
        port = int(os.environ.get("WTTR_HUB_PORT", hub.PORT))
        origins = tuple(o for o in os.environ.get("WTTR_HUB_ORIGINS", "").split() if o)
        server = hub.serve(store, host, port, origins)
        print(f"wttr hub on http://{host}:{port} (put HTTPS in front of it)", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("stopped")
        return 0


def cmd_service(args: argparse.Namespace) -> int:
    from . import serve

    if args.action == "install":
        return serve.install()
    if args.action == "uninstall":
        return serve.uninstall()
    if args.action == "token":
        from .api import token

        print(token())  # the API's bearer token, for clients of http://127.0.0.1:7341
        return 0
    alive = serve.service_alive()
    print("wttr serve is running" if alive else "wttr serve is not running")
    return 0 if alive else 1


COMMANDS: dict[str, Callable[[argparse.Namespace, Store], int]] = {
    "serve": cmd_serve,
    "ask": cmd_ask,
    "chat": cmd_chat,
    "add": cmd_add,
    "list": cmd_list,
    "show": cmd_show,
    "move": cmd_move,
    "rm": cmd_rm,
    "comment": cmd_comment,
    "settings": cmd_settings,
    "start": cmd_start,
    "next": cmd_next,
}


def open_board() -> int:
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print(f"{PROG}: the board needs a terminal; see '{PROG} --help'", file=sys.stderr)
        return 2
    from typing import cast

    from .agentcron import Client
    from .app import Controller
    from .remote import LocalApiClient, RemoteError, RemoteStore, local
    from .ui import run

    http = local()
    if http is not None:
        try:
            http.call("GET", "/status")
        except RemoteError:
            http = None  # an older wttr serve, or one still starting: read the database
    if http is not None:
        # Like any other client: the board talks to this machine's wttr serve.
        run(Controller(cast(Store, RemoteStore(http)), cast(Client, LocalApiClient(http))))
        return 0
    with Store(db_path()) as store:
        controller = Controller(store, Client())
        controller.board.message = (
            "wttr serve is not running: tickets start only while the board is open"
            " (wttr service install)"
        )
        run(controller)
    return 0


def open_remote(target: str) -> int:
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print(f"{PROG}: the board needs a terminal; see '{PROG} --help'", file=sys.stderr)
        return 2
    from typing import cast

    from .agentcron import Client
    from .app import Controller
    from .remote import RemoteClient, RemoteError, RemoteStore, connect, local_only
    from .ui import run

    try:
        conn = connect(target)
    except RemoteError as exc:
        print(f"{PROG}: {clean_line(str(exc))}", file=sys.stderr)
        return 1
    try:
        controller = Controller(
            cast(Store, RemoteStore(conn.http)),
            cast(Client, RemoteClient(conn.http)),
            service=lambda: True,  # the server's wttr serve starts runners and keeps answers
            editor=local_only,
            drafter=local_only,
            repairer=local_only,
        )
        controller.board.message = f"Connected to {conn.label}"
        run(controller)
    finally:
        conn.close()
    return 0


def cmd_setup(args: argparse.Namespace) -> int:
    from .agentcron import Client
    from .setup import repo_root, run_import, run_init

    repo = repo_root(args.path)
    if repo is None:
        print(f"{PROG}: {args.path or 'this folder'} is not in a git repository", file=sys.stderr)
        return 1
    ask = input if confirming() else _yes
    if args.command == "import":
        manifest = None
        if args.main:
            from .autoimport import main_manifest
            from .manifest import ManifestError

            try:
                manifest, commit = main_manifest(repo)
            except ManifestError as exc:
                print(f"{PROG}: {clean_line(str(exc))}", file=sys.stderr)
                return 1
            if manifest is None:
                print(f"{PROG}: origin's main branch has no wttr.json", file=sys.stderr)
                return 1
            print(f"Importing wttr.json from main ({commit})")
        return run_import(
            repo, check=args.check, client=Client(), ask=ask, out=sys.stdout, manifest=manifest
        )
    return run_init(
        repo,
        harness=args.harness or "",
        agent=not args.no_agent,
        client=Client(),
        ask=ask,
        out=sys.stdout,
    )


def _yes(question: str) -> str:
    """Without WTTR_CONFIRM nothing waits for y: the question is shown, answered yes."""
    print(f"{question.rstrip()} y")
    return "y"


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not os.environ.get("WTTR_DB"):
        for moved in move_legacy():
            print(f"{PROG}: moved {moved}", file=sys.stderr)
    try:
        if args.remote is not None:
            if args.command is not None:
                print(
                    f"{PROG}: --remote opens the board; run commands on the server", file=sys.stderr
                )
                return 2
            return open_remote(args.remote)
        if args.command is None:
            return open_board()
        if args.command in ("init", "import"):
            return cmd_setup(args)
        if args.command == "service":
            return cmd_service(args)
        if args.command == "hub":
            return cmd_hub(args)
        if args.command == "auto-import":
            return cmd_auto_import(args)
        if args.command == "session":
            return cmd_session(args)
        with Store(db_path()) as store:
            if store.backup_path is not None:
                print(
                    f"{PROG}: upgraded the database; backup at {store.backup_path}", file=sys.stderr
                )
            return COMMANDS[args.command](args, store)
    except (StoreError, ValueError) as exc:
        print(f"{PROG}: {clean_line(str(exc))}", file=sys.stderr)
        return 1
    except sqlite3.Error as exc:
        print(f"{PROG}: database error ({db_path()}): {clean_line(str(exc))}", file=sys.stderr)
        return 1
