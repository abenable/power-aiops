"""Traces: a row per run in ``runs`` and a row per model or tool call in ``run_steps``, both in ``agent.db``.

The supervisor writes the run rows. The brake logs each model call before it happens (the hourly
cap counts those rows) and ``trace`` fills in how it went; ``PolicyMiddleware`` logs every tool
call, read or action. A later outcome (the target came back, the outage fallback undid a step, the
operator rejected an action) is added to the run, and a run that ends is scored with the eval
grader's checks that need no lab. A question across threads is SQL on these tables;
``read_thread()`` stays the view of one thread.
"""

import asyncio
import functools
import importlib.util
import json
import logging
import sqlite3
import time
from contextlib import contextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path

from langchain.agents.middleware import wrap_model_call
from langchain_core.messages import AIMessage, messages_to_dict
from langgraph.config import get_config

from agent import inbox
from agent.config.settings import DB_PATH, settings
from agent.memory import short_thread_id
from agent.scrub import scrub
from agent.watchlist.repository import init_db

# The eval's grader, one stdlib-only file; the image copies it beside src/.
GRADER = Path(__file__).resolve().parents[2] / "eval" / "grade.py"
CHECKS = ("format", "errored", "valid_tools", "tool_calls")  # the grader's checks that need no lab
RECENT = "-1 days"  # how long after an incident run a recovery or an undo is still its outcome

logger = logging.getLogger(__name__)


def schema(conn: sqlite3.Connection) -> None:
    """The ``runs`` and ``run_steps`` tables; a ``runs`` table from before a column existed gains it, and the
    ``model_calls`` table that ``run_steps`` replaced is dropped."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, at TEXT NOT NULL DEFAULT (datetime('now')), "
        "thread_id TEXT NOT NULL, priority TEXT NOT NULL, status TEXT NOT NULL, actor TEXT NOT NULL DEFAULT '', "
        "surface TEXT NOT NULL DEFAULT '', agent_id TEXT NOT NULL DEFAULT '', agent_env TEXT NOT NULL DEFAULT '', "
        "kind TEXT, parent TEXT, message TEXT, outcome TEXT, format INTEGER, errored INTEGER, "
        "valid_tools INTEGER, tool_calls INTEGER)"
    )
    have = {row[1] for row in conn.execute("PRAGMA table_info(runs)")}
    columns = [(c, "TEXT NOT NULL DEFAULT ''") for c in ("surface", "agent_id", "agent_env")]
    for column, kind in [*columns, ("outcome", "TEXT"), *((c, "INTEGER") for c in CHECKS)]:
        if column not in have:
            with suppress(sqlite3.OperationalError):  # another connection added it first
                conn.execute(f"ALTER TABLE runs ADD COLUMN {column} {kind}")
    # ponytail: kept for good, like the audit; prune by `at` if agent.db grows too big
    conn.execute(
        "CREATE TABLE IF NOT EXISTS run_steps (id INTEGER PRIMARY KEY, at TEXT NOT NULL, run_id TEXT NOT NULL, "
        "thread_id TEXT NOT NULL, kind TEXT NOT NULL, name TEXT NOT NULL, args TEXT NOT NULL DEFAULT '', "
        "rule TEXT NOT NULL DEFAULT '', status TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '', "
        "tokens_in INTEGER, tokens_out INTEGER, latency_ms INTEGER)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS run_steps_run ON run_steps (run_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS run_steps_at ON run_steps (kind, at)")
    conn.execute("DROP TABLE IF EXISTS model_calls")  # the hourly cap's count before run_steps held it


@contextmanager
def _db():
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    try:
        schema(conn)
        with conn:
            yield conn
    finally:
        conn.close()


def _configurable() -> dict:
    try:
        return get_config().get("configurable", {})
    except RuntimeError:  # called outside a run (a script, a test): the row names no run or thread
        return {}


_INSERT = (
    "INSERT INTO run_steps (at, run_id, thread_id, kind, name, args, rule, status, detail, tokens_in, tokens_out, "
    "latency_ms) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


def step(kind: str, name: str, status: str, *, args="", rule: str = "", detail: str = "", tokens=(None, None),
         started: float | None = None, conn: sqlite3.Connection | None = None) -> None:
    """One ``run_steps`` row for the run in progress (``kind`` is ``model`` or ``tool``). ``args`` (a dict is
    written as JSON) and ``detail`` are scrubbed first; ``started`` is the call's ``time.monotonic()``."""
    c = _configurable()
    if not isinstance(args, str):
        args = scrub(json.dumps(args, sort_keys=True, default=str))  # as text, so a `"password": ...` pair is caught too
    row = (datetime.now(UTC).isoformat(timespec="seconds"), str(c.get("run_id", "")), str(c.get("thread_id", "")),
           kind, name, args, rule, status, scrub(str(detail))[:2000], *tokens,
           None if started is None else int((time.monotonic() - started) * 1000))
    if conn is not None:  # the brake's transaction: there a failure stops the call it would have counted
        conn.execute(_INSERT, row)
        return
    try:
        with _db() as db:
            db.execute(_INSERT, row)
    except sqlite3.Error:  # after the call ran: a trace that fails must not fail the call, or a retry runs it again
        logger.exception("could not trace the %s call %s", kind, name)


def model_done(offered: list[str], started: float, status: str, detail: str = "", tokens=(None, None)) -> None:
    """Fill in the brake's row for this model call. A retry inside ``ModelRetryMiddleware`` has none, so it gets its own."""
    c = _configurable()
    latency = int((time.monotonic() - started) * 1000)
    try:
        with _db() as db:
            updated = db.execute(
                "UPDATE run_steps SET args = ?, status = ?, detail = ?, tokens_in = ?, tokens_out = ?, latency_ms = ? "
                "WHERE id = (SELECT MAX(id) FROM run_steps WHERE run_id = ? AND thread_id = ? AND kind = 'model' "
                "AND status = 'started')",
                (json.dumps(offered), status, scrub(detail)[:2000], *tokens, latency,
                 str(c.get("run_id", "")), str(c.get("thread_id", ""))),
            ).rowcount
            if not updated:
                step("model", settings.model_id, status, args=json.dumps(offered), detail=detail, tokens=tokens,
                     started=started, conn=db)
    except sqlite3.Error:  # the call has happened: its trace failing must not turn it into an error
        logger.exception("could not trace the model call")


FAILING = 3  # model calls in a row that raised: what one run makes of a model that is down, with its retries


def model_failing() -> bool:
    """Whether the agent's last ``FAILING`` model calls of the last two hours all raised. Two hours covers the longest
    wait between the tries of a failed event (``inbox.BACKOFF``)."""
    since = (datetime.now(UTC) - timedelta(hours=2)).isoformat(timespec="seconds")
    with _db() as db:
        rows = db.execute("SELECT status FROM run_steps WHERE kind = 'model' AND status IN ('done', 'error') AND at >= ? "
                          "ORDER BY id DESC LIMIT ?", (since, FAILING)).fetchall()
    return len(rows) == FAILING and all(status == "error" for (status,) in rows)


@wrap_model_call
async def trace(request, handler):
    """Each model call: the tools it was offered, its token counts, its latency, and its error if it raised.
    Inside ``bind_by_run``, so the tools are the ones this run was given."""
    offered = sorted(name for t in request.tools if (name := getattr(t, "name", "")))
    started = time.monotonic()
    try:
        response = await handler(request)
    except BaseException as exc:
        model_done(offered, started, "cancelled" if isinstance(exc, asyncio.CancelledError) else "error", str(exc))
        raise
    ai = next((m for m in getattr(response, "result", [response]) if isinstance(m, AIMessage)), None)
    usage = (ai and ai.usage_metadata) or {}
    model_done(offered, started, "done", tokens=(usage.get("input_tokens"), usage.get("output_tokens")))
    return response


def outcome(run_id: str, text: str) -> None:
    """Add ``text`` to the run's outcome, once: a target that flaps adds its recovery one time."""
    with _db() as db:
        db.execute(
            "UPDATE runs SET outcome = COALESCE(outcome || '; ', '') || ? WHERE id = ? AND instr(COALESCE(outcome, ''), ?) = 0",
            (text, run_id, text),
        )


def incident_outcome(target: str, text: str, recovered: bool = False) -> None:
    """Add ``text`` to the latest run on ``target``'s incident from the last day, in flight or ended, that started in
    the target's outage: at or after its last down transition, with no up since (for ``recovered``, none but the up
    just logged). A target with no outage open, such as a node the fallback capped, gets no note. Called after an
    alert or an undo, so it logs a failure instead of raising."""
    try:
        init_db()  # the monitor's transition log, which nothing may have written yet
        thread = inbox.thread_of(target) or short_thread_id(f"incident:{target}")
        with _db() as db:
            last = db.execute("SELECT state, at FROM events WHERE target = ? ORDER BY rowid DESC LIMIT 2", (target,)).fetchall()
            if recovered:
                last = last[1:]  # the up just logged
            if not last or last[0][0] != "down":
                return
            row = db.execute(
                "SELECT id FROM runs WHERE thread_id = ? AND at >= datetime('now', ?) AND at >= ? "
                "ORDER BY at DESC, rowid DESC LIMIT 1",
                (thread, RECENT, last[0][1]),
            ).fetchone()
        if row:
            outcome(row[0], text)
    except sqlite3.Error:
        logger.exception("could not add the outcome of incident:%s", target)


@functools.cache
def _grader():
    spec = importlib.util.spec_from_file_location("grade", GRADER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# The runs of one turn: this one and those before it on its thread, back to the last that started with a message.
# A run that resumed another (an approval, a restart) has none of its own. ``eval/build_tasks.py`` reads the same.
TURN = (
    "SELECT t.id FROM runs r JOIN runs t ON t.thread_id = r.thread_id AND t.rowid <= r.rowid AND t.rowid >= "
    "COALESCE((SELECT MAX(p.rowid) FROM runs p WHERE p.thread_id = r.thread_id AND p.message IS NOT NULL "
    "AND p.rowid <= r.rowid), 0) WHERE r.id = ?"
)


def score(run_id: str, kind: str | None, answer: str, messages: list) -> dict:
    """Score an ended run with ``eval/grade.py``'s checks that need no lab, and store them on its row.

    Over the whole turn, as the offline grader scores it: the calls are those since the last human message in
    ``messages`` (the thread's), and the tools it may call are the ones its turn's model calls were offered.
    An incident run must end with **Likely Cause** and **Recommended Action**.
    """
    grade = _grader()
    calls = grade.this_turn_calls(messages_to_dict(messages))
    with _db() as db:
        offered = {t for (a,) in db.execute(
            f"SELECT args FROM run_steps WHERE kind = 'model' AND args != '' AND run_id IN ({TURN})", (run_id,)
        ) for t in json.loads(a)}
        checks = grade.grade({"available_tools": sorted(offered), "sections": kind == "incident"}, answer, calls)
        db.execute(f"UPDATE runs SET {', '.join(f'{c} = ?' for c in CHECKS)} WHERE id = ?",
                   (*(checks[c] for c in CHECKS), run_id))
    return checks
