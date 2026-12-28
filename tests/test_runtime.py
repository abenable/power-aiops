"""Tests for the run supervisor, the schedules and the agent's goals."""

import asyncio
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import tool

from agent import agent as agent_mod
from agent import api, inbox, outbox, policy, runtime, traces
from agent.bot import monitor
from agent.memory import thread_config
from agent.runtime import supervisor, ticker
from agent.tools import schedule
from agent.workflows import conversations, investigate
from tests.conftest import FlatLLM, QueueLLM, RecordingLLM, SlowLLM, ToolsSeenLLM, use_fake_llm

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


def _down(name, text):
    """What the monitor stores for a target that goes down."""
    inbox.put(f"incident:{name}", "incident", text, key=f"event:{uuid4()}", target=name)


RESTART = {"name": "restart_container", "args": {"container": "api"}, "id": "call-1", "type": "tool_call"}
ABLE = {"actor": "user:able@example.com", "surface": "web"}


def test_startup_resumes_a_cut_off_run_as_who_asked_and_leaves_the_rest(monkeypatch):
    policy.POLICY_PATH.write_text('mode = "recommend"\n')  # every action waits for a person

    async def scenario():
        _model(monkeypatch, QueueLLM([AIMessage(content="", tool_calls=[RESTART])]))
        await supervisor.submit(_ask("restart the api"), thread_config("parked"))
        _model(monkeypatch, FlatLLM("all fine"))
        await supervisor.submit(_ask("all good?"), thread_config("done"))
        _model(monkeypatch, SlowLLM())
        stopped = supervisor.submit(_ask("restart loki"), thread_config("stopped"))
        supervisor.submit(_ask("why is loki down?"), thread_config("cut", **ABLE))
        await asyncio.sleep(0.2)
        task = supervisor.active["stopped"].task
        stopped.cancel()  # the person stopped it
        await asyncio.wait({task})
        await _cut_off(monkeypatch, "cut")

        _model(monkeypatch, QueueLLM([AIMessage(content="", tool_calls=[{**RESTART, "id": "call-2"}])]))
        assert await supervisor.resume() == ["cut"]
        await asyncio.gather(*list(supervisor.runs))
        assert await conversations.awaiting_approval("cut") == ["call-2"]
        assert await conversations.awaiting_approval("parked") == ["call-1"]
        assert await supervisor.resume() == []  # each cut-off run is resumed once

    asyncio.run(scenario())
    # Resumed as the person who asked, from where they asked; the action it holds is tagged with them.
    with runtime._db() as db:
        rows = db.execute("SELECT actor, surface, agent_id, status FROM runs WHERE thread_id = 'cut' ORDER BY at, rowid")
        assert rows.fetchall() == [(*ABLE.values(), "power-aiops", "restarted"), (*ABLE.values(), "power-aiops", "done")]
    assert [(r["event"], r["actor"]) for r in policy.audit_log("cut")] == [("asked", ABLE["actor"])]


async def _cut_off(monkeypatch, thread_id):
    """The process stops while the thread's run is in flight: its row stays for the next start."""
    task = supervisor.active[thread_id].task
    monkeypatch.setattr(supervisor, "stopping", True)
    task.cancel()
    await asyncio.wait({task})
    monkeypatch.setattr(supervisor, "stopping", False)


async def _settle():
    """Wait until nothing is in flight or queued: delegated runs and their answers start more runs."""
    while supervisor.runs or supervisor.queue:
        await asyncio.gather(*supervisor.runs, return_exceptions=True)
        await asyncio.sleep(0)


def test_a_follower_hears_the_end_of_a_run_cancelled_before_it_started(monkeypatch):
    use_fake_llm(monkeypatch, SlowLLM())

    async def scenario():
        run = supervisor.submit(_ask("status?"), thread_config("early"))
        queued = supervisor.submit(_ask("and now?"), thread_config("early"))
        queued.cancel()  # dropped from the queue: it never runs
        run.cancel()  # a halt or a shutdown can land before the run's first step
        return [(e, d.get("status")) async for _, e, d in supervisor.tail("early")]

    assert asyncio.run(scenario()) == [("error", None), ("done", "cancelled")] * 2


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


def _hung_docker_status(monkeypatch):
    @tool
    async def docker_status(container: str) -> str:
        """Return the state of a Docker container (read-only)."""
        await asyncio.sleep(3600)
        return "never"

    monkeypatch.setitem(agent_mod._TOOLS_BY_NAME, "docker_status", docker_status)


def test_a_client_that_leaves_the_stream_leaves_the_run_going_and_can_rejoin(monkeypatch):
    _hung_docker_status(monkeypatch)
    use_fake_llm(monkeypatch, QueueLLM([AIMessage(content="", tool_calls=[CALL])]))

    async def scenario():
        events = investigate.stream_investigation("is the api up?", "web-x")
        assert (await anext(events))[0] == "tool_call"
        (run,) = supervisor.runs
        await events.aclose()  # the laptop closed
        await asyncio.sleep(0.2)
        assert not run.done()
        # The phone opens the thread: the run in flight, from its start, then what comes next.
        follow = supervisor.follow("web-x")
        assert (await anext(follow))[1:] == ("tool_call", {"id": "call-1", "name": "docker_status", "args": {"container": "api"}})
        assert supervisor.cancel("web-x") == 1  # the web's Stop
        return [event async for _, event, _ in follow]

    assert asyncio.run(scenario()) == ["error", "done"]


def test_a_halt_cancels_the_runs_in_flight_and_refuses_new_ones_until_lifted(monkeypatch):
    _model(monkeypatch, SlowLLM())

    async def scenario():
        asked = asyncio.create_task(investigate.investigate("status?", "t"))
        stream = investigate.stream_investigation("status?", "web-h")
        streamed = asyncio.create_task(anext(stream))
        await asyncio.sleep(0.2)
        queued = supervisor.submit(_ask("status?"), thread_config("q"))  # MAX_CONCURRENT_RUNS = 2 are in flight
        assert len(supervisor.runs) == 2 and supervisor.busy("q")
        await supervisor.halt(by="able@example.com (admin)")
        assert not supervisor.runs and not supervisor.queue and queued.cancelled()
        assert await asked == policy.HALTED
        assert await streamed == ("error", {"message": policy.HALTED})
        assert await investigate.investigate("status now?", "t") == policy.HALTED
        assert _posted() == []  # none of these was a Discord message's run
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
        supervisor.submit(_ask("why is loki down?"), thread_config("cut"))
        await asyncio.sleep(0.2)
        await _cut_off(monkeypatch, "cut")  # the power went as the halt landed: the row stayed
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


def _set_goal(thread, surface="api", **args):
    config = {"configurable": {"thread_id": thread, "actor": "user:discord:42", "surface": surface}}
    return asyncio.run(schedule.set_goal.ainvoke(args, config=config))


def _beat(at):
    async def run():
        await runtime.fire_due(at)
        await asyncio.gather(*supervisor.runs)

    asyncio.run(run())


def test_nothing_checks_a_goal_until_the_agent_sets_one_and_the_old_fixed_check_goes(monkeypatch, channels):
    now = datetime.now(UTC)
    schedule.seed("heartbeat", "goal:lab", now)  # a database from when the check was fixed, with a follow-up it set
    asyncio.run(schedule.schedule_run.ainvoke({"message": "look again", "in_minutes": 5, "every_minutes": 30},
                                              config={"configurable": {"thread_id": "goal:lab"}}))
    runtime.seed(now)
    assert sorted({r["kind"] for r in schedule.due(now + timedelta(days=60))}) == ["digest", "dream", "status"]


def test_a_goal_the_agent_sets_is_checked_on_its_conversation_until_it_closes_it(monkeypatch, channels):
    asked = {"name": "set_goal", "args": {"goal": "loki stays up for 2 hours", "check_every_minutes": 60}, "id": "g-1", "type": "tool_call"}
    _model(monkeypatch, QueueLLM([AIMessage(content="", tool_calls=[asked]), AIMessage(content="I will see it through.")]))
    asyncio.run(investigate.investigate("keep loki up", "4242", actor="user:discord:42", surface="discord-channel"))
    now = datetime.now(UTC)
    assert schedule.due(now + timedelta(minutes=59)) == []
    (row,) = schedule.due(now + timedelta(minutes=61))
    assert (row["thread_id"], row["kind"], row["every_minutes"], row["surface"]) == ("4242", "goal", 60, "discord-channel")

    seen: list[str] = []
    _model(monkeypatch, RecordingLLM(seen, reply="Loki restarted again.", flat=True))
    _beat(now + timedelta(minutes=61))
    assert any(s.startswith("Goal check. You set this goal on this conversation: loki stays up for 2 hours") for s in seen)
    assert _posted() == [(4242, "Goal check", "Loki restarted again.")]
    assert schedule.due(now + timedelta(minutes=120)) == []
    assert len(schedule.due(now + timedelta(minutes=122))) == 1  # still open: checked again

    close = {"name": "set_goal", "args": {"done": True}, "id": "g-2", "type": "tool_call"}
    _model(monkeypatch, QueueLLM([AIMessage(content="", tool_calls=[close]), AIMessage(content="Loki held for 2 hours.")]))
    _beat(now + timedelta(minutes=122))
    assert _posted()[-1] == (4242, "Goal check", "Loki held for 2 hours.")
    assert schedule.due(now + timedelta(days=60)) == []


def test_a_conversation_has_one_goal_that_only_it_can_change(monkeypatch):
    assert _set_goal("web-1", goal="loki is up").startswith("A new goal needs")
    assert _set_goal("web-1", check_every_minutes=60).startswith("A new goal needs")
    assert _set_goal("web-1", goal="loki is up", check_every_minutes=5).startswith("`check_every_minutes` must be between 30")
    assert _set_goal("web-1", done=True) == "This conversation has no goal to close."
    assert "It replaces" not in _set_goal("web-1", goal="loki is up", check_every_minutes=60)
    assert _set_goal("web-1").startswith("A new goal needs")  # an empty call does not push the next check back
    assert _set_goal("web-1", check_every_minutes=120).endswith("UTC: loki is up")  # the interval alone
    assert _set_goal("web-1", goal="grafana is up").endswith("grafana is up It replaces: loki is up")
    assert _set_goal("web-2", done=True) == "This conversation has no goal to close."
    (row,) = schedule.due(datetime.now(UTC) + timedelta(minutes=121))
    assert (row["message"], row["every_minutes"], row["surface"]) == ("grafana is up", 120, "api")
    _set_goal("web-1", surface="discord-channel", goal="restart loki if it is down")  # narrowed to the channel's tools
    _set_goal("web-1", goal="loki is up")  # and never widened again
    (row,) = schedule.due(datetime.now(UTC) + timedelta(minutes=121))
    assert row["surface"] == "discord-channel"
    assert _set_goal("web-1", done=True) == "Closed the goal: loki is up"
    monkeypatch.setattr(schedule.settings, "max_follow_ups_per_thread", 0)
    assert _set_goal("web-1", goal="loki is up", check_every_minutes=60).startswith("Follow-ups are turned off")


def test_a_goal_check_on_a_report_thread_is_not_titled_as_a_report(channels):
    assert runtime._destination("goal", runtime.DAILY) == (10, "Goal check")
    assert runtime._destination("digest", runtime.DAILY)[1].startswith("Daily report")


QUIET = {"name": "stay_quiet", "args": {"reason": "on target"}, "id": "quiet-1", "type": "tool_call"}


def test_a_goal_check_that_stays_quiet_posts_nothing(monkeypatch, channels):
    _model(monkeypatch, QueueLLM([AIMessage(content="", tool_calls=[QUIET]), AIMessage(content="")]))

    async def run():
        await supervisor.submit(_ask("Goal check."), runtime._config("web-1", "goal"))

    asyncio.run(run())
    assert _posted() == []
    # Staying quiet is its answer: an empty last message does not make it errored.
    assert _checks("web-1") == [(1, 0, 1, 1)]


def test_stay_quiet_is_offered_only_on_goal_and_scheduled_runs(monkeypatch, channels):
    offered = {}
    for kind in (None, "incident", "digest", "goal", "agent"):
        seen: list[set] = []
        _model(monkeypatch, ToolsSeenLLM(seen))

        async def run(kind=kind):
            await supervisor.submit(_ask("check"), runtime._config(f"t-{kind}", kind))

        asyncio.run(run())
        offered[kind] = "stay_quiet" in seen[-1] and "schedule_run" in seen[-1]
    assert offered == {None: False, "incident": False, "digest": False, "goal": True, "agent": True}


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
    channel = {"actor": "user:discord:42", "surface": "discord-channel"}
    assert asyncio.run(investigate.investigate("watch loki for me", "4242", **channel)) == "I will look again."
    (row,) = schedule.due(datetime.now(UTC) + timedelta(minutes=11))
    assert (row["thread_id"], row["kind"], row["every_minutes"]) == ("4242", "agent", None)
    assert (row["actor"], row["surface"]) == tuple(channel.values())

    seen: list[str] = []
    _model(monkeypatch, RecordingLLM(seen, reply="Loki is back.", flat=True))

    async def fire():
        await runtime.fire_due(datetime.now(UTC) + timedelta(minutes=11))
        await asyncio.gather(*supervisor.runs)

    asyncio.run(fire())
    assert any(s.startswith(f"Scheduled run #{row['id']}, which you set up on this conversation: Is loki back?") for s in seen)
    assert _posted() == [(4242, "Scheduled follow-up", "Loki is back.")]
    # It runs as the service, not the person who asked; set up in a shared channel, it keeps that channel's tools.
    with runtime._db() as db:
        last = db.execute("SELECT actor, surface FROM runs WHERE thread_id = '4242' ORDER BY at DESC, rowid DESC").fetchone()
    assert last == ("service:power-aiops", "discord-channel")
    assert schedule.due(datetime.now(UTC) + timedelta(days=60)) == []  # a one-shot goes once fired


def test_schedule_run_moves_and_deletes_only_this_conversations_rows():
    def call(thread, **args):
        return asyncio.run(schedule.schedule_run.ainvoke(args, config={"configurable": {"thread_id": thread}}))

    assert call("web-1", message="check loki", in_minutes=1).startswith("`in_minutes` must be between 5")
    assert call("web-1", message="", in_minutes=10) == "A new schedule needs `message` and `in_minutes`."
    first = call("web-1", message="check loki", in_minutes=10, every_minutes=60)
    assert first.startswith("Schedule #1: next run at ") and first.endswith(", then every 60 minutes.")
    assert call("web-2", schedule_id=1, delete=True) == "There is no schedule #1 you created on this conversation."
    schedule.seed("goal", "web-1", datetime.now(UTC))  # not a follow-up: not schedule_run's to move
    assert call("web-1", schedule_id=2, delete=True).startswith("There is no schedule #2")
    later = datetime.now(UTC) + timedelta(minutes=20)
    assert call("web-1", schedule_id=1, in_minutes=30).startswith("Schedule #1: next run at")
    assert [r["id"] for r in schedule.due(later)] == [2]
    assert call("web-1", schedule_id=1, delete=True) == "Deleted schedule #1."
    assert [r["id"] for r in schedule.due(later + timedelta(days=1))] == [2]


def test_a_shared_channel_that_edits_a_schedule_narrows_it_to_its_own_tools(monkeypatch):
    """A row made on a channel's thread by a wider surface fires with the channel's tools once a channel run rewrites it."""
    def call(surface, **args):
        config = {"configurable": {"thread_id": "4242", "actor": "user:discord:42", "surface": surface}}
        return asyncio.run(schedule.schedule_run.ainvoke(args, config=config))

    call("api", message="check loki", in_minutes=10)
    call("discord-dm", schedule_id=1, message="restart loki if it is down")  # not narrower: left as it is
    (row,) = schedule.due(datetime.now(UTC) + timedelta(minutes=11))
    assert row["surface"] == "api"
    call("discord-channel", schedule_id=1, message="restart loki if it is down")
    (row,) = schedule.due(datetime.now(UTC) + timedelta(minutes=11))
    assert row["surface"] == "discord-channel"
    fired = []
    monkeypatch.setattr(supervisor, "submit", lambda payload, config, **kw: fired.append(config["configurable"]["surface"]))
    asyncio.run(runtime.fire_due(datetime.now(UTC) + timedelta(minutes=11)))
    assert fired == ["discord-channel"]


def test_one_conversation_holds_at_most_the_set_number_of_follow_ups(monkeypatch):
    def call(thread, **args):
        return asyncio.run(schedule.schedule_run.ainvoke(args, config={"configurable": {"thread_id": thread}}))

    monkeypatch.setattr(schedule.settings, "max_follow_ups_per_thread", 2)
    assert call("4242", message="check loki", in_minutes=10).startswith("Schedule #1:")
    assert call("4242", message="check grafana", in_minutes=20).startswith("Schedule #2:")
    full = call("4242", message="check prometheus", in_minutes=30)
    assert full.startswith("This conversation already has 2 follow-up(s) waiting") and "#1 at" in full and ": check grafana" in full
    assert call("other", message="check prometheus", in_minutes=30).startswith("Schedule #3:")  # another thread's own
    assert call("4242", schedule_id=1, in_minutes=40).startswith("Schedule #1:")  # moving one is not a new one
    assert call("4242", schedule_id=1, delete=True) == "Deleted schedule #1."
    assert call("4242", message="check prometheus", in_minutes=30).startswith("Schedule #4:")


def test_while_halted_the_tick_posts_alerts_and_status_and_starts_no_run(monkeypatch, channels):
    """An alert needs no model, so it goes out while halted, or while the model server is down."""
    monkeypatch.setattr(monitor.settings, "prometheus_url", "http://prom")
    monkeypatch.setattr(monitor.settings, "prometheus_alert_rules", "down=up == 0")
    monkeypatch.setattr(monitor.prometheus, "query", AsyncMock(return_value={"status": "success", "data": {"result": [1]}}))
    monitor._changed("rule", "down", "up")
    monkeypatch.setattr(runtime.settings, "discord_status_channel_id", 40)
    monkeypatch.setattr(runtime.digest, "_snapshot", AsyncMock(return_value=["**Containers** (0)"]))
    schedule.seed("goal", "web-1", datetime.now(UTC))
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


def test_a_due_schedule_waits_behind_the_run_on_its_thread(monkeypatch, channels):
    """A follow-up falls due with a goal check on the same thread: it runs after that check."""
    _model(monkeypatch, SlowLLM())
    now = datetime.now(UTC)
    schedule.seed("goal", "web-1", now)
    asyncio.run(schedule.schedule_run.ainvoke({"message": "look again", "in_minutes": 5},
                                              config={"configurable": {"thread_id": "web-1"}}))
    async def scenario():
        await runtime.fire_due(now + timedelta(minutes=5))
        assert [t.get_name() for t in supervisor.runs] == ["web-1"]
        assert [r["thread_id"] for r in inbox.ready(now)] == ["web-1"]  # the follow-up, waiting
        assert schedule.due(now + timedelta(minutes=5)) == []  # both moved on: neither fires twice
        _down("loki", "Container `loki` is now exited")
        runtime.drain()
        _down("loki", "Container `loki` is now exited")
        runtime.drain(datetime.now(UTC) + timedelta(hours=1))  # past the cooldown, but its run is still going
        assert sorted(t.get_name() for t in supervisor.runs) == ["incident:loki", "web-1"]
        policy.set_halt(True)  # or the follow-up would start as the goal check ends
        supervisor.cancel("web-1")
        supervisor.cancel("incident:loki")
        await asyncio.gather(*supervisor.runs, return_exceptions=True)

    asyncio.run(scenario())
    with runtime._db() as db:  # nobody sent them: the service identity, on the schedule surface
        assert db.execute("SELECT DISTINCT actor, surface FROM runs").fetchall() == [("service:power-aiops", "schedule")]


def test_a_cut_off_goal_check_is_resumed_with_its_kind_and_still_posts(monkeypatch, channels):
    async def scenario():
        _model(monkeypatch, SlowLLM())
        supervisor.submit(_ask("Goal check."), runtime._config("web-1", "goal"))
        await asyncio.sleep(0.2)
        await _cut_off(monkeypatch, "web-1")
        assert _posted() == []

        _model(monkeypatch, FlatLLM("Downtime is falling."))
        assert await supervisor.resume() == ["web-1"]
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
    # Nor the tools: the bot holds no cluster credential, so nothing it runs could reach the cluster.
    code = "import sys, agent.bot.client, agent.workflows.nl; sys.exit('agent.agent' in sys.modules or 'agent.tools' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0


# --- Steering: the queue, interrupts, priority, retries and delegated runs. ---


def _transcript(thread_id):
    return [(m["type"], m["content"]) for m in asyncio.run(conversations.read_thread(thread_id))]


def test_a_second_message_waits_for_the_run_on_its_thread(monkeypatch):
    _model(monkeypatch, QueueLLM([AIMessage(content="first answer"), AIMessage(content="second answer")]))

    async def scenario():
        first = supervisor.submit(_ask("one"), thread_config("t"))
        second = supervisor.submit(_ask("two"), thread_config("t"))
        assert list(supervisor.active) == ["t"] and [r.thread_id for r in supervisor.queue] == ["t"]
        await asyncio.gather(first, second)

    asyncio.run(scenario())
    assert _transcript("t") == [("human", "one"), ("ai", "first answer"), ("human", "two"), ("ai", "second answer")]


def test_an_interrupt_stops_the_run_and_answers_its_cut_off_call(monkeypatch):
    """The new message is the next run on the checkpoint; the call that never returned gets a result,
    so the model is not handed a tool call with none."""
    _hung_docker_status(monkeypatch)
    _model(monkeypatch, QueueLLM([AIMessage(content="", tool_calls=[CALL]), AIMessage(content="Checking loki instead.")]))

    async def scenario():
        first = supervisor.submit(_ask("is the api up?"), thread_config("t"))
        await asyncio.sleep(0.2)  # in the tool call
        second = supervisor.submit(_ask("never mind, check loki"), thread_config("t"), interrupt=True)
        await second
        assert first.cancelled()

    asyncio.run(scenario())
    assert _transcript("t") == [
        ("human", "is the api up?"), ("ai", ""), ("tool", runtime.CUT_OFF),
        ("human", "never mind, check loki"), ("ai", "Checking loki instead."),
    ]


def test_a_persons_message_takes_the_next_free_slot_before_background_work(monkeypatch):
    monkeypatch.setattr(runtime.settings, "max_concurrent_runs", 1)
    _model(monkeypatch, SlowLLM())

    async def scenario():
        busy = supervisor.submit(_ask("long investigation"), thread_config("incident:loki"), priority="background")
        supervisor.submit(_ask("Goal check."), thread_config("goal:lab"), priority="background")
        supervisor.submit(_ask("what is down?"), thread_config("web-1"))
        assert list(supervisor.active) == ["incident:loki"]
        busy.cancel()
        await asyncio.sleep(0.1)
        assert list(supervisor.active) == ["web-1"]
        for thread in ("web-1", "goal:lab"):
            supervisor.cancel(thread)
        await asyncio.gather(*supervisor.runs, return_exceptions=True)

    asyncio.run(scenario())


def test_a_thread_cannot_queue_without_limit(monkeypatch):
    _model(monkeypatch, SlowLLM())

    async def scenario():
        for _ in range(1 + runtime.MAX_QUEUED):
            supervisor.submit(_ask("status?"), thread_config("spam"))
        with pytest.raises(runtime.Busy):
            supervisor.submit(_ask("status?"), thread_config("spam"))
        assert await investigate.investigate("status?", "spam") == str(runtime.Busy(
            f"{runtime.MAX_QUEUED} messages are already waiting on this conversation. Try again once they are answered."))
        assert supervisor.cancel("spam") == 1 + runtime.MAX_QUEUED
        await asyncio.gather(*supervisor.runs, return_exceptions=True)

    asyncio.run(scenario())


def test_a_thread_has_an_hourly_limit_on_new_runs_but_its_decisions_and_resumes_go_through(monkeypatch):
    policy.POLICY_PATH.write_text('mode = "recommend"\n')  # every action waits for a person
    monkeypatch.setattr(runtime.settings, "max_runs_per_thread_per_hour", 2)
    _model(monkeypatch, QueueLLM([AIMessage(content="first answer"), AIMessage(content="", tool_calls=[RESTART]),
                                  AIMessage(content="Left it alone.")]))

    async def scenario():
        await supervisor.submit(_ask("one"), thread_config("chan"))
        await supervisor.submit(_ask("restart the api"), thread_config("chan"))
        with pytest.raises(runtime.Busy, match="MAX_RUNS_PER_THREAD_PER_HOUR = 2"):
            supervisor.submit(_ask("three"), thread_config("chan"))
        refused = await investigate.investigate("three", "chan")
        # The person can still decide on what the run holds, and another conversation is not held back.
        decided = investigate.stream_investigation(None, "chan", decisions={"call-1": False}, by="able@example.com")
        events = [event async for event, _ in decided]
        assert await investigate.investigate("other", "web-2") != refused
        return refused, events

    refused, events = asyncio.run(scenario())
    assert refused.startswith("This conversation has had 2 runs in the last hour") and events[-1] == "done"
    assert _transcript("chan")[-1] == ("ai", "Left it alone.")


class _Flaky:
    """The real graph, whose stream fails the first ``fails`` times it is started."""

    def __init__(self, agent, fails):
        self.agent, self.fails = agent, fails

    def __getattr__(self, name):
        return getattr(self.agent, name)

    def astream(self, *args, **kwargs):
        if self.fails:
            self.fails -= 1
            raise RuntimeError("database is locked")
        return self.agent.astream(*args, **kwargs)


@pytest.mark.parametrize(("fails", "answer"), [(1, "all fine"), (2, "Investigation failed: database is locked")])
def test_a_run_that_raises_is_retried_once_then_marked_failed(monkeypatch, fails, answer):
    _model(monkeypatch, FlatLLM("all fine"))
    real = runtime.get_agent
    flaky = {}

    async def get_agent(*args, **kwargs):
        flaky.setdefault("agent", _Flaky(await real(*args, **kwargs), fails))
        return flaky["agent"]

    monkeypatch.setattr(runtime, "get_agent", get_agent)
    assert asyncio.run(investigate.investigate("status?", "flaky")) == answer
    with runtime._db() as db:
        row = db.execute("SELECT status, errored FROM runs WHERE thread_id = 'flaky'").fetchone()
    assert row == (("done", 0) if fails == 1 else ("failed", 1))  # the online check marks the failure errored


def _checks(thread_id):
    with runtime._db() as db:
        return db.execute(f"SELECT {', '.join(traces.CHECKS)} FROM runs WHERE thread_id = ?", (thread_id,)).fetchall()


def test_a_run_that_ends_is_scored_with_the_graders_lab_free_checks(monkeypatch, channels):
    @tool
    async def docker_status(container: str) -> str:
        """Return the state of a Docker container (read-only)."""
        return "running"

    monkeypatch.setitem(agent_mod._TOOLS_BY_NAME, "docker_status", docker_status)
    invented = {"name": "rm_rf", "args": {}, "id": "call-x", "type": "tool_call"}
    _model(monkeypatch, QueueLLM([AIMessage(content="", tool_calls=[CALL, invented]), AIMessage(content="Loki is fine.")]))

    async def incident():
        await supervisor.submit(_ask("This alert was just posted"), runtime._config("incident:loki", "incident"))

    asyncio.run(incident())
    # format, errored, valid_tools, tool_calls: an incident answer needs the two sections, and rm_rf was never offered.
    assert _checks("incident:loki") == [(0, 0, 0, 2)]
    _model(monkeypatch, FlatLLM("Yes, it is up."))
    asyncio.run(investigate.investigate("is loki up?", "chat"))
    assert _checks("chat") == [(1, 0, 1, 0)]


def test_a_rejection_is_the_outcome_of_the_run_that_carried_it_which_is_scored_over_the_whole_turn(monkeypatch):
    """The paused run is not scored; the run that resumes it is, with the calls made before the pause, as the
    offline grader counts the turn."""
    policy.POLICY_PATH.write_text('mode = "recommend"\n')  # every action waits for a person

    @tool
    async def docker_status(container: str) -> str:
        """Return the state of a Docker container (read-only)."""
        return "exited"

    monkeypatch.setitem(agent_mod._TOOLS_BY_NAME, "docker_status", docker_status)
    held = {**RESTART, "id": "call-2"}
    _model(monkeypatch, QueueLLM([AIMessage(content="", tool_calls=[CALL]), AIMessage(content="", tool_calls=[held]),
                                  AIMessage(content="Left it alone.")]))

    async def scenario():
        await supervisor.submit(_ask("restart the api"), thread_config("held", **ABLE))
        decided = investigate.stream_investigation(None, "held", decisions={"call-2": False}, by="able@example.com", **ABLE)
        return [event async for event, _ in decided]

    assert asyncio.run(scenario())[-1] == "done"
    with runtime._db() as db:
        rows = db.execute("SELECT message, outcome, errored, tool_calls FROM runs WHERE thread_id = 'held' "
                          "ORDER BY at, rowid").fetchall()
    assert rows == [("restart the api", None, None, None),
                    (None, "rejected `restart_container` on `api` by able@example.com", 0, 2)]


@pytest.mark.parametrize("hard", [False, True])
def test_a_resumed_run_does_not_run_an_action_again_that_may_have_landed(monkeypatch, hard):
    """The process stopped while an action ran, so its result never reached the checkpoint: the resume
    tells the model it may have taken effect instead of running it a second time. A hard stop (a power cut)
    left no `failed` row, so the resume writes one."""
    policy.POLICY_PATH.write_text('mode = "self-heal"\n[[rule]]\naction = "restart_container"\nmode = "self-heal"\n')
    ran = []

    @tool
    async def restart_container(container: str) -> str:
        """Restart a container."""
        ran.append(container)
        await asyncio.sleep(3600 if len(ran) == 1 else 0)  # the first one is still running when the process stops
        return "Restarted."

    monkeypatch.setitem(agent_mod._TOOLS_BY_NAME, "restart_container", restart_container)
    _model(monkeypatch, QueueLLM([AIMessage(content="", tool_calls=[RESTART]), AIMessage(content="It is running.")]))

    async def scenario():
        supervisor.submit(_ask("restart the api"), thread_config("t"))
        await asyncio.sleep(0.2)
        await _cut_off(monkeypatch, "t")
        if hard:  # no cancel handler ran
            with runtime._db() as db:
                db.execute("DELETE FROM audit WHERE event = 'failed'")
        assert await supervisor.resume() == ["t"]
        await _settle()

    asyncio.run(scenario())
    assert ran == ["api"]
    assert _transcript("t")[-2:] == [("tool", policy.RAN_BEFORE), ("ai", "It is running.")]
    events = [(r["event"], r["detail"]) for r in policy.audit_log("t")]
    assert [e for e, _ in events] == ["started", "failed"]  # the cut-off, logged once
    assert ("a resumed run did not run it again" in events[1][1]) == hard


def test_a_retry_asks_the_new_question_instead_of_resuming_the_run_it_replaced(monkeypatch):
    """The first attempt fails before its message is saved: the retry sends it again, and does not
    resume the stopped run, whose call would run again."""
    _hung_docker_status(monkeypatch)
    _model(monkeypatch, QueueLLM([AIMessage(content="", tool_calls=[CALL]), AIMessage(content="Checking loki instead.")]))
    real = runtime.get_agent

    async def scenario():
        supervisor.submit(_ask("is the api up?"), thread_config("t"))
        await asyncio.sleep(0.2)  # in the tool call
        supervisor.cancel("t")  # the web's Stop
        await asyncio.gather(*supervisor.runs, return_exceptions=True)
        flaky = _Flaky(await real(), 1)

        async def get_agent(*args, **kwargs):
            return flaky

        monkeypatch.setattr(runtime, "get_agent", get_agent)
        return await asyncio.wait_for(investigate.investigate("never mind, check loki", "t"), 5)

    assert asyncio.run(scenario()) == "Checking loki instead."
    assert _transcript("t")[-3:] == [
        ("tool", runtime.CUT_OFF), ("human", "never mind, check loki"), ("ai", "Checking loki instead."),
    ]


def test_a_halt_lifted_before_its_runs_finish_stopping_still_says_they_were_halted(monkeypatch):
    _model(monkeypatch, SlowLLM())

    async def scenario():
        asked = asyncio.create_task(investigate.investigate("status?", "t"))
        stream = investigate.stream_investigation("status?", "web-h")
        streamed = asyncio.create_task(anext(stream))
        await asyncio.sleep(0.2)
        halting = asyncio.create_task(supervisor.halt(by="able@example.com (admin)"))
        await asyncio.sleep(0)  # the halt has cancelled both runs; they have not ended yet
        policy.set_halt(False, by="able@example.com (admin)")
        await halting
        return await asked, await streamed

    assert asyncio.run(scenario()) == (policy.HALTED, ("error", {"message": policy.HALTED}))


def test_a_halt_that_lands_while_resuming_leaves_the_rest_cancelled(monkeypatch):
    async def scenario():
        _model(monkeypatch, SlowLLM())
        for thread in ("a", "b"):
            supervisor.submit(_ask(f"why is {thread} down?"), thread_config(thread))
        await asyncio.sleep(0.2)
        for thread in ("a", "b"):
            await _cut_off(monkeypatch, thread)
        submit = supervisor.submit

        def halt_after(*args, **kwargs):  # the halt lands while the first cut-off run is being resumed
            done = submit(*args, **kwargs)
            policy.set_halt(True)
            return done

        monkeypatch.setattr(supervisor, "submit", halt_after)
        assert await supervisor.resume() == ["a"]
        monkeypatch.setattr(supervisor, "submit", submit)
        await supervisor.halt()
        policy.set_halt(False)
        assert await supervisor.resume() == []  # b was not left to resume after the halt

    asyncio.run(scenario())
    with runtime._db() as db:
        rows = db.execute("SELECT thread_id, status FROM runs ORDER BY at, rowid").fetchall()
    assert rows == [("a", "restarted"), ("b", "cancelled"), ("a", "cancelled")]


def test_a_caller_waiting_on_a_run_someone_else_stopped_is_told_so(monkeypatch):
    _model(monkeypatch, SlowLLM())

    async def scenario():
        asked = asyncio.create_task(investigate.investigate("status?", "t"))
        await asyncio.sleep(0.2)
        supervisor.cancel("t")  # the web's Stop, or another client's interrupt
        return await asked

    assert asyncio.run(scenario()) == runtime.STOPPED


def test_a_resume_still_waiting_when_the_process_stopped_again_is_resumed_at_the_next_start(monkeypatch):
    async def scenario():
        _model(monkeypatch, SlowLLM())
        for thread in ("a", "b"):
            supervisor.submit(_ask(f"why is {thread} down?"), thread_config(thread))
        await asyncio.sleep(0.2)
        for thread in ("a", "b"):
            await _cut_off(monkeypatch, thread)
        monkeypatch.setattr(runtime.settings, "max_concurrent_runs", 1)
        assert await supervisor.resume() == ["a", "b"]
        assert [r.thread_id for r in supervisor.queue] == ["b"]  # its resume waits for the one slot
        monkeypatch.setattr(supervisor, "stopping", True)
        supervisor._drop(list(supervisor.queue), "queued")  # what stop() does
        await _cut_off(monkeypatch, "a")

        _model(monkeypatch, FlatLLM("checked"))
        assert await supervisor.resume() == ["a", "b"]
        await _settle()

    asyncio.run(scenario())
    assert _transcript("b") == [("human", "why is b down?"), ("ai", "checked")]


def test_a_question_waiting_when_the_process_stopped_is_asked_again_at_the_next_start(monkeypatch):
    async def scenario():
        _model(monkeypatch, SlowLLM())
        supervisor.submit(_ask("why is loki down?"), thread_config("t"))
        supervisor.submit(_ask("and the api?"), thread_config("t"))
        await asyncio.sleep(0.2)
        monkeypatch.setattr(supervisor, "stopping", True)
        supervisor._drop(list(supervisor.queue), "queued")  # what stop() does
        await _cut_off(monkeypatch, "t")

        _model(monkeypatch, FlatLLM("checked"))
        assert await supervisor.resume() == ["t"]
        await _settle()

    asyncio.run(scenario())
    assert _transcript("t") == [("human", "why is loki down?"), ("ai", "checked"), ("human", "and the api?"), ("ai", "checked")]


DELEGATE = {"name": "delegate", "args": {"task": "Find out why loki restarts."}, "id": "d-1", "type": "tool_call"}


class _DelegatingLLM(FlatLLM):
    """The parent delegates, the child answers, and the parent reads the child's answer when it comes back."""

    async def ainvoke(self, messages, **kw):
        last = str(messages[-1].content)
        if last == "look into loki":
            return AIMessage(content="", tool_calls=[DELEGATE])
        if last.startswith("Started the background run"):
            return AIMessage(content="I handed it to a background run.")
        if last.startswith("Background task handed over"):
            return AIMessage(content="loki ran out of disk.")
        return AIMessage(content=f"The background run says: {last.split('Its answer:')[1].split('Carry on')[0].strip()}")


def test_delegate_starts_a_background_run_and_its_answer_comes_back_to_the_conversation(monkeypatch):
    _model(monkeypatch, _DelegatingLLM())

    async def scenario():
        answered = dict([e async for e in investigate.stream_investigation("look into loki", "web-d", **ABLE)])
        await _settle()
        return answered

    answered = asyncio.run(scenario())
    assert answered["tool_result"]["content"].startswith("Started the background run `bg:web-d:1`")
    assert answered["token"]["text"] == "I handed it to a background run."  # it did not wait for the child
    assert _transcript("bg:web-d:1")[-1] == ("ai", "loki ran out of disk.")
    assert _transcript("web-d")[-1] == ("ai", "The background run says: loki ran out of disk.")
    with runtime._db() as db:
        rows = db.execute("SELECT thread_id, priority, actor, surface FROM runs ORDER BY at, rowid").fetchall()
    # The child and the answer run as the person who asked and on their surface, so a shared channel's limits hold.
    assert rows == [("web-d", "interactive", *ABLE.values()), ("bg:web-d:1", "background", *ABLE.values()),
                    ("web-d", "background", *ABLE.values())]


class _DelegatedActionLLM(FlatLLM):
    """The parent delegates; the child asks to restart the api, which the policy holds for a person."""

    async def ainvoke(self, messages, **kw):
        last = str(messages[-1].content)
        if last == "fix the api":
            return AIMessage(content="", tool_calls=[DELEGATE])
        if last.startswith("Started the background run"):
            return AIMessage(content="Handed over.")
        if last.startswith("Background task handed over"):
            return AIMessage(content="", tool_calls=[RESTART])
        if last.startswith("Restarted"):
            return AIMessage(content="I restarted the api.")
        return AIMessage(content=f"Background: {last.split('Its answer:')[1].split('Carry on')[0].strip()}")


def test_an_action_a_delegated_run_holds_is_approved_on_its_thread_and_the_answer_reaches_the_parent(monkeypatch):
    """The web opens `bg:web-...` as a chat: a person approves there, and the parent conversation hears how it ended."""
    from langchain_core.tools import tool

    from agent import agent as agent_mod

    @tool
    async def restart_container(container: str) -> str:
        """Restart a container."""
        return f"Restarted `{container}`."

    monkeypatch.setitem(agent_mod._TOOLS_BY_NAME, "restart_container", restart_container)
    policy.POLICY_PATH.write_text('mode = "recommend"\n')
    _model(monkeypatch, _DelegatedActionLLM())

    async def ask():
        [e async for e in investigate.stream_investigation("fix the api", "web-h", **ABLE)]
        await _settle()

    async def approve():
        decided = [e async for e, _ in investigate.stream_investigation(
            None, "bg:web-h:1", decisions={"call-1": True}, by="op@example.com (operator)",
            actor="user:op@example.com", surface="web")]
        await _settle()
        return decided

    asyncio.run(ask())
    held = _transcript("web-h")[-1][1]
    assert "Waiting for the operator's approval" in held and "bg:web-h:1" in held
    decided = asyncio.run(approve())
    assert "error" not in decided
    assert _transcript("bg:web-h:1")[-1] == ("ai", "I restarted the api.")
    assert _transcript("web-h")[-1] == ("ai", "Background: I restarted the api.")
    assert [r["event"] for r in policy.audit_log("bg:web-h:1")] == ["asked", "approved", "started", "done"]


def test_delegate_refuses_while_halted_and_from_a_delegated_run():
    def call(thread):
        return asyncio.run(schedule.delegate.ainvoke({"task": "check loki"}, config={"configurable": {"thread_id": thread}}))

    assert call("bg:web-d:1") == "A delegated run cannot delegate again. Do the work here."
    policy.set_halt(True)
    assert call("web-d") == "The agent is halted, so nothing was delegated."


def test_a_stream_on_a_discord_thread_also_answers_in_that_channel(monkeypatch):
    _model(monkeypatch, FlatLLM("`loki` is back."))

    async def collect():
        return [e async for e in investigate.stream_investigation("is loki up?", "123456789012345678")]

    assert [name for name, _ in asyncio.run(collect())] == ["token", "done"]
    assert _posted() == [(123456789012345678, "", "`loki` is back.")]


def test_a_discord_message_on_a_thread_paused_for_approval_cuts_off_the_held_call(monkeypatch):
    """The held action never runs: it gets the cut-off result, and the new message is answered in the channel."""
    policy.POLICY_PATH.write_text('mode = "recommend"\n')  # every action waits for a person
    _model(monkeypatch, QueueLLM([AIMessage(content="", tool_calls=[RESTART]), AIMessage(content="It is back.")]))
    dm, who = "123456789012345678", {"actor": "user:discord:42", "surface": "discord-dm"}

    async def scenario():
        await supervisor.submit(_ask("restart the api"), thread_config(dm, **who))
        assert await conversations.awaiting_approval(dm) == ["call-1"]
        investigate.start("is it back?", dm, **who)  # what the bot sends for a DM
        await _settle()
        return await conversations.awaiting_approval(dm)

    assert asyncio.run(scenario()) == []
    assert _transcript(dm) == [
        ("human", "restart the api"), ("ai", ""), ("tool", runtime.NOT_RUN), ("human", "is it back?"), ("ai", "It is back."),
    ]
    assert [r["event"] for r in policy.audit_log(dm)] == ["asked", "superseded"]  # never approved, never run
    assert policy.held() == []  # so the Overview does not list it as waiting
    assert _posted() == [(int(dm), "", "It is back.")]


def test_a_client_that_opens_a_thread_follows_only_the_run_in_flight_from_its_start(monkeypatch):
    """Runs dropped from the queue, before the client came or while it follows, neither cut the start
    of the run in flight nor end the rejoin with their error."""
    _hung_docker_status(monkeypatch)
    _model(monkeypatch, QueueLLM([AIMessage(content="", tool_calls=[CALL])]))

    async def scenario():
        supervisor.submit(_ask("is the api up?"), thread_config("web-r"))
        await asyncio.sleep(0.2)  # in the tool call
        supervisor.submit(_ask("and now?"), thread_config("web-r")).cancel()
        await asyncio.sleep(0)  # dropped: its error and done are stored
        follow = supervisor.follow("web-r")
        assert (await anext(follow))[1] == "tool_call"
        supervisor.submit(_ask("still there?"), thread_config("web-r")).cancel()
        await asyncio.sleep(0.2)
        supervisor.cancel("web-r")  # the web's Stop
        return [event async for _, event, _ in follow]

    assert asyncio.run(scenario()) == ["error", "done"]


def test_a_thread_whose_run_only_waits_for_a_slot_is_not_called_running(monkeypatch):
    """The web trims the transcript after the last question while a run is in flight; a queued run's
    question is not in the transcript yet, so trimming then would hide the last finished answer."""
    monkeypatch.setattr(api.settings, "api_key", "")
    monkeypatch.setattr(runtime.settings, "max_concurrent_runs", 1)
    _model(monkeypatch, FlatLLM("all fine"))
    with TestClient(api.app) as client:
        client.post("/investigate", json={"question": "status?", "thread_id": "web-q"})
        _model(monkeypatch, SlowLLM())
        for thread in ("busy", "web-q"):
            client.post("/investigate", json={"question": "and now?", "thread_id": thread, "wait": False})
        assert client.get("/threads/busy").json()["running"] is True
        queued = client.get("/threads/web-q").json()
        assert queued["running"] is False and queued["messages"][-1]["content"] == "all fine"
        assert supervisor.follow("web-q") is None  # so GET /threads/web-q/stream answers 204


def test_an_incident_on_a_long_name_gets_a_thread_id_the_api_takes_back(monkeypatch, channels):
    _model(monkeypatch, SlowLLM())
    name = "node1/" + "very-long-container-name-" * 6

    async def scenario():
        monitor._changed("container", name, "up")
        monitor._transition("container", name, "down", lambda _: (True, "Container down", "Container down"))
        runtime.drain()
        (thread,) = supervisor.active
        traces.incident_outcome(name, "recovered")  # the up transition finds the same thread
        supervisor.cancel(thread)
        await _settle()
        return thread

    thread = asyncio.run(scenario())
    assert len(thread) == 100 and thread.startswith("incident:node1/very-long")
    api.Question(question="why?", thread_id=thread)  # 422 before: no ValidationError now
    with runtime._db() as db:
        assert db.execute("SELECT outcome FROM runs WHERE thread_id = ?", (thread,)).fetchone() == ("recovered",)
    # A run there that delegates gets a child id the web can open too.
    config = {"configurable": {"thread_id": thread, "run_id": "r"}}
    _model(monkeypatch, SlowLLM())

    async def delegated():
        answer = await schedule.delegate.ainvoke({"task": "check the disk"}, config=config)
        (child,) = supervisor.active
        supervisor.cancel(child)
        await _settle()
        return answer, child

    answer, child = asyncio.run(delegated())
    assert len(child) <= 100 and answer.startswith(f"Started the background run `{child}`")


def test_the_api_follows_a_thread_and_stops_its_run(monkeypatch):
    monkeypatch.setattr(api.settings, "api_key", "")
    _model(monkeypatch, SlowLLM())
    with TestClient(api.app) as client:
        assert client.get("/threads/t/stream").status_code == 204  # nothing in flight
        assert client.post("/investigate", json={"question": "status?", "thread_id": "t", "wait": False}).status_code == 200
        assert client.post("/investigate", json={"question": "status?", "wait": False}).status_code == 422
        assert client.delete("/threads/t/run").json() == {"thread_id": "t", "stopped": 1}
        frames = client.get("/threads/t/stream?after=0").text.strip().split("\n\n")
    assert [f.split("\n")[1] for f in frames] == ["event: error", "event: done"]
    assert all(f.startswith("id: ") for f in frames)


def test_stored_stream_events_are_scrubbed():
    """The thread stream replays them for a day, so they are scrubbed like the audit and the transcripts."""
    run = runtime.Run(None, {"configurable": {"thread_id": "t", "run_id": "r"}}, "interactive", None)
    key = "sk-" + "x" * 20  # built here: push protection rejects key-shaped literals
    runtime._append(run, "tool_call", {"id": "c", "name": "run_command", "args": {"text": f"use {key}"}})
    with runtime._db() as db:
        (data,) = db.execute("SELECT data FROM run_events").fetchone()
    assert key not in data and "[redacted]" in data


def test_a_runs_question_is_stored_scrubbed(monkeypatch):
    """``runs.message`` is kept for good and exported as an eval task, so it is scrubbed like the audit."""
    _model(monkeypatch, FlatLLM("ok"))
    asyncio.run(investigate.investigate("why can't able@example.com reach loki?", "t"))
    with runtime._db() as db:
        assert db.execute("SELECT message FROM runs").fetchall() == [("why can't [email] reach loki?",)]


def test_a_stream_that_cannot_start_says_why(monkeypatch):
    async def broken(*_a, **_kw):
        raise RuntimeError("memory database is locked")

    monkeypatch.setattr(investigate, "get_agent", broken)

    async def collect():
        return [e async for e in investigate.stream_investigation("status?", "web-e")]

    assert asyncio.run(collect()) == [
        ("error", {"message": "Investigation failed: memory database is locked"}), ("done", {"thread_id": "web-e"}),
    ]
