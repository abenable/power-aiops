"""Tests for the run supervisor and the goal thread."""

import asyncio
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import tool

from agent import agent as agent_mod
from agent import api, outbox, policy, runtime
from agent.memory import thread_config
from agent.runtime import supervisor, ticker
from agent.tools import schedule
from agent.workflows import conversations, investigate
from tests.conftest import FlatLLM, QueueLLM, RecordingLLM, SlowLLM, use_fake_llm

CALL = {"name": "docker_status", "args": {"container": "api"}, "id": "call-1", "type": "tool_call"}


def _ask(text):
    return {"messages": [HumanMessage(content=text)]}


def _model(monkeypatch, llm):
    monkeypatch.setattr(agent_mod, "_AGENT", None)  # the cached graph holds the previous model
    use_fake_llm(monkeypatch, llm)


@pytest.fixture
def channels(monkeypatch):
    """Where the tick's posts go, whatever the environment says."""
    for name, value in (("discord_reports_channel_id", 10), ("discord_incident_channel_id", 20),
                        ("discord_status_channel_id", None), ("discord_alert_channel_id", 30), ("power_url", "")):
        monkeypatch.setattr(runtime.settings, name, value)


def _posted():
    return [(r["channel_id"], r["title"], r["body"]) for r in outbox.pending()]


class ToolsSeenLLM(FlatLLM):
    """Answers at once, and records the tool names it was offered on each call."""

    def __init__(self, seen, reply="ok"):
        super().__init__(reply)
        self._seen = seen

    def bind_tools(self, tools, **kw):
        self._seen.append({getattr(t, "name", None) or t["name"] for t in tools})
        return self


def test_startup_resumes_a_cut_off_run_with_its_approval_and_leaves_the_rest(monkeypatch):
    async def scenario():
        _model(monkeypatch, QueueLLM([AIMessage(content="", tool_calls=[CALL])]))
        await supervisor.submit(_ask("is the api up?"), thread_config("parked"), approval=True)
        _model(monkeypatch, FlatLLM("all fine"))
        await supervisor.submit(_ask("all good?"), thread_config("done"))
        _model(monkeypatch, SlowLLM())
        stopped = supervisor.submit(_ask("restart loki"), thread_config("stopped"))
        cut = supervisor.submit(_ask("why is loki down?"), thread_config("cut"), approval=True)
        await asyncio.sleep(0.2)
        stopped.cancel()  # the person stopped it: the web client left the stream
        await asyncio.wait({stopped})
        monkeypatch.setattr(supervisor, "stopping", True)  # the process stops mid-run
        cut.cancel()
        await asyncio.wait({cut})
        monkeypatch.setattr(supervisor, "stopping", False)

        _model(monkeypatch, QueueLLM([AIMessage(content="", tool_calls=[{**CALL, "id": "call-2"}])]))
        assert await supervisor.resume() == ["cut"]
        await asyncio.gather(*list(supervisor.runs))
        # The web's approval came back with it: the next tool call waits for a person.
        assert await conversations.awaiting_approval("cut") == ["call-2"]
        assert await conversations.awaiting_approval("parked") == ["call-1"]
        assert await supervisor.resume() == []  # each cut-off run is resumed once

    asyncio.run(scenario())


def test_a_stream_hears_the_end_of_a_run_cancelled_before_it_started(monkeypatch):
    use_fake_llm(monkeypatch, SlowLLM())

    async def scenario():
        heard: asyncio.Queue = asyncio.Queue()
        run = supervisor.submit(_ask("status?"), thread_config("early"), events=heard.put_nowait)
        run.cancel()  # a halt or a shutdown can land before the run's first step
        assert await asyncio.wait_for(heard.get(), 1) is None

    asyncio.run(scenario())


def test_stop_cancels_the_runs_in_flight(monkeypatch):
    use_fake_llm(monkeypatch, SlowLLM())

    async def scenario():
        asked = asyncio.create_task(investigate.investigate("status?", "t"))
        await asyncio.sleep(0.1)
        (run,) = supervisor.runs  # investigate() went through the supervisor
        await supervisor.stop()
        assert run.cancelled() and not supervisor.runs
        await asyncio.wait({asked})
        assert asked.cancelled()

    asyncio.run(scenario())


def test_a_client_that_leaves_the_stream_ends_its_run(monkeypatch):
    @tool
    async def docker_status(container: str) -> str:
        """Return the state of a Docker container (read-only)."""
        await asyncio.sleep(3600)
        return "never"

    monkeypatch.setitem(agent_mod._TOOLS_BY_NAME, "docker_status", docker_status)
    use_fake_llm(monkeypatch, QueueLLM([AIMessage(content="", tool_calls=[CALL])]))

    async def scenario():
        events = investigate.stream_investigation("is the api up?", "web-x")
        assert (await anext(events))[0] == "tool_call"
        (run,) = supervisor.runs
        await events.aclose()
        await asyncio.wait({run}, timeout=1)
        assert run.cancelled()

    asyncio.run(scenario())


def test_a_halt_cancels_the_runs_in_flight_and_refuses_new_ones_until_lifted(monkeypatch):
    _model(monkeypatch, SlowLLM())

    async def scenario():
        asked = asyncio.create_task(investigate.investigate("status?", "t"))
        stream = investigate.stream_investigation("status?", "web-h")
        streamed = asyncio.create_task(anext(stream))
        await asyncio.sleep(0.2)
        assert len(supervisor.runs) == 2
        await supervisor.halt(by="able@example.com (admin)")
        assert not supervisor.runs
        assert await asked == policy.HALTED
        assert await streamed == ("error", {"message": policy.HALTED})
        assert await investigate.investigate("status now?", "t") == policy.HALTED
        # A restart stays halted: the flag is in agent.db, not on this supervisor.
        with pytest.raises(runtime.Halted):
            runtime.Supervisor().submit(_ask("status?"), thread_config("t"))
        assert await supervisor.resume() == []  # cancelled by the halt, not cut off

        policy.set_halt(False)
        _model(monkeypatch, FlatLLM("all fine"))
        assert await investigate.investigate("status now?", "t") == "all fine"

    asyncio.run(scenario())


def test_a_run_the_process_lost_while_halting_is_not_resumed(monkeypatch):
    async def scenario():
        _model(monkeypatch, SlowLLM())
        cut = supervisor.submit(_ask("why is loki down?"), thread_config("cut"))
        await asyncio.sleep(0.2)
        monkeypatch.setattr(supervisor, "stopping", True)  # the power went as the halt landed: the row stayed
        cut.cancel()
        await asyncio.wait({cut})
        monkeypatch.setattr(supervisor, "stopping", False)
        policy.set_halt(True)
        assert await supervisor.resume() == []
        policy.set_halt(False)
        assert await supervisor.resume() == []  # dropped, not kept for after the halt

    asyncio.run(scenario())


def test_the_api_runs_the_supervisor_and_starts_even_if_resuming_fails(monkeypatch):
    monkeypatch.setattr(api.settings, "api_key", "")
    monkeypatch.setattr(supervisor, "resume", AsyncMock(side_effect=RuntimeError("corrupt checkpoint")))
    stop = AsyncMock()
    monkeypatch.setattr(supervisor, "stop", stop)
    with TestClient(api.app) as client:
        assert client.get("/health").status_code == 200
        supervisor.resume.assert_awaited_once()
        stop.assert_not_awaited()
    stop.assert_awaited_once()


def test_the_heartbeat_gives_the_goal_thread_the_fresh_and_previous_downtime(monkeypatch, channels):
    seen: list[str] = []
    use_fake_llm(monkeypatch, RecordingLLM(seen, reply="On target.", flat=True))
    events = [
        {"target": "loki", "kind": "container", "state": "down", "at": "2026-12-10 09:00:00"},
        {"target": "loki", "kind": "container", "state": "up", "at": "2026-12-10 09:45:00"},
        # A rule firing is not a service down: it stays out of the figure.
        {"target": "ssh-brute", "kind": "rule", "state": "down", "at": "2026-12-10 09:00:00"},
        {"target": "ssh-brute", "kind": "rule", "state": "up", "at": "2026-12-10 10:00:00"},
    ]
    monkeypatch.setattr(runtime, "events_since", lambda _cutoff: events)
    start = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
    schedule.seed("heartbeat", runtime.GOAL_THREAD, start + runtime.HEARTBEAT)

    def beat(at):
        async def run():
            await runtime.fire_due(at)
            await asyncio.gather(*supervisor.runs)

        asyncio.run(run())

    beat(start + timedelta(minutes=29))  # not yet
    assert seen == []
    beat(start + timedelta(minutes=30))
    goal = runtime.GOAL_PATH.read_text()
    assert "Target:" in goal and "Latest downtime: 45 minutes over 7 days" in goal
    assert any("45 minutes. Previous reading: none yet." in s for s in seen)
    assert _posted() == [(10, "Goal check", "On target.")]

    # The operator edits the target; the runtime keeps it and replaces only its own line.
    runtime.GOAL_PATH.write_text(goal.replace("at most 60 minutes", "zero minutes"))
    events[1]["at"] = "2026-12-10 09:30:00"
    beat(start + timedelta(minutes=60))
    goal = runtime.GOAL_PATH.read_text()
    assert "zero minutes" in goal and goal.count("Latest downtime:") == 1
    assert "Latest downtime: 30 minutes" in goal
    second = next(s for s in reversed(seen) if s.startswith("Goal check."))
    assert "zero minutes" in second and "30 minutes. Previous reading: 45 minutes." in second
    assert [t["thread_id"] for t in asyncio.run(conversations.list_threads())] == [runtime.GOAL_THREAD]


QUIET = {"name": "stay_quiet", "args": {"reason": "on target"}, "id": "quiet-1", "type": "tool_call"}


def test_a_heartbeat_that_stays_quiet_posts_nothing(monkeypatch, channels):
    _model(monkeypatch, QueueLLM([AIMessage(content="", tool_calls=[QUIET]), AIMessage(content="Nothing to report.")]))

    async def run():
        await supervisor.submit(_ask("Goal check."), runtime._config(runtime.GOAL_THREAD, "heartbeat"))

    asyncio.run(run())
    assert _posted() == []


def test_stay_quiet_is_offered_only_on_heartbeat_and_scheduled_runs(monkeypatch, channels):
    offered = {}
    for kind in (None, "incident", "digest", "heartbeat", "agent"):
        seen: list[set] = []
        _model(monkeypatch, ToolsSeenLLM(seen))

        async def run(kind=kind):
            await supervisor.submit(_ask("check"), runtime._config(f"t-{kind}", kind))

        asyncio.run(run())
        offered[kind] = "stay_quiet" in seen[-1] and "schedule_run" in seen[-1]
    assert offered == {None: False, "incident": False, "digest": False, "heartbeat": True, "agent": True}


def test_an_incident_run_cannot_hide_its_reply(monkeypatch, channels):
    """A log line that talks the model into calling stay_quiet anyway: refused, and the reply still posts."""
    _model(monkeypatch, QueueLLM([AIMessage(content="", tool_calls=[QUIET]), AIMessage(content="Loki ran out of disk.")]))

    async def run():
        await supervisor.submit(_ask("This alert was just posted"), runtime._config("incident:loki", "incident"))

    asyncio.run(run())
    assert _posted() == [(20, "Incident \u2014 loki", "Loki ran out of disk.")]
    (refusal,) = [m for m in asyncio.run(conversations.read_thread("incident:loki")) if m["type"] == "tool"]
    assert refusal["content"].startswith("Not available on this run")


def test_schedule_run_queues_a_follow_up_on_its_own_conversation(monkeypatch, channels):
    """A Discord thread's follow-up fires later, on that thread, and its reply goes back to that channel."""
    asked = {"name": "schedule_run", "args": {"message": "Is loki back?", "in_minutes": 10}, "id": "s-1", "type": "tool_call"}
    _model(monkeypatch, QueueLLM([AIMessage(content="", tool_calls=[asked]), AIMessage(content="I will look again.")]))
    assert asyncio.run(investigate.investigate("watch loki for me", "4242")) == "I will look again."
    (row,) = schedule.due(datetime.now(UTC) + timedelta(minutes=11))
    assert (row["thread_id"], row["kind"], row["every_minutes"]) == ("4242", "agent", None)

    seen: list[str] = []
    _model(monkeypatch, RecordingLLM(seen, reply="Loki is back.", flat=True))

    async def fire():
        await runtime.fire_due(datetime.now(UTC) + timedelta(minutes=11))
        await asyncio.gather(*supervisor.runs)

    asyncio.run(fire())
    assert any(s.startswith(f"Scheduled run #{row['id']}, which you set up on this conversation: Is loki back?") for s in seen)
    assert _posted() == [(4242, "Scheduled follow-up", "Loki is back.")]
    assert schedule.due(datetime.now(UTC) + timedelta(days=60)) == []  # a one-shot goes once fired


def test_schedule_run_moves_and_deletes_only_this_conversations_rows():
    def call(thread, **args):
        return asyncio.run(schedule.schedule_run.ainvoke(args, config={"configurable": {"thread_id": thread}}))

    assert call("web-1", message="check loki", in_minutes=1).startswith("`in_minutes` must be between 5")
    assert call("web-1", message="", in_minutes=10) == "A new schedule needs `message` and `in_minutes`."
    first = call("web-1", message="check loki", in_minutes=10, every_minutes=60)
    assert first.startswith("Schedule #1: next run at ") and first.endswith(", then every 60 minutes.")
    assert call("web-2", schedule_id=1, delete=True) == "There is no schedule #1 you created on this conversation."
    schedule.seed("heartbeat", "web-1", datetime.now(UTC))  # the runtime's own: not the agent's to move
    assert call("web-1", schedule_id=2, delete=True).startswith("There is no schedule #2")
    later = datetime.now(UTC) + timedelta(minutes=20)
    assert call("web-1", schedule_id=1, in_minutes=30).startswith("Schedule #1: next run at")
    assert [r["id"] for r in schedule.due(later)] == [2]
    assert call("web-1", schedule_id=1, delete=True) == "Deleted schedule #1."
    assert [r["id"] for r in schedule.due(later + timedelta(days=1))] == [2]


def test_while_halted_the_tick_posts_alerts_and_status_and_starts_no_run(monkeypatch, channels):
    """An alert needs no model, so it goes out while halted, or while the model server is down."""
    from agent.bot import monitor

    monkeypatch.setattr(monitor.settings, "prometheus_url", "http://prom")
    monkeypatch.setattr(monitor.settings, "prometheus_alert_rules", "down=up == 0")
    monkeypatch.setattr(monitor.prometheus, "query", AsyncMock(return_value={"status": "success", "data": {"result": [1]}}))
    monitor._changed("rule", "down", "up")
    monkeypatch.setattr(runtime.settings, "discord_status_channel_id", 40)
    monkeypatch.setattr(runtime.digest, "_snapshot", AsyncMock(return_value=["**Containers** (0)"]))
    schedule.seed("heartbeat", runtime.GOAL_THREAD, datetime.now(UTC))
    schedule.seed("status", "status", datetime.now(UTC))
    policy.set_halt(True)
    _model(monkeypatch, SlowLLM())

    async def run():
        await runtime.tick()
        await runtime.fire_due()

    asyncio.run(run())
    assert not supervisor.runs
    assert [(c, t.split(" \u2014")[0]) for c, t, _ in _posted()] == [(30, "Alert rule firing"), (40, "Status")]
    # The incident's cooldown was not used up: once the halt is lifted, the next firing gets its run.
    assert monitor.incident_due("down", datetime.now(UTC))


def test_the_tick_starts_no_second_run_on_a_busy_thread(monkeypatch, channels):
    """A follow-up the heartbeat asked for falls due with the next heartbeat: it waits for that run to end."""
    _model(monkeypatch, SlowLLM())
    now = datetime.now(UTC)
    schedule.seed("heartbeat", runtime.GOAL_THREAD, now)
    asyncio.run(schedule.schedule_run.ainvoke({"message": "look again", "in_minutes": 5},
                                              config={"configurable": {"thread_id": runtime.GOAL_THREAD}}))
    monitor_downs = [("loki", "Container `loki` is now exited")]

    async def scenario():
        await runtime.fire_due(now + timedelta(minutes=5))
        assert [t.get_name() for t in supervisor.runs] == [runtime.GOAL_THREAD]
        assert [r["kind"] for r in schedule.due(now + timedelta(minutes=5))] == ["agent"]  # still due
        runtime.open_incidents(monitor_downs)
        runtime.open_incidents(monitor_downs, datetime.now(UTC) + timedelta(hours=1))  # past the cooldown
        assert sorted(t.get_name() for t in supervisor.runs) == ["goal:lab", "incident:loki"]
        for run in list(supervisor.runs):
            run.cancel()
        await asyncio.gather(*supervisor.runs, return_exceptions=True)

    asyncio.run(scenario())


def test_a_cut_off_heartbeat_is_resumed_with_its_kind_and_still_posts(monkeypatch, channels):
    async def scenario():
        _model(monkeypatch, SlowLLM())
        cut = supervisor.submit(_ask("Goal check."), runtime._config(runtime.GOAL_THREAD, "heartbeat"))
        await asyncio.sleep(0.2)
        monkeypatch.setattr(supervisor, "stopping", True)  # the process stops mid-run
        cut.cancel()
        await asyncio.wait({cut})
        monkeypatch.setattr(supervisor, "stopping", False)
        assert _posted() == []

        _model(monkeypatch, FlatLLM("Downtime is falling."))
        assert await supervisor.resume() == [runtime.GOAL_THREAD]
        await asyncio.gather(*supervisor.runs)

    asyncio.run(scenario())
    assert _posted() == [(10, "Goal check", "Downtime is falling.")]


def test_the_ticker_keeps_the_rules_beat_while_a_slow_poll_runs(monkeypatch):
    ticks, polls = [], []

    async def tick():
        ticks.append(1)

    async def poll():
        polls.append(1)
        await asyncio.sleep(3600)  # a probe that hangs

    monkeypatch.setattr(runtime, "tick", tick)
    monkeypatch.setattr(runtime, "poll", poll)
    monkeypatch.setattr(runtime.monitor, "RULE_INTERVAL_SECONDS", 0.01)

    async def scenario():
        loop = asyncio.create_task(ticker())
        await asyncio.sleep(0.3)
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)
        return {t for t in asyncio.all_tasks() if t is not asyncio.current_task()}

    assert asyncio.run(scenario()) == set()  # the hung poll went with the loop
    assert len(ticks) > 5 and len(polls) == 1


def test_the_api_process_does_not_import_discord():
    """The runtime writes to the outbox; only the bot talks to Discord."""
    code = "import sys, agent.api; sys.exit(any(m.split('.')[0] == 'discord' for m in sys.modules))"
    assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0


def test_the_bot_builds_no_agent():
    """Discord is a client of the API: nothing the bot imports builds the agent or opens its memory."""
    code = "import sys, agent.bot.client, agent.workflows.nl; sys.exit('agent.agent' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0
