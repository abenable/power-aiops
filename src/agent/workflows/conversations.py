"""Stored conversations read back from agent memory, for browsing and transcript review."""

from contextlib import aclosing
from datetime import datetime
from re import fullmatch

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from agent.agent import get_agent
from agent.bot.fallback import THREAD as FALLBACK_THREAD
from agent.memory import checkpointer, thread_config
from agent.runtime import _db as _runs
from agent.scrub import scrub
from agent.workflows.investigate import _awaiting, _text

# Same shape the web app uses for History filters and for which threads open as a live chat.
WEB_THREAD = r"(?:web-[\w-]{1,64}|bg:web-[\w-]{1,64}:\d{1,4})"
SOURCES = ("all", "web", "discord", "other")


def source_of(thread_id: str) -> str:
    """``web``, ``discord`` (a bare Discord snowflake) or ``other`` (API, incident, goal, non-web bg)."""
    if fullmatch(WEB_THREAD, thread_id):
        return "web"
    return "discord" if fullmatch(r"\d{15,20}", thread_id) else "other"


def _messages(item) -> list:
    return item.checkpoint["channel_values"].get("messages", [])


def _is_summary(message) -> bool:
    return message.additional_kwargs.get("lc_source") == "summarization"


def _title(messages: list) -> str:
    for message in messages:
        if isinstance(message, HumanMessage) and not _is_summary(message):
            return scrub(_text(message.content))[:200]
    return ""


def _root(item) -> bool:
    return item.config["configurable"].get("checkpoint_ns", "") == ""


def admin_only(thread_ids) -> set[str]:
    """The threads among ``thread_ids`` that only a web admin may read: a Discord DM (any run on it came from
    one, a delegated run of one included), and a Discord thread no run has recorded as a shared channel, such
    as one from before runs carried a surface. There is no link from a Discord id to a web user, so it is
    admins rather than the same person."""
    with _runs() as db:
        rows = db.execute("SELECT DISTINCT thread_id, surface FROM runs WHERE surface LIKE 'discord-%'").fetchall()
    dms = {t for t, surface in rows if surface == "discord-dm"}
    channels = {t for t, surface in rows if surface == "discord-channel"}
    return {t for t in thread_ids if t in dms or (t.isdigit() and t not in channels)}


def thread_actors(thread_ids) -> dict[str, str]:
    """The first non-empty ``actor`` recorded for each thread (oldest run wins), for web ownership checks.

    Empty when the thread has no run yet or every run left actor blank (history from before actors were stored).
    """
    ids = [t for t in thread_ids if t]
    if not ids:
        return {}
    with _runs() as db:
        placeholders = ",".join("?" * len(ids))
        rows = db.execute(
            f"SELECT thread_id, actor FROM runs WHERE thread_id IN ({placeholders}) AND actor != '' "
            "ORDER BY at ASC, rowid ASC",
            ids,
        ).fetchall()
    out: dict[str, str] = {}
    for thread_id, actor in rows:
        out.setdefault(thread_id, actor)
    return out


def thread_actor(thread_id: str) -> str | None:
    """The owner actor of one thread, or None when unknown."""
    return thread_actors([thread_id]).get(thread_id)


async def list_threads(
    *,
    include_dm: bool = False,
    q: str | None = None,
    source: str = "all",
    actor: str | None = None,
    page: int = 1,
    per_page: int | None = None,
) -> list[dict] | dict:
    """Every stored conversation, most recently active first; Discord DMs only with ``include_dm`` (``admin_only``).

    When ``per_page`` is set, returns ``{"threads", "total", "pages", "page", "per_page"}`` after filtering by
    ``source`` (``all`` / ``web`` / ``discord`` / ``other``), optional ``q`` on title or thread id, and optional
    ``actor`` (exact match on the thread's first run actor; also includes unowned threads when set).
    Without ``per_page``, returns the full filtered list (tests and older clients).
    """
    # ponytail: deserializes every checkpoint; SQL paging needs a thread index the checkpointer does not have yet
    threads: dict[str, dict] = {}
    async for item in (await checkpointer()).alist(None):
        thread_id = item.config["configurable"]["thread_id"]
        if not _root(item) or thread_id == FALLBACK_THREAD:  # the outage fallback's state, not a conversation
            continue
        at = item.checkpoint["ts"]
        if thread_id in threads:
            threads[thread_id]["started_at"] = min(threads[thread_id]["started_at"], at)
            continue
        messages = _messages(item)
        threads[thread_id] = {
            "thread_id": thread_id,
            "title": _title(messages),
            "started_at": at,
            "updated_at": at,
            "turns": sum(isinstance(m, HumanMessage) and not _is_summary(m) for m in messages),
            "messages": len(messages),
        }
    hidden = set() if include_dm else admin_only(threads)
    found = sorted((t for t in threads.values() if t["thread_id"] not in hidden), key=lambda t: t["updated_at"], reverse=True)
    actors = thread_actors(t["thread_id"] for t in found)
    for t in found:
        t["actor"] = actors.get(t["thread_id"], "")
    if source != "all":
        found = [t for t in found if source_of(t["thread_id"]) == source]
    if actor is not None:
        found = [t for t in found if not t["actor"] or t["actor"] == actor]
    if q:
        needle = q.lower()
        found = [t for t in found if needle in t["title"].lower() or needle in t["thread_id"].lower()]
    if per_page is None:
        return found
    total = len(found)
    pages = max(1, (total + per_page - 1) // per_page)
    page = min(max(1, page), pages)
    start = (page - 1) * per_page
    return {"threads": found[start : start + per_page], "total": total, "pages": pages, "page": page, "per_page": per_page}


def _record(message, at: str | None) -> dict:
    record = {
        "id": message.id,
        "type": "summary" if _is_summary(message) else message.type,
        "content": _text(message.content),
        "at": at,
    }
    if isinstance(message, AIMessage):
        record["tool_calls"] = [
            {"id": c["id"], "name": c["name"], "args": c["args"]} for c in message.tool_calls
        ]
        record["usage"] = message.usage_metadata
    if isinstance(message, ToolMessage):
        record |= {"tool_call_id": message.tool_call_id, "name": message.name, "status": message.status}
    return record


async def read_thread(thread_id: str) -> list[dict] | None:
    """Every message the thread ever held, in order, stamped with when it first appeared.

    Replays the checkpoint history rather than the latest state, so turns that
    summarization later folded away still show up.
    """
    history = [
        item
        async for item in (await checkpointer()).alist(thread_config(thread_id))
        if _root(item)
    ]
    if not history:
        return None
    first_seen: dict[str, tuple] = {}
    for item in reversed(history):
        for message in _messages(item):
            if message.id and message.id not in first_seen:
                first_seen[message.id] = (message, item.checkpoint["ts"])
    # Scrubbed here too: messages stored before scrubbing existed, and what people typed.
    return [scrub(_record(message, at)) for message, at in first_seen.values()]


async def corrections(since: datetime, prefixes: tuple[str, ...]) -> list[dict]:
    """What people wrote since ``since`` on the threads whose ids start with ``prefixes``, oldest first.

    A run that starts with a message writes an input checkpoint holding that message in its pending
    writes. The runtime's own runs (a goal check, an alert) carry their kind in its metadata; a person's
    does not. The saver lists newest first, so the scan stops at ``since`` instead of reading all history.
    """
    found: list[dict] = []
    async with aclosing((await checkpointer()).alist(None, filter={"source": "input"})) as items:
        async for item in items:
            if datetime.fromisoformat(item.checkpoint["ts"]) < since:
                break
            thread_id = item.config["configurable"]["thread_id"]
            if not _root(item) or not thread_id.startswith(prefixes) or item.metadata.get("kind"):
                continue
            for _, channel, value in item.pending_writes or []:
                for message in (value if isinstance(value, list) else [value]) if channel == "messages" else []:
                    if isinstance(message, HumanMessage):
                        found.append({"thread_id": thread_id, "at": item.checkpoint["ts"],
                                      "content": scrub(_text(message.content))})
    return found[::-1]


async def awaiting_approval(thread_id: str) -> list[str]:
    """Ids of the tool calls a paused run in this thread is holding for a decision."""
    agent = await get_agent()
    return [c["id"] for c in _awaiting(await agent.aget_state(thread_config(thread_id)))]
