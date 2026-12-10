"""The run supervisor: the one place in the API process where a run of the agent starts.

Every run goes through ``supervisor.submit``: ``investigate()``, the streamed web chat, and the
resume of a run that a crash or a restart cut off. Discord and the web are clients of this
process (they call the API), so no other process builds the agent.
"""

import asyncio
import logging
import re
from datetime import UTC, datetime, timedelta

from langchain_core.messages import HumanMessage

from agent.agent import get_agent
from agent.bot.digest import _downtime
from agent.config.settings import DB_PATH, settings
from agent.memory import checkpointer, close_memory, thread_config
from agent.watchlist.repository import events_since

logger = logging.getLogger(__name__)


class Supervisor:
    """Holds every run in flight, so it can resume them after a crash and stop them on shutdown."""

    def __init__(self):
        self.runs: set[asyncio.Task] = set()

    def submit(self, payload, config, *, tools=None, approval=False, events=None) -> asyncio.Task:
        """Start one run of the agent on ``config``'s thread and return its task.

        ``payload`` is a new message, a ``Command(resume=...)`` for a paused run, or ``None`` to
        continue from the last checkpoint. ``events``, if given, is called with every
        ``(mode, data)`` the graph streams and then with ``None`` when the run ends.
        """
        # ponytail: no per-thread queue or priority yet; two submits on one thread run side by side (the steering stage adds them)
        task = asyncio.create_task(self._run(payload, config, tools, approval, events))
        self.runs.add(task)
        task.add_done_callback(self.runs.discard)
        return task

    async def _run(self, payload, config, tools, approval, events):
        try:
            agent = await get_agent(tools, approval=approval)
            modes = ["messages", "updates"] if events else ["updates"]
            async for item in agent.astream(payload, config, stream_mode=modes):
                if events:
                    events(item)
        finally:
            if events:
                events(None)

    async def resume(self) -> list[str]:
        """Continue every thread a crash or a restart cut off mid-run.

        A thread paused for a person's approval stays parked until the web sends the decision.
        """
        agent = await get_agent()
        threads: dict[str, None] = {}
        # ponytail: reads every checkpoint once at startup; query thread ids in SQL if history grows large
        async for item in (await checkpointer()).alist(None):
            if item.config["configurable"].get("checkpoint_ns", "") == "":
                threads.setdefault(item.config["configurable"]["thread_id"])
        resumed = []
        for thread_id in threads:
            config = thread_config(thread_id)
            state = await agent.aget_state(config)
            if state.next and not state.interrupts:
                logger.info("resuming the run cut off on thread %s", thread_id)
                self.submit(None, config)
                resumed.append(thread_id)
        return resumed

    async def start(self) -> None:
        try:
            await self.resume()
        except Exception:  # noqa: BLE001 - the API must still start; the threads stay as they are
            logger.exception("could not resume cut-off runs")

    async def stop(self) -> None:
        """Cancel the runs in flight (the next start resumes them) and close the checkpointer."""
        tasks = list(self.runs)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await close_memory()


supervisor = Supervisor()


# The outcome the agent works toward, and the metric it reads to see whether it is getting there.
GOAL_THREAD = "goal:lab"
GOAL_PATH = DB_PATH.parent / "goals" / "lab.md"
_GOAL = """# Lab goal

Outcome: keep the lab's watched services running through power cuts and faults.
Target: at most 60 minutes of watched-service downtime over the digest window.
"""
_LATEST = re.compile(r"^Latest downtime: (\d+) minutes.*$", re.MULTILINE)


def downtime_minutes(now: datetime) -> int:
    """Watched-service downtime (containers, endpoints, nodes) over the digest window, from the events table."""
    stats = _downtime(events_since(now - timedelta(days=settings.digest_lookback_days)))
    return int(sum((s["downtime"] for s in stats.values() if s["kind"] != "rule"), timedelta()).total_seconds() // 60)


def goal_reading(now: datetime | None = None) -> str:
    """Write the latest downtime onto the goal file and return the wakeup message for the goal thread.

    The file is the operator's; it is created with a default outcome and target when missing.
    """
    now = now or datetime.now(UTC)
    if not GOAL_PATH.exists():
        GOAL_PATH.parent.mkdir(parents=True, exist_ok=True)
        GOAL_PATH.write_text(_GOAL)
    text = GOAL_PATH.read_text()
    previous = _LATEST.search(text)
    minutes = downtime_minutes(now)
    days = settings.digest_lookback_days
    latest = f"Latest downtime: {minutes} minutes over {days} days, at {now:%Y-%m-%d %H:%M} UTC"
    goal = _LATEST.sub("", text).rstrip()
    GOAL_PATH.write_text(f"{goal}\n\n{latest}\n")
    before = f"{previous.group(1)} minutes" if previous else "none yet"
    return (
        f"Goal check.\n\n{goal}\n\n"
        f"Watched-service downtime over the last {days} days: {minutes} minutes. Previous reading: {before}.\n"
        "If it meets the target, say so in one line. If not, or if it did not fall since the "
        "previous reading, investigate a cause you have not looked at yet on this thread."
    )


def wake_goal(now: datetime | None = None) -> asyncio.Task:
    """One wakeup of the goal pursuit: a run on ``goal:lab`` carrying the fresh downtime figure."""
    return supervisor.submit({"messages": [HumanMessage(content=goal_reading(now))]}, thread_config(GOAL_THREAD))
