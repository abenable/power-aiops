"""The policy layer: every mode and kind of action gets exactly the verdict the policy states,
and the agent runs, holds or refuses each action accordingly, logging every step."""

import asyncio
import json
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from langchain_core.messages import AIMessage
from langchain_core.tools import tool

from agent import agent as agent_mod
from agent import policy, traces
from agent.policy import (
    MODES,
    OBSERVE,
    Policy,
    Rule,
    decide,
    load_policy,
    parse_policy,
    set_mode,
)
from agent.tools import actions, configured_tools, network
from agent.tools.actions import (
    ACTIONS,
    restart_container,
    set_cpu_limit,
    start_container,
    stop_container,
)
from agent.watchlist.repository import record_event
from agent.runtime import supervisor
from agent.workflows import investigate
from tests.conftest import QueueLLM, RecordingLLM, ToolsSeenLLM, use_fake_llm

# (mode, reversible, a rule names the action) -> verdict
EXPECTED = {
    ("observe", False, False): "refuse",
    ("observe", False, True): "refuse",
    ("observe", True, False): "refuse",
    ("observe", True, True): "refuse",
    ("recommend", False, False): "ask",
    ("recommend", False, True): "ask",
    ("recommend", True, False): "ask",
    ("recommend", True, True): "ask",
    ("confirm", False, False): "ask",
    ("confirm", False, True): "ask",
    ("confirm", True, False): "run",
    ("confirm", True, True): "run",
    ("self-heal", False, False): "ask",
    ("self-heal", False, True): "run",
    ("self-heal", True, False): "run",
    ("self-heal", True, True): "run",
}


@pytest.mark.parametrize("action", sorted(set(ACTIONS) - actions.APPROVAL_ONLY))
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("named", [False, True])
def test_every_action_in_every_mode_gets_the_stated_verdict(action, mode, named):
    rules = (Rule(action, "*", mode),) if named else ()
    verdict, applied, _ = decide(Policy(mode, 3, rules), action, "pi1/lab-api")
    assert verdict == EXPECTED[(mode, ACTIONS[action], named)]
    assert applied == mode


@pytest.mark.parametrize("action", ["docker_exec", "docker_logs", "rm -rf /", ""])
def test_anything_outside_the_bounded_set_is_refused(action):
    assert decide(Policy("self-heal", 3, (Rule("*", "*", "self-heal"),)), action, "x")[0] == "refuse"


def test_the_operators_mode_caps_every_rule():
    capped = Policy("recommend", 3, (Rule("restart_container", "*", "self-heal"),))
    assert decide(capped, "restart_container", "pi1/lab-api")[:2] == ("ask", "recommend")


def test_the_first_matching_rule_wins_and_targets_are_patterns():
    p = Policy("self-heal", 3, (
        Rule("*", "*/api", "observe"),
        Rule("restart_container", "pi1/*", "self-heal"),
    ))
    assert decide(p, "restart_container", "ctl/api")[0] == "refuse"
    assert decide(p, "restart_container", "pi1/lab-api")[0] == "run"
    assert decide(p, "restart_container", "pi2/lab-api")[0] == "ask"  # no rule names it there


def test_a_pattern_does_not_approve_an_irreversible_action():
    everything = Policy("self-heal", 3, (Rule("*", "*", "self-heal"),))
    assert decide(everything, "restart_container", "pi1/lab-api")[0] == "ask"
    assert decide(everything, "pause_container", "pi1/lab-api")[0] == "run"


def test_the_shipped_policy_asks_before_every_action_and_protects_the_agent():
    shipped = parse_policy((Path(__file__).parents[1] / "policy.toml").read_text())
    assert shipped.mode == "recommend"
    assert {decide(shipped, a, "pi1/lab-api")[0] for a in ACTIONS} == {"ask"}
    raised = Policy("self-heal", shipped.max_actions_per_incident, shipped.rules)
    for target in ("bot", "ctl/api", "pi1/web", "ctl/prometheus", "loki", "ctl/grafana"):
        assert decide(raised, "pause_container", target)[0] == "refuse", target
    assert decide(raised, "pause_container", "ctl/lab-api")[0] == "run"  # only the agent's own api
    for target in ("node:ctl", "node:ctl/docker.service"):
        assert decide(raised, "pause_container", target)[0] == "refuse", target
    assert decide(raised, "pause_container", "node:pi1")[0] == "run"


@pytest.mark.parametrize(
    ("args", "target"),
    [
        ({"container": "pi1/lab-api"}, "pi1/lab-api"),
        ({"node": "pi1"}, "node:pi1"),
        ({"node": "pi1", "unit": "chrony.service"}, "node:pi1/chrony.service"),
        ({"node": "pi1", "address": "192.168.88.50"}, "node:pi1"),  # the node, not what is done on it
        ({"criticality": "sheddable"}, "class:sheddable"),
        ({"device": "laptop"}, "tailnet:laptop"),
        ({"address": "192.168.88.50", "minutes": 60}, "address:192.168.88.50"),
        ({"cpus": 1}, ""),
    ],
)
def test_each_kind_of_target_gets_its_own_name(args, target, monkeypatch):
    monkeypatch.setattr(policy, "_declared", lambda: {"x": frozenset(args)})
    assert policy._target({"name": "x", "id": "1", "args": args}) == target


def test_every_action_declares_the_arguments_its_target_comes_from():
    assert set(policy._declared()) == set(ACTIONS)


def test_an_argument_the_tool_does_not_take_cannot_change_the_target():
    # The model can add any argument; the tool drops the ones it does not take, so must the policy.
    shipped = replace(parse_policy(SHIPPED), mode="confirm")
    cap = {"name": "set_node_power_cap", "id": "1", "args": {"node": "ctl", "level": "low", "container": "pi1/lab-api"}}
    shed = {"name": "shed_load", "id": "2", "args": {"criticality": "deferrable", "container": "pi1/lab-api"}}
    assert policy._target(cap) == "node:ctl" and decide(shipped, cap["name"], policy._target(cap))[0] == "refuse"
    assert policy._target(shed) == "class:deferrable" and decide(shipped, shed["name"], policy._target(shed))[0] == "ask"


def test_a_call_without_a_target_is_refused_even_under_a_catch_all_rule():
    everything = Policy("self-heal", 3, (Rule("*", "*", "self-heal"),))
    assert decide(everything, "pause_container", "")[0] == "refuse"


def test_an_approval_only_action_asks_in_every_mode_above_observe(monkeypatch):
    monkeypatch.setattr(policy, "APPROVAL_ONLY", {"pause_container"})
    named = (Rule("pause_container", "*", "self-heal"),)
    assert decide(Policy("observe", 3, named), "pause_container", "pi1/x")[0] == "refuse"
    for mode in ("recommend", "confirm", "self-heal"):
        assert decide(Policy(mode, 3, named), "pause_container", "pi1/x")[0] == "ask", mode


@pytest.mark.parametrize("text", [
    'mode = "yolo"',
    'mod = "self-heal"',
    'mode = "self-heal"\n[[rule]]\naction = "restart_container"',
    'mode = "self-heal"\n[[rule]]\nmode = "self-heal"\ntargets = "*"',
    'max_actions_per_incident = -1',
    'max_actions_per_incident = true',
    'mode = self-heal',
])
def test_a_malformed_policy_is_rejected(text):
    with pytest.raises(ValueError):
        parse_policy(text)


def test_a_missing_or_broken_policy_file_means_observe(tmp_path):
    assert load_policy(tmp_path / "absent.toml") == OBSERVE
    broken = tmp_path / "broken.toml"
    broken.write_text('mode = "self-heal"\nmod = "x"')
    assert load_policy(broken) == OBSERVE
    (tmp_path / "dir.toml").mkdir()  # what Docker leaves when the mounted file is missing
    assert load_policy(tmp_path / "dir.toml") == OBSERVE


SHIPPED = (Path(__file__).parents[1] / "policy.toml").read_text()


def test_setting_the_mode_rewrites_only_its_line_in_place_and_logs_it():
    policy.POLICY_PATH.write_text(SHIPPED)
    inode = policy.POLICY_PATH.stat().st_ino  # a rename would detach a Docker bind mount
    assert set_mode("confirm") == replace(parse_policy(SHIPPED), mode="confirm")
    assert policy.POLICY_PATH.read_text() == SHIPPED.replace('\nmode = "recommend"\n', '\nmode = "confirm"\n', 1)
    assert policy.POLICY_PATH.stat().st_ino == inode
    set_mode("confirm")  # unchanged: not written or logged again
    [entry] = policy.audit_log("web")
    assert (entry["event"], entry["action"], entry["target"], entry["mode"], entry["detail"]) == (
        "mode", "set_mode", "policy", "confirm", "recommend → confirm",
    )


def test_setting_the_mode_adds_the_line_when_missing():
    policy.POLICY_PATH.write_text('max_actions_per_incident = 2\n[[rule]]\ntarget = "bot"\nmode = "observe"\n')
    set_mode("self-heal")
    assert load_policy() == Policy("self-heal", 2, (Rule("*", "bot", "observe"),))


def test_setting_the_mode_refuses_a_missing_file():
    # A new file would hold the mode and none of the rules that protect.
    with pytest.raises(FileNotFoundError):
        set_mode("self-heal")
    assert not policy.POLICY_PATH.exists() and policy.audit_log() == []


@pytest.mark.parametrize("text", ['mode = "self-heal"\nmod = "x"', 'mode = "observe"\nmode = "confirm"'])
def test_setting_the_mode_refuses_a_file_that_does_not_parse(text):
    policy.POLICY_PATH.write_text(text)
    with pytest.raises(ValueError):
        set_mode("recommend")
    with pytest.raises(ValueError):
        set_mode("yolo")
    assert policy.POLICY_PATH.read_text() == text and policy.audit_log() == []


# --- Through the agent: a scripted model asks for actions; the policy decides. ---

def _call(container="pi1/lab-api", call_id="call-r"):
    return {"name": "restart_container", "args": {"container": container}, "id": call_id, "type": "tool_call"}


def _set_policy(text: str) -> None:
    policy.POLICY_PATH.write_text(text)


SELF_HEAL = 'mode = "self-heal"\n[[rule]]\naction = "restart_container"\ntarget = "pi1/*"\nmode = "self-heal"\n'


def _agent_asks_for(monkeypatch, *calls) -> list[str]:
    ran: list[str] = []

    @tool
    async def restart_container(container: str) -> str:
        """Restart a container."""
        ran.append(container)
        return f"Restarted `{container}`."

    monkeypatch.setitem(agent_mod._TOOLS_BY_NAME, "restart_container", restart_container)
    use_fake_llm(monkeypatch, QueueLLM([
        *(AIMessage(content="", tool_calls=[c]) for c in calls),
        AIMessage(content="Done."),
    ]))
    return ran


def _events(question, thread_id, **kw):
    async def collect():
        return [e async for e in investigate.stream_investigation(question, thread_id, **kw)]

    return asyncio.run(collect())


def _audit(thread_id):
    return [r["event"] for r in policy.audit_log(thread_id)]


def test_observe_gives_the_agent_no_actions_and_says_why_it_cannot_act():
    assert not {t.name for t in configured_tools()} & set(ACTIONS)
    observing = agent_mod.system_prompt(configured_tools())
    for text in (
        "3. Observe mode: the operating policy is set to observe, so every action is switched off",
        "That mode, not a limit of yours, is why you cannot act",
        "name the exact action and target you would use (e.g. `update_packages` on `pi2`)",
        "the equivalent command an operator could run by hand",
        "an admin can change the mode on the web app's Actions page (Discord `/mode` shows the current mode)",
        "none of which you can call now: `restart_container`,",
        "`update_packages`, `exclude_node`, `include_node`, `reboot_node`, `block_address`,",
    ):
        assert text in observing, text
    assert "read-only" not in observing and "{" + "step3}" not in observing and "{actions}" not in observing
    _set_policy('mode = "recommend"')
    # Every action, except those whose access level is not configured (tools/network.py) and node actions without NODES.
    assert {a for a in ACTIONS if network.bound(a) and a not in actions.NODE_ACTIONS} <= {t.name for t in configured_tools()}
    assert "3. Act:" in agent_mod.system_prompt(configured_tools())
    # Above observe but narrowed to reads, it does not blame the mode.
    narrowed = agent_mod.system_prompt([t for t in configured_tools() if t.name not in ACTIONS])
    assert "3. No actions here: this conversation was limited to tools that only read" in narrowed
    assert "observe" not in narrowed


def test_self_heal_runs_a_named_action_and_logs_it(monkeypatch):
    _set_policy(SELF_HEAL)
    ran = _agent_asks_for(monkeypatch, _call())
    events = _events("lab-api is down", "heal", actor="user:discord:42", surface="discord-dm")
    assert [name for name, _ in events] == ["tool_call", "tool_result", "token", "done"]
    assert ran == ["pi1/lab-api"]
    assert _audit("heal") == ["started", "done"]
    entry = policy.audit_log("heal")[-1]
    assert (entry["action"], entry["target"], entry["mode"]) == ("restart_container", "pi1/lab-api", "self-heal")
    # The agent's key did it, tagged with the person the run was for.
    assert {r["actor"] for r in policy.audit_log("heal")} == {"user:discord:42"}


SHARED = set(ACTIONS) | {t.name for t in network.NETWORK_TOOLS} | {"write_memory", "node_access_inventory"}


def test_a_shared_discord_channel_is_offered_no_action_and_no_network_tool(monkeypatch):
    _set_policy('mode = "recommend"')
    monkeypatch.setattr(network.settings, "prometheus_url", "http://prom")  # network_status is bound
    monkeypatch.setattr(network.settings, "nodes", "ctl=unix:///var/run/docker.sock pi2=100.110.92.62")  # so are the node tools
    seen: list[set] = []
    use_fake_llm(monkeypatch, ToolsSeenLLM(seen))
    for surface in ("discord-channel", "discord-dm", "web", "schedule", "api"):
        asyncio.run(investigate.investigate("status?", f"t-{surface}", surface=surface))
    channel, dm, *others = seen
    assert {"restart_container", "network_status", "docker_status", "node_access_inventory", "isolate_node"} <= dm
    assert channel == dm - SHARED and "docker_status" in channel
    assert all(o == dm for o in others)  # the same tools as configured_tools() binds, and the policy decides


def test_a_shared_discord_channel_is_told_it_can_take_no_action(monkeypatch):
    """The prompt follows the tools the run is offered, so a channel run is not told it can act."""
    _set_policy('mode = "recommend"')
    seen: list[str] = []
    use_fake_llm(monkeypatch, RecordingLLM(seen, flat=True))
    asyncio.run(investigate.investigate("status?", "t-chan", surface="discord-channel"))
    channel = seen[0]
    seen.clear()
    asyncio.run(investigate.investigate("status?", "t-web", surface="web"))
    assert "3. No actions here" in channel and "3. Act:" not in channel
    assert "3. Act:" in seen[0] and "3. No actions here" not in seen[0]


def test_a_tool_a_shared_channel_lacks_is_refused_if_the_model_calls_it_anyway(monkeypatch):
    """The graph would run any tool it holds, offered or not, so the gate refuses it, and never asks first."""
    _set_policy('mode = "recommend"')  # anywhere else it would wait for a person's approval
    probe = {"name": "network_status", "args": {}, "id": "n-1", "type": "tool_call"}
    ran = _agent_asks_for(monkeypatch, _call(), probe)
    events = _events("restart it", "chan", actor="user:discord:42", surface="discord-channel")
    assert "approval_required" not in [name for name, _ in events]
    results = [d for name, d in events if name == "tool_result"]
    assert [r["status"] for r in results] == ["error", "error"] and ran == []
    assert all("not available in a shared Discord channel" in r["content"] for r in results)
    (row,) = policy.audit_log("chan")  # the action is logged; the network read just does not run
    assert (row["event"], row["action"], row["actor"]) == ("refused", "restart_container", "user:discord:42")


def test_recommend_holds_the_action_until_the_operator_approves(monkeypatch):
    _set_policy('mode = "recommend"')
    ran = _agent_asks_for(monkeypatch, _call())
    paused = _events("lab-api is down", "rec")
    assert [name for name, _ in paused] == ["tool_call", "approval_required", "done"]
    assert ran == [] and _audit("rec") == ["asked"]

    _events(None, "rec", decisions={"call-r": True})
    assert ran == ["pi1/lab-api"]
    assert _audit("rec") == ["asked", "approved", "started", "done"]


def test_a_held_action_carries_the_policys_verdict(monkeypatch):
    _set_policy('mode = "recommend"')
    _agent_asks_for(monkeypatch, _call())
    held = dict(_events("lab-api is down", "why"))["approval_required"]["tool_calls"]
    assert held[0]["policy"] == {
        "verdict": "ask",
        "mode": "recommend",
        "reason": "`restart_container` on `pi1/lab-api` is in recommend mode and cannot be undone",
    }


def test_a_rejected_action_never_runs(monkeypatch):
    _set_policy('mode = "recommend"')
    ran = _agent_asks_for(monkeypatch, _call())
    _events("lab-api is down", "rej")
    _events(None, "rej", decisions={"call-r": False})
    assert ran == [] and _audit("rej") == ["asked", "rejected"]


def test_the_audit_log_names_who_approved_rejected_or_changed_the_mode(monkeypatch):
    from fastapi.testclient import TestClient

    from agent import api

    monkeypatch.setattr(api.settings, "api_key", "k")
    policy.POLICY_PATH.write_text(SHIPPED)
    client = TestClient(api.app, headers={"X-API-Key": "k", "X-Operator": "able@example.com (admin)"})
    assert client.put("/policy/mode", json={"mode": "confirm"}).status_code == 200
    assert policy.audit_log("web")[-1]["detail"] == "recommend → confirm by able@example.com (admin)"

    _agent_asks_for(monkeypatch, _call(call_id="c1"), _call(call_id="c2"))
    _events("lab-api is down", "who")
    client.post("/investigate/stream", json={"thread_id": "who", "decisions": {"c1": True}})
    _events(None, "who", decisions={"c2": False}, by="op@example.com (operator)")
    decided = {r["call_id"]: r["detail"] for r in policy.audit_log("who") if r["event"] in ("approved", "rejected")}
    assert decided["c1"] == "by able@example.com (admin)"
    assert decided["c2"].startswith("by op@example.com (operator): The person reviewing")
    # The detail keeps what the web wrote; the actor is the person, as their own runs name them.
    actors = {r["call_id"]: r["actor"] for r in policy.audit_log("who") if r["event"] in ("approved", "rejected")}
    assert actors == {"c1": "user:able@example.com", "c2": "user:op@example.com"}
    assert policy.audit_log("web")[-1]["actor"] == "user:able@example.com"
    with sqlite3.connect(policy.DB_PATH) as conn:  # stored that way, so a query on the column finds one person
        assert {a for (a,) in conn.execute("SELECT actor FROM audit WHERE event IN ('mode', 'approved')")} == {
            "user:able@example.com"}


def test_an_actor_written_as_email_and_role_reads_as_the_same_person():
    """Rows from before runs carried `user:<email>` named the web's person as `email (role)`."""
    policy.record("t", _call(call_id="c1"), "done", actor="user:able@example.com")
    with sqlite3.connect(policy.DB_PATH) as conn:
        conn.execute("UPDATE audit SET actor = 'able@example.com (admin)'")
    policy.record("t", _call(call_id="c2"), "done", actor="able@example.com (operator)")
    policy.record("t", _call(call_id="c3"), "done", actor="user:discord:42")
    policy.record("t", _call(call_id="c4"), "done", actor="service:power-aiops")
    policy.record("t", _call(call_id="c5"), "mode", actor="discord:able (42)")  # the bot's /stop
    assert [r["actor"] for r in policy.audit_log("t")] == [
        "user:able@example.com", "user:able@example.com", "user:discord:42", "service:power-aiops", "user:discord:42"]


def test_lowering_the_mode_stops_an_action_already_approved(monkeypatch):
    _set_policy('mode = "recommend"')
    ran = _agent_asks_for(monkeypatch, _call())
    _events("lab-api is down", "kill")
    _set_policy('mode = "observe"')
    resumed = _events(None, "kill", decisions={"call-r": True})
    assert dict(resumed)["tool_result"]["content"].startswith("Refused by the operating policy")
    assert ran == [] and _audit("kill") == ["asked", "approved", "refused"]


def test_raising_the_mode_does_not_run_an_action_the_operator_rejected(monkeypatch):
    _set_policy('mode = "recommend"')
    ran = _agent_asks_for(monkeypatch, _call())
    _events("lab-api is down", "raise")
    _set_policy(SELF_HEAL)
    _events(None, "raise", decisions={"call-r": False})
    assert ran == [] and _audit("raise") == ["asked", "rejected"]


def test_a_protected_target_is_refused_without_asking(monkeypatch):
    _set_policy('mode = "self-heal"\n[[rule]]\ntarget = "*/api"\nmode = "observe"\n')
    ran = _agent_asks_for(monkeypatch, _call("ctl/api"))
    events = _events("restart yourself", "self")
    assert "approval_required" not in dict(events)
    assert ran == [] and _audit("self") == ["refused"]


def test_an_incident_stops_at_its_action_limit(monkeypatch):
    _set_policy("max_actions_per_incident = 1\n" + SELF_HEAL)
    ran = _agent_asks_for(monkeypatch, _call(call_id="c1"), _call(call_id="c2"))
    _events("lab-api keeps dying", "limit")
    assert ran == ["pi1/lab-api"]
    assert _audit("limit") == ["started", "done", "refused"]
    assert "used all 1" in policy.audit_log("limit")[-1]["detail"]


def test_the_action_limit_starts_again_with_a_new_incident_but_not_in_a_crash_loop():
    now = datetime.now(UTC)

    def event(state, minutes_ago):
        record_event("pi1/lab-api", "container", state)
        with sqlite3.connect(policy.DB_PATH) as conn:
            conn.execute("UPDATE events SET at = ? WHERE rowid = (SELECT MAX(rowid) FROM events)",
                         ((now - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%d %H:%M:%S"),))

    def act(call_id, thread="incident:pi1/lab-api", action="restart_container", limit=1, minutes_ago=0):
        call = {"id": call_id, "name": action, "args": {"container": "pi1/lab-api"}}
        started = policy._start(thread, call, "self-heal", limit)
        with sqlite3.connect(policy.DB_PATH) as conn:
            conn.execute("UPDATE audit SET at = ? WHERE call_id = ?",
                         ((now - timedelta(minutes=minutes_ago)).isoformat(timespec="seconds"), call_id))
        return started

    event("down", 100)
    assert act("c1", minutes_ago=99)
    event("up", 98)
    event("down", 90)  # failed again 8 minutes after the fix: the same incident
    assert not act("c2")
    assert act("c3", action="unpause_container")  # putting something back is never held up
    assert not act("c4", action="unpause_container", limit=0)
    event("up", 80)
    event("down", 10)  # up for 70 minutes: a new one
    assert act("c5")
    assert not act("c6")

    assert act("d1", thread="4242", minutes_ago=5 * 60)  # any other conversation: 6 hours after each action
    assert not act("d2", thread="4242")
    assert act("e1", thread="4343", minutes_ago=7 * 60)
    assert act("e2", thread="4343")


def test_a_held_action_is_reported_where_no_one_can_approve_it(monkeypatch):
    _set_policy('mode = "recommend"')
    _agent_asks_for(monkeypatch, _call())
    answer = asyncio.run(investigate.investigate("lab-api is down", thread_id="discord-1"))
    assert "Waiting for the operator's approval" in answer
    assert "restart_container" in answer and "discord-1" in answer


def test_a_change_of_mode_reaches_the_cached_agent_without_a_restart(monkeypatch):
    # The Discord bot and /investigate share the cached default agent.
    _set_policy(SELF_HEAL.replace("self-heal", "observe", 1))
    ran = _agent_asks_for(monkeypatch, _call())
    observing = asyncio.run(agent_mod.get_agent())
    set_mode("self-heal")
    asyncio.run(investigate.investigate("lab-api is down", thread_id="discord-2"))
    assert ran == ["pi1/lab-api"]
    set_mode("observe")
    assert asyncio.run(agent_mod.get_agent()) is not observing
    assert not set(agent_mod._AGENT[0]) & set(ACTIONS)  # rebuilt without the acting tools


def test_an_audit_log_from_before_agent_id_and_actor_gains_both():
    with sqlite3.connect(policy.DB_PATH) as conn:
        conn.execute(
            "CREATE TABLE audit (at TEXT NOT NULL, thread_id TEXT NOT NULL, call_id TEXT NOT NULL, event TEXT NOT NULL, "
            "action TEXT NOT NULL, target TEXT NOT NULL, args TEXT NOT NULL, mode TEXT NOT NULL, detail TEXT NOT NULL, "
            "UNIQUE (thread_id, call_id, event))"
        )
        conn.execute("INSERT INTO audit VALUES ('2026-12-01T00:00:00+00:00', 't', 'c1', 'done', 'x', 'y', '{}', 'confirm', '')")
    policy.record("t", _call(call_id="c2"), "approved", actor="able@example.com (admin)")
    assert [(r["agent_id"], r["actor"]) for r in policy.audit_log("t")] == [
        ("power-aiops", ""),
        ("power-aiops", "user:able@example.com"),
    ]


# --- The brakes on the model: the halt and the hourly cap ---

CHECK = {"name": "docker_status", "args": {"container": "api"}, "id": "call-s", "type": "tool_call"}


def _agent_checks(monkeypatch, during=lambda: None) -> QueueLLM:
    """A model that calls docker_status once and then answers; ``during`` runs inside the tool."""

    @tool
    async def docker_status(container: str) -> str:
        """Return the state of a Docker container (read-only)."""
        during()
        return "running"

    monkeypatch.setitem(agent_mod._TOOLS_BY_NAME, "docker_status", docker_status)
    return use_fake_llm(monkeypatch, QueueLLM([AIMessage(content="", tool_calls=[CHECK]), AIMessage(content="Up.")]))


def _model_calls() -> list[tuple]:
    with policy._audit_db() as conn:
        return conn.execute("SELECT thread_id, status, rule FROM run_steps WHERE kind = 'model' ORDER BY id").fetchall()


def test_a_halt_ends_the_run_before_its_next_model_call(monkeypatch):
    # Set inside the run, the way a halt that lands between two model calls would be.
    llm = _agent_checks(monkeypatch, during=lambda: policy.set_halt(True, by="able@example.com (admin)"))
    assert asyncio.run(investigate.investigate("is the api up?", thread_id="halt")) == policy.HALTED
    # The call the halt stopped is logged with its rule, and the audit says the halt ended the run.
    assert len(llm._responses) == 1 and _model_calls() == [("halt", "done", ""), ("halt", "refused", "halt")]
    assert [(r["event"], r["action"], r["detail"]) for r in policy.audit_log("halt")] == [("ended", "halt", policy.HALTED)]


def test_the_hourly_cap_counts_model_calls_from_the_last_hour_only(monkeypatch):
    monkeypatch.setattr(policy.settings, "max_model_calls_per_hour", 2)
    now = datetime.now(UTC)
    with policy._audit_db() as conn:
        conn.executemany(
            "INSERT INTO run_steps (at, run_id, thread_id, kind, name, status) VALUES (?, '', ?, 'model', 'm', 'done')",
            [((now - timedelta(hours=2)).isoformat(timespec="seconds"), "old"),
             ((now - timedelta(minutes=10)).isoformat(timespec="seconds"), "recent"),
             ((now + timedelta(days=3)).isoformat(timespec="seconds"), "clock-stepped-back")],
        )
    llm = _agent_checks(monkeypatch)
    answer = asyncio.run(investigate.investigate("is the api up?", thread_id="cap"))
    # Only "recent" and the run's first call count: the old one and the one dated in the future do not.
    assert "(MAX_MODEL_CALLS_PER_HOUR = 2)" in answer and len(llm._responses) == 1
    assert _model_calls()[3:] == [("cap", "done", ""), ("cap", "refused", "spend")]
    ([event, action, actor, detail],) = [(r["event"], r["action"], r["actor"], r["detail"]) for r in policy.audit_log("cap")]
    assert (event, action, actor, detail) == ("ended", "spend", "local", answer)
    # A refused call is not counted: the next run is refused at the same count, not a higher one.
    assert "made 2 model calls" in asyncio.run(investigate.investigate("and now?", thread_id="cap"))


def test_the_model_calls_table_run_steps_replaced_is_dropped():
    with sqlite3.connect(policy.DB_PATH) as conn:
        conn.execute("CREATE TABLE model_calls (at TEXT NOT NULL, thread_id TEXT NOT NULL)")  # as the cap kept it
    policy.halted()  # any connection to agent.db brings it up to date
    with sqlite3.connect(policy.DB_PATH) as conn:
        assert conn.execute("SELECT name FROM sqlite_master WHERE name = 'model_calls'").fetchall() == []


# --- Traces: every model and tool call is a row in run_steps ---


def _steps(thread_id: str) -> list[tuple]:
    with policy._audit_db() as conn:
        return conn.execute(
            "SELECT kind, name, args, rule, status, detail, tokens_in, tokens_out FROM run_steps "
            "WHERE thread_id = ? ORDER BY kind, name, id", (thread_id,)
        ).fetchall()


def test_every_model_and_tool_call_is_a_step_with_scrubbed_args_and_the_rule_that_decided_it(monkeypatch):
    @tool
    async def docker_status(container: str) -> str:
        """Return the state of a Docker container (read-only)."""
        return "running, LOKI_TOKEN=abcdef123456"

    monkeypatch.setitem(agent_mod._TOOLS_BY_NAME, "docker_status", docker_status)
    read = {**CHECK, "args": {"container": "api password=hunter2hunter2"}}
    used = {"input_tokens": 50, "output_tokens": 7, "total_tokens": 57}
    use_fake_llm(monkeypatch, QueueLLM([
        AIMessage(content="", tool_calls=[read, _call("api")], usage_metadata=used), AIMessage(content="Up."),
    ]))
    asyncio.run(investigate.investigate("is the api up?", thread_id="steps"))
    first, second, (_, _, args, rule, status, detail, _, _), refused = _steps("steps")
    # Each model call: what it was offered (observe mode: no action), its tokens, how it went.
    assert first[1] == policy.settings.model_id and first[3:] == ("", "done", "", 50, 7)
    assert "docker_status" in json.loads(first[2]) and not set(json.loads(first[2])) & set(ACTIONS)
    assert second[4] == "done" and second[6] is None  # this answer said nothing about its tokens
    # A read: scrubbed arguments and result, no rule.
    assert json.loads(args) == {"container": "api password=[redacted]"}
    assert (rule, status, detail) == ("", "done", "running, LOKI_TOKEN=[redacted]")
    # An action the model called anyway: refused, with the rule from decide().
    assert refused[:2] == ("tool", "restart_container") and refused[4] == "refused"
    assert refused[3] == "`restart_container` on `api` is in observe mode"


def test_a_model_call_that_raises_is_a_step_with_its_error_even_with_no_row_from_the_brake():
    """A retry inside ModelRetryMiddleware has no row of its own from the brake."""

    async def down(_request):
        raise ConnectionError("endpoint down")

    request = SimpleNamespace(tools=[SimpleNamespace(name="docker_status")])
    with pytest.raises(ConnectionError):
        asyncio.run(traces.trace.awrap_model_call(request, down))
    [(kind, _, args, _, status, detail, _, _)] = _steps("")
    assert (kind, json.loads(args), status, detail) == ("model", ["docker_status"], "error", "endpoint down")


def test_a_trace_that_cannot_be_written_fails_no_call(monkeypatch, tmp_path):
    """A retry after a failed trace would run the calls of that step again, actions included."""
    monkeypatch.setattr(traces, "DB_PATH", tmp_path)  # a directory: every trace write fails
    _agent_checks(monkeypatch)
    assert asyncio.run(investigate.investigate("is the api up?", thread_id="no-trace")) == "Up."
    traces.incident_outcome("api", "recovered")  # nor does an outcome the monitor or the fallback adds raise


def test_an_action_cut_off_by_a_halt_is_logged(monkeypatch):
    _set_policy(SELF_HEAL)

    @tool
    async def restart_container(container: str) -> str:
        """Restart a container."""
        await asyncio.sleep(5)
        return "Restarted."

    monkeypatch.setitem(agent_mod._TOOLS_BY_NAME, "restart_container", restart_container)
    use_fake_llm(monkeypatch, QueueLLM([AIMessage(content="", tool_calls=[_call()]), AIMessage(content="Done.")]))

    async def scenario():
        asked = asyncio.create_task(investigate.investigate("lab-api is down", "heal"))
        await asyncio.sleep(0.3)
        await supervisor.halt(by="able@example.com (admin)")
        return await asked

    assert asyncio.run(scenario()) == policy.HALTED
    (started, failed) = policy.audit_log("heal")
    assert (started["event"], failed["event"]) == ("started", "failed") and "may have taken effect" in failed["detail"]


# --- The acting tools themselves ---

LAB_API = {"Id": "abc", "Names": ["/lab-api"], "Node": "pi1", "State": "running"}


def test_actions_need_the_exact_name_the_policy_matched():
    calls = AsyncMock(return_value=None)
    with patch("agent.tools.docker.list_containers", new=AsyncMock(return_value=[LAB_API])), \
            patch.object(actions, "_call", new=calls):
        assert "no container named exactly" in asyncio.run(restart_container.ainvoke({"container": "lab_api"}))
        calls.assert_not_called()
        assert "cannot be undone" in asyncio.run(restart_container.ainvoke({"container": "pi1/lab-api"}))
    assert calls.call_args.args[1:3] == ("POST", "/containers/abc/restart")


def test_set_cpu_limit_reports_how_to_undo_it():
    calls = AsyncMock(side_effect=[{"HostConfig": {"NanoCpus": 1_500_000_000}}, None])
    with patch("agent.tools.docker.list_containers", new=AsyncMock(return_value=[LAB_API])), \
            patch.object(actions, "_call", new=calls):
        out = asyncio.run(set_cpu_limit.ainvoke({"container": "pi1/lab-api", "cpus": 0.5}))
    assert calls.call_args.kwargs["json"] == {"NanoCpus": 500_000_000}
    assert "was 1.5" in out and 'set_cpu_limit(container="pi1/lab-api", cpus=1.5)' in out


def test_lifting_a_cpu_cap_allows_every_cpu_on_the_node():
    # Docker ignores NanoCpus=0 in an update, so 0 has to become the node's CPU count.
    calls = AsyncMock(side_effect=[{"HostConfig": {"NanoCpus": 500_000_000}}, {"NCPU": 4}, None])
    with patch("agent.tools.docker.list_containers", new=AsyncMock(return_value=[LAB_API])), \
            patch.object(actions, "_call", new=calls):
        out = asyncio.run(set_cpu_limit.ainvoke({"container": "pi1/lab-api", "cpus": 0}))
    assert calls.call_args.kwargs["json"] == {"NanoCpus": 4_000_000_000}
    assert "to 4.0 (was 0.5)" in out


def test_stopping_says_how_to_undo_it_and_starting_a_running_container_changes_nothing():
    calls = AsyncMock(side_effect=[None, {"unchanged": True}])
    with patch("agent.tools.docker.list_containers", new=AsyncMock(return_value=[LAB_API])), \
            patch.object(actions, "_call", new=calls):
        stopped = asyncio.run(stop_container.ainvoke({"container": "pi1/lab-api"}))
        started = asyncio.run(start_container.ainvoke({"container": "pi1/lab-api"}))
    assert [c.args[1:3] for c in calls.call_args_list] == [
        ("POST", "/containers/abc/stop"), ("POST", "/containers/abc/start"),
    ]
    assert "cannot be undone" in stopped and 'start_container(container="pi1/lab-api")' in stopped
    assert "already running" in started


# --- Node actions: targets, the shipped rules, and the same gate, limit and audit as containers ---

NODE_ARGS = {"restart_unit": {"node": "pi2", "unit": "chrony.service"}}


@pytest.mark.parametrize("action", actions.NODE_ACTIONS)
def test_each_node_action_targets_its_node_or_unit(action):
    args = NODE_ARGS.get(action, {"node": "pi2"})
    expected = "node:pi2/chrony.service" if "unit" in args else "node:pi2"
    assert policy._target({"name": action, "id": "1", "args": args}) == expected
    # An argument the tool does not take (here a container) cannot change the target.
    assert policy._target({"name": action, "id": "1", "args": {**args, "container": "pi1/lab-api"}}) == expected


def test_node_action_reversibility():
    assert {a for a in actions.NODE_ACTIONS if not ACTIONS[a]} == {
        "restart_unit", "vacuum_journal", "prune_images", "update_packages", "reboot_node", "kill_session"}


def _shipped(mode, *extra):
    shipped = parse_policy(SHIPPED)
    return replace(shipped, mode=mode, rules=(*shipped.rules, *extra))


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("action", actions.NODE_ACTIONS)
def test_the_shipped_policy_never_acts_on_ctl(mode, action):
    target = "node:ctl/docker.service" if action == "restart_unit" else "node:ctl"
    named = Rule(action, "*", "self-heal")  # an operator's rule after the shipped ones changes nothing
    assert decide(_shipped(mode, named), action, target)[0] == "refuse"


@pytest.mark.parametrize("mode", MODES)
def test_the_shipped_policy_pins_reboot_at_recommend_and_keeps_the_jetsons_packages(mode):
    named = (Rule("reboot_node", "node:pi2", "self-heal"), Rule("update_packages", "node:jetson", "self-heal"))
    reboot = decide(_shipped(mode, *named), "reboot_node", "node:pi2")
    assert reboot[0] == ("refuse" if mode == "observe" else "ask")
    assert reboot[1] == ("observe" if mode == "observe" else "recommend")
    assert decide(_shipped(mode, *named), "update_packages", "node:jetson")[0] == "refuse"


def test_node_actions_on_a_spare_node_follow_the_modes():
    # confirm: reversible runs, irreversible asks; self-heal: irreversible runs only if a rule names it.
    expect = {
        "observe": {"exclude_node": "refuse", "update_packages": "refuse", "restart_unit": "refuse"},
        "recommend": {"exclude_node": "ask", "update_packages": "ask", "restart_unit": "ask"},
        "confirm": {"exclude_node": "ask", "include_node": "run", "update_packages": "ask", "restart_unit": "ask"},
        "self-heal": {"exclude_node": "ask", "include_node": "run", "update_packages": "ask", "prune_images": "ask", "vacuum_journal": "ask"},
    }
    for mode, verdicts in expect.items():
        for action, verdict in verdicts.items():
            target = "node:pi2/chrony.service" if action == "restart_unit" else "node:pi2"
            assert decide(_shipped(mode), action, target)[0] == verdict, (mode, action)
    named = _shipped("self-heal", Rule("update_packages", "node:pi2", "self-heal"))
    assert decide(named, "update_packages", "node:pi2")[0] == "run"
    assert decide(named, "update_packages", "node:pi1")[0] == "ask"  # the rule names pi2 only


def _node_agent_asks_for(monkeypatch, *calls) -> list[str]:
    """Like _agent_asks_for, for exclude_node and update_packages on a cluster."""
    from agent.config.settings import settings

    monkeypatch.setattr(settings, "nodes", "ctl=unix:///var/run/docker.sock pi2=100.110.92.62")
    ran: list[str] = []

    @tool
    async def exclude_node(node: str) -> str:
        """Pause a node's workloads."""
        ran.append(f"exclude_node {node}")
        return f"Excluded `{node}`."

    @tool
    async def update_packages(node: str) -> str:
        """Upgrade a node's packages."""
        ran.append(f"update_packages {node}")
        return f"Upgraded 2 package(s) on `{node}`."

    for fake in (exclude_node, update_packages):
        monkeypatch.setitem(agent_mod._TOOLS_BY_NAME, fake.name, fake)
    monkeypatch.setattr(agent_mod, "_AGENT", None)  # a cached agent would keep the last fake model
    use_fake_llm(monkeypatch, QueueLLM([
        *(AIMessage(content="", tool_calls=[c]) for c in calls),
        AIMessage(content="Done."),
    ]))
    return ran


def _node_call(name, node="pi2", call_id="n1"):
    return {"name": name, "args": {"node": node}, "id": call_id, "type": "tool_call"}


def test_node_actions_count_against_the_incident_limit_and_are_audited(monkeypatch):
    _set_policy('mode = "confirm"\nmax_actions_per_incident = 1\n[[rule]]\ntarget = "node:ctl"\nmode = "observe"\n')
    ran = _node_agent_asks_for(
        monkeypatch, _node_call("exclude_node", "ctl", "n0"), _node_call("exclude_node", call_id="n1"),
        _node_call("exclude_node", call_id="n2"),
    )
    _events("pi2 runs hot", "node-limit")
    assert ran == ["exclude_node pi2"]
    rows = policy.audit_log("node-limit")
    assert [(r["event"], r["target"]) for r in rows] == [
        ("refused", "node:ctl"), ("started", "node:pi2"), ("done", "node:pi2"), ("refused", "node:pi2"),
    ]
    assert "used all 1" in rows[-1]["detail"]


def test_an_approved_upgrade_runs_once_and_is_audited(monkeypatch):
    _set_policy('mode = "recommend"')
    ran = _node_agent_asks_for(monkeypatch, _node_call("update_packages"))
    held = dict(_events("run a system update on pi2", "upgrade"))["approval_required"]["tool_calls"]
    assert held[0]["policy"]["reason"] == "`update_packages` on `node:pi2` is in recommend mode and cannot be undone"
    assert ran == []
    resumed = dict(_events(None, "upgrade", decisions={"n1": True}))
    assert "error" not in resumed and ran == ["update_packages pi2"]
    assert _audit("upgrade") == ["asked", "approved", "started", "done"]
