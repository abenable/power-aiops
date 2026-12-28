"""Past incidents: what was alerted, what the agent found, what it did and how it turned out, searched by likeness.

One row per incident run that ended, in a full-text index in ``agent.db``. The search ranks by the words two
incidents share (SQLite's BM25), rare ones counting for more, so it needs no embedding model.
"""

import re
import sqlite3
from contextlib import contextmanager

from agent import traces
from agent.config.settings import DB_PATH
from agent.tools.actions import ACTIONS

_COMMON = frozenset("the and for was with that this from are has have not but its is it in on of to at by an as or be no".split())


@contextmanager
def _db():
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    try:
        traces.schema(conn)
        conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS incidents USING fts5(target, alert, finding, "
                     "run_id UNINDEXED, at UNINDEXED, tokenize = 'porter unicode61')")
        with conn:
            yield conn
    finally:
        conn.close()


def save(run_id: str, target: str, finding: str) -> None:
    """The incident run that just ended, with the alert its turn started from."""
    with _db() as db:
        row = db.execute(f"SELECT at, message FROM runs WHERE id IN ({traces.TURN}) AND message IS NOT NULL", (run_id,)).fetchone()
        at, message = row or ("", "")
        # Only the alert: the instructions after it are the same in every incident, and would match them all.
        alert = re.sub(r"\A(?:This alert was|These \d+ alerts were) just posted:\n\n", "", message).split("\n\n")[0]
        db.execute("DELETE FROM incidents WHERE run_id = ?", (run_id,))  # a restart as the run ended closes it again
        db.execute("INSERT INTO incidents (target, alert, finding, run_id, at) VALUES (?, ?, ?, ?, ?)",
                   (target, alert, finding, run_id, at))


def search(query: str, limit: int = 5) -> list[dict]:
    """The incidents most like ``query``, closest first, each with its actions and outcome as they stand now."""
    words = dict.fromkeys(w for w in re.findall(r"\w+", query.lower()) if len(w) > 1 and w not in _COMMON)
    if not words:
        return []
    match = " OR ".join(f'"{w}"' for w in list(words)[:60])
    out = []
    with _db() as db:
        rows = db.execute("SELECT target, alert, finding, run_id, at FROM incidents WHERE incidents MATCH ? "
                          "ORDER BY bm25(incidents, 3.0, 2.0, 1.0) LIMIT ?", (match, limit)).fetchall()
        for target, alert, finding, run_id, at in rows:
            steps = db.execute(f"SELECT name, args, status FROM run_steps WHERE kind = 'tool' AND run_id IN ({traces.TURN}) "
                               "ORDER BY id", (run_id,)).fetchall()
            outcomes = db.execute(f"SELECT outcome FROM runs WHERE id IN ({traces.TURN}) AND outcome IS NOT NULL", (run_id,))
            out.append({"at": at, "target": target, "alert": alert, "finding": finding,
                        "actions": [f"{n} {a} {s}" for n, a, s in steps if n in ACTIONS],
                        "outcome": "; ".join(o for (o,) in outcomes)})
    return out
