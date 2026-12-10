"""Tests for the run supervisor and the goal thread."""

import asyncio
import subprocess
import sys
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import tool

from agent import agent as agent_mod
from agent import api, policy, runtime
from agent.memory import thread_config
from agent.runtime import supervisor
from agent.workflows import conversations, investigate
from tests.conftest import FlatLLM, QueueLLM, RecordingLLM, SlowLLM, use_fake_llm

CALL = {"name": "docker_status", "args": {"container": "api"}, "id": "call-1", "type": "tool_call"}


def _ask(text):
    return {"messages": [HumanMessage(content=text)]}


def _model(monkeypatch, llm):
    monkeypatch.setattr(agent_mod, "_AGENT", None)  # the cached graph holds the previous model
    use_fake_llm(monkeypatch, llm)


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


def test_the_goal_thread_gets_the_fresh_and_previous_downtime(monkeypatch):
    seen: list[str] = []
    use_fake_llm(monkeypatch, RecordingLLM(seen, flat=True))
    events = [
        {"target": "loki", "kind": "container", "state": "down", "at": "2026-12-10 09:00:00"},
        {"target": "loki", "kind": "container", "state": "up", "at": "2026-12-10 09:45:00"},
        # A rule firing is not a service down: it stays out of the figure.
        {"target": "ssh-brute", "kind": "rule", "state": "down", "at": "2026-12-10 09:00:00"},
        {"target": "ssh-brute", "kind": "rule", "state": "up", "at": "2026-12-10 10:00:00"},
    ]
    monkeypatch.setattr(runtime, "events_since", lambda _cutoff: events)

    async def wake():
        await runtime.wake_goal()

    asyncio.run(wake())
    goal = runtime.GOAL_PATH.read_text()
    assert "Target:" in goal and "Latest downtime: 45 minutes over 7 days" in goal
    assert any("45 minutes. Previous reading: none yet." in s for s in seen)

    # The operator edits the target; the runtime keeps it and replaces only its own line.
    runtime.GOAL_PATH.write_text(goal.replace("at most 60 minutes", "zero minutes"))
    events[1]["at"] = "2026-12-10 09:30:00"
    asyncio.run(wake())
    goal = runtime.GOAL_PATH.read_text()
    assert "zero minutes" in goal and goal.count("Latest downtime:") == 1
    assert "Latest downtime: 30 minutes" in goal
    second = next(s for s in reversed(seen) if s.startswith("Goal check."))
    assert "zero minutes" in second and "30 minutes. Previous reading: 45 minutes." in second
    assert [t["thread_id"] for t in asyncio.run(conversations.list_threads())] == [runtime.GOAL_THREAD]


def test_the_bot_builds_no_agent():
    """Discord is a client of the API: nothing the bot imports builds the agent or opens its memory."""
    code = "import sys, agent.bot.client, agent.workflows.nl; sys.exit('agent.agent' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0
