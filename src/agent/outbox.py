"""The outbox: what the API process has to say on Discord. The bot polls it and posts each row.

The runtime writes alerts, status snapshots and the replies of scheduled and incident runs here,
so it never imports discord.py and an alert is stored even while Discord or the bot is down.
"""

import sqlite3
from contextlib import contextmanager

from agent.config.settings import DB_PATH

# ponytail: rows older than a day go, posted or not; a stale alert is noise by then
_RETENTION = "-1 days"


@contextmanager
def _db():
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS outbox (id INTEGER PRIMARY KEY, at TEXT NOT NULL DEFAULT (datetime('now')), "
            "channel_id INTEGER NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL, "
            "severity TEXT NOT NULL DEFAULT '', delivered INTEGER NOT NULL DEFAULT 0)"
        )
        with conn:
            yield conn
    finally:
        conn.close()


def put(channel_id: int, body: str, title: str = "", severity: str = "") -> None:
    """Queue one post. With ``severity`` it is an alert embed; without, a report, chunked to fit."""
    with _db() as db:
        db.execute(
            "INSERT INTO outbox (channel_id, title, body, severity) VALUES (?, ?, ?, ?)",
            (channel_id, title, body, severity),
        )
        db.execute("DELETE FROM outbox WHERE at < datetime('now', ?)", (_RETENTION,))


def pending() -> list[dict]:
    """Rows not yet posted, oldest first."""
    with _db() as db:
        return [dict(r) for r in db.execute("SELECT * FROM outbox WHERE delivered = 0 ORDER BY id")]


def delivered(row_id: int) -> None:
    with _db() as db:
        db.execute("UPDATE outbox SET delivered = 1 WHERE id = ?", (row_id,))
