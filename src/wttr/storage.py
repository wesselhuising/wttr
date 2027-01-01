"""SQLite storage for tasks.

Several agentcron runs may add tasks at the same moment, so every write runs in a
BEGIN IMMEDIATE transaction and the connection waits (busy timeout) instead of failing
when another process holds the lock. The schema is versioned with PRAGMA user_version.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import os
import sqlite3
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .approval import approves, asks_import
from .sanitize import clean_line, clean_text

STATUSES = ("inbox", "todo", "doing", "done")
STATUS_LABELS = {"inbox": "Inbox", "todo": "To do", "doing": "Doing", "done": "Done"}
MAX_TITLE = 200
MAX_BODY = 20_000
MAX_NAME = 200
IDS_PER_QUERY = 500  # ids bound in one IN (...): old SQLite builds allow only 999 parameters

# One tuple of statements per schema version: MIGRATIONS[0] brings a new database to version 1.
# Never edit a released migration; append a new one.
MIGRATIONS: tuple[tuple[str, ...], ...] = (
    (
        """CREATE TABLE tasks (
            id INTEGER PRIMARY KEY,
            title TEXT NOT NULL,
            body TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'inbox'
                CHECK (status IN ('inbox', 'todo', 'doing', 'done')),
            project TEXT NOT NULL DEFAULT '',
            job TEXT NOT NULL DEFAULT '',
            run_id TEXT NOT NULL DEFAULT '',
            seen INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )""",
        "CREATE INDEX tasks_by_status ON tasks (status, updated_at)",
        # At most one open task per title, schedule and project: repeats raise `seen`.
        "CREATE UNIQUE INDEX tasks_open_key ON tasks (title, job, project) WHERE status != 'done'",
    ),
    (
        # Every report of a task, so a ticket links to all the runs that found it.
        """CREATE TABLE sightings (
            id INTEGER PRIMARY KEY,
            task_id INTEGER NOT NULL REFERENCES tasks (id) ON DELETE CASCADE,
            job TEXT NOT NULL DEFAULT '',
            run_id TEXT NOT NULL DEFAULT '',
            seen_at TEXT NOT NULL
        )""",
        "CREATE INDEX sightings_by_task ON sightings (task_id, seen_at)",
        """INSERT INTO sightings (task_id, job, run_id, seen_at)
            SELECT id, job, run_id, updated_at FROM tasks""",
    ),
    (
        # Who works on a ticket: '' nobody, queued for the project's worker job, working, or
        # waiting for the owner's answer.
        """ALTER TABLE tasks ADD COLUMN agent TEXT NOT NULL DEFAULT ''
            CHECK (agent IN ('', 'queued', 'working', 'waiting'))""",
        "CREATE INDEX tasks_by_agent ON tasks (agent, project, updated_at)",
        # The conversation on a ticket: the owner's feedback and the agent's replies.
        """CREATE TABLE comments (
            id INTEGER PRIMARY KEY,
            task_id INTEGER NOT NULL REFERENCES tasks (id) ON DELETE CASCADE,
            author TEXT NOT NULL,
            body TEXT NOT NULL,
            run_id TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        )""",
        "CREATE INDEX comments_by_task ON comments (task_id, created_at)",
    ),
    (
        # Questions to wttr itself (a in the board), answered by the wttr-ask job.
        """CREATE TABLE questions (
            id INTEGER PRIMARY KEY,
            question TEXT NOT NULL,
            answer TEXT NOT NULL DEFAULT '',
            state TEXT NOT NULL DEFAULT 'queued'
                CHECK (state IN ('queued', 'answering', 'answered', 'failed')),
            run_id TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            answered_at TEXT NOT NULL DEFAULT ''
        )""",
        "CREATE INDEX questions_by_state ON questions (state, id)",
    ),
    (
        # Later: a ticket parked until a date (YYYY-MM-DD), out of the Inbox till then.
        "ALTER TABLE tasks ADD COLUMN until TEXT NOT NULL DEFAULT ''",
    ),
    (
        # Chats with wttr: each question belongs to one (the id of its first question). The
        # questions asked before chats were one conversation: they become the first chat.
        "ALTER TABLE questions ADD COLUMN chat INTEGER NOT NULL DEFAULT 0",
        "UPDATE questions SET chat = (SELECT MIN(id) FROM questions)",
        "CREATE INDEX questions_by_chat ON questions (chat, id)",
    ),
)
AGENT_STATES = ("", "queued", "working", "waiting")
AGENT_LABELS = {"queued": "queued", "working": "working", "waiting": "needs you"}
OWNER = "you"
MAX_COMMENT = 20_000
SCHEMA_VERSION = len(MIGRATIONS)


class StoreError(Exception):
    """A problem the user can act on; the message is safe to print."""


class NotFoundError(StoreError):
    pass


@dataclass(frozen=True)
class Task:
    id: int
    title: str
    body: str
    status: str
    project: str
    job: str
    run_id: str
    seen: int
    created_at: str
    updated_at: str
    agent: str = ""
    until: str = ""

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Task:
        return cls(*(row[name] for name in cls.__dataclass_fields__))


@dataclass(frozen=True)
class Sighting:
    job: str
    run_id: str
    seen_at: str


@dataclass(frozen=True)
class Deleted:
    """A deleted ticket's rows, kept by the board so u can undo the delete."""

    task: dict[str, Any]
    sightings: list[dict[str, Any]]
    comments: list[dict[str, Any]]


@dataclass(frozen=True)
class Question:
    id: int
    question: str
    answer: str
    state: str
    run_id: str
    created_at: str
    answered_at: str
    chat: int = 0  # the id of the chat's first question

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Question:
        return cls(*(row[name] for name in cls.__dataclass_fields__))


MAX_QUESTION = 20_000  # a pasted plan or log fits
MAX_ANSWER = 100_000


@dataclass(frozen=True)
class Chat:
    """One chat with wttr: its questions, newest activity last."""

    id: int
    title: str  # the first question's first line
    questions: int
    state: str  # the last question's: queued, answering, answered or failed
    started_at: str
    last_at: str


@dataclass(frozen=True)
class Comment:
    author: str
    body: str
    run_id: str
    created_at: str


@dataclass(frozen=True)
class AddResult:
    task: Task
    created: bool


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="microseconds")


def parse_status(value: str) -> str:
    key = value.strip().lower().replace("-", "").replace("_", "").replace(" ", "")
    if key in STATUSES:
        return key
    raise ValueError(f"unknown status {value!r}; use one of: {', '.join(STATUSES)}")


def parse_date(value: str) -> str:
    """A day as YYYY-MM-DD."""
    try:
        return dt.date.fromisoformat(value.strip()).isoformat()
    except ValueError:
        raise StoreError(f"not a date like 2027-01-28: {clean_line(value)[:40]!r}") from None


# A reply from the owner that is only one of these closes the ticket.
CLOSE_WORDS = {
    "done", "close", "closed", "close it", "fixed", "resolved", "solved", "ok done",
    "all done", "klaar", "opgelost",
}  # fmt: skip


def closes(reply: str) -> bool:
    return " ".join(reply.casefold().split()).strip(" .!") in CLOSE_WORDS


def normalize_title(title: str) -> str:
    return " ".join(clean_line(title).split())[:MAX_TITLE]


def _name(value: str) -> str:
    return clean_line(value).strip()[:MAX_NAME]


class Store:
    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        clock: Callable[[], str] = utc_now,
        timeout: float = 30.0,
    ) -> None:
        self.path = str(path)
        self.backup_path: Path | None = None
        self._clock = clock
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._db = sqlite3.connect(self.path, timeout=timeout, isolation_level=None)
        try:
            self._db.row_factory = sqlite3.Row
            self._db.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)}")
            self._db.execute("PRAGMA foreign_keys = ON")
            if self.path != ":memory:":
                self._wal(timeout)
            self._migrate()
        except BaseException:
            self._db.close()
            raise

    def _wal(self, timeout: float) -> None:
        """Switch to WAL. On a new file another process may hold the lock, and SQLite answers
        'locked' at once there, without the busy timeout: so retry until the timeout."""
        deadline = time.monotonic() + timeout
        while True:
            try:
                self._db.execute("PRAGMA journal_mode = WAL")
                return
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc) or time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)

    # -- lifecycle -------------------------------------------------------------------------

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @contextlib.contextmanager
    def _tx(self) -> Iterator[None]:
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        self._db.execute("COMMIT")

    def data_version(self) -> int:
        """Changes when another connection commits to the database; this connection's own
        commits leave it alone. Microseconds at any size: the board reloads only on a change."""
        return int(self._db.execute("PRAGMA data_version").fetchone()[0])

    def schema_version(self) -> int:
        return int(self._db.execute("PRAGMA user_version").fetchone()[0])

    def _migrate(self) -> None:
        version = self.schema_version()
        if version > SCHEMA_VERSION:
            raise StoreError(
                f"{self.path} has schema version {version}, but this wttr only "
                f"knows up to {SCHEMA_VERSION}; upgrade wttr"
            )
        if version == SCHEMA_VERSION:
            return
        if version > 0 and self.path != ":memory:":
            self.backup_path = self._backup(version)
        with self._tx():
            version = self.schema_version()  # another process may have migrated meanwhile
            for number in range(version + 1, SCHEMA_VERSION + 1):
                for statement in MIGRATIONS[number - 1]:
                    self._db.execute(statement)
            self._db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def _backup(self, version: int) -> Path:
        stamp = dt.datetime.now().strftime("%Y%m%dT%H%M%S")
        target = Path(f"{self.path}.v{version}-{stamp}-{os.getpid()}.bak")
        dest = sqlite3.connect(str(target))
        try:
            self._db.backup(dest)
        finally:
            dest.close()
        return target

    # -- queries ---------------------------------------------------------------------------

    def get(self, task_id: int) -> Task | None:
        row = self._db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return Task.from_row(row) if row else None

    def _require(self, task_id: int) -> Task:
        task = self.get(task_id)
        if task is None:
            raise NotFoundError(f"no task #{task_id}")
        return task

    def tasks(
        self, *, status: str | None = None, job: str | None = None, project: str | None = None
    ) -> list[Task]:
        clauses: list[str] = []
        params: list[str] = []
        for column, value in (("status", status), ("job", job), ("project", project)):
            if value is not None:
                clauses.append(f"{column} = ?")
                params.append(value)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._db.execute(
            f"SELECT * FROM tasks {where} ORDER BY updated_at DESC, id DESC",  # noqa: S608
            params,
        )
        return [Task.from_row(row) for row in rows]

    def sightings(self, task_id: int) -> list[Sighting]:
        rows = self._db.execute(
            "SELECT job, run_id, seen_at FROM sightings WHERE task_id = ? ORDER BY seen_at, id",
            (task_id,),
        )
        return [Sighting(row["job"], row["run_id"], row["seen_at"]) for row in rows]

    def comments(self, task_id: int) -> list[Comment]:
        rows = self._db.execute(
            "SELECT author, body, run_id, created_at FROM comments"
            " WHERE task_id = ? ORDER BY created_at, id",
            (task_id,),
        )
        return [Comment(r["author"], r["body"], r["run_id"], r["created_at"]) for r in rows]

    def open_and_recent_done(self, done: int) -> list[Task]:
        """Open tasks, then the `done` newest done ones; each part newest first, as tasks()."""
        rows = self._db.execute(
            "SELECT * FROM tasks WHERE status IN ('inbox', 'todo', 'doing')"
            " ORDER BY updated_at DESC, id DESC"
        ).fetchall()
        rows += self._db.execute(
            "SELECT * FROM tasks WHERE status = 'done' ORDER BY updated_at DESC, id DESC LIMIT ?",
            (done,),
        ).fetchall()
        return [Task.from_row(row) for row in rows]

    def _by_task(self, sql: str, task_ids: list[int]) -> Iterator[sqlite3.Row]:
        """Rows of `sql` (with {ids} for the placeholders) for task_ids, in chunks that stay
        under SQLite's limit on query parameters."""
        for start in range(0, len(task_ids), IDS_PER_QUERY):
            chunk = task_ids[start : start + IDS_PER_QUERY]
            yield from self._db.execute(sql.format(ids=", ".join("?" * len(chunk))), chunk)

    def sightings_of(self, task_ids: list[int]) -> dict[int, list[Sighting]]:
        """sightings() of many tasks at once; tasks without any are left out."""
        found: dict[int, list[Sighting]] = {}
        sql = (
            "SELECT task_id, job, run_id, seen_at FROM sightings"
            " WHERE task_id IN ({ids}) ORDER BY task_id, seen_at, id"
        )
        for r in self._by_task(sql, task_ids):
            found.setdefault(r["task_id"], []).append(Sighting(r["job"], r["run_id"], r["seen_at"]))
        return found

    def comments_of(self, task_ids: list[int]) -> dict[int, list[Comment]]:
        """comments() of many tasks at once; tasks without any are left out."""
        found: dict[int, list[Comment]] = {}
        sql = (
            "SELECT task_id, author, body, run_id, created_at FROM comments"
            " WHERE task_id IN ({ids}) ORDER BY task_id, created_at, id"
        )
        for r in self._by_task(sql, task_ids):
            comment = Comment(r["author"], r["body"], r["run_id"], r["created_at"])
            found.setdefault(r["task_id"], []).append(comment)
        return found

    def comment_counts(self) -> dict[int, int]:
        rows = self._db.execute("SELECT task_id, COUNT(*) AS n FROM comments GROUP BY task_id")
        return {int(r["task_id"]): int(r["n"]) for r in rows}

    # -- changes ---------------------------------------------------------------------------

    def _set(self, task_id: int, status: str | None, agent: str | None, now: str) -> None:
        """Change status and/or agent state inside a transaction, as move() words errors."""
        try:
            self._db.execute(
                "UPDATE tasks SET status = COALESCE(?, status), agent = COALESCE(?, agent),"
                " updated_at = ? WHERE id = ?",
                (status, agent, now, task_id),
            )
        except sqlite3.IntegrityError:
            raise StoreError(
                f"#{task_id} cannot be reopened: an open task with the same title, "
                "schedule and project is already on the board"
            ) from None

    def comment(
        self,
        task_id: int,
        body: str,
        *,
        author: str = OWNER,
        run_id: str = "",
        status: str | None = None,
        agent: str | None = None,
        until: str | None = None,
    ) -> Task:
        """Add a comment, and optionally move the ticket or change who works on it.

        until parks it in Later till that day: Inbox, nobody working on it."""
        body = clean_text(body).strip()[:MAX_COMMENT]
        if until is not None:
            until, status, agent = parse_date(until), "inbox", ""
        if not body:
            raise StoreError("the comment is empty")
        if status is not None:
            status = parse_status(status)
        if agent is not None and agent not in AGENT_STATES:
            raise StoreError(f"unknown agent state {agent!r}")
        now = self._clock()
        with self._tx():
            self._require(task_id)
            self._db.execute(
                "INSERT INTO comments (task_id, author, body, run_id, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (task_id, _name(author) or OWNER, body, _name(run_id), now),
            )
            self._set(task_id, status, agent, now)
            if until is not None or status is not None:
                # Parked, or moved on: a date set earlier no longer applies.
                self._db.execute("UPDATE tasks SET until = ? WHERE id = ?", (until or "", task_id))
            return self._require(task_id)

    def reply(self, task_id: int, body: str, *, starts: bool = False) -> Task:
        """The owner's reply, which decides what happens next: "done" (or close, fixed, …)
        closes the ticket; any other reply to a ticket waiting for them, or parked in Later,
        hands it back to the project's ticket runner with that answer. With starts
        (WTTR_REPLY_STARTS), any reply to an open ticket of a project does."""
        task = self._require(task_id)
        if closes(body):
            return self.comment(task_id, body, status="done", agent="")
        if approves(body) and self.asks_import(task_id):
            # Yes to importing wttr.json: the board or wttr serve imports it, not the runner.
            return self.comment(task_id, body)
        handed = task.agent == "waiting" or bool(task.until) or (starts and task.agent == "")
        if task.project and task.status != "done" and handed:
            task = self.comment(task_id, body)
            return self.start(task_id)
        return self.comment(task_id, body)

    def asks_import(self, task_id: int) -> bool:
        """Whether the ticket waits for the owner to approve importing wttr.json."""
        task = self._require(task_id)
        others = [c.body for c in self.comments(task_id) if c.author != OWNER]
        return task.status != "done" and asks_import(task.title, task.body, others)

    def import_approved(self, task_id: int) -> bool:
        """The owner said yes to the import, after the last thing anyone else said there."""
        comments = self.comments(task_id)
        last_other = max((c.created_at for c in comments if c.author != OWNER), default="")
        seen = max((s.seen_at for s in self.sightings(task_id)), default="")
        mine = [c for c in comments if c.author == OWNER and c.created_at > max(last_other, seen)]
        return bool(mine) and approves(mine[-1].body) and self.asks_import(task_id)

    def wake(self, today: str) -> list[Task]:
        """Tickets whose Later date has come: back to the ticket runner (To do), or to the
        Inbox when they have no project."""
        woken: list[Task] = []
        rows = self._db.execute(
            "SELECT id FROM tasks WHERE until != '' AND until <= ? AND status != 'done'",
            (today,),
        ).fetchall()
        for row in rows:
            task = self._require(int(row["id"]))
            note = f"Back from Later: {task.until} has come."
            if task.project:
                self.comment(task.id, f"{note} Queued for the ticket runner.", author="wttr",
                             status="inbox")  # fmt: skip
                task = self.start(task.id)
            else:
                task = self.comment(task.id, note, author="wttr", status="inbox")
            woken.append(task)
        return woken

    def start(self, task_id: int) -> Task:
        """Queue the ticket for its project's worker job: it moves to To do."""
        with self._tx():
            task = self._require(task_id)
            if task.agent == "working":
                raise StoreError(f"#{task_id} is already being worked on")
            self._set(task_id, "todo", "queued", self._clock())
            self._db.execute("UPDATE tasks SET until = '' WHERE id = ?", (task_id,))
            return self._require(task_id)

    # -- questions to wttr ------------------------------------------------------------------

    def ask(self, question: str, chat: int = 0) -> Question:
        """Queue a question: in chat (the id of its first question), or 0 for a new chat."""
        text = question.strip()
        if not text:
            raise StoreError("the question is empty")
        with self._tx():
            if chat:
                row = self._db.execute(
                    "SELECT 1 FROM questions WHERE chat = ? LIMIT 1", (int(chat),)
                ).fetchone()
                if row is None:
                    raise StoreError(f"no chat {int(chat)}")
            cur = self._db.execute(
                "INSERT INTO questions (question, created_at, chat) VALUES (?, ?, ?)",
                (text[:MAX_QUESTION], self._clock(), int(chat)),
            )
            new = int(cur.lastrowid or 0)
            if not chat:
                self._db.execute("UPDATE questions SET chat = id WHERE id = ?", (new,))
            return self._question(new)

    def chats(self, limit: int = 100) -> list[Chat]:
        """The chats, the one with the latest question first."""
        rows = self._db.execute(
            """SELECT chat, COUNT(*) AS n, MIN(created_at) AS started, MAX(id) AS last_id
               FROM questions GROUP BY chat ORDER BY last_id DESC LIMIT ?""",
            (limit,),
        ).fetchall()
        chats = []
        for row in rows:
            first = self._db.execute(
                "SELECT question FROM questions WHERE chat = ? ORDER BY id LIMIT 1",
                (row["chat"],),
            ).fetchone()
            last = self._question(int(row["last_id"]))
            title = next((ln.strip() for ln in first["question"].splitlines() if ln.strip()), "")
            chats.append(Chat(int(row["chat"]), title[:200], int(row["n"]), last.state,
                              row["started"], last.created_at))  # fmt: skip
        return chats

    def _question(self, question_id: int) -> Question:
        row = self._db.execute("SELECT * FROM questions WHERE id = ?", (question_id,)).fetchone()
        if row is None:
            raise StoreError(f"no question {question_id}")
        return Question.from_row(row)

    def questions(self, limit: int = 20, chat: int = 0) -> list[Question]:
        """The latest questions, oldest first: of one chat, or of all when chat is 0."""
        if chat:
            rows = self._db.execute(
                "SELECT * FROM questions WHERE chat = ? ORDER BY id DESC LIMIT ?",
                (int(chat), limit),
            ).fetchall()
        else:
            rows = self._db.execute(
                "SELECT * FROM questions ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [Question.from_row(r) for r in reversed(rows)]

    def claim_question(self, run_id: str) -> Question | None:
        """The oldest queued question, now being answered by this run."""
        with self._tx():
            row = self._db.execute(
                "SELECT id FROM questions WHERE state = 'queued' ORDER BY id LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            self._db.execute(
                "UPDATE questions SET state = 'answering', run_id = ? WHERE id = ?",
                (run_id, row["id"]),
            )
            return self._question(int(row["id"]))

    def answer_question(self, question_id: int, answer: str, *, failed: bool = False) -> Question:
        with self._tx():
            self._question(question_id)
            self._db.execute(
                "UPDATE questions SET answer = ?, state = ?, answered_at = ? WHERE id = ?",
                (answer[:MAX_ANSWER], "failed" if failed else "answered", self._clock(),
                 question_id),
            )  # fmt: skip
            return self._question(question_id)

    def open_questions(self) -> int:
        """Questions queued or being answered."""
        row = self._db.execute(
            "SELECT COUNT(*) FROM questions WHERE state IN ('queued', 'answering')"
        )
        return int(row.fetchone()[0])

    def release_run(self, run_id: str, note: str, *, again: bool) -> list[Task]:
        """Tickets a failed run left as working: queued for the runner again (again), or back
        to the owner, with a note saying why."""
        with self._tx():
            rows = self._db.execute(
                "SELECT id FROM tasks WHERE agent = 'working' AND run_id = ?", (_name(run_id),)
            ).fetchall()
        released = []
        for row in rows:
            status, agent = ("todo", "queued") if again else ("inbox", "waiting")
            released.append(
                self.comment(int(row["id"]), note, author="wttr", status=status, agent=agent)
            )
        return released

    def requeue_question(self, question_id: int) -> Question:
        """A question whose run failed on a network error waits for the next run again."""
        with self._tx():
            self._question(question_id)
            self._db.execute(
                "UPDATE questions SET state = 'queued', run_id = '' WHERE id = ?", (question_id,)
            )
            return self._question(question_id)

    def queued_projects(self) -> set[str]:
        """Projects with tickets waiting for their ticket runner."""
        rows = self._db.execute("SELECT DISTINCT project FROM tasks WHERE agent = 'queued'")
        return {str(r["project"]) for r in rows if r["project"]}

    def claim(self, *, project: str | None = None, job: str = "", run_id: str = "") -> Task | None:
        """Give the oldest queued ticket to a worker run: it moves to Doing. None if none."""
        now = self._clock()
        with self._tx():
            sql = "SELECT id FROM tasks WHERE agent = 'queued'"
            params: list[str] = []
            if project is not None:
                sql += " AND project = ?"
                params.append(_name(project))
            row = self._db.execute(sql + " ORDER BY updated_at, id LIMIT 1", params).fetchone()
            if row is None:
                return None
            task_id = int(row["id"])
            self._set(task_id, "doing", "working", now)
            if run_id:
                self._db.execute(
                    "UPDATE tasks SET run_id = ? WHERE id = ?", (_name(run_id), task_id)
                )
            self._db.execute(
                "INSERT INTO comments (task_id, author, body, run_id, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (task_id, _name(job) or "worker", "Started working on this.", _name(run_id), now),
            )
            return self._require(task_id)

    def add(
        self, title: str, body: str = "", *, project: str = "", job: str = "", run_id: str = ""
    ) -> AddResult:
        """Add a task to the Inbox, or count another sighting of the same open task."""
        title = normalize_title(title)
        if not title:
            raise StoreError("the title is empty")
        body = clean_text(body).strip()[:MAX_BODY]
        project, job, run_id = _name(project), _name(job), _name(run_id)
        now = self._clock()
        with self._tx():
            row = self._db.execute(
                "SELECT id, run_id FROM tasks"
                " WHERE title = ? AND job = ? AND project = ? AND status != 'done'",
                (title, job, project),
            ).fetchone()
            if row is None:
                cursor = self._db.execute(
                    "INSERT INTO tasks (title, body, project, job, run_id, created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (title, body, project, job, run_id, now, now),
                )
                task_id = int(cursor.lastrowid or 0)
                created = True
            else:
                task_id = int(row["id"])
                created = False
                if run_id and row["run_id"] == run_id:
                    # The same run reported it twice: one sighting, keep the newest details.
                    if body:
                        self._db.execute("UPDATE tasks SET body = ? WHERE id = ?", (body, task_id))
                    return AddResult(self._require(task_id), created)
                self._db.execute(
                    "UPDATE tasks SET seen = seen + 1, updated_at = ?,"
                    " run_id = CASE WHEN ? = '' THEN run_id ELSE ? END,"
                    " body = CASE WHEN ? = '' THEN body ELSE ? END"
                    " WHERE id = ?",
                    (now, run_id, run_id, body, body, task_id),
                )
            self._db.execute(
                "INSERT INTO sightings (task_id, job, run_id, seen_at) VALUES (?, ?, ?, ?)",
                (task_id, job, run_id, now),
            )
            task = self._require(task_id)
        return AddResult(task, created)

    def move(self, task_id: int, status: str) -> Task:
        status = parse_status(status)
        with self._tx():
            task = self.get(task_id)
            if task is None:
                raise NotFoundError(f"no task #{task_id}")
            if task.status != status:
                # Moving a ticket by hand takes it away from the worker, and out of Later.
                self._set(task_id, status, "", self._clock())
                self._db.execute("UPDATE tasks SET until = '' WHERE id = ?", (task_id,))
            return self._require(task_id)

    def delete(self, task_id: int) -> bool:
        with self._tx():
            cursor = self._db.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        return cursor.rowcount > 0

    def snapshot(self, task_id: int) -> Deleted | None:
        """Everything about a ticket, so a delete can be undone."""
        row = self._db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            return None
        sightings = self._db.execute(
            "SELECT task_id, job, run_id, seen_at FROM sightings WHERE task_id = ?", (task_id,)
        ).fetchall()
        comments = self._db.execute(
            "SELECT task_id, author, body, run_id, created_at FROM comments WHERE task_id = ?",
            (task_id,),
        ).fetchall()
        return Deleted(dict(row), [dict(r) for r in sightings], [dict(r) for r in comments])

    def restore(self, deleted: Deleted) -> Task:
        """Put a deleted ticket back, with its id, history and comments."""
        with self._tx():
            for table, rows in (
                ("tasks", [deleted.task]),
                ("sightings", deleted.sightings),
                ("comments", deleted.comments),
            ):
                schema = {r["name"] for r in self._db.execute(f"PRAGMA table_info({table})")}
                for item in rows:
                    names = [n for n in item if n in schema]  # only the table's own columns
                    self._db.execute(
                        f"INSERT INTO {table} ({', '.join(names)})"  # noqa: S608 - schema names
                        f" VALUES ({', '.join('?' for _ in names)})",
                        [item[n] for n in names],
                    )
            return self._require(int(deleted.task["id"]))
