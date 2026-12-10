"""Agent memory: conversation state checkpointed per ``thread_id``."""

import asyncio
import hashlib
from contextlib import AsyncExitStack
from uuid import uuid4

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from agent.config.settings import AGENT_ID, MEMORY_DB_PATH, settings

THREAD_ID_MAX = 100  # the longest thread id the API and the web accept (``api.Question``, ``web/src/server``)

_CHECKPOINTER: AsyncSqliteSaver | None = None
_STACK: AsyncExitStack | None = None
_OPENING: asyncio.Lock | None = None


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
    ``schedule`` or ``api``; a shared Discord channel gets fewer tools (``agent.policy.off_surface``).
    """
    return {"configurable": {"thread_id": thread_id or str(uuid4()), "actor": actor, "surface": surface,
                             "agent_id": AGENT_ID, "agent_env": settings.agent_env}}

