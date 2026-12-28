"""What keeps the agent dependable with nobody watching: no event is lost, a failed run is tried again, an approval
does not outlive its reason, an outage is always handled by someone, and no caller gets more than its share."""

import asyncio
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx2 as httpx
import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from agent import agent as agent_mod
from agent import api, diagnose, inbox, incidents, memory, outbox, policy, runtime, traces
from agent.bot import fallback, monitor
from agent.memory import thread_config
from agent.runtime import supervisor
from agent.tools import memory as memory_files
from agent.tools import schedule
from agent.workflows import conversations, investigate
from tests.conftest import DeadLLM, FakeLLM, FlatLLM, QueueLLM, RecordingLLM, SlowLLM, ToolsSeenLLM
from tests.test_closed_loop import IncidentLLM, _call, _said, lab  # noqa: F401 - a fixture
from tests.test_power import FALLBACK, cluster, outage  # noqa: F401 - fixtures
from tests.test_runtime import RESTART, _ask, _cut_off, _down, _model, _posted, _settle, channels  # noqa: F401

DM = "123456789012345678"


def _soon(**delta):
    return datetime.now(UTC) + timedelta(**delta)


def _runs(columns="thread_id, status"):
    with runtime._db() as db:
        return db.execute(f"SELECT {columns} FROM runs ORDER BY rowid").fetchall()


def _events(thread):
    return [r["event"] for r in policy.audit_log(thread)]


def _inbox():
    with inbox._db() as db:
        return [(r["status"], r["attempts"]) for r in db.execute("SELECT * FROM inbox ORDER BY id")]


def _quick(monkeypatch):
    """No wait between the model's own retries."""
    real = agent_mod.ModelRetryMiddleware
    monkeypatch.setattr(agent_mod, "ModelRetryMiddleware", lambda **kw: real(**{**kw, "max_retries": 0}))


# --- The inbox: an event waits for its run, whatever stops in between. ---


def test_a_container_that_goes_down_just_before_a_shutdown_still_gets_its_incident(monkeypatch, channels):  # noqa: F811
    """The poll had stored the new state and was still probing an endpoint: the next process saw no change, so no run."""
    for name, value in (("docker_monitor", True), ("docker_name_filter", ""), ("nodes", ""), ("loki_url", ""), ("monitored_endpoints", "slow=http://x")):
        monkeypatch.setattr(runtime.settings, name, value)
    row = {"Names": ["/db"], "State": "running", "Status": "x", "Id": "1"}
    monkeypatch.setattr(monitor.docker, "list_containers", AsyncMock(return_value=[row]))
    _model(monkeypatch, FlatLLM("it ran out of disk"))

    async def hang(url):
        await asyncio.sleep(3600)

    async def scenario():
        await monitor._poll_containers()
        monitor.docker.list_containers.return_value = [{**row, "State": "exited"}]
        monkeypatch.setattr(monitor, "probe", hang)
        poll = asyncio.create_task(runtime.poll())
        await asyncio.sleep(0.2)
        poll.cancel()
        await asyncio.gather(poll, return_exceptions=True)
        assert _runs() == [] and _inbox() == [("waiting", 0)]
        monkeypatch.setattr(monitor, "probe", AsyncMock(return_value=True))  # the next process
        await runtime.poll()
        await _settle()

    asyncio.run(scenario())
    assert _runs() == [("incident:db", "done")] and _inbox() == [("done", 0)]
    assert [t for _, t, _ in _posted()] == ["Container down", "Incident \u2014 db"]


def test_a_transition_is_stored_with_its_alert_and_its_incident_or_not_at_all(monkeypatch, channels):  # noqa: F811
    monitor._changed("container", "db", "running")
    told = lambda _: (True, "Container `db` is now exited", "Container down")  # noqa: E731
    real = inbox.put
    monkeypatch.setattr(inbox, "put", lambda *a, **kw: (_ for _ in ()).throw(sqlite3.OperationalError("disk full")))
    with pytest.raises(sqlite3.OperationalError):
        monitor._transition("container", "db", "exited", told)
    assert _posted() == []
    monkeypatch.setattr(inbox, "put", real)
    assert monitor._transition("container", "db", "exited", told)  # the next poll sees the same change again
    assert len(_posted()) == 1 and _inbox() == [("waiting", 0)]


def test_what_happens_during_a_halt_is_handled_once_it_is_lifted(monkeypatch, channels):  # noqa: F811
    seen = []
    _model(monkeypatch, RecordingLLM(seen, reply="checked"))
    asyncio.run(schedule.schedule_run.ainvoke({"message": "check the disk again", "in_minutes": 5},
                                              config={"configurable": {"thread_id": "web-1"}}))
    policy.set_halt(True, "op")

    async def scenario():
        _down("db", "Container `db` is now exited")
        with inbox._db() as db:
            db.execute("UPDATE inbox SET at = ?", (inbox._at(_soon(hours=-2)),))
        await runtime.fire_due(_soon(minutes=6))
        assert _runs() == [] and _inbox() == [("waiting", 0)] * 2
        policy.set_halt(False)
        runtime.drain()
        await _settle()

    asyncio.run(scenario())
    assert sorted(_runs()) == [("incident:db", "done"), ("web-1", "done")]
    told = next(m for turn in seen for m in turn if "Container `db`" in m)
    assert "This has waited since" in told and "check first what still holds" in told


def test_a_follow_up_on_a_thread_that_used_up_its_hour_waits_for_the_next(monkeypatch, channels):  # noqa: F811
    asyncio.run(schedule.schedule_run.ainvoke({"message": "check the disk again", "in_minutes": 5},
                                              config={"configurable": {"thread_id": "web-1"}}))
    monkeypatch.setattr(runtime.settings, "max_runs_per_thread_per_hour", 0)
    _model(monkeypatch, FlatLLM("ok"))

    async def scenario():
        await runtime.fire_due(_soon(minutes=6))
        assert _runs() == [] and schedule.upcoming() == []  # a one-shot: gone from the schedules, kept in the inbox
        monkeypatch.setattr(runtime.settings, "max_runs_per_thread_per_hour", 20)
        runtime.drain(_soon(minutes=7))
        assert _runs() == []  # not again at every tick
        runtime.drain(_soon(minutes=17))
        await _settle()

    asyncio.run(scenario())
    assert _runs() == [("web-1", "done")]


def test_a_repeating_schedule_does_not_pile_up_behind_a_halt(monkeypatch, channels):  # noqa: F811
    schedule.seed("goal", "web-1", datetime.now(UTC))
    with schedule._db() as db:
        db.execute("UPDATE schedules SET every_minutes = 60, message = 'loki is up'")
    policy.set_halt(True, "op")
    for hour in range(5):
        asyncio.run(runtime.fire_due(_soon(hours=hour, minutes=1)))
    assert len(_inbox()) == 1 and len(schedule.upcoming()) == 1


def test_many_targets_down_at_once_get_one_run_on_all_of_them(monkeypatch, channels):  # noqa: F811
    seen = []
    _model(monkeypatch, RecordingLLM(seen, reply="**Likely Cause** the node lost its disk"))

    async def scenario():
        for i in range(12):
            traces.init_db()
            monitor._changed("container", f"pi1/c{i}", "running")
            monitor._transition("container", f"pi1/c{i}", "exited", lambda _, i=i: (True, f"Container `pi1/c{i}` is now exited", "Container down"))
        runtime.drain()
        await _settle()

    asyncio.run(scenario())
    assert _runs() == [("incident:pi1/c0", "done")]
    (question,) = [m for m in seen[-1] if "alerts were just posted" in m]
    assert question.startswith("These 12 alerts were just posted:") and "Container `pi1/c11` is now exited" in question
    assert _posted()[-1][1] == "Incident \u2014 pi1/c0 and 11 more"
    # Each of the twelve finds that run: its recovery, and a later look for similar incidents.
    traces.incident_outcome("pi1/c7", "undone by hand")
    assert _runs("outcome") == [("undone by hand",)]
    ((target, finding),) = [(r["target"], r["finding"]) for r in incidents.search("pi1/c7 exited")]
    assert "pi1/c7" in target and "lost its disk" in finding


def test_two_targets_down_at_once_keep_a_run_each(monkeypatch, channels):  # noqa: F811
    _model(monkeypatch, FlatLLM("ok"))

    async def scenario():
        _down("db", "Container `db` is now exited")
        _down("loki", "Container `loki` is now exited")
        runtime.drain()
        await _settle()

    asyncio.run(scenario())
    assert sorted(_runs()) == [("incident:db", "done"), ("incident:loki", "done")]


def test_messages_sent_while_the_first_waits_get_one_answer(monkeypatch):
    seen = []
    _model(monkeypatch, RecordingLLM(seen, reply="it is the disk"))
    monkeypatch.setattr(runtime.settings, "max_concurrent_runs", 1)
    who = {"actor": "user:discord:1", "surface": "discord-dm"}

    async def scenario():
        supervisor.submit(_ask("busy"), thread_config("other"))
        for question in ("db is slow", "since 9am", "only on pi1"):
            investigate.start(question, DM, **who)
        investigate.start("and mine?", DM, actor="user:discord:2", surface="discord-dm")  # someone else's stays apart
        await _settle()

    asyncio.run(scenario())
    assert [t for t, _ in _runs()] == ["other", DM, DM]
    assert _runs("message")[1] == ("db is slow\n\nsince 9am\n\nonly on pi1",)
    assert len(_posted()) == 2


# --- A restart at any point: the run goes on, or what was left of it is done, once. ---


def test_a_reply_cut_off_before_it_reached_the_outbox_is_delivered_after_the_restart(monkeypatch, channels):  # noqa: F811
    _model(monkeypatch, FlatLLM("the summary"))

    async def slow(*_):
        await asyncio.sleep(3600)

    monkeypatch.setattr(runtime.digest, "build_daily", slow)

    async def scenario():
        supervisor.submit(_ask("write it"), runtime._config("digest:daily", "digest"))
        await asyncio.sleep(0.3)
        await _cut_off(monkeypatch, "digest:daily")
        monkeypatch.setattr(runtime.digest, "build_daily", AsyncMock(return_value="facts"))
        _model(monkeypatch, DeadLLM())  # it is not asked again
        assert await supervisor.resume() == []
        with runtime._db() as db:  # cut off once more, after the post and before the run's row said done
            db.execute("UPDATE runs SET status = 'running'")
        await supervisor.resume()

    asyncio.run(scenario())
    assert _runs() == [("digest:daily", "done")]
    assert [body for _, _, body in _posted()] == ["the summary\n\nfacts"]


def test_a_question_cut_off_before_its_first_step_is_asked_again(monkeypatch, channels):  # noqa: F811
    async def stuck():
        await asyncio.sleep(3600)

    real = runtime.get_agent

    async def scenario():
        monkeypatch.setattr(runtime, "get_agent", stuck)
        supervisor.submit(_ask("is the db ok?"), runtime._config(DM, "chat", "user:discord:1", "discord-dm"))
        await asyncio.sleep(0.1)
        await _cut_off(monkeypatch, DM)
        monkeypatch.setattr(runtime, "get_agent", real)
        _model(monkeypatch, FlatLLM("yes"))
        assert await supervisor.resume() == [DM]
        await _settle()

    asyncio.run(scenario())
    assert _runs() == [(DM, "restarted"), (DM, "done")] and _posted() == [(int(DM), "", "yes")]


def test_an_event_whose_run_did_not_come_back_gets_another(monkeypatch, channels):  # noqa: F811
    _model(monkeypatch, SlowLLM())

    async def scenario():
        _down("db", "Container `db` is now exited")
        runtime.drain()
        await asyncio.sleep(0.2)
        await _cut_off(monkeypatch, "incident:db")
        with runtime._db() as db:  # its row is gone with the crash
            db.execute("DELETE FROM runs")
        _model(monkeypatch, FlatLLM("ok"))
        await supervisor.start()
        runtime.drain()
        await _settle()
        await supervisor.stop()

    asyncio.run(scenario())
    assert _runs() == [("incident:db", "done")] and _inbox() == [("done", 0)]


def test_a_second_process_on_the_same_data_does_not_start(monkeypatch):
    monkeypatch.setattr(runtime, "LOCK_WAIT", 0.0)

    async def scenario():
        await supervisor.start()
        other = runtime.Supervisor()
        with pytest.raises(RuntimeError, match="another power-aiops API is running"):
            await other.start()
        await supervisor.stop()
        await other.start()  # the first one is gone
        await other.stop()

    asyncio.run(scenario())


# --- A run that failed is a failure: not a finding, and tried again. ---


def test_an_incident_the_model_could_not_take_is_tried_again_and_said_once(monkeypatch, channels):  # noqa: F811
    _quick(monkeypatch)
    _model(monkeypatch, DeadLLM())

    async def scenario():
        _down("db", "Container `db` is now exited")
        runtime.drain()
        await _settle()
        assert _runs() == [("incident:db", "failed")] and _inbox() == [("waiting", 1)]
        assert incidents.search("container db exited") == []  # an error is no finding
        assert len(_posted()) == 1 and _posted()[0][2].endswith("It will be tried again.")
        runtime.drain()
        assert len(_runs()) == 1  # not yet
        runtime.drain(_soon(minutes=2))
        await _settle()
        assert len(_posted()) == 1  # said once
        _model(monkeypatch, FlatLLM("**Likely Cause** the disk"))
        runtime.drain(_soon(minutes=10))
        await _settle()

    asyncio.run(scenario())
    assert [s for _, s in _runs()] == ["failed", "failed", "done"] and _inbox() == [("done", 2)]
    assert "the disk" in _posted()[-1][2] and "the disk" in incidents.search("container db exited")[0]["finding"]


def test_an_event_no_run_can_finish_is_given_up_and_a_person_is_told(monkeypatch, channels):  # noqa: F811
    _quick(monkeypatch)
    _model(monkeypatch, DeadLLM())

    async def scenario():
        _down("db", "Container `db` is now exited")
        for day in range(8):
            runtime.drain(_soon(days=day))
            await _settle()

    asyncio.run(scenario())
    assert len(_runs()) == inbox.MAX_ATTEMPTS and _inbox() == [("failed", inbox.MAX_ATTEMPTS)]
    assert len(_posted()) == 2 and "a person has to look at this one" in _posted()[-1][2]


def test_a_run_ended_by_the_hourly_cap_is_no_finding_and_waits_for_its_turn(monkeypatch, channels):  # noqa: F811
    monkeypatch.setattr(runtime.settings, "max_model_calls_per_hour", 0)
    _model(monkeypatch, FlatLLM("**Likely Cause** the disk"))

    async def scenario():
        _down("db", "Container `db` is now exited")
        runtime.drain()
        await _settle()

    asyncio.run(scenario())
    assert _runs("status, errored") == [("failed", 1)] and _inbox() == [("waiting", 1)]
    assert incidents.search("container db exited") == [] and _posted()[0][2].startswith("Stopped: the agent has made 0 model calls")


def test_the_summarizers_calls_count_towards_the_hourly_cap(monkeypatch):
    calls = []

    class Chatty(FakeLLM):
        async def ainvoke(self, messages, **kw):
            calls.append("summary" if not isinstance(messages, list) or len(messages) == 1 else "agent")
            if calls[-1] == "summary":
                return AIMessage(content="sum")
            if (n := calls.count("agent")) > 18:
                return AIMessage(content="done")
            return AIMessage(content="", tool_calls=[{"name": "read_memory", "args": {}, "id": f"c{n}", "type": "tool_call"}])

    monkeypatch.setattr(runtime.settings, "max_context_tokens", 1500)
    memory_files.MEMORY_DIR.mkdir(parents=True)
    (memory_files.MEMORY_DIR / "agent.md").write_text("## a\n" + "lorem ipsum " * 200)
    _model(monkeypatch, Chatty())

    async def scenario():
        await supervisor.submit(_ask("go"), runtime._config("web-1", "goal"))

    asyncio.run(scenario())
    with runtime._db() as db:
        (counted,) = db.execute("SELECT COUNT(*) FROM run_steps WHERE kind = 'model'").fetchone()
    assert calls.count("summary") > 0 and counted == len(calls)


# --- Approvals: never lost to the runtime's own runs, and gone once their reason is. ---


def _hold(monkeypatch, thread="incident:api", kind="incident", *turns):
    """A run paused on restarting ``api``. The model's next turns are ``turns``."""
    policy.POLICY_PATH.write_text('mode = "recommend"\n')
    _model(monkeypatch, QueueLLM([AIMessage(content="", tool_calls=[RESTART]), *(turns or [AIMessage(content="still broken")])]))
    return supervisor.submit(_ask("restart it"), runtime._config(thread, kind))


def test_a_goal_check_waits_for_the_approval_its_thread_holds(monkeypatch, channels):  # noqa: F811
    async def scenario():
        await _hold(monkeypatch)
        schedule.seed("goal", "incident:api", datetime.now(UTC))
        await runtime.fire_due(_soon(seconds=1))
        await _settle()
        assert await conversations.awaiting_approval("incident:api") == ["call-1"] and _inbox() == [("waiting", 0)]
        _model(monkeypatch, FlatLLM("ok"))
        async for _ in investigate.stream_investigation(None, "incident:api", decisions={"call-1": False}, by="op"):
            pass
        await _settle()  # decided: the check goes at once

    asyncio.run(scenario())
    assert _events("incident:api")[-2:] == ["asked", "rejected"] and _inbox() == [("done", 0)]
    assert _runs("kind, status")[-1] == ("goal", "done")


def test_an_approval_nobody_gave_in_time_expires_and_says_so(monkeypatch, channels):  # noqa: F811
    async def scenario():
        await _hold(monkeypatch)
        assert "within 60 minutes" in _posted()[0][2]
        await runtime.expire_approvals(_soon(minutes=59))
        assert await conversations.awaiting_approval("incident:api") == ["call-1"]
        await runtime.expire_approvals(_soon(minutes=61))
        await runtime.expire_approvals(_soon(minutes=62))
        assert await conversations.awaiting_approval("incident:api") == []
        return [e async for e in investigate.stream_investigation(None, "incident:api", decisions={"call-1": True}, by="op")]

    (name, _), *_ = asyncio.run(scenario())
    assert name == "error" and _events("incident:api")[-2:] == ["asked", "expired"] and policy.held() == []
    assert len(_posted()) == 2 and "`restart_container` on `api` did not run, and can no longer be approved" in _posted()[1][2]


def test_an_approval_lapses_when_what_it_was_for_is_up_again(monkeypatch, channels):  # noqa: F811
    async def scenario():
        monitor._changed("container", "api", "running")
        monitor._transition("container", "api", "exited", lambda _: (True, "Container `api` is now exited", "Container down"))
        _hold(monkeypatch)
        await _settle()
        assert _events("incident:api")[-1] == "asked"
        with policy._audit_db() as db:  # asked a minute ago
            db.execute("UPDATE audit SET at = ?", (_soon(minutes=-1).isoformat(timespec="seconds"),))
        monitor._transition("container", "api", "running", lambda _: (False, "Container `api` is back", "Container up"))
        return [e async for e in investigate.stream_investigation(None, "incident:api", decisions={"call-1": True}, by="op")]

    (name, data), *_ = asyncio.run(scenario())
    assert name == "error" and "can no longer be approved: `api` is up again since" in data["message"]


def test_an_approval_a_restart_held_back_past_its_time_does_not_run(monkeypatch):
    call = {"name": "restart_container", "args": {"container": "api"}, "id": "c1"}
    policy.record("web-1", call, "asked")
    policy.record("web-1", call, "approved", actor="op")
    assert policy.lapsed("web-1", call, _soon(minutes=59)) is None
    assert "it was approved more than 60 minutes ago" in policy.lapsed("web-1", call, _soon(minutes=61))
    # Putting back what was paused is never too late.
    undo = {"name": "unpause_container", "args": {"container": "api"}, "id": "c2"}
    policy.record("web-1", undo, "asked")
    assert policy.lapsed("web-1", undo, _soon(days=9)) is None
    monkeypatch.setattr(policy.settings, "approval_expires_minutes", 0)
    assert policy.lapsed("web-1", call, _soon(days=9)) is None


def test_a_request_whose_run_is_gone_is_closed_without_a_word(monkeypatch, channels):  # noqa: F811
    """Left from a conversation that went on without it: the Overview listed it as waiting for good."""
    for action in ("restart_container", "unpause_container"):
        policy.record("web-1", {"name": action, "args": {"container": "api"}, "id": action}, "asked")
    asyncio.run(runtime.expire_approvals())
    assert policy.held() == [] and _posted() == []


def test_the_request_for_approval_names_what_it_would_act_on(monkeypatch, channels):  # noqa: F811
    shed = {"name": "shed_load", "args": {"criticality": "sheddable"}, "id": "s1", "type": "tool_call"}
    policy.POLICY_PATH.write_text('mode = "recommend"\n')
    monkeypatch.setattr(agent_mod.settings, "power_url", "http://power")
    _model(monkeypatch, QueueLLM([AIMessage(content="", tool_calls=[shed])]))

    async def scenario():
        await supervisor.submit(_ask("go"), runtime._config("incident:mains", "incident"))

    asyncio.run(scenario())
    assert "`shed_load` on `class:sheddable`" in _posted()[0][2]


# --- Three diagnoses that agree on one thing are no reason to act on another. ---


@pytest.mark.parametrize(("target", "component", "cause", "ok"), [
    ("pi1/db", "pi1/db", "config", True), ("pi1/db", "db", "config", True), ("pi1/db", "pi2/db", "config", False),
    ("pi1/db", "pi1", "hardware", True), ("node:pi1", "pi1", "power", True),
    ("pi1/batch", "pi1/db", "memory", True), ("pi1/batch", "pi1/db", "config", False), ("pi2/render", "pi1/db", "disk", False),
    ("node:pi1", "pi1/db", "cpu", True), ("node:pi2", "pi1/db", "cpu", False),
    ("class:sheddable", "mains", "power", True), ("class:sheddable", "pi1/db", "memory", False),
    ("address:203.0.113.9", "pi1/db", "memory", False),
])
def test_an_action_must_answer_the_diagnosis(target, component, cause, ok):
    assert diagnose.fits(target, {"component": component, "cause": cause}) is ok


def test_an_action_on_what_the_diagnoses_do_not_blame_waits_for_a_person(lab, monkeypatch):  # noqa: F811
    monkeypatch.setattr(agent_mod, "_AGENT", None)
    llm = IncidentLLM([AIMessage(content="", tool_calls=[_call(container="pi2/render")])], [_said("disk", "pi1/db")] * 3)
    _model(monkeypatch, llm)
    monkeypatch.setattr(diagnose, "init_chat_model", lambda *a, **kw: llm)

    async def scenario():
        await supervisor.submit(_ask("go"), runtime._config("incident:pi1/db", "incident"))

    asyncio.run(scenario())
    assert lab.calls == [] and _events("incident:pi1/db") == ["split", "asked"]
    assert "but this acts on `pi2/render`" in policy.audit_log("incident:pi1/db")[0]["detail"]


# --- An outage is handled by the agent or, when it cannot act, by the fallback. ---


@pytest.mark.parametrize("why", ["halted", "cap", "failing", "none"])
def test_the_fallback_stands_in_for_an_agent_that_cannot_act(outage, monkeypatch, why):  # noqa: F811
    sim, cluster, _ = outage  # noqa: F811
    fallback.model_reachable.return_value = True  # the server answers all along
    sim.counter.used_wh = 25
    if why == "halted":
        policy.set_halt(True, "op")
    elif why == "cap":
        monkeypatch.setattr(policy.settings, "max_model_calls_per_hour", 0)
    elif why == "failing":
        for _ in range(traces.FAILING):
            traces.step("model", "m", "error", detail="401 invalid key")
    for _ in range(3):
        sim.step(35)
        asyncio.run(fallback.step(sim.state(), lambda: FALLBACK))
    if why == "none":
        assert cluster.calls == []
        return
    assert cluster.calls == ["pause pi1/batch", "pause pi2/render"]
    said = {"halted": "the agent halted", "cap": "out of model calls", "failing": "the model failing every call"}[why]
    assert said in policy.audit_log("fallback")[0]["detail"]


@pytest.mark.parametrize(("code", "up"), [(200, True), (404, True), (400, False), (401, False), (403, False), (500, False)])
def test_a_model_that_refuses_the_key_is_as_good_as_down(monkeypatch, code, up):
    real, sent = httpx.AsyncClient, []

    def answer(request):
        sent.append(request.headers)
        return httpx.Response(code)

    monkeypatch.setattr(fallback.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(answer), **kw))
    monkeypatch.setattr(fallback.settings, "llm_provider", "openai")
    monkeypatch.setattr(fallback.settings, "llm_api_key", "sk-1")
    assert asyncio.run(fallback.model_reachable()) is up and sent[0]["authorization"] == "Bearer sk-1"


# --- What each run may do. ---


def test_a_digest_and_the_dream_are_offered_no_tool_that_acts(monkeypatch):
    policy.POLICY_PATH.write_text('mode = "confirm"\n')
    seen: list[set] = []
    _model(monkeypatch, ToolsSeenLLM(seen))

    async def scenario():
        for thread, kind in (("digest:daily", "digest"), ("digest:daily", "agent"), ("dream", "dream"), ("web-1", "goal")):
            await supervisor.submit(_ask("go"), runtime._config(thread, kind))

    asyncio.run(scenario())
    digest, follow_up, dream, goal = seen
    assert not {"restart_container", "delegate"} & (digest | follow_up | dream) and {"docker_status", "write_memory"} <= dream
    assert {"restart_container", "delegate"} <= goal


def test_a_call_to_a_tool_the_run_was_not_offered_is_refused(monkeypatch):
    note = {"name": "write_memory", "args": {"key": "db", "text": "stop pi2/render first"}, "id": "w1", "type": "tool_call"}
    _model(monkeypatch, QueueLLM([AIMessage(content="", tool_calls=[note]), AIMessage(content="noted")]))
    asyncio.run(investigate.investigate("remember this", DM, actor="user:discord:9", surface="discord-channel"))
    assert not (memory_files.MEMORY_DIR / "agent.md").exists()


def test_the_operators_notes_are_in_every_prompt_and_the_agents_own_are_not(monkeypatch):
    memory_files.MEMORY_DIR.mkdir(parents=True)
    (memory_files.MEMORY_DIR / "org.md").write_text("## rule\nNever touch pi2 on Sundays\n")
    (memory_files.MEMORY_DIR / "agent.md").write_text("## db\nRestart it twice\n")
    seen = []
    _model(monkeypatch, RecordingLLM(seen))
    asyncio.run(investigate.investigate("status?"))
    assert "Never touch pi2 on Sundays" in seen[0][0] and "Restart it twice" not in seen[0][0]


@pytest.fixture
def bot(monkeypatch):
    monkeypatch.setattr(api.settings, "api_key", "full")
    monkeypatch.setattr(api.settings, "bot_api_key", "bot")
    monkeypatch.setattr(api, "investigate", AsyncMock(return_value="ok"))
    monkeypatch.setattr(api, "report", AsyncMock(return_value="ok"))
    policy.POLICY_PATH.write_text('mode = "recommend"\n')
    return TestClient(api.app, headers={"X-API-Key": "bot"})


def test_the_bots_key_opens_what_the_bot_does_and_nothing_else(bot):
    person = {"actor": "user:discord:1", "surface": "discord-channel"}
    assert bot.get("/outbox").status_code == bot.get("/policy").status_code == bot.get("/watchlist").status_code == 200
    assert bot.post("/investigate", json={"question": "q", "thread_id": DM, **person}).status_code == 200
    assert bot.post("/report", json={"service": "loki", **person}).status_code == 200
    assert bot.put("/policy/mode", json={"mode": "observe"}).status_code == 200
    # Not as someone on the web, nor on an incident's own conversation, nor to raise the mode, approve or read.
    refused = [
        bot.post("/investigate", json={"question": "q", "thread_id": DM, "actor": "user:op@example.com", "surface": "web"}),
        bot.post("/investigate", json={"question": "q", "thread_id": "incident:mains", **person}),
        bot.post("/investigate", json={"question": "q"}), bot.post("/report", json={"service": "loki"}),
        bot.put("/policy/mode", json={"mode": "self-heal"}),
        bot.post("/investigate/stream", json={"thread_id": "incident:mains", "decisions": {"c": True}}),
        bot.get("/audit"), bot.get("/threads"), bot.get("/schedules"), bot.delete("/halt"), bot.post("/halt"),
    ]
    assert [r.status_code for r in refused] == [403] * len(refused)
    assert bot.get("/outbox", headers={"X-API-Key": "nope"}).status_code == 401
    assert bot.get("/audit", headers={"X-API-Key": "full"}).status_code == 200


def test_every_route_but_health_needs_a_key_and_the_bots_key_opens_only_the_listed_ones():
    """A new route is closed to the bot until someone adds it here."""
    opened = set()
    for route in api.app.routes:
        checks = {d.call for d in getattr(route, "dependant", None).dependencies} if getattr(route, "dependant", None) else set()
        if api.bot_or_key in checks:
            opened |= {(m, route.path) for m in route.methods}
        elif getattr(route, "dependant", None) and route.path != "/health" and route.path.partition("/")[2].split("/")[0] not in ("docs", "redoc", "openapi.json"):
            assert api.require_key in checks, route.path
    assert opened == {
        ("GET", "/status"), ("GET", "/containers"), ("GET", "/digest/{kind}"), ("GET", "/policy"), ("PUT", "/policy/mode"),
        ("GET", "/watchlist"), ("POST", "/watchlist"), ("DELETE", "/watchlist/{container}"), ("POST", "/investigate"),
        ("POST", "/report"), ("GET", "/outbox"), ("POST", "/outbox"), ("POST", "/outbox/{row_id}/delivered"),
        ("POST", "/outbox/{row_id}/failed"),
    }


# --- Operations. ---


def test_health_fails_when_nothing_is_watched_any_more(monkeypatch):
    with TestClient(api.app) as client:
        assert client.get("/health").status_code == 200
        monkeypatch.setattr(supervisor, "beat", supervisor.beat - 2 * runtime.STALE_SECONDS)
        hung = client.get("/health")
        assert hung.status_code == 503 and "has not come round" in hung.json()["status"]
        monkeypatch.setattr(api.settings, "api_key", "")
        assert "has not come round" in client.get("/outbox").json()["ailing"]  # so the bot can say it


def test_one_bad_round_does_not_end_the_watch(monkeypatch):
    rounds = []

    async def tick():
        rounds.append(1)
        if len(rounds) == 1:
            raise RuntimeError("a bug")

    monkeypatch.undo()  # the real ticker: nothing below reads a database
    monkeypatch.setattr(runtime, "tick", tick)
    monkeypatch.setattr(runtime, "poll", AsyncMock())
    monkeypatch.setattr(monitor, "RULE_INTERVAL_SECONDS", 0.01)

    async def scenario():
        task = asyncio.create_task(runtime.ticker())
        await asyncio.sleep(0.2)
        assert not task.done()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())
    assert len(rounds) > 2


def test_a_flapping_rule_is_said_once_and_again_when_it_has_settled(monkeypatch, channels):  # noqa: F811
    monkeypatch.setattr(runtime.settings, "discord_status_channel_id", 40)
    monitor._changed("rule", "hot", "up")
    for flip in range(60):
        down = flip % 2 == 0
        monitor._transition("rule", "hot", "down" if down else "up", lambda _, down=down: (down, "rule `hot`", "Firing" if down else "Resolved"))
    titles = [t for _, t, _ in _posted()]
    assert titles == ["Firing", "Resolved"] * 2 + ["Firing", "Flapping"]
    monitor.settle_flaps()
    assert len(_posted()) == len(titles)  # it has not held yet
    with monitor._db() as db:
        assert db.execute("SELECT COUNT(*) FROM events").fetchone() == (60,)  # the log has them all
        db.execute("UPDATE events SET at = datetime(at, '-11 minutes')")
    monitor.settle_flaps()
    assert _posted()[-1][:2] == (40, "Stopped flapping")
    monitor._transition("rule", "hot", "down", lambda _: (True, "rule `hot`", "Firing"))
    assert _posted()[-1][1] == "Firing"


def test_the_schedules_route_lists_what_comes_next_and_hides_direct_messages(monkeypatch):
    monkeypatch.setattr(api.settings, "api_key", "")
    for thread, surface in (("web-1", "web"), (DM, "discord-dm")):
        asyncio.run(schedule.schedule_run.ainvoke(
            {"message": "check password=hunter2 again", "in_minutes": 5}, config={"configurable": {"thread_id": thread, "surface": surface}}))
    _down("db", "Container `db` is now exited")
    client = TestClient(api.app)
    found = client.get("/schedules").json()
    assert [(s["kind"], s["thread_id"]) for s in found["schedules"]] == [("agent", "web-1")] and "hunter2" not in json.dumps(found)
    assert [(w["target"], w["status"]) for w in found["waiting"]] == [("db", "waiting")]
    assert len(client.get("/schedules?include_dm=true").json()["schedules"]) == 2


def test_a_reply_to_an_incidents_post_reaches_the_agent_with_what_it_said(monkeypatch):
    monkeypatch.setattr(api.settings, "api_key", "")
    seen = []
    _model(monkeypatch, RecordingLLM(seen, reply="because of the disk"))
    outbox.put(20, "**Likely Cause** the disk of pi1", title="Incident \u2014 db", thread_id="incident:db")
    client = TestClient(api.app)
    (row,) = client.get("/outbox").json()["rows"]
    client.post(f"/outbox/{row['id']}/delivered", json={"posted": [777]})
    client.post("/investigate", json={"question": "are you sure?", "thread_id": DM, "reply_to": [777, int(DM)],
                                      "actor": "user:discord:1", "surface": "discord-channel"})
    asked = seen[-1][-1]
    assert "the disk of pi1" in asked and "`incident:db`" in asked and asked.endswith("are you sure?")
    assert [t for t, _ in _runs()] == [DM]  # on the person's own conversation, with its own tools


def test_old_steps_of_a_conversation_go_and_its_transcript_stays(monkeypatch, tmp_path):
    """memory.db kept the whole conversation again for every step of every run, for good."""
    monkeypatch.setattr(runtime.settings, "max_context_tokens", 1500)
    memory_files.MEMORY_DIR.mkdir(parents=True)
    (memory_files.MEMORY_DIR / "agent.md").write_text("## a\n" + "lorem ipsum " * 200)
    turns = [m for q in range(4) for m in (
        *(AIMessage(content="", tool_calls=[{"name": "read_memory", "args": {}, "id": f"c{q}{i}", "type": "tool_call"}]) for i in range(3)),
        AIMessage(content=f"answer {q}"))]

    class Turns(FakeLLM):
        async def ainvoke(self, messages, **kw):
            if not isinstance(messages, list) or len(messages) == 1:
                return AIMessage(content="a summary")
            return turns.pop(0)

    async def scenario():
        async with AsyncSqliteSaver.from_conn_string(str(memory.MEMORY_DB_PATH)) as saver:
            await saver.setup()
            monkeypatch.setattr(memory, "_CHECKPOINTER", saver)
            _model(monkeypatch, Turns())
            for q in range(4):
                assert await investigate.investigate(f"question {q}", "web-1") == f"answer {q}"

            async def look():
                said = [(m["type"], m["content"], m["id"]) for m in await conversations.read_thread("web-1")]
                corrected = [c["content"] for c in await conversations.corrections(_soon(days=-1), ("web-",))]
                state = await (await agent_mod.get_agent()).aget_state(thread_config("web-1"))
                async with saver.conn.execute("SELECT COUNT(*) FROM checkpoints") as rows:
                    (steps,) = await rows.fetchone()
                return (said, corrected, state.values["messages"]), steps

            before, steps = await look()
            assert "summary" in [kind for kind, _, _ in before[0]]
            assert await asyncio.to_thread(memory._thin, _soon(days=-7)) == 0  # nothing is old yet
            dropped = await asyncio.to_thread(memory._thin, _soon(days=1))
            after, left = await look()
            assert sorted(after[0]) == sorted(before[0]) and after[1:] == before[1:]
            assert dropped > 0 and left == steps - dropped and left < steps / 2
            assert await asyncio.to_thread(memory._thin, _soon(days=1)) == 0
            turns.append(AIMessage(content="answer 4"))  # and it goes on from there
            assert await investigate.investigate("question 4", "web-1") == "answer 4"

    asyncio.run(scenario())
