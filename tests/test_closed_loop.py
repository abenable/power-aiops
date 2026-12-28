"""Before and after an action the agent chose itself: three diagnoses that must agree, the check that it worked,
its undo if it did not, and the record of past incidents."""

import asyncio
import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from agent import agent as agent_mod
from agent import diagnose, incidents, outbox, policy, runtime, traces, verify
from agent.config.settings import settings
from agent.tools import actions
from agent.tools.memory import search_incidents
from agent.watchlist.repository import record_event
from agent.workflows import investigate
from tests.conftest import FakeLLM, use_fake_llm
from tests.test_power import SHIPPED, cluster  # noqa: F401 - the fake cluster

API = "incident:pi1/db"


def _said(cause="memory", component="pi1/db"):
    return json.dumps({"component": component, "cause": cause, "why": "it was OOM-killed"})


class IncidentLLM(FakeLLM):
    """The agent's own turns from one queue, and the diagnoses, told apart by their prompt, from another."""

    def __init__(self, turns, diagnoses=()):
        self.turns, self.diagnoses, self.evidence = list(turns), list(diagnoses), []

    async def ainvoke(self, messages, **kw):
        if isinstance(messages[0], SystemMessage) and "root cause of one incident" in messages[0].content:
            self.evidence.append(messages[1].content)
            answer = self.diagnoses.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return AIMessage(content=answer)
        return self.turns.pop(0)


def _call(name="pause_container", call_id="c1", **args):
    return {"name": name, "args": args or {"container": "pi1/batch"}, "id": call_id, "type": "tool_call"}


@pytest.fixture
def lab(cluster, monkeypatch):  # noqa: F811
    for name, value in (("discord_alert_channel_id", 30), ("discord_status_channel_id", 40),
                        ("discord_incident_channel_id", 20)):
        monkeypatch.setattr(settings, name, value)

    def mode(name):
        policy.POLICY_PATH.write_text(SHIPPED.replace('\nmode = "recommend"\n', f'\nmode = "{name}"\n', 1))

    cluster.mode = mode
    mode("confirm")
    return cluster


def _model(monkeypatch, *turns, diagnoses=()):
    monkeypatch.setattr(agent_mod, "_AGENT", None)
    llm = use_fake_llm(monkeypatch, IncidentLLM(turns, diagnoses))
    monkeypatch.setattr(diagnose, "init_chat_model", lambda *a, **kw: llm)
    return llm


def _incident(message="This alert was just posted:\n\nContainer `pi1/db` is down\n\nDecide whether", thread=API):
    async def go():
        await runtime.supervisor.submit({"messages": [HumanMessage(content=message)]}, runtime._config(thread, "incident"))

    asyncio.run(go())


def _acts(monkeypatch, *calls, diagnoses, **kw):
    llm = _model(monkeypatch, AIMessage(content="", tool_calls=list(calls or [_call()])),
                 AIMessage(content="**Likely Cause** memory\n**Recommended Action** none"), diagnoses=diagnoses)
    _incident(**kw)
    return llm


def _events(thread=API):
    return [r["event"] for r in policy.audit_log(thread)]


def _later(**delta):
    return asyncio.run(verify.check(datetime.now(UTC) + timedelta(**delta)))


# --- Three diagnoses before acting. ---


def test_two_of_three_diagnoses_alike_let_the_action_run(lab, monkeypatch):
    llm = _acts(monkeypatch, diagnoses=[_said(), _said("disk"), "Sure:\n```json\n" + _said(component="db") + "\n```"])
    assert lab.calls == ["pause pi1/batch"]
    assert _events() == ["agreed", "started", "done"]
    assert "2 of 3 diagnoses agree: memory in `pi1/db`" in policy.audit_log(API)[0]["detail"]
    assert len(set(llm.evidence)) == 1 and "Container `pi1/db` is down" in llm.evidence[0]
    with sqlite3.connect(policy.DB_PATH) as conn:  # they are model calls: the hourly cap counts them
        assert conn.execute("SELECT COUNT(*) FROM run_steps WHERE kind = 'model' AND status = 'done'").fetchone() == (5,)


@pytest.mark.parametrize("diagnoses", [
    [_said("memory"), _said("disk"), _said("network")],
    [_said(component="pi1/db"), _said(component="pi2/db"), _said("cpu")],
    [_said("unknown")] * 3,
    [_said(), ConnectionError("down"), "I think it is the memory."],
])
def test_an_action_is_held_for_a_person_when_the_diagnoses_do_not_agree(lab, monkeypatch, diagnoses):
    llm = _acts(monkeypatch, diagnoses=diagnoses)
    assert lab.calls == [] and _events() == ["split", "asked"]
    assert "do not agree" in policy.audit_log(API)[1]["detail"]

    async def approve():
        return [e async for e in investigate.stream_investigation(None, API, decisions={"c1": True}, by="able@example.com (admin)")]

    asyncio.run(approve())  # what a person approved runs, and is not diagnosed again
    assert lab.calls == ["pause pi1/batch"] and _events() == ["split", "asked", "approved", "started", "done"]
    assert llm.diagnoses == []


def test_what_a_person_asked_for_a_power_cut_and_putting_back_need_no_diagnosis(lab, monkeypatch):
    _model(monkeypatch, AIMessage(content="", tool_calls=[_call()]), AIMessage(content="Done."))
    asyncio.run(investigate.investigate("pause pi1/batch", "t-1", actor="user:able@example.com"))
    _acts(monkeypatch, _call("shed_load", "c2", criticality="sheddable"), diagnoses=(), thread="incident:mains")
    _acts(monkeypatch, _call("unpause_container", "c3"), diagnoses=())
    assert lab.calls == ["pause pi1/batch", "pause pi2/render", "unpause pi1/batch"]
    assert not {"agreed", "split"} & {r["event"] for r in policy.audit_log()}


def test_a_refused_action_is_not_diagnosed(lab, monkeypatch):
    _acts(monkeypatch, _call(container="pi2/prometheus"), diagnoses=())
    assert _events() == ["refused"]


def test_the_evidence_leaves_out_what_the_agent_said_itself():
    text = diagnose._evidence([
        HumanMessage(content="an earlier question"),
        HumanMessage(content="db is down"),
        AIMessage(content="I am sure it is the disk", tool_calls=[_call("docker_logs", "r1", container="db")]),
        ToolMessage(content="OOMKilled", name="docker_logs", tool_call_id="r1"),
    ])
    assert text == 'db is down\n\ndocker_logs {"container": "db"}:\nOOMKilled'


# --- The check after an action, and its undo. ---


def _paused_for(monkeypatch, lab, mode="confirm"):
    record_event("pi1/db", "container", "down")
    _acts(monkeypatch, diagnoses=[_said()] * 3)
    lab.mode(mode)


def test_an_action_that_fixed_the_incident_is_verified_once_it_has_settled(lab, monkeypatch):
    _paused_for(monkeypatch, lab)
    record_event("pi1/db", "container", "up")
    assert _later(seconds=30) == [] and _events()[-1] == "done"  # a crash loop looks up for a moment
    assert _later(seconds=70) == [] and _events()[-1] == "verified"
    assert _later(minutes=20) == [] and _events().count("verified") == 1
    assert lab.state["pi1/batch"] == "paused" and {r["channel_id"] for r in outbox.pending()} == {20}
    assert "worked: `pause_container` on `pi1/batch`, and `pi1/db` is up" in incidents.search("pi1/db down")[0]["outcome"]


def test_an_action_that_did_not_fix_the_incident_is_undone_and_diagnosed_again(lab, monkeypatch):
    _paused_for(monkeypatch, lab)
    assert _later(minutes=9) == [] and lab.state["pi1/batch"] == "paused"
    ((thread, message),) = _later(minutes=11)
    assert lab.state["pi1/batch"] == "running"
    assert thread == API and "`pi1/db` is still down" in message and "It was undone" in message
    assert _events()[-2:] == ["undone", "no_effect"]
    assert [r["title"] for r in outbox.pending() if r["channel_id"] == 30] == ["Fix did not work"]
    assert _later(minutes=30) == []


@pytest.mark.parametrize(("mode", "halt", "why"), [("recommend", False, "needs a person"), ("confirm", True, "is halted")])
def test_an_undo_the_agent_may_not_do_itself_is_left_to_a_person(lab, monkeypatch, mode, halt, why):
    _paused_for(monkeypatch, lab, mode)
    if halt:
        policy.set_halt(True)
    ((_, message),) = _later(minutes=11)
    assert lab.state["pi1/batch"] == "paused" and _events()[-1] == "no_effect"
    assert why in message and "Undo it with `unpause_container` with container=pi1/batch" in message


def test_an_undo_leaves_alone_what_someone_has_changed_since(lab, monkeypatch):
    _paused_for(monkeypatch, lab)
    lab.state["pi1/batch"] = "exited"  # stopped by hand
    ((_, message),) = _later(minutes=11)
    assert "nothing to undo" in message and lab.calls == ["pause pi1/batch"]


def test_an_undo_that_fails_says_the_action_is_still_in_place(lab, monkeypatch):
    _paused_for(monkeypatch, lab)
    lab.fail.add("pi1/batch")
    ((_, message),) = _later(minutes=11)
    assert "Undoing it failed" in message and "undo_failed" in _events()


def test_a_restart_that_did_not_hold_is_reported_and_cannot_be_undone(lab, monkeypatch):
    lab.mode("recommend")  # a person's own request: checked the same, with no incident to answer to
    _model(monkeypatch, AIMessage(content="", tool_calls=[_call("restart_container", container="pi1/plain")]), AIMessage(content="Done."))

    async def go():
        await investigate.investigate("restart plain", "t-1", actor="user:able@example.com")
        return [e async for e in investigate.stream_investigation(None, "t-1", decisions={"c1": True})]

    asyncio.run(go())
    lab.state["pi1/plain"] = "restarting"
    assert _later(minutes=4) == [] and _events("t-1")[-1] == "done"
    assert _later(minutes=6) == []  # no incident thread, so no new run: the alert tells a person
    (alert,) = [r for r in outbox.pending() if r["channel_id"] == 30]
    assert "`pi1/plain` is restarting, not running" in alert["body"] and "cannot be undone" in alert["body"]


def test_a_cpu_limit_goes_back_to_what_it_was_unless_someone_changed_it(lab, monkeypatch):
    limits = {"pi1/batch": 2_000_000_000}

    async def call(c, method, path, **kw):
        name = actions.docker.container_name(c)
        if method == "GET":
            return {"HostConfig": {"NanoCpus": limits[name]}}
        limits[name] = kw["json"]["NanoCpus"]

    monkeypatch.setattr(actions, "_call", call)
    record_event("pi1/db", "container", "down")
    _acts(monkeypatch, _call("set_cpu_limit", container="pi1/batch", cpus=0.5), diagnoses=[_said()] * 3)
    assert limits["pi1/batch"] == 500_000_000
    _later(minutes=11)
    assert limits["pi1/batch"] == 2_000_000_000
    _acts(monkeypatch, _call("set_cpu_limit", "c2", container="pi1/batch", cpus=0.5), diagnoses=[_said()] * 3)
    limits["pi1/batch"] = 1_000_000_000
    _later(minutes=11)
    assert limits["pi1/batch"] == 1_000_000_000


def test_undoing_a_cap_does_not_lift_the_one_that_was_there_before(lab):
    call = lambda i, level: {"name": "set_node_power_cap", "id": i, "args": {"node": "pi1", "level": level}}  # noqa: E731
    undo = {"undo": ["set_node_power_cap", {"node": "pi1", "level": "full"}]}
    for call_id in ("p1", "p2"):
        policy.record(API, call(call_id, "low"), "done")
        if call_id == "p1":
            verify.watch(API, "", call("p1", "low"), "node:pi1", undo)
    verify.watch(API, "", call("p2", "low"), "node:pi1", undo)
    with sqlite3.connect(policy.DB_PATH) as conn:
        kept = dict(conn.execute("SELECT call_id, did FROM checks"))
    assert json.loads(kept["p1"])["undo"] and json.loads(kept["p2"])["undo"] is None


def test_the_poll_starts_the_run_that_diagnoses_again(lab, monkeypatch):
    started = []

    async def nothing():
        return []

    record_event("pi1/db", "container", "down")
    _acts(monkeypatch, diagnoses=[_said()] * 3)
    real = verify.check

    async def check():  # as if the ten minutes were over
        return await real(datetime.now(UTC) + timedelta(minutes=11))

    for name in ("_poll_nodes", "_poll_containers", "_poll_endpoints", "_poll_log_rules"):
        monkeypatch.setattr(runtime.monitor, name, nothing)
    monkeypatch.setattr(runtime.verify, "check", check)
    monkeypatch.setattr(runtime.settings, "discord_incident_channel_id", 20)
    monkeypatch.setattr(runtime.supervisor, "submit", lambda p, config, **kw: started.append(
        (config["configurable"]["thread_id"], config["configurable"]["kind"], p["messages"][0].content)))
    asyncio.run(runtime.poll())
    ((thread, kind, message),) = started
    assert (thread, kind) == (API, "incident") and "did not work: `pi1/db` is still down" in message


# --- Approving shed_load in recommend mode. ---


def test_an_approved_shed_covers_what_the_policy_would_ask_about_but_not_what_it_refuses(lab, monkeypatch):
    lab.mode("recommend")
    _model(monkeypatch, AIMessage(content="", tool_calls=[_call("shed_load", criticality="sheddable")]), AIMessage(content="Done."))

    async def go():
        await investigate.investigate("shed", "t-1")
        assert lab.calls == []
        return [e async for e in investigate.stream_investigation(None, "t-1", decisions={"c1": True})]

    asyncio.run(go())
    assert lab.calls == ["pause pi1/batch", "pause pi2/render"]  # never the mislabelled pi2/prometheus


def _excluded_for(monkeypatch, lab):
    """The agent excludes pi1 by itself, which needs the shipped rule that asks a person raised."""
    asks = 'action = "exclude_node"\nmode = "recommend"'
    text = policy.POLICY_PATH.read_text()
    assert asks in text
    policy.POLICY_PATH.write_text(text.replace(asks, asks.replace("recommend", "confirm")))
    record_event("pi1/db", "container", "down")
    _acts(monkeypatch, _call("exclude_node", node="pi1"), diagnoses=[_said("hardware", "pi1")] * 3)
    paused = {n for n, s in lab.state.items() if s == "paused"}
    assert paused and paused == set(actions._excluded()["pi1"])
    return paused


def test_an_excluded_node_goes_back_in_service_when_that_did_not_help(lab, monkeypatch):
    paused = _excluded_for(monkeypatch, lab)
    ((_, message),) = _later(minutes=11)
    assert "It was undone with `include_node` with node=pi1" in message
    assert all(lab.state[n] == "running" for n in paused) and actions._excluded() == {}


def test_what_an_undo_could_not_resume_stays_listed_for_include_node(lab, monkeypatch):
    stuck, *_ = sorted(_excluded_for(monkeypatch, lab))
    lab.fail.add(stuck)
    ((_, message),) = _later(minutes=11)
    assert "Undoing it failed" in message and actions._excluded() == {"pi1": [stuck]}


def test_exclude_node_leaves_alone_a_container_the_policy_would_ask_about(lab, monkeypatch):
    """confirm mode runs exclude_node unasked, but that is no approval for a container pinned at recommend."""
    text = policy.POLICY_PATH.read_text()
    first = text.index("[[rule]]")
    policy.POLICY_PATH.write_text(f'{text[:first]}[[rule]]\ntarget = "pi1/batch"\nmode = "recommend"\n\n{text[first:]}')
    paused = _excluded_for(monkeypatch, lab)
    assert "pi1/batch" not in paused and lab.state["pi1/batch"] == "running"


def test_putting_a_node_back_is_not_held_by_the_action_limit(lab, monkeypatch):
    _excluded_for(monkeypatch, lab)
    text = policy.POLICY_PATH.read_text()
    policy.POLICY_PATH.write_text(text.replace("max_actions_per_incident = 3", "max_actions_per_incident = 1"))
    _acts(monkeypatch, _call("include_node", "c2", node="pi1"), diagnoses=[])
    assert _events()[-2:] == ["started", "done"] and actions._excluded() == {}


# --- Past incidents. ---


def test_a_finished_incident_is_found_by_the_next_one_like_it(lab, monkeypatch):
    _acts(monkeypatch, diagnoses=[_said()] * 3)
    _model(monkeypatch, AIMessage(content="**Likely Cause** the certificate expired\n**Recommended Action** renew it"))
    _incident("This alert was just posted:\n\nEndpoint `shop` stopped answering\n\nDecide whether", "incident:shop")
    traces.incident_outcome("nothing", "no incident of this name")
    (first, *_) = incidents.search("pi2/db is down: container exited")
    assert (first["target"], first["alert"]) == ("pi1/db", "Container `pi1/db` is down")
    assert first["actions"] == ['pause_container {"container": "pi1/batch"} done']
    assert [i["target"] for i in incidents.search("endpoint shop not answering")] == ["shop"]
    assert incidents.search("decide whether") == []  # the instructions are not part of the record
    text = asyncio.run(search_incidents.ainvoke({"query": 'endpoint "shop" AND (certificate'}))  # not query syntax
    assert "the certificate expired" in text and "Did: nothing" in text and "Outcome: not recorded" in text
    assert asyncio.run(search_incidents.ainvoke({"query": "the ?"})) == "No past incident is like this."
