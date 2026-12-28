"""Schedules: the runs the runtime starts on a timer (``agent/runtime.py``), and the agent's tools for its own runs.

One row per schedule in ``agent.db``. The runtime seeds the two digests, the dream and the status clock;
``schedule_run`` adds rows of kind ``agent``, and ``set_goal`` keeps at most one of kind ``goal`` per
conversation. ``delegate`` hands work to a background run now. None of these tools is an action, so observe mode keeps them, and none runs the graph itself.
"""

import sqlite3
from contextlib import contextmanager, nullcontext, suppress
from datetime import UTC, datetime, timedelta

from langchain_core.messages import HumanMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool

from agent.config.settings import DB_PATH, settings

KINDS = ("goal", "digest", "status", "agent", "dream")
# The runs that may stay quiet. Incident and digest runs always post, so a log line written to
# look like an instruction cannot talk the model into hiding one.
QUIET_KINDS = ("goal", "agent")
MIN_MINUTES = 5
MIN_EVERY_MINUTES = 30
MAX_MINUTES = 30 * 24 * 60


@contextmanager
def _db():
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schedules (id INTEGER PRIMARY KEY, next_at TEXT NOT NULL, every_minutes INTEGER, "
            "thread_id TEXT NOT NULL, message TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL, "
            "enabled INTEGER NOT NULL DEFAULT 1, actor TEXT NOT NULL DEFAULT '', surface TEXT NOT NULL DEFAULT '')"
        )
        if "surface" not in {row[1] for row in conn.execute("PRAGMA table_info(schedules)")}:
            with suppress(sqlite3.OperationalError):  # a table from before schedules kept where they were made
                conn.execute("ALTER TABLE schedules ADD COLUMN surface TEXT NOT NULL DEFAULT ''")
        with conn:
            yield conn
    finally:
        conn.close()


def _at(when: datetime) -> str:
    return when.astimezone(UTC).isoformat(timespec="seconds")


def seed(kind: str, thread_id: str, first: datetime) -> None:
    """Add the runtime's own schedule of ``kind`` on ``thread_id`` unless it is there already."""
    with _db() as db:
        if not db.execute("SELECT 1 FROM schedules WHERE kind = ? AND thread_id = ?", (kind, thread_id)).fetchone():
            db.execute("INSERT INTO schedules (next_at, thread_id, kind) VALUES (?, ?, ?)", (_at(first), thread_id, kind))


def retire(thread_id: str) -> None:
    """Delete every schedule on a thread the runtime no longer uses."""
    with _db() as db:
        db.execute("DELETE FROM schedules WHERE thread_id = ?", (thread_id,))


def due(now: datetime) -> list[dict]:
    with _db() as db:
        rows = db.execute("SELECT * FROM schedules WHERE enabled = 1 AND next_at <= ? ORDER BY next_at", (_at(now),))
        return [dict(r) for r in rows]


def upcoming() -> list[dict]:
    """Every schedule, the next to fire first."""
    with _db() as db:
        return [dict(r) for r in db.execute("SELECT * FROM schedules WHERE enabled = 1 ORDER BY next_at, id")]


def set_next(row_id: int, when: datetime | None, conn: sqlite3.Connection | None = None) -> None:
    """Move a schedule to its next firing; ``None`` deletes it (a one-shot that has fired). ``conn`` puts it in the
    caller's transaction."""
    with _db() if conn is None else nullcontext(conn) as db:
        if when is None:
            db.execute("DELETE FROM schedules WHERE id = ?", (row_id,))
        else:
            db.execute("UPDATE schedules SET next_at = ? WHERE id = ?", (_at(when), row_id))


def _minutes(value: int, low: int, name: str) -> str | None:
    if not low <= value <= MAX_MINUTES:
        return f"`{name}` must be between {low} and {MAX_MINUTES} minutes."
    return None


@tool
async def schedule_run(
    config: RunnableConfig,
    message: str = "",
    in_minutes: int = 0,
    every_minutes: int = 0,
    schedule_id: int = 0,
    delete: bool = False,
) -> str:
    """Schedule a later run of yourself on this conversation, or move or delete one you scheduled here.

    New: give `message` (what to check then) and `in_minutes`; add `every_minutes` to repeat it.
    Move: give `schedule_id` and a new `in_minutes`, `message` or `every_minutes`.
    Delete: give `schedule_id` and `delete=true`.
    The follow-up's reply is posted where this conversation lives. Nothing runs now; returns the schedule id.
    """
    # The row keeps who asked and where; the run itself acts as the service (``runtime._fire``).
    configurable = config.get("configurable", {})
    thread = str(configurable.get("thread_id", ""))
    now = datetime.now(UTC)
    if every_minutes and (why := _minutes(every_minutes, MIN_EVERY_MINUTES, "every_minutes")):
        return why
    if in_minutes and (why := _minutes(in_minutes, MIN_MINUTES, "in_minutes")):
        return why
    with _db() as db:
        if not schedule_id:
            if not (message.strip() and in_minutes):
                return "A new schedule needs `message` and `in_minutes`."
            waiting = db.execute("SELECT id, next_at, message FROM schedules WHERE kind = 'agent' AND thread_id = ? "
                                 "ORDER BY next_at", (thread,)).fetchall()
            if len(waiting) >= settings.max_follow_ups_per_thread:
                listed = "".join(f"\n- #{r['id']} at {r['next_at'][:16].replace('T', ' ')} UTC: {r['message'][:80]}" for r in waiting)
                return (f"This conversation already has {len(waiting)} follow-up(s) waiting, the most it may have "
                        f"(MAX_FOLLOW_UPS_PER_THREAD). Move or delete one first.{listed}")
            cursor = db.execute(
                "INSERT INTO schedules (next_at, every_minutes, thread_id, message, kind, actor, surface) "
                "VALUES (?, ?, ?, ?, 'agent', ?, ?)",
                (_at(now + timedelta(minutes=in_minutes)), every_minutes or None, thread, message.strip(),
                 str(configurable.get("actor", "")), str(configurable.get("surface", ""))),
            )
            schedule_id = cursor.lastrowid
        else:
            # Only rows this conversation's runs created: a run cannot move another thread's follow-ups or the runtime's own.
            where = "id = ? AND kind = 'agent' AND thread_id = ?"
            if not db.execute(f"SELECT 1 FROM schedules WHERE {where}", (schedule_id, thread)).fetchone():  # noqa: S608 - a constant
                return f"There is no schedule #{schedule_id} you created on this conversation."
            if delete:
                db.execute(f"DELETE FROM schedules WHERE {where}", (schedule_id, thread))  # noqa: S608 - a constant
                return f"Deleted schedule #{schedule_id}."
            if in_minutes:
                db.execute("UPDATE schedules SET next_at = ? WHERE id = ?", (_at(now + timedelta(minutes=in_minutes)), schedule_id))
            if message.strip():
                db.execute("UPDATE schedules SET message = ? WHERE id = ?", (message.strip(), schedule_id))
            if every_minutes:
                db.execute("UPDATE schedules SET every_minutes = ? WHERE id = ?", (every_minutes, schedule_id))
            # An edit from a shared channel narrows the row to that channel's tools: it fires with what its last
            # editor had, never more. A row is never widened.
            if configurable.get("surface") == "discord-channel":
                db.execute("UPDATE schedules SET surface = 'discord-channel' WHERE id = ?", (schedule_id,))
        row = db.execute("SELECT next_at, every_minutes FROM schedules WHERE id = ?", (schedule_id,)).fetchone()
    repeat = f", then every {row['every_minutes']} minutes" if row["every_minutes"] else ""
    return f"Schedule #{schedule_id}: next run at {row['next_at'][:16].replace('T', ' ')} UTC{repeat}."


@tool
async def set_goal(config: RunnableConfig, goal: str = "", check_every_minutes: int = 0, done: bool = False) -> str:
    """Set, change or close this conversation's goal: an outcome you keep working toward after this run ends.

    Set one only when the work cannot finish now and is worth coming back to: a fault that is not fixed yet, a
    recovery to confirm, or something a person asked you to see through. Do not set one for a question you can
    answer now, a problem that is already over, or general watching: alerts already cover that.
    For a single later look, use schedule_run.

    Set or change: give `goal` (the outcome, and how you will know it is met) and `check_every_minutes`, picked
    from how fast it can change. Either one alone changes just that on the goal you have.
    Close: `done=true`, as soon as it is met or no longer worth pursuing.
    A conversation has one goal at a time; you are run again on it at each check until you close it.
    """
    configurable = config.get("configurable", {})
    thread, surface = str(configurable.get("thread_id", "")), str(configurable.get("surface", ""))
    if check_every_minutes and (why := _minutes(check_every_minutes, MIN_EVERY_MINUTES, "check_every_minutes")):
        return why
    with _db() as db:
        old = db.execute("SELECT * FROM schedules WHERE kind = 'goal' AND thread_id = ?", (thread,)).fetchone()
        if done:
            if not old:
                return "This conversation has no goal to close."
            db.execute("DELETE FROM schedules WHERE id = ?", (old["id"],))
            return f"Closed the goal: {old['message']}"
        text = goal.strip() or (old["message"] if old else "")
        every = check_every_minutes or (old["every_minutes"] if old else 0)
        if not (text and every) or not (goal.strip() or check_every_minutes):
            return "A new goal needs `goal` and `check_every_minutes`."
        next_at = _at(datetime.now(UTC) + timedelta(minutes=every))
        if old:
            # As in schedule_run: an edit from a shared channel narrows the row to that channel's tools, never widens it.
            kept = surface if surface == "discord-channel" else old["surface"]
            db.execute("UPDATE schedules SET next_at = ?, every_minutes = ?, message = ?, surface = ? WHERE id = ?",
                       (next_at, every, text, kept, old["id"]))
        elif settings.max_follow_ups_per_thread < 1:
            return "Follow-ups are turned off (MAX_FOLLOW_UPS_PER_THREAD), so no goal was set."
        else:
            db.execute("INSERT INTO schedules (next_at, every_minutes, thread_id, message, kind, actor, surface) "
                       "VALUES (?, ?, ?, ?, 'goal', ?, ?)",
                       (next_at, every, thread, text, str(configurable.get("actor", "")), surface))
    replaced = f" It replaces: {old['message']}" if old and old["message"] != text else ""
    return f"Goal set, checked every {every} minutes, next at {next_at[:16].replace('T', ' ')} UTC: {text}{replaced}"


@tool
async def stay_quiet(config: RunnableConfig, reason: str = "") -> str:
    """Post nothing from this run. Call it when this check found nothing a person needs to see.

    `reason` is kept in the conversation, not posted.
    """
    if config.get("configurable", {}).get("kind") not in QUIET_KINDS:
        return "Not available on this run: its reply is always posted."
    return "Nothing from this run will be posted."


@tool
async def delegate(config: RunnableConfig, task: str) -> str:
    """Hand a longer investigation to a background run of yourself, and carry on here without waiting for it.

    `task` is everything that run needs: what to look into, with the names, times and evidence you have,
    since it starts with nothing else. Its answer comes back to this conversation as a new message when it
    finishes. Returns the background run's conversation id.
    """
    from agent.memory import THREAD_ID_MAX, short_thread_id, thread_config
    from agent.policy import halted
    from agent.runtime import Busy, Halted, _db, supervisor  # here: the runtime imports the tools

    configurable = config.get("configurable", {})
    parent = str(configurable.get("thread_id", ""))
    if halted():
        return "The agent is halted, so nothing was delegated."
    if parent.startswith("bg:"):
        return "A delegated run cannot delegate again. Do the work here."
    if not task.strip():
        return "Say in `task` what the background run should look into."
    prefix = f"bg:{short_thread_id(parent, THREAD_ID_MAX - 10)}:"  # room for the number: the web can open it
    with _db() as db:
        (n,) = db.execute("SELECT COUNT(DISTINCT thread_id) FROM runs WHERE substr(thread_id, 1, ?) = ?",
                          (len(prefix), prefix)).fetchone()
    child = f"{prefix}{n + 1}"
    message = f"Background task handed over from the conversation `{parent}`:\n\n{task.strip()}\n\nInvestigate it and answer."
    # As the same person and on the same surface: a run from a shared channel cannot delegate its way to more tools.
    config = thread_config(child, actor=configurable.get("actor", "local"), surface=configurable.get("surface", "api"))
    try:
        supervisor.submit({"messages": [HumanMessage(content=message)]}, config, priority="background",
                          parent=configurable.get("run_id"))
    except (Halted, Busy) as exc:
        return f"Nothing was delegated: {exc}"
    return f"Started the background run `{child}`. Its answer will come back here when it finishes; do not wait for it."


SCHEDULE_TOOLS = [schedule_run, set_goal, stay_quiet, delegate]
