"""The policy layer: every mode and kind of action gets exactly the verdict the policy states,
and the agent runs, holds or refuses each action accordingly, logging every step."""

import asyncio
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from langchain_core.messages import AIMessage
from langchain_core.tools import tool

from agent import agent as agent_mod
from agent import policy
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
from agent.workflows import investigate
from tests.conftest import QueueLLM, use_fake_llm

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


def test_the_shipped_policy_is_observe_only_and_protects_the_agent():
    shipped = parse_policy((Path(__file__).parents[1] / "policy.toml").read_text())
    assert shipped.mode == "observe"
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
    assert policy.POLICY_PATH.read_text() == SHIPPED.replace('\nmode = "observe"\n', '\nmode = "confirm"\n', 1)
    assert policy.POLICY_PATH.stat().st_ino == inode
    set_mode("confirm")  # unchanged: not written or logged again
    [entry] = policy.audit_log("web")
    assert (entry["event"], entry["action"], entry["target"], entry["mode"], entry["detail"]) == (
        "mode", "set_mode", "policy", "confirm", "observe → confirm",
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
        "`update_packages`, `exclude_node`, `include_node`, `reboot_node`.",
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
    events = _events("lab-api is down", "heal")
    assert [name for name, _ in events] == ["tool_call", "tool_result", "token", "done"]
    assert ran == ["pi1/lab-api"]
    assert _audit("heal") == ["started", "done"]
    entry = policy.audit_log("heal")[-1]
    assert (entry["action"], entry["target"], entry["mode"]) == ("restart_container", "pi1/lab-api", "self-heal")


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
    assert client.put("/policy/mode", json={"mode": "recommend"}).status_code == 200
    assert policy.audit_log("web")[-1]["detail"] == "observe → recommend by able@example.com (admin)"

    _agent_asks_for(monkeypatch, _call(call_id="c1"), _call(call_id="c2"))
    _events("lab-api is down", "who")
    client.post("/investigate/stream", json={"thread_id": "who", "decisions": {"c1": True}})
    _events(None, "who", decisions={"c2": False}, by="op@example.com (operator)")
    decided = {r["call_id"]: r["detail"] for r in policy.audit_log("who") if r["event"] in ("approved", "rejected")}
    assert decided["c1"] == "by able@example.com (admin)"
    assert decided["c2"].startswith("by op@example.com (operator): The person reviewing")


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
    assert {a for a in actions.NODE_ACTIONS if ACTIONS[a]} == {"exclude_node", "include_node"}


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
        "confirm": {"exclude_node": "run", "include_node": "run", "update_packages": "ask", "restart_unit": "ask"},
        "self-heal": {"include_node": "run", "update_packages": "ask", "prune_images": "ask", "vacuum_journal": "ask"},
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
        await asyncio.sleep(0.3)  # longer than the test's investigation time limit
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


def test_an_approved_upgrade_gets_its_own_time_beyond_the_investigation_limit(monkeypatch):
    _set_policy('mode = "recommend"')
    ran = _node_agent_asks_for(monkeypatch, _node_call("update_packages"))
    held = dict(_events("run a system update on pi2", "upgrade"))["approval_required"]["tool_calls"]
    assert held[0]["policy"]["reason"] == "`update_packages` on `node:pi2` is in recommend mode and cannot be undone"
    monkeypatch.setattr(investigate, "_INVESTIGATION_TIMEOUT", 0.2)  # shorter than the upgrade's wait
    resumed = dict(_events(None, "upgrade", decisions={"n1": True}))
    assert "error" not in resumed and ran == ["update_packages pi2"]
    assert _audit("upgrade") == ["asked", "approved", "started", "done"]

    # Without the extra time, the same wait would have timed the investigation out.
    monkeypatch.setattr(investigate, "_INVESTIGATION_TIMEOUT", 60)
    ran = _node_agent_asks_for(monkeypatch, _node_call("update_packages", call_id="n2"))
    _events("again", "upgrade-2")
    monkeypatch.setattr(investigate, "_INVESTIGATION_TIMEOUT", 0.2)
    monkeypatch.setitem(actions.ACTION_SECONDS, "update_packages", 0)
    assert "timed out" in dict(_events(None, "upgrade-2", decisions={"n2": True}))["error"]["message"]
