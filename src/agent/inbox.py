"""The inbox: what is waiting for the agent. An event is stored here before anything runs on it, and is done only
once its run has ended, so a restart, a halt or a busy thread delays an event and never loses it.

Alerts, power events, due schedules, actions that did not work and the answers of delegated runs all come through
here. A person's question does not: the API answers that caller at once, and its run's row (``runs``) keeps it.
``runtime.drain`` starts the runs: one at a time on each thread, with everything waiting for that thread in it.

``key`` names the event at its source (a transition's row, a schedule's firing, a run), so one event stored twice
is one row. A run that fails goes back to waiting, a little longer each time, up to ``MAX_ATTEMPTS``.
"""

import sqlite3
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime, timedelta

from agent.config.settings import DB_PATH, SERVICE

# The wait before each new try of a run that failed; after the last, the event is given up and a person is told.
BACKOFF = (timedelta(minutes=1), timedelta(minutes=5), timedelta(minutes=15), timedelta(hours=1))
MAX_ATTEMPTS = len(BACKOFF) + 1
_RETENTION = "-30 days"  # of events that are over


def _table(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS inbox (id INTEGER PRIMARY KEY, at TEXT NOT NULL, key TEXT NOT NULL UNIQUE, "
        "thread_id TEXT NOT NULL, kind TEXT NOT NULL DEFAULT '', message TEXT NOT NULL, "
        # The name an alert is about; empty for every other event.
        "target TEXT NOT NULL DEFAULT '', actor TEXT NOT NULL, surface TEXT NOT NULL, "
        # waiting -> running -> done, failed (given up) or skipped (its incident had a run moments before)
        "status TEXT NOT NULL DEFAULT 'waiting', attempts INTEGER NOT NULL DEFAULT 0, next_at TEXT, run_id TEXT, "
        "detail TEXT NOT NULL DEFAULT '')"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS inbox_status ON inbox (status)")


@contextmanager
def _db():
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        _table(conn)
        with conn:
            yield conn
    finally:
        conn.close()


@contextmanager
def transaction():
    """One transaction on ``agent.db``, to store an event together with the change it comes from (a schedule moved
    on, a check settled): pass it as ``conn`` to each. Either all of it is kept or none."""
    with _db() as conn:
        yield conn


def _at(when: datetime) -> str:
    return when.astimezone(UTC).isoformat(timespec="seconds")


def put(thread_id: str, kind: str | None, message: str, *, key: str, target: str = "", actor: str = SERVICE,
        surface: str = "schedule", conn: sqlite3.Connection | None = None) -> None:
    """Store one event for a run on ``thread_id``. A ``key`` stored before changes nothing."""
    if conn is not None:
        _table(conn)
    with _db() if conn is None else nullcontext(conn) as db:
        db.execute(
            "INSERT OR IGNORE INTO inbox (at, key, thread_id, kind, message, target, actor, surface) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (_at(datetime.now(UTC)), key, thread_id, kind or "", message, target, actor, surface),
        )
        db.execute("DELETE FROM inbox WHERE status NOT IN ('waiting', 'running') AND at < datetime('now', ?)", (_RETENTION,))


def ready(now: datetime) -> list[dict]:
    """The events whose turn it is, oldest first."""
    with _db() as db:
        return [dict(r) for r in db.execute(
            "SELECT * FROM inbox WHERE status = 'waiting' AND (next_at IS NULL OR next_at <= ?) ORDER BY id", (_at(now),))]


def waiting() -> list[dict]:
    """Every event no run has finished with, oldest first: for the web's page of what is still to come."""
    with _db() as db:
        return [dict(r) for r in db.execute("SELECT * FROM inbox WHERE status IN ('waiting', 'running') ORDER BY id")]


def holds(prefix: str) -> bool:
    """Whether an event whose key starts with ``prefix`` is still waiting for its run."""
    with _db() as db:
        return db.execute("SELECT 1 FROM inbox WHERE status = 'waiting' AND substr(key, 1, ?) = ?",
                          (len(prefix), prefix)).fetchone() is not None


def _set(ids: list[int], **values) -> None:
    with _db() as db:
        db.executemany(f"UPDATE inbox SET {', '.join(f'{c} = ?' for c in values)} WHERE id = ?",
                       [(*values.values(), i) for i in ids])


def claim(ids: list[int], thread_id: str, run_id: str | None) -> None:
    """These events are the run's now. The run may be on another thread than theirs: one for many alerts."""
    _set(ids, status="running", thread_id=thread_id, run_id=run_id)


def hold(ids: list[int], until: datetime, why: str) -> None:
    """Leave them waiting until then. It is not a failed attempt."""
    _set(ids, next_at=_at(until), detail=why)


def skip(ids: list[int], why: str) -> None:
    """They get no run of their own."""
    _set(ids, status="skipped", detail=why)


def attempt(run_id: str) -> int | None:
    """Which try this run is at its events, from 1; None for a run that did not come from the inbox."""
    with _db() as db:
        (tried,) = db.execute("SELECT MAX(attempts) FROM inbox WHERE run_id = ? AND status = 'running'", (run_id,)).fetchone()
    return None if tried is None else tried + 1


def settle(run_id: str, how: str, detail: str = "", now: datetime | None = None) -> None:
    """The run has ended. ``done``: so are its events. ``failed``: they wait for another try, or are given up after
    the last. ``released``: something outside the run stopped it (a halt, a restart), so they wait as they did."""
    now = now or datetime.now(UTC)
    with _db() as db:
        rows = db.execute("SELECT id, attempts FROM inbox WHERE run_id = ? AND status = 'running'", (run_id,)).fetchall()
        for row_id, attempts in rows:
            if how == "done":
                values = ("done", attempts, None)
            elif how == "released":
                values = ("waiting", attempts, None)
            elif attempts < len(BACKOFF):
                values = ("waiting", attempts + 1, _at(now + BACKOFF[attempts]))
            else:
                values = ("failed", attempts + 1, None)
            db.execute("UPDATE inbox SET status = ?, attempts = ?, next_at = ?, detail = ? WHERE id = ?",
                       (*values, detail[:500], row_id))


def moved(old: str, new: str) -> None:
    """A restart carried the run on as another: its events go with it."""
    with _db() as db:
        db.execute("UPDATE inbox SET run_id = ? WHERE run_id = ? AND status = 'running'", (new, old))


def release(live: set[str]) -> None:
    """At startup: events whose run did not come back wait for a new one."""
    with _db() as db:
        lost = [(r["id"],) for r in db.execute("SELECT id, run_id FROM inbox WHERE status = 'running'") if r["run_id"] not in live]
        db.executemany("UPDATE inbox SET status = 'waiting', next_at = NULL WHERE id = ?", lost)


def targets(thread_id: str) -> list[str]:
    """What the last incident run on ``thread_id`` is about: one name, or all of those it was started for at once."""
    with _db() as db:
        rows = db.execute(
            "SELECT target FROM inbox WHERE target != '' AND run_id = (SELECT run_id FROM inbox WHERE thread_id = ? "
            "AND target != '' AND run_id IS NOT NULL ORDER BY id DESC LIMIT 1) ORDER BY id", (thread_id,)).fetchall()
    return list(dict.fromkeys(r["target"] for r in rows))


def thread_of(target: str) -> str | None:
    """The thread of the last incident run that covered ``target``; its own unless many went down at once."""
    with _db() as db:
        row = db.execute("SELECT thread_id FROM inbox WHERE target = ? AND run_id IS NOT NULL ORDER BY id DESC LIMIT 1",
                         (target,)).fetchone()
    return row["thread_id"] if row else None
