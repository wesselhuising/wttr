from __future__ import annotations

import sqlite3
import subprocess
import sys
import textwrap
from collections.abc import Iterator
from pathlib import Path

import pytest

from wttr.paths import db_path
from wttr.storage import (
    MIGRATIONS,
    SCHEMA_VERSION,
    NotFoundError,
    Store,
    StoreError,
    parse_status,
)


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    with Store(tmp_path / "board.db") as s:
        yield s


def test_data_version_moves_only_for_other_connections(store: Store) -> None:
    before = store.data_version()
    store.add("own write")
    assert store.data_version() == before  # the board reloads after its own writes itself
    with Store(store.path) as other:
        other.add("from a run")
        seen = other.data_version()
    after = store.data_version()
    assert after != before
    assert store.data_version() == after  # stable until the next outside commit
    assert seen  # every connection has one


def test_new_tasks_go_to_inbox(store: Store) -> None:
    result = store.add("Fix flaky test", "details", project="shop", job="shop-ci", run_id="r1")
    assert result.created
    task = result.task
    assert (task.status, task.seen, task.project, task.job, task.run_id) == (
        "inbox",
        1,
        "shop",
        "shop-ci",
        "r1",
    )
    assert [s.run_id for s in store.sightings(task.id)] == ["r1"]


def test_same_title_schedule_project_raises_seen(store: Store) -> None:
    first = store.add("Fix flaky test", "old", project="shop", job="shop-ci", run_id="r1")
    again = store.add("  Fix   flaky test ", "new", project="shop", job="shop-ci", run_id="r2")
    assert not again.created
    assert again.task.id == first.task.id
    assert again.task.seen == 2
    assert again.task.run_id == "r2"
    assert again.task.body == "new"
    assert [s.run_id for s in store.sightings(first.task.id)] == ["r1", "r2"]
    assert len(store.tasks()) == 1


def test_empty_body_on_repeat_keeps_old_body(store: Store) -> None:
    store.add("t", "keep me", job="j", run_id="r1")
    assert store.add("t", job="j", run_id="r2").task.body == "keep me"


def test_same_run_reporting_twice_counts_once(store: Store) -> None:
    store.add("t", "a", job="j", run_id="r1")
    again = store.add("t", "b", job="j", run_id="r1")
    assert again.task.seen == 1
    assert again.task.body == "b"
    assert len(store.sightings(again.task.id)) == 1


@pytest.mark.parametrize(
    ("project", "job"), [("other", "shop-ci"), ("shop", "other-job"), ("", ""), ("shop", "")]
)
def test_different_schedule_or_project_is_a_new_task(store: Store, project: str, job: str) -> None:
    store.add("Fix flaky test", project="shop", job="shop-ci")
    assert store.add("Fix flaky test", project=project, job=job).created
    assert len(store.tasks()) == 2


def test_done_task_is_not_deduplicated(store: Store) -> None:
    first = store.add("t", job="j").task
    store.move(first.id, "done")
    second = store.add("t", job="j")
    assert second.created
    assert second.task.id != first.id
    with pytest.raises(StoreError, match="cannot be reopened"):
        store.move(first.id, "inbox")
    assert store.get(first.id) is not None
    assert store.get(first.id).status == "done"  # type: ignore[union-attr]


def test_move_delete_and_missing(store: Store) -> None:
    task = store.add("t").task
    assert store.move(task.id, "To do").status == "todo"
    assert store.move(task.id, "doing").status == "doing"
    assert store.move(task.id, "doing").status == "doing"
    with pytest.raises(ValueError, match="unknown status"):
        store.move(task.id, "later")
    with pytest.raises(NotFoundError):
        store.move(999, "done")
    assert store.delete(task.id)
    assert not store.delete(task.id)
    assert store.get(task.id) is None
    assert store.sightings(task.id) == []


def test_filters(store: Store) -> None:
    store.add("a", job="j1", project="p1")
    b = store.add("b", job="j2", project="p1").task
    store.move(b.id, "doing")
    assert [t.title for t in store.tasks(job="j1")] == ["a"]
    assert [t.title for t in store.tasks(status="doing")] == ["b"]
    assert [t.title for t in store.tasks(project="p1")] == ["b", "a"]  # newest change first


def test_empty_title_rejected(store: Store) -> None:
    with pytest.raises(StoreError, match="empty"):
        store.add(" \x1b[0m \n ")


def test_control_characters_are_stripped_on_the_way_in(store: Store) -> None:
    task = store.add(
        "\x1b[2Jevil\u202e title\x07", "line1\n\x1b[31mline2\x00", job="j\x1b]0;x\x07"
    ).task
    assert task.title == "evil title"
    assert task.body == "line1\nline2"
    assert task.job == "j"


def test_hostile_text_is_stored_verbatim_not_executed(store: Store) -> None:
    title = "x'); DROP TABLE tasks; --"
    store.add(title)
    assert store.tasks()[0].title == title


def test_unicode_survives(store: Store) -> None:
    assert store.add("修复 测试 🚀").task.title == "修复 测试 🚀"


def test_parse_status() -> None:
    assert parse_status("To do") == "todo"
    assert parse_status("to-do") == "todo"
    assert parse_status("DONE") == "done"
    with pytest.raises(ValueError):
        parse_status("blocked")


def test_wal_and_busy_timeout(tmp_path: Path) -> None:
    with Store(tmp_path / "b.db", timeout=7) as s:
        assert s._db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert s._db.execute("PRAGMA busy_timeout").fetchone()[0] == 7000


# -- migrations ------------------------------------------------------------------------------


def _make_v1(path: Path) -> None:
    db = sqlite3.connect(path)
    for statement in MIGRATIONS[0]:
        db.execute(statement)
    db.executemany(
        "INSERT INTO tasks (title, body, status, project, job, run_id, seen, created_at,"
        " updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            ("old one", "b", "todo", "p", "p-job", "r_old", 3, "2026-01-01", "2026-01-02"),
            ("manual", "", "done", "", "", "", 1, "2026-01-01", "2026-01-01"),
        ],
    )
    db.execute("PRAGMA user_version = 1")
    db.commit()
    db.close()


def test_migrates_old_database_without_losing_tasks(tmp_path: Path) -> None:
    path = tmp_path / "board.db"
    _make_v1(path)
    with Store(path) as s:
        assert s.schema_version() == SCHEMA_VERSION
        tasks = {t.title: t for t in s.tasks()}
        assert set(tasks) == {"old one", "manual"}
        assert tasks["old one"].seen == 3
        assert tasks["old one"].status == "todo"
        assert [x.run_id for x in s.sightings(tasks["old one"].id)] == ["r_old"]
        assert tasks["old one"].agent == "" and s.comments(tasks["old one"].id) == []
        assert tasks["old one"].until == ""
        backup = s.backup_path
    assert backup is not None and backup.exists()
    old = sqlite3.connect(backup)
    assert old.execute("PRAGMA user_version").fetchone()[0] == 1
    assert old.execute("SELECT count(*) FROM tasks").fetchone()[0] == 2
    old.close()


def test_new_and_current_databases_are_not_backed_up(tmp_path: Path) -> None:
    path = tmp_path / "board.db"
    with Store(path) as s:
        assert s.backup_path is None
    with Store(path) as s:
        assert s.backup_path is None
    assert list(tmp_path.glob("*.bak")) == []


def test_refuses_newer_database(tmp_path: Path) -> None:
    path = tmp_path / "board.db"
    db = sqlite3.connect(path)
    db.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    db.close()
    with pytest.raises(StoreError, match="upgrade"):
        Store(path)


# -- concurrency -----------------------------------------------------------------------------

WORKER = textwrap.dedent(
    """
    import sys
    from wttr.storage import Store
    path, worker = sys.argv[1], sys.argv[2]
    with Store(path) as s:
        for i in range(25):
            s.add("shared problem", job="j", project="p", run_id=f"{worker}-{i}")
            s.add(f"own {worker}-{i}", job="j", project="p")
    """
)


def test_parallel_adds_from_many_processes(tmp_path: Path) -> None:
    path = tmp_path / "board.db"
    Store(path).close()
    procs = [subprocess.Popen([sys.executable, "-c", WORKER, str(path), str(n)]) for n in range(8)]
    assert [p.wait(timeout=120) for p in procs] == [0] * 8
    with Store(path) as s:
        tasks = s.tasks()
        shared = [t for t in tasks if t.title == "shared problem"]
        assert len(shared) == 1
        assert shared[0].seen == 8 * 25
        assert len(s.sightings(shared[0].id)) == 8 * 25
        assert len(tasks) == 1 + 8 * 25


def test_parallel_first_open_migrates_once(tmp_path: Path) -> None:
    path = tmp_path / "fresh.db"
    script = "import sys; from wttr.storage import Store; Store(sys.argv[1]).close()"
    procs = [subprocess.Popen([sys.executable, "-c", script, str(path)]) for _ in range(6)]
    assert [p.wait(timeout=60) for p in procs] == [0] * 6
    with Store(path) as s:
        assert s.schema_version() == SCHEMA_VERSION


# -- paths -----------------------------------------------------------------------------------


def test_db_path(tmp_path: Path) -> None:
    home = Path.home()
    assert db_path({}) == home / ".local/share/wttr/board.db"
    assert db_path({"XDG_DATA_HOME": "/x"}) == Path("/x/wttr/board.db")
    assert db_path({"XDG_DATA_HOME": "relative"}) == home / ".local/share/wttr/board.db"
    assert db_path({"WTTR_DB": str(tmp_path / "a.db"), "XDG_DATA_HOME": "/x"}) == (
        tmp_path / "a.db"
    )
    assert db_path({"WTTR_DB": "~/b.db"}) == home / "b.db"


def test_comments_start_claim_and_hand_back(store: Store) -> None:
    a = store.add("Fix sitemap", project="site").task
    b = store.add("Other project", project="shop").task
    store.comment(a.id, "  use the \x1b[31mnew\x1b[0m route  ")
    assert [(c.author, c.body) for c in store.comments(a.id)] == [("you", "use the new route")]
    assert store.comment_counts() == {a.id: 1}
    with pytest.raises(StoreError, match="empty"):
        store.comment(a.id, "   ")
    with pytest.raises(NotFoundError):
        store.comment(999, "hi")
    started = store.start(a.id)
    assert (started.status, started.agent) == ("todo", "queued")
    store.start(b.id)
    assert store.claim(project="nope") is None
    claimed = store.claim(project="site", job="site-tickets", run_id="r_w")
    assert claimed is not None and claimed.id == a.id
    assert (claimed.status, claimed.agent, claimed.run_id) == ("doing", "working", "r_w")
    assert store.comments(a.id)[-1].author == "site-tickets"
    assert store.claim(project="site") is None  # nothing else queued there
    with pytest.raises(StoreError, match="already being worked on"):
        store.start(a.id)
    asked = store.comment(
        a.id, "Which route?", author="site-tickets", status="inbox", agent="waiting"
    )
    assert (asked.status, asked.agent) == ("inbox", "waiting")
    assert store.start(a.id).agent == "queued"
    store.claim()
    done = store.comment(
        a.id, "Done: switched routes", author="site-tickets", status="done", agent=""
    )
    assert (done.status, done.agent) == ("done", "")


def test_moving_by_hand_takes_the_ticket_from_the_worker(store: Store) -> None:
    task = store.start(store.add("x").task.id)
    assert store.move(task.id, "inbox").agent == ""


def test_two_workers_never_claim_the_same_ticket(tmp_path: Path) -> None:
    path = tmp_path / "board.db"
    with Store(path) as s:
        for i in range(10):
            s.start(s.add(f"ticket {i}", project="p").task.id)
    script = textwrap.dedent(
        f"""
        from wttr.storage import Store
        with Store({str(path)!r}) as s:
            got = []
            while (t := s.claim(project="p")) is not None:
                got.append(t.id)
            print(" ".join(map(str, got)))
        """
    )
    procs = [
        subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, text=True)
        for _ in range(4)
    ]
    ids = [int(i) for proc in procs for i in proc.communicate()[0].split()]
    assert sorted(ids) == list(range(1, 11))  # each ticket exactly once


def test_questions_asked_before_chats_become_one_chat(tmp_path: Path) -> None:
    path = tmp_path / "board.db"
    with Store(path) as s:
        s.ask("one")
        s.ask("two")
    db = sqlite3.connect(path)  # as a database of version 5: no chats yet
    db.execute("DROP INDEX questions_by_chat")
    db.execute("ALTER TABLE questions DROP COLUMN chat")
    db.execute("PRAGMA user_version = 5")
    db.commit()
    db.close()
    with Store(path) as s:
        assert [q.chat for q in s.questions()] == [1, 1]
        assert [(c.id, c.title, c.questions) for c in s.chats()] == [(1, "one", 2)]


def test_chats(store: Store) -> None:
    first = store.ask("\n  Set up security checks\n| a | b |")
    assert first.chat == first.id
    again = store.ask("and the weekly one?", first.chat)
    other = store.ask("what failed today?")
    assert again.chat == first.chat and other.chat == other.id
    chats = store.chats()
    assert [(c.id, c.title, c.questions, c.state) for c in chats] == [
        (other.id, "what failed today?", 1, "queued"),
        (first.id, "Set up security checks", 2, "queued"),
    ]
    assert [q.id for q in store.questions(chat=first.chat)] == [first.id, again.id]
    with pytest.raises(StoreError, match="no chat"):
        store.ask("hi", 999)
    long = "x" * 20_000
    assert store.ask(long).question == long  # a pasted plan is kept whole
