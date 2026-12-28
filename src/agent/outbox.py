"""The outbox: what the API process has to say on Discord. The bot polls it and posts each row.

The runtime writes alerts, status snapshots and the replies of scheduled and incident runs here,
so it never imports discord.py and an alert is stored even while Discord or the bot is down.

A row with a ``key`` is stored once, so a run whose delivery a restart cut short is delivered again without a second
post. A post that fails waits a little longer before each new try and goes on from the part it had reached. What was
posted stays linked to its conversation (``posts``), so a person's reply to it reaches the agent with what it says.
"""

import json
import logging
import sqlite3
from contextlib import contextmanager, nullcontext, suppress
from datetime import UTC, datetime, timedelta

from agent.config.settings import DB_PATH

logger = logging.getLogger(__name__)

# ponytail: rows older than a day go, posted or not; a stale alert is noise by then
_RETENTION = "-1 days"
_POSTS_RETENTION = "-30 days"  # how long a post can be replied to with what it said
RETRY_SECONDS = 5  # doubled at each failure, up to:
RETRY_MAX_SECONDS = 300

_COLUMNS = (
    ("key", "TEXT"),
    ("thread_id", "TEXT NOT NULL DEFAULT ''"),  # the agent's conversation it is from
    ("attempts", "INTEGER NOT NULL DEFAULT 0"),
    ("next_at", "TEXT"),
    ("sent", "INTEGER NOT NULL DEFAULT 0"),  # how many of its parts are posted already
    ("posted", "TEXT NOT NULL DEFAULT '[]'"),  # and the Discord ids they got
)


def _table(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS outbox (id INTEGER PRIMARY KEY, at TEXT NOT NULL DEFAULT (datetime('now')), "
        "channel_id INTEGER NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL, "
        "severity TEXT NOT NULL DEFAULT '', delivered INTEGER NOT NULL DEFAULT 0)"
    )
    have = {row[1] for row in conn.execute("PRAGMA table_info(outbox)")}
    for column, kind in _COLUMNS:
        if column not in have:
            with suppress(sqlite3.OperationalError):  # another connection added it first
                conn.execute(f"ALTER TABLE outbox ADD COLUMN {column} {kind}")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS outbox_key ON outbox (key) WHERE key IS NOT NULL")
    conn.execute("CREATE TABLE IF NOT EXISTS posts (discord_id INTEGER PRIMARY KEY, at TEXT NOT NULL DEFAULT (datetime('now')), "
                 "thread_id TEXT NOT NULL, body TEXT NOT NULL)")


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


def put(channel_id: int, body: str, title: str = "", severity: str = "", *, key: str | None = None, thread_id: str = "",
        conn: sqlite3.Connection | None = None) -> None:
    """Queue one post. With ``severity`` it is an alert embed; without, a report, chunked to fit. ``conn`` puts it in
    the caller's transaction."""
    if conn is not None:
        _table(conn)
    with _db() if conn is None else nullcontext(conn) as db:
        db.execute(
            "INSERT OR IGNORE INTO outbox (channel_id, title, body, severity, key, thread_id) VALUES (?, ?, ?, ?, ?, ?)",
            (channel_id, title, body, severity, key, thread_id),
        )
        _expire(db)


def _expire(db: sqlite3.Connection) -> None:
    lost = db.execute("SELECT id, title, at FROM outbox WHERE delivered = 0 AND at < datetime('now', ?)", (_RETENTION,)).fetchall()
    for row_id, title, at in lost:
        logger.error("dropped outbox row %s (%s), written %s UTC and not posted for a day", row_id, title or "a reply", at)
    db.execute("DELETE FROM outbox WHERE at < datetime('now', ?)", (_RETENTION,))
    db.execute("DELETE FROM posts WHERE at < datetime('now', ?)", (_POSTS_RETENTION,))


def pending(now: datetime | None = None) -> list[dict]:
    """Rows not yet posted, oldest first, but for those waiting to be tried again."""
    now = now or datetime.now(UTC)
    with _db() as db:
        rows = db.execute("SELECT * FROM outbox WHERE delivered = 0 AND (next_at IS NULL OR next_at <= ?) ORDER BY id",
                          (now.isoformat(timespec="seconds"),))
        return [{**dict(r), "posted": json.loads(r["posted"])} for r in rows]


def delivered(row_id: int, posted: list[int] = ()) -> None:
    """The row is posted, as the Discord messages (or the forum post) ``posted``, or never can be."""
    with _db() as db:
        row = db.execute("SELECT thread_id, body FROM outbox WHERE id = ?", (row_id,)).fetchone()
        db.execute("UPDATE outbox SET delivered = 1 WHERE id = ?", (row_id,))
        # A bare number is a Discord conversation: a reply there is on that thread already.
        if row and row["thread_id"] and not row["thread_id"].isdigit():
            db.executemany("INSERT OR REPLACE INTO posts (discord_id, thread_id, body) VALUES (?, ?, ?)",
                           [(i, row["thread_id"], row["body"]) for i in posted])


def failed(row_id: int, sent: int = 0, posted: list[int] = ()) -> None:
    """The post failed after ``sent`` of its parts: try it again later, from there."""
    with _db() as db:
        row = db.execute("SELECT attempts, title FROM outbox WHERE id = ?", (row_id,)).fetchone()
        if row is None:
            return
        wait = min(RETRY_SECONDS * 2 ** min(row["attempts"], 10), RETRY_MAX_SECONDS)
        db.execute("UPDATE outbox SET attempts = attempts + 1, next_at = ?, sent = ?, posted = ? WHERE id = ?",
                   ((datetime.now(UTC) + timedelta(seconds=wait)).isoformat(timespec="seconds"), sent, json.dumps(list(posted)), row_id))


def about(*discord_ids: int | None) -> dict | None:
    """The post a person answered, ``{"thread_id", "body"}``: by the message they replied to, or the forum post they wrote in."""
    ids = [i for i in discord_ids if i]
    with _db() as db:
        for discord_id in ids:
            if row := db.execute("SELECT thread_id, body FROM posts WHERE discord_id = ?", (discord_id,)).fetchone():
                return dict(row)
    return None
