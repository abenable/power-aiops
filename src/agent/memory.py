"""Agent memory: conversation state checkpointed per ``thread_id``, thinned once it is old."""

import asyncio
import hashlib
import json
import logging
import sqlite3
import threading
import time
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from agent.config.settings import AGENT_ID, MEMORY_DB_PATH, settings

THREAD_ID_MAX = 100  # the longest thread id the API and the web accept (``api.Question``, ``web/src/server``)

_CHECKPOINTER: AsyncSqliteSaver | None = None
_STACK: AsyncExitStack | None = None
_OPENING: asyncio.Lock | None = None

logger = logging.getLogger(__name__)
THIN_EVERY = 24 * 3600  # seconds
_thinned_at: float | None = None


async def checkpointer():
    """The process-wide saver, opened on first use inside the running loop.

    Concurrent first callers (the API serving parallel requests) share one open;
    the saver is published only once its setup has finished.
    """
    global _CHECKPOINTER, _STACK, _OPENING
    if _CHECKPOINTER is None:
        _OPENING = _OPENING or asyncio.Lock()
        async with _OPENING:
            if _CHECKPOINTER is None:
                stack = AsyncExitStack()
                saver = await stack.enter_async_context(
                    AsyncSqliteSaver.from_conn_string(str(MEMORY_DB_PATH))
                )
                await saver.setup()
                _STACK, _CHECKPOINTER = stack, saver
    return _CHECKPOINTER


async def close_memory() -> None:
    """Close the checkpointer's connection. Must be called before the loop ends."""
    global _CHECKPOINTER, _STACK, _OPENING
    if _STACK is not None:
        await _STACK.aclose()
    _CHECKPOINTER = _STACK = _OPENING = None


def short_thread_id(thread_id: str, limit: int = THREAD_ID_MAX) -> str:
    """``thread_id`` itself, or when it is longer than ``limit`` its start and a hash of the whole: the same id
    every time, and one the API and the web accept back. For ids built from a name: an incident's target, or the
    conversation a delegated run came from."""
    if len(thread_id) <= limit:
        return thread_id
    return f"{thread_id[: limit - 9]}~{hashlib.sha256(thread_id.encode()).hexdigest()[:8]}"


def thread_config(thread_id: str | None = None, *, actor: str = "local", surface: str = "api") -> RunnableConfig:
    """Config for one conversation thread (omit ``thread_id`` for a one-shot), with who a run on it is for.

    ``actor``: ``user:discord:<id>``, ``user:<email>``, ``service:power-aiops`` (the tick's runs) or
    ``local`` (a call that named no one). ``surface``: ``discord-dm``, ``discord-channel``, ``web``,
    ``schedule`` or ``api``; a shared Discord channel gets fewer tools (``agent.policy.withheld``).
    """
    return {"configurable": {"thread_id": thread_id or str(uuid4()), "actor": actor, "surface": surface,
                             "agent_id": AGENT_ID, "agent_env": settings.agent_env}}


def thin_soon() -> None:
    """Once a day, drop the steps of conversations older than ``CHECKPOINT_KEEP_DAYS`` that nothing reads any more.
    In a thread of its own, so the monitor does not wait for it: the first time there is a whole history to go through.

    Every step of a run stores the whole conversation again, so the file grows with the square of its length. A
    transcript needs far fewer: see ``_thin_thread``. No message is lost; one from an old run is dated by its run.
    """
    global _thinned_at
    if not settings.checkpoint_keep_days or not MEMORY_DB_PATH.exists():
        return
    if _thinned_at is not None and time.monotonic() - _thinned_at < THIN_EVERY:
        return
    _thinned_at = time.monotonic()
    # A daemon: a stop of the API does not wait for it. Each conversation is its own transaction, and the next goes on.
    threading.Thread(target=_thin_all, args=(datetime.now(UTC) - timedelta(days=settings.checkpoint_keep_days),), daemon=True).start()


def _thin_all(before: datetime) -> None:
    try:
        if dropped := _thin(before):
            logger.info("dropped %d old steps of conversations from memory.db", dropped)
    except Exception:  # noqa: BLE001 - tomorrow's goes on from here
        logger.exception("could not thin memory.db")


def _thin(before: datetime) -> int:
    conn = sqlite3.connect(str(MEMORY_DB_PATH), timeout=30)
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'checkpoints'").fetchone():
            return 0
        with conn:  # how far each conversation has been looked through, so a step is read once and not every day
            conn.execute("CREATE TABLE IF NOT EXISTS thinned (thread_id TEXT PRIMARY KEY, checkpoint_id TEXT NOT NULL)")
        threads = [t for (t,) in conn.execute("SELECT DISTINCT thread_id FROM checkpoints WHERE checkpoint_ns = ''")]
        return sum(_thin_thread(conn, t, before) for t in threads)
    finally:
        conn.close()


def _thin_thread(conn: sqlite3.Connection, thread_id: str, before: datetime) -> int:
    """Drop the old steps of one conversation, and what they wrote. Kept are the last one (the conversation as it
    stands, which a paused run continues from), each run's first (it holds what the person wrote) and last, and any
    that holds a message the next no longer does: a summary replaced it there."""
    serde = JsonPlusSerializer()
    since = conn.execute("SELECT checkpoint_id FROM thinned WHERE thread_id = ?", (thread_id,)).fetchone()
    rows = conn.execute("SELECT checkpoint_id, type, checkpoint, metadata FROM checkpoints WHERE thread_id = ? AND "
                        "checkpoint_ns = '' AND checkpoint_id > ? ORDER BY checkpoint_id", (thread_id, since[0] if since else ""))
    drop, seen, last = [], None, None
    for checkpoint_id, kind, blob, metadata in rows:
        checkpoint, meta = serde.loads_typed((kind, blob)), json.loads(metadata or b"{}")
        ids = {m.id for m in checkpoint["channel_values"].get("messages", []) if getattr(m, "id", None)}
        if last:  # judged by the one after it
            last_id, last_meta, last_ids = last
            if last_meta.get("source") != "input" and last_meta.get("run_id") == meta.get("run_id") and last_ids <= ids:
                drop.append(last_id)
            seen = last_id
        if datetime.fromisoformat(checkpoint["ts"]) >= before:
            break
        last = checkpoint_id, meta, ids
    rows.close()
    if seen is None:
        return 0
    with conn:
        for table in ("writes", "checkpoints"):
            conn.executemany(f"DELETE FROM {table} WHERE thread_id = ? AND checkpoint_ns = '' AND checkpoint_id = ?",
                             [(thread_id, i) for i in drop])
        conn.execute("INSERT OR REPLACE INTO thinned VALUES (?, ?)", (thread_id, seen))
    return len(drop)
