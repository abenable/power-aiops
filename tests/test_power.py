"""The power plan's first phase: runtime prediction, the power service on its sim backend,
the power tools and actions, the [power] policy table and the outage fallback."""

import asyncio
import json
import os
import sqlite3
import subprocess
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from agent import agent as agent_mod
from agent import api, memory, outbox, policy, runtime, traces
from agent.bot import fallback, monitor
from agent.config.settings import settings
from agent.memory import thread_config
from agent.policy import FallbackStep, Policy, Rule, parse_policy
from agent.tools import actions, docker, nodes, power
from agent.watchlist import repository as repo
from agent.watchlist.repository import events_since
from agent.workflows import investigate
from power.runtime import Battery, EnergyCounter, runtime_left, usable_wh
from power.service import Config, Sim, create_app, load_config
from tests.conftest import QueueLLM, use_fake_llm

ROOT = Path(__file__).parents[1]
CURVE = Battery(curve=((10, 60), (30, 50)))

# --- Runtime prediction (power/runtime.py) ---


def test_without_a_curve_the_nameplate_estimate_is_used_and_said():
    assert usable_wh(Battery(), 30) == (42.0, "nameplate estimate")
    assert runtime_left(Battery(), 21, 0) == (7200, 1.0, "nameplate estimate")


@pytest.mark.parametrize(("load", "wh"), [(20, 55), (10, 60), (5, 60), (30, 50), (100, 50)])
def test_the_curve_is_interpolated_and_held_at_its_ends(load, wh):
    assert usable_wh(CURVE, load) == (wh, "runtime curve")


def test_time_left_takes_the_capacity_factor_and_never_goes_negative():
    left, soc, _ = runtime_left(Battery(curve=CURVE.curve, capacity_factor=0.5), 20, 11)
    assert left == pytest.approx((55 * 0.5 - 11) / 20 * 3600) and soc == pytest.approx(1 - 11 / (55 * 0.5))
    assert runtime_left(Battery(), 20, 100)[:2] == (0, 0)


def test_zero_load_has_no_time_limit():
    assert runtime_left(Battery(), 0, 21) == (None, 0.5, "nameplate estimate")


def test_near_cut_off_a_falling_voltage_cuts_the_estimate():
    falling = [(t, 10.86 - 0.001 * t) for t in range(0, 300, 30)]  # reaches 10.5 V 60 s after the last reading
    left, _, source = runtime_left(Battery(), 10, 0, falling)
    assert left == pytest.approx(90) and source == "nameplate estimate, cut by the voltage trend"
    high = [(t, 12.5 - 0.001 * t) for t in range(0, 300, 30)]  # falling, but nowhere near cut-off
    assert runtime_left(Battery(), 10, 0, high)[0] == pytest.approx(42 / 10 * 3600)


def test_the_energy_counter_integrates_resets_when_full_and_reloads(tmp_path):
    b = Battery()
    counter = EnergyCounter.load(tmp_path / "e.json")  # no file yet: a fresh, full battery
    counter.add(b, 12, 2, 3600)
    assert counter.used_wh == pytest.approx(24)
    counter.add(b, 13.6, -1, 3600)  # charge goes back at 85%
    assert counter.used_wh == pytest.approx(24 - 13.6 * 0.85)
    counter.save()
    assert EnergyCounter.load(tmp_path / "e.json").used_wh == pytest.approx(counter.used_wh, abs=1e-3)
    counter.add(b, 13.6, -0.1, 590)  # at float with a trickle, but not yet 10 minutes
    assert counter.used_wh > 0
    counter.add(b, 12.4, 0.5, 1)  # a discharge restarts the 10 minutes
    counter.add(b, 13.6, -0.1, 599)
    assert counter.used_wh > 0
    counter.add(b, 13.6, -0.1, 1)
    assert counter.used_wh == 0


# --- The power service on its sim backend (power/service.py) ---

TOKEN = {"Authorization": "Bearer s3cret", "X-Caller": "injector"}


@pytest.fixture
def service(tmp_path):
    app = create_app(Config(), tmp_path, "s3cret")
    return TestClient(app), app.state.sim


def test_changes_need_the_token_and_reads_do_not(service, tmp_path):
    client, _ = service
    for method, path, body in [
        ("post", "/supply", {"on": False}),
        ("post", "/relays/pi1", {"on": False}),
        ("post", "/schedule", {"start": "2026-12-11T08:00:00Z", "end": "2026-12-11T12:00:00Z"}),
        ("delete", "/schedule", None),
        ("post", "/reset", None),
        ("get", "/log", None),
    ]:
        kw = {"json": body} if body else {}
        assert client.request(method, path, **kw).status_code == 401, path
        assert client.request(method, path, headers={"Authorization": "Bearer wrong"}, **kw).status_code == 401, path
    for path in ("/state", "/runtime?load_w=20", "/schedule", "/metrics"):
        assert client.get(path).status_code == 200, path
    # With no token configured at all, no change is accepted.
    tokenless = TestClient(create_app(Config(), tmp_path / "other", ""))
    assert tokenless.post("/supply", json={"on": False}, headers={"Authorization": "Bearer "}).status_code == 503


def test_an_outage_drains_the_battery_and_every_change_is_logged(service):
    client, sim = service
    state = client.get("/state").json()
    assert state["mains"]["up"] and state["battery"]["soc"] == 1
    assert state["summary"].startswith("on mains for under a minute, drawing 29 W, if mains failed now, about 1 h 27 min left")
    assert client.post("/supply", json={"on": False, "reason": "outage"}, headers=TOKEN).json() == {"on": False, "volts": 13.6}
    for _ in range(30):
        sim.step(60)
    state = client.get("/state").json()
    assert not state["mains"]["up"] and state["mains"]["for_sec"] == 1800 and state["mains"]["losses"] == 1
    assert state["battery"]["amps"] > 0 and 0.6 < state["battery"]["soc"] < 0.7
    assert state["transitions"] == [{"up": False, "ago_sec": 1800}]
    assert state["summary"].startswith("on battery for 30 min, drawing 29 W, about ")
    # Shedding a node's branch lowers the draw and lengthens the time left.
    before = state["battery"]["runtime_sec"]
    assert client.post("/relays/jetson", json={"on": False, "reason": "shed"}, headers=TOKEN).json() == {
        "node": "jetson", "on": False, "was": True,
    }
    for _ in range(2):
        sim.step(60)
    assert client.get("/state").json()["battery"]["runtime_sec"] > before
    assert client.post("/relays/ctl", json={"on": False}, headers=TOKEN).status_code == 403
    assert client.post("/relays/pi9", json={"on": False}, headers=TOKEN).status_code == 404
    # /state shows what a lab could observe, never who changed what or why.
    assert "injector" not in str(state) and "outage" not in str(state)
    log = client.get("/log", headers=TOKEN).json()["entries"]
    assert [(e["change"], e["caller"], e["reason"]) for e in log] == [("supply", "injector", "outage"), ("relay", "injector", "shed")]
    assert log[1]["node"] == "jetson" and log[1]["was"] is True
    later = (datetime.now(UTC) + timedelta(minutes=1)).isoformat()
    assert client.get("/log", params={"since": later}, headers=TOKEN).json()["entries"] == []


def test_the_log_skips_a_torn_line_and_the_caller_name_is_capped(service):
    client, sim = service
    client.post("/supply", json={"on": False}, headers=TOKEN | {"X-Caller": "x" * 500})
    with sim.log_path.open("a") as f:
        f.write('{"at": "2026-12-10T10:00:00+00:00", "change": "rel\n{}\n[1]\n')  # a crash mid-write
    client.post("/supply", json={"on": True}, headers=TOKEN)
    log = client.get("/log", headers=TOKEN)
    assert log.status_code == 200
    assert [(e["change"], e["caller"]) for e in log.json()["entries"]] == [("supply", "x" * 64), ("supply", "injector")]


def test_reset_restores_nominal_with_a_full_battery_and_logs_it(service):
    client, sim = service
    client.post("/supply", json={"on": False}, headers=TOKEN)
    client.post("/relays/pi1", json={"on": False}, headers=TOKEN)
    for _ in range(10):
        sim.step(60)
    state = client.post("/reset", json={"reason": "next task"}, headers=TOKEN).json()
    assert state["mains"]["up"] and state["battery"]["soc"] == 1 and all(state["relays"].values())
    assert client.get("/log", headers=TOKEN).json()["entries"][-1]["change"] == "reset"


def test_a_brownout_below_the_battery_puts_the_cluster_on_battery_and_shows_in_the_minimum(service):
    client, sim = service
    client.get("/metrics")
    client.post("/supply", json={"on": True, "volts": 11.0, "reason": "brownout"}, headers=TOKEN)
    sim.step(1)
    client.post("/supply", json={"on": True, "volts": 13.6}, headers=TOKEN)
    sim.step(1)
    metrics = client.get("/metrics").text
    assert "power_supply_volts_min 11.0" in metrics and "power_mains_loss_total 1" in metrics
    assert "power_mains_up 1" in metrics and 'power_relay_on{node="pi1"} 1' in metrics
    assert "power_supply_volts_min 13.6" in client.get("/metrics").text  # the minimum is per scrape


def test_a_load_shedding_notice_shows_in_state_and_metrics(service):
    client, _ = service
    start = datetime.now(UTC) + timedelta(hours=1)
    body = {"start": start.isoformat(), "end": (start + timedelta(hours=4)).isoformat(), "source": "Umeme"}
    assert client.post("/schedule", json=body, headers=TOKEN).status_code == 200
    assert client.get("/state").json()["next_shedding"]["source"] == "Umeme"
    assert f"power_shedding_next_start_timestamp_seconds {start.timestamp():.0f}" in client.get("/metrics").text
    assert client.post("/schedule", json={**body, "end": body["start"]}, headers=TOKEN).status_code == 422
    client.delete("/schedule", headers=TOKEN)
    assert client.get("/state").json()["next_shedding"] is None
    assert [e["change"] for e in client.get("/log", headers=TOKEN).json()["entries"]] == ["schedule", "schedule cleared"]


def test_runtime_answers_what_if_and_says_its_source(service):
    client, _ = service
    body = client.get("/runtime", params={"load_w": 21}).json()
    assert body["runtime_sec"] == 7200 and body["summary"] == "At 21 W: about 2 h 0 min left (nameplate estimate), 100% charge"
    assert client.get("/runtime", params={"load_w": -1}).status_code == 422


def test_the_config_file_is_optional_and_a_typo_is_an_error(tmp_path):
    assert load_config(tmp_path / "absent.toml") == Config()
    good = tmp_path / "power.toml"
    good.write_text('speedup = 60\nprotected = ["ctl"]\n[nodes]\nctl = 6\npi1 = 5\n[battery]\ncurve = [[10, 60], [30, 50]]\n')
    config = load_config(good)
    assert config.speedup == 60 and config.nodes == {"ctl": 6, "pi1": 5} and config.battery.curve == ((10, 60), (30, 50))
    good.write_text("[battery]\nnameplate = 84\n")
    with pytest.raises(ValueError):
        load_config(good)


def test_the_counter_survives_a_restart(tmp_path):
    sim = Sim(Config(), tmp_path)
    sim.supply_on = False
    for _ in range(10):
        sim.step(60)
    sim.counter.save()
    assert Sim(Config(), tmp_path).counter.used_wh == pytest.approx(sim.counter.used_wh, abs=1e-3)


# --- The cap helper (power/power-aiops-cap) on a stand-in cpufreq tree ---


def test_the_cap_helper_caps_and_lifts_a_pi_clock_and_prints_the_old_setting(tmp_path):
    policy0 = tmp_path / "policy0"
    policy0.mkdir()
    for name, khz in (("scaling_max_freq", 1800000), ("cpuinfo_min_freq", 600000), ("cpuinfo_max_freq", 1800000)):
        (policy0 / name).write_text(f"{khz}\n")
    # A copy pointed at the fake tree: the installed helper takes no path from outside.
    script = (ROOT / "power/power-aiops-cap").read_text()
    script = script.replace("/sys/devices/system/cpu/cpufreq", str(tmp_path))
    script = script.replace("/etc/default/power-aiops-cap", str(tmp_path / "none"))
    copy = tmp_path / "power-aiops-cap"
    copy.write_text(script)

    def cap(level):
        return subprocess.run(["sh", copy, level], env={"PATH": "/usr/bin:/bin"}, capture_output=True, text=True)

    assert cap("low").stdout == "max MHz 1800\n" and (policy0 / "scaling_max_freq").read_text() == "600000\n"
    assert cap("full").stdout == "max MHz 600\n" and (policy0 / "scaling_max_freq").read_text() == "1800000\n"
    assert cap("high").returncode == 2
    assert os.access(ROOT / "power/power-aiops-cap", os.X_OK)


# --- The power tools and actions ---


def test_set_node_power_cap_runs_the_helper_and_returns_the_old_setting(monkeypatch):
    run = AsyncMock(return_value=(0, "nvpmodel mode 0\n", ""))
    monkeypatch.setattr(actions.nodes, "run_on_node", run)
    out = asyncio.run(actions.set_node_power_cap.ainvoke({"node": "jetson", "level": "low"}))
    run.assert_awaited_once_with("jetson", ["sudo", "-n", "/usr/local/sbin/power-aiops-cap", "low"])
    assert out == 'Set `jetson` to low power (was: nvpmodel mode 0). Undo with set_node_power_cap(node="jetson", level="full").'
    assert "must be" in asyncio.run(actions.set_node_power_cap.ainvoke({"node": "jetson", "level": "5W"}))
    run.return_value = (1, "", "sudo: a password is required")
    with pytest.raises(RuntimeError, match="password is required"):
        asyncio.run(actions.set_node_power_cap.ainvoke({"node": "jetson", "level": "full"}))
    run.side_effect = ValueError("no node named exactly 'jet'; use a name from list_nodes")
    assert "no node named exactly" in asyncio.run(actions.set_node_power_cap.ainvoke({"node": "jet", "level": "low"}))


NODES = "ctl=unix:///var/run/docker.sock pi1=ssh://admin@192.168.88.11 pi2=ssh://admin@192.168.88.12 jetson=ssh://admin@192.168.88.14"
LABELS = {
    "ctl/alloy": "sheddable",  # on the agent's own host: never shed, whatever its label
    "pi1/batch": "sheddable",
    "pi1/train": "deferrable",
    "pi1/db": "critical",
    "pi1/plain": None,
    "pi2/render": "sheddable",
    "pi2/idle": "sheddable",
    "pi2/prometheus": "sheddable",  # mislabelled: the policy keeps it up
}
SHIPPED = (ROOT / "policy.toml").read_text()


class FakeCluster:
    """Docker on each node, under the real listing and pause/unpause code: (un)pausing changes the state."""

    def __init__(self, labels, state=None):
        self.labels = labels
        self.state = {name: "running" for name in labels} | (state or {})
        self.calls = []
        self.down = set()  # nodes whose Docker can't be reached
        self.fail = set()  # containers whose (un)pause Docker refuses

    async def list(self, target, all_containers):
        node = {t: n for n, t in docker.docker_nodes().items()}.get(target)
        if node in self.down:
            return None
        return [
            {"Id": name.replace("/", "-"), "Names": [f"/{name.rpartition('/')[2]}"], "State": self.state[name],
             "Labels": {"power-aiops.criticality": label} if label else {}}
            for name, label in self.labels.items()
            if (name.rpartition("/")[0] or None) == node
        ]

    async def call(self, c, method, path, **kw):
        name, verb = docker.container_name(c), path.rsplit("/", 1)[1]
        if name in self.fail:
            raise RuntimeError("Docker refused it (500): timeout")
        self.calls.append(f"{verb} {name}")
        self.state[name] = "paused" if verb == "pause" else "running"


@pytest.fixture
def cluster(monkeypatch):
    fake = FakeCluster(LABELS, {"pi2/idle": "exited"})
    monkeypatch.setattr(settings, "nodes", NODES)
    monkeypatch.setattr(docker, "_list", fake.list)
    monkeypatch.setattr(actions, "_call", fake.call)
    policy.POLICY_PATH.write_text(SHIPPED.replace('\nmode = "recommend"\n', '\nmode = "confirm"\n', 1))
    return fake


def test_shed_load_pauses_only_its_class_and_skips_the_agents_host_and_what_the_policy_protects(cluster):
    out = asyncio.run(actions.shed_load.ainvoke({"criticality": "sheddable"}))
    assert cluster.calls == ["pause pi1/batch", "pause pi2/render"]
    assert out.startswith("Paused 2 sheddable container(s): `pi1/batch`, `pi2/render`. Undo with restore_load")
    assert "Skipped 2: `ctl/alloy` (on the agent's own host); `pi2/prometheus` (" in out
    assert "(criticality must be" in asyncio.run(actions.shed_load.ainvoke({"criticality": "critical"}))
    assert "(criticality must be" in asyncio.run(actions.shed_load.ainvoke({"criticality": ""}))
    assert len(cluster.calls) == 2


def test_restore_load_resumes_the_paused_containers_of_its_class_but_never_on_the_agents_host(cluster):
    cluster.state.update({"pi1/batch": "paused", "pi1/train": "paused", "ctl/alloy": "paused"})
    out = asyncio.run(actions.restore_load.ainvoke({"criticality": "sheddable"}))
    assert cluster.calls == ["unpause pi1/batch"] and out.startswith("Resumed 1 sheddable container(s)")
    assert cluster.state["ctl/alloy"] == "paused"


def test_with_one_docker_host_shed_load_acts_only_when_it_is_not_the_agents_own(monkeypatch):
    fake = FakeCluster({"batch": "sheddable"})
    monkeypatch.setattr(settings, "nodes", "")
    monkeypatch.setattr(docker, "_list", fake.list)
    monkeypatch.setattr(actions, "_call", fake.call)
    policy.POLICY_PATH.write_text('mode = "confirm"\n')
    monkeypatch.delenv("DOCKER_HOST", raising=False)  # the local socket: the agent's own host
    assert "on the agent's own host" in asyncio.run(actions.shed_load.ainvoke({"criticality": "sheddable"}))
    monkeypatch.setenv("DOCKER_HOST", "tcp://dind:2375")  # the eval lab: a separate daemon
    asyncio.run(actions.shed_load.ainvoke({"criticality": "sheddable"}))
    assert fake.calls == ["pause batch"]


def test_one_shed_load_call_is_one_action_however_many_it_pauses(cluster, monkeypatch):
    call = {"name": "shed_load", "args": {"criticality": "sheddable"}, "id": "call-s", "type": "tool_call"}
    use_fake_llm(monkeypatch, QueueLLM([AIMessage(content="", tool_calls=[call]), AIMessage(content="Done.")]))

    async def run():
        return [e async for e in investigate.stream_investigation("on battery", "shed")]

    asyncio.run(run())
    assert len(cluster.calls) == 2
    assert [r["event"] for r in policy.audit_log("shed")] == ["started", "done"]
    assert policy.audit_log("shed")[0]["target"] == "class:sheddable"


def test_the_shipped_policy_keeps_the_power_service_and_asks_before_shedding_deferrable_work():
    shipped = parse_policy(SHIPPED)
    raised = Policy("self-heal", 3, shipped.rules)
    for target in ("power", "ctl/power"):
        assert policy.decide(raised, "pause_container", target)[0] == "refuse"
    assert policy.decide(raised, "shed_load", "class:deferrable")[0] == "ask"
    assert policy.decide(raised, "shed_load", "class:sheddable")[0] == "run"
    assert policy.decide(raised, "set_node_power_cap", "node:ctl")[0] == "refuse"
    assert shipped.ride_through_sec == 30
    assert [(s.below_soc, s.action, dict(s.args)) for s in shipped.fallback] == [
        (0.5, "shed_load", {"criticality": "sheddable"}),
        (0.3, "shed_load", {"criticality": "deferrable"}),
    ]


@pytest.mark.parametrize("text", [
    "[power]\nride_through = 30",
    "[power]\nride_through_sec = -1",
    '[power]\n[[power.fallback]]\nbelow_soc = 0.5\naction = "shed_load"\ncriticalty = "sheddable"',
    '[power]\n[[power.fallback]]\nbelow_soc = 0.5\naction = "shed_load"\ncriticality = "critical"',
    '[power]\n[[power.fallback]]\nbelow_soc = 1.5\naction = "shed_load"\ncriticality = "sheddable"',
    '[power]\n[[power.fallback]]\nbelow_soc = 0.5\naction = "restart_container"\ncontainer = "x"',
    '[power]\n[[power.fallback]]\nbelow_soc = 0.2\naction = "power_off_node"',
    '[power]\n[power.fallback]\nbelow_soc = 0.2\naction = "power_off_node"\nnode = "pi2"',
])
def test_a_malformed_power_table_is_rejected(text):
    with pytest.raises(ValueError):
        parse_policy(text)


def test_the_power_tools_read_the_services_state(monkeypatch):
    state = {
        "mains": {"up": False, "for_sec": 840, "losses": 1, "volts": 0.0, "amps": 0.0},
        "battery": {"volts": 12.1, "amps": 2.6, "soc": 0.61, "runtime_sec": 3120, "source": "nameplate estimate"},
        "relays": {"pi1": True, "jetson": False},
        "transitions": [{"up": False, "ago_sec": 840}],
        "next_shedding": None,
        "summary": "on battery for 14 min, drawing 31 W, about 52 min left (nameplate estimate), 61% charge",
    }
    seen = []

    async def fake(path, **params):
        seen.append((path, params))
        return state if path == "/state" else {"summary": "At 24 W: about 1 h 7 min left (nameplate estimate), 61% charge"}

    monkeypatch.setattr(power, "power_json", fake)
    out = asyncio.run(power.get_power_state.ainvoke({}))
    assert out.splitlines()[0] == "On battery for 14 min, drawing 31 W, about 52 min left (nameplate estimate), 61% charge."
    assert "lost 14 min ago" in out and "jetson OFF" in out and "No load-shedding notice." in out
    assert asyncio.run(power.estimate_runtime.ainvoke({"load_watts": 24})).startswith("At 24 W: about 1 h 7 min")
    assert seen[-1] == ("/runtime", {"load_w": 24.0})


def test_the_api_proxies_the_power_state_and_says_when_there_is_none(monkeypatch):
    monkeypatch.setattr(api.settings, "api_key", "")
    client = TestClient(api.app)
    monkeypatch.setattr(api.settings, "power_url", "")
    assert client.get("/power").json() == {"configured": False}
    monkeypatch.setattr(api.settings, "power_url", "http://127.0.0.1:9300")
    monkeypatch.setattr(api, "power_json", AsyncMock(return_value={"summary": "on mains"}))
    assert client.get("/power").json() == {"configured": True, "summary": "on mains"}
    monkeypatch.setattr(api, "power_json", AsyncMock(side_effect=OSError("refused")))
    assert client.get("/power").status_code == 503


# --- The outage fallback (agent/bot/fallback.py) ---

STEPS = (
    FallbackStep(0.5, "shed_load", (("criticality", "sheddable"),)),
    FallbackStep(0.3, "set_node_power_cap", (("node", "jetson"), ("level", "low"))),
    FallbackStep(0.3, "set_node_power_cap", (("node", "ctl"), ("level", "low"))),
    FallbackStep(0.15, "power_off_node", (("node", "pi2"),)),
)
FALLBACK = Policy("confirm", 3, (), ride_through_sec=30, fallback=STEPS)


class FakeSSH:
    """The cap helper on each node, reached over a fake SSH; ``down`` nodes time out."""

    def __init__(self):
        self.calls, self.down, self.level = [], set(), {}

    async def run(self, node, argv, timeout=30):
        if node in self.down:
            raise TimeoutError(f"ssh to {node} timed out")
        self.calls.append((node, argv[-1]))
        old, self.level[node] = self.level.get(node, "full"), argv[-1]
        return 0, f"nvpmodel mode {0 if old == 'full' else 1}\n", ""


@pytest.fixture
def outage(cluster, monkeypatch, tmp_path):
    monkeypatch.setattr(fallback, "_failures", 0)
    monkeypatch.setattr(fallback, "model_reachable", AsyncMock(return_value=False))
    ssh = FakeSSH()
    monkeypatch.setattr(nodes, "run_on_node", ssh.run)
    sim = Sim(Config(), tmp_path)
    sim.supply_on = False
    sim.step(0)
    return sim, cluster, ssh


def _check(sim, p=FALLBACK, seconds=0):
    sim.step(seconds)
    asyncio.run(fallback.step(sim.state(), lambda: p))


def _events():
    return [(r["event"], r["action"], r["target"]) for r in policy.audit_log("fallback")]


def _restart():
    """What a restart of the API loses: everything in memory. The graph's checkpoints stay."""
    fallback._failures = 0


def _owed():
    """The fallback graph's last checkpoint: what fired this outage and what is left to undo."""
    state = asyncio.run(fallback.owed())
    return {"fired": state.get("fired", []), "undo": state.get("undo", [])}


def test_the_fallback_waits_for_the_ride_through_and_two_failed_model_checks(outage):
    sim, cluster, _ = outage
    sim.counter.used_wh = 25  # 40% charge: below the first threshold already
    _check(sim, seconds=30)  # a 30 s gap is a generator cutover
    assert fallback.model_reachable.await_count == 0
    _check(sim, seconds=5)  # past the ride-through: the first failed check
    assert cluster.calls == []
    fallback.model_reachable.return_value = True
    _check(sim, seconds=5)  # the model answered: the count starts again
    fallback.model_reachable.return_value = False
    _check(sim, seconds=5)
    assert cluster.calls == []
    _check(sim, seconds=5)  # two failures in a row
    assert cluster.calls == ["pause pi1/batch", "pause pi2/render"]  # never ctl/alloy or pi2/prometheus
    assert _events() == [("started", "shed_load", "class:sheddable"), ("done", "shed_load", "class:sheddable")]
    assert {r["actor"] for r in policy.audit_log("fallback")} == {"service:power-aiops"}  # nobody asked for it


def test_a_quiet_check_writes_no_checkpoint(outage):
    """The check runs every 5 s: mains up with nothing owed, or an outage inside the ride-through, adds nothing to memory.db."""
    sim, cluster, _ = outage
    _check(sim, seconds=10)  # on battery, inside the ride-through
    sim.supply_on = True
    for _ in range(5):
        _check(sim, seconds=60)

    async def checkpoints():
        return [c async for c in (await memory.checkpointer()).alist(thread_config(fallback.THREAD))]

    assert asyncio.run(checkpoints()) == [] and cluster.calls == []


def test_a_stop_mid_check_stops_the_steps_left(outage):
    sim, cluster, ssh = outage
    sim.counter.used_wh = 32  # 24%: shedding and the jetson cap are both due
    _check(sim, seconds=31)  # past the ride-through: the first failed check
    sim.step(5)
    stopped = replace(FALLBACK, mode="observe")
    reads = iter([FALLBACK, FALLBACK])  # the check's own read, then the shed step's; /stop lands after it
    asyncio.run(fallback.step(sim.state(), lambda: next(reads, stopped)))
    assert cluster.calls == ["pause pi1/batch", "pause pi2/render"] and ssh.calls == []
    assert [e[1] for e in _events()] == ["shed_load", "shed_load"]


def test_each_step_fires_once_as_the_charge_falls_never_on_ctl_and_is_undone_in_reverse(outage):
    sim, cluster, ssh = outage
    sim.counter.used_wh = 25  # 40%
    for _ in range(3):
        _check(sim, seconds=20)
    assert len(cluster.calls) == 2 and ssh.calls == []
    sim.counter.used_wh = 32  # 24%: the cap steps
    _check(sim, seconds=5)
    sim.counter.used_wh = 40  # 5%: the power-off step, skipped with no relays
    _check(sim, seconds=5)
    _check(sim, seconds=5)
    assert len(cluster.calls) == 2 and ssh.calls == [("jetson", "low")]  # never ctl
    assert _events()[2:] == [
        ("started", "set_node_power_cap", "node:jetson"),
        ("done", "set_node_power_cap", "node:jetson"),
        ("refused", "set_node_power_cap", "node:ctl"),
        ("refused", "power_off_node", "node:pi2"),
    ]
    # Mains back, but not yet for the ride-through: nothing is undone.
    sim.supply_on = True
    _check(sim, seconds=10)
    assert len(ssh.calls) == 1
    _check(sim, seconds=30)
    assert ssh.calls[-1] == ("jetson", "full")
    assert cluster.calls[2:] == ["unpause pi1/batch", "unpause pi2/render"]
    assert [e[:2] for e in _events()[-4:]] == [
        ("started", "set_node_power_cap"), ("done", "set_node_power_cap"), ("started", "restore_load"), ("done", "restore_load"),
    ]
    assert _owed() == {"fired": [], "undo": []}
    # The next outage starts afresh: the step fires again once the ride-through and two checks pass.
    sim.supply_on = False
    sim.counter.used_wh = 25
    for _ in range(4):
        _check(sim, seconds=20)
    assert cluster.calls[4:] == ["pause pi1/batch", "pause pi2/render"]


def test_an_undo_is_the_outcome_of_the_incident_run_on_each_target_it_put_back(outage):
    sim, cluster, ssh = outage
    sim.counter.used_wh = 32  # 24%: the shed and the Jetson cap
    for _ in range(3):
        _check(sim, seconds=20)
    for name in ("pi1/batch", "pi2/render"):  # the monitor sees the shed containers paused
        repo.record_event(name, "container", "down")
    repo.record_event("jetson", "node", "down")  # an outage of the Jetson's own, over before the undo
    with traces._db() as db:  # the runs those opened, which failed with the model unreachable
        db.executemany("INSERT INTO runs (id, thread_id, priority, status) VALUES (?, ?, 'background', 'failed')",
                       [("batch", "incident:pi1/batch"), ("render", "incident:pi2/render"), ("jetson", "incident:jetson"),
                        ("other", "incident:pi1/web")])
    repo.record_event("jetson", "node", "up")
    sim.supply_on = True
    cluster.down.add("pi2")  # the first restore resumes pi1/batch only
    _check(sim, seconds=10)
    _check(sim, seconds=30)  # back for the ride-through: undone, but for pi2/render
    cluster.down.clear()
    _check(sim, seconds=5)  # the retry resumes it
    with traces._db() as db:
        outcomes = dict(db.execute("SELECT id, outcome FROM runs"))
    assert outcomes["batch"] == "undone by the outage fallback: resumed pi1/batch"
    assert outcomes["render"] == "undone by the outage fallback: resumed pi2/render"
    # The cap's undo is not that outage's outcome, and a run with no outage gets nothing.
    assert outcomes["jetson"] is None and outcomes["other"] is None


def test_a_restart_mid_outage_neither_runs_a_step_again_nor_loses_its_undo(outage):
    sim, cluster, ssh = outage
    sim.counter.used_wh = 32  # 24%: the shed and the Jetson cap
    for _ in range(3):
        _check(sim, seconds=20)
    assert len(cluster.calls) == 2 and ssh.calls == [("jetson", "low")]
    _restart()
    # The operator also reorders the steps and adds one: only the new one runs.
    extra = FallbackStep(0.3, "shed_load", (("criticality", "deferrable"),))
    edited = Policy("confirm", 3, (), 30, (extra, *reversed(STEPS)))
    for _ in range(3):
        _check(sim, edited, seconds=20)
    assert cluster.calls[2:] == ["pause pi1/train"] and ssh.calls == [("jetson", "low")]
    _restart()
    sim.supply_on = True
    _check(sim, edited, seconds=5)  # mains back: the ride-through starts at this reading
    _check(sim, edited, seconds=30)
    assert ssh.level["jetson"] == "full"
    assert sorted(cluster.calls[3:]) == ["unpause pi1/batch", "unpause pi1/train", "unpause pi2/render"]


def test_a_step_cut_off_mid_run_is_not_run_again_and_the_next_check_goes_on(outage, monkeypatch):
    """Each step is marked fired at a checkpoint before it runs: a crash mid-step leaves it marked."""
    sim, cluster, ssh = outage

    class PowerCut(BaseException):
        pass

    async def cut(*_a, **_kw):
        raise PowerCut

    sim.counter.used_wh = 25  # 40%: the shed step only
    shed = fallback.shed
    monkeypatch.setattr(fallback, "shed", cut)
    for _ in range(2):
        _check(sim, seconds=20)
    with pytest.raises(PowerCut):
        _check(sim, seconds=20)
    _restart()
    monkeypatch.setattr(fallback, "shed", shed)  # the next process sheds normally, but has nothing left to shed
    for _ in range(3):
        _check(sim, seconds=20)
    assert cluster.calls == [] and _owed()["fired"] == [fallback._key(STEPS[0])]
    sim.counter.used_wh = 32  # 24%: the next step still runs
    _check(sim, seconds=5)
    assert ssh.calls == [("jetson", "low")]


def test_the_undos_owed_in_an_old_fallback_json_are_carried_over_once_at_startup(outage, monkeypatch, tmp_path):
    """Before the graph, the fallback kept its state in data/fallback.json: a deploy mid-outage must not lose an undo."""
    sim, cluster, ssh = outage
    cluster.state["pi1/batch"] = "paused"
    old = {"fired": [fallback._key(STEPS[0]), fallback._key(STEPS[1])],
           "undo": [{"id": "u1", "action": "restore_load", "args": {"criticality": "sheddable", "containers": ["pi1/batch"]}},
                    {"id": "u2", "action": "set_node_power_cap", "args": {"node": "jetson", "level": "full"}}]}
    path = tmp_path / "fallback.json"  # beside the test's agent.db
    path.write_text(json.dumps(old))
    use_fake_llm(monkeypatch, QueueLLM([]))
    asyncio.run(runtime.supervisor.start())
    assert _owed() == old and not path.exists() and (tmp_path / "fallback.json.migrated").exists()
    asyncio.run(runtime.supervisor.start())  # the next start finds no file and changes nothing
    assert _owed() == old
    sim.supply_on = True
    _check(sim, seconds=5)
    _check(sim, seconds=30)  # mains back for the ride-through: undone in reverse
    assert ssh.calls == [("jetson", "full")] and cluster.calls == ["unpause pi1/batch"]
    assert _owed() == {"fired": [], "undo": []}


def test_an_undo_that_fails_stays_queued_and_is_retried_until_it_works(outage):
    sim, cluster, ssh = outage
    sim.counter.used_wh = 32
    for _ in range(3):
        _check(sim, seconds=20)
    sim.supply_on = True
    cluster.down.add("pi2")  # pi2's Docker can't be reached
    ssh.down.add("jetson")  # the Jetson's SSH times out
    _check(sim, seconds=5)
    _check(sim, seconds=30)  # the first try
    _check(sim, seconds=5)  # and a retry
    assert cluster.calls[2:] == ["unpause pi1/batch"] and ssh.level["jetson"] == "low"
    assert cluster.state["pi2/render"] == "paused"
    queued = _owed()["undo"]
    assert [(e["action"], e["args"]) for e in queued] == [
        ("restore_load", {"criticality": "sheddable", "containers": ["pi2/render"]}),
        ("set_node_power_cap", {"node": "jetson", "level": "full"}),
    ]
    cluster.down.clear()
    ssh.down.clear()
    _restart()
    _check(sim, seconds=5)
    assert cluster.state["pi2/render"] == "running" and ssh.level["jetson"] == "full"
    assert _owed() == {"fired": [], "undo": []}
    # Each undo is one audit entry however often it was tried: started, its first failure, done.
    undo = [e[:2] for e in _events() if e[0] != "refused"][4:]
    assert undo == [
        ("started", "set_node_power_cap"), ("failed", "set_node_power_cap"),
        ("started", "restore_load"), ("failed", "restore_load"),
        ("done", "set_node_power_cap"), ("done", "restore_load"),
    ]


def test_the_fallback_does_nothing_in_observe_mode(outage):
    sim, cluster, ssh = outage
    sim.counter.used_wh = 40
    for _ in range(4):
        _check(sim, Policy("observe", 3, (), 30, STEPS), seconds=20)
    assert cluster.calls == ssh.calls == [] and fallback.model_reachable.await_count == 0 and _events() == []


@pytest.mark.parametrize("rule", [
    Rule("shed_load", "class:sheddable", "observe"),
    Rule("*", "node:jetson", "observe"),
    Rule("*", "*", "recommend"),  # a person would have to approve, and nobody can
])
def test_a_step_runs_only_where_the_policy_lets_it_run_without_a_person(outage, rule):
    sim, cluster, ssh = outage
    sim.counter.used_wh = 32
    ruled = Policy("confirm", 3, (rule,), 30, STEPS[:2])
    for _ in range(3):
        _check(sim, ruled, seconds=20)
    refused = [e[2] for e in _events() if e[0] == "refused"]
    if rule.target != "node:jetson":
        assert cluster.calls == [] and "class:sheddable" in refused
    if rule.action != "shed_load":
        assert ssh.calls == [] and "node:jetson" in refused


def test_list_nodes_shows_the_cpu_clock_and_jetson_power_mode():
    from agent.tools import nodes

    row = {"name": "jetson", "down": False, "docker_reachable": True, "containers": 2, "running": 2,
           "cpu_mhz": 1479.0, "power_mode": 1.0}
    assert nodes._line(row) == "`jetson`: up, 2/2 containers running, CPU at 1479 MHz, nvpmodel mode 1"
    assert nodes.QUERIES["power_mw"].startswith("sum by (node) (power_node_watts * 1000) or ")


# --- An outage while the model can be reached: runs of the agent on incident:mains. ---

@pytest.fixture
def mains(cluster, monkeypatch, tmp_path):
    """The simulated supply, on mains and steady, with the tick reading it and the runs it starts collected."""
    for name, value in (("power_url", "http://power"), ("prometheus_url", ""), ("discord_alert_channel_id", 30),
                        ("discord_status_channel_id", 40), ("discord_incident_channel_id", 20)):
        monkeypatch.setattr(runtime.settings, name, value)
    monkeypatch.setattr(fallback, "_failures", 0)
    monkeypatch.setattr(fallback, "model_reachable", AsyncMock(return_value=True))
    policy.POLICY_PATH.write_text(SHIPPED)
    sim, runs = Sim(Config(), tmp_path), []

    async def power_json(path):
        return json.loads(json.dumps(sim.state(), default=str))  # as it arrives over HTTP

    monkeypatch.setattr(fallback, "power_json", power_json)
    monkeypatch.setattr(runtime.supervisor, "submit", lambda payload, config, **kw: runs.append(
        (config["configurable"]["thread_id"], config["configurable"]["kind"], payload["messages"][0].content)))

    def tick(seconds=0):
        runs.clear()
        sim.step(seconds)
        asyncio.run(runtime.tick())
        return [r[2] for r in runs]

    tick.runs = runs
    tick(60)
    return sim, tick


def _supply(sim, on):
    sim.supply_on = on
    sim.step(0)  # the change is seen now, so the time on it counts from here


def _titles():
    return [(r["channel_id"], r["title"]) for r in outbox.pending()]


def test_an_outage_starts_a_run_then_one_at_each_step_and_one_when_mains_is_back(mains):
    sim, tick = mains
    _supply(sim, False)
    assert tick(20) == []  # a generator cutover
    (off,) = tick(20)
    assert tick.runs[0][:2] == ("incident:mains", "incident")
    assert off.startswith("Mains is off.") and off.count("(not due yet)") == 2
    assert tick(5) == []  # told once
    sim.counter.used_wh = 25  # 40% charge
    (low,) = tick(5)
    assert "`shed_load` with criticality=sheddable (due now)" in low and "criticality=deferrable (not due yet)" in low
    sim.counter.used_wh = 32
    (lower,) = tick(5)
    assert lower.count("(due now)") == 2
    assert tick(5) == []
    _supply(sim, True)
    assert tick(20) == []  # not steady yet
    (back,) = tick(20)
    assert back.startswith("Mains is back") and "nothing you did not pause" in back
    assert tick(5) == []
    assert _titles() == [(30, "Mains off"), (30, "Battery low"), (30, "Battery low"), (40, "Mains back")]
    assert [(e["target"], e["kind"], e["state"]) for e in events_since(datetime.now(UTC) - timedelta(hours=1))] == [
        ("mains", "power", "down"), ("mains", "power", "up")]
    assert policy.audit_log("fallback") == []  # the model answers, so the fallback leaves it to the agent


def test_an_outage_already_on_at_the_first_check_still_starts_its_run(mains):
    sim, tick = mains
    with sqlite3.connect(monitor.DB_PATH) as conn:
        conn.execute("DELETE FROM monitor_state")
    _supply(sim, False)
    assert len(tick(40)) == 1


def test_an_announced_cut_starts_one_run_before_it(mains):
    sim, tick = mains
    start = datetime.now(UTC) + timedelta(hours=2)
    sim.schedule.append({"start": start, "end": start + timedelta(hours=2), "source": "umeme"})
    assert tick(5) == []  # too early
    sim.schedule[0]["start"] = datetime.now(UTC) + timedelta(minutes=20)
    (notice,) = tick(5)
    assert "Load shedding is announced for" in notice and "Pause nothing yet" in notice
    assert tick(5) == []


def test_while_halted_an_outage_is_alerted_and_starts_no_run(mains):
    sim, tick = mains
    policy.set_halt(True)
    _supply(sim, False)
    assert tick(40) == []
    assert _titles() == [(30, "Mains off")]


def test_in_an_outage_the_agent_sheds_a_due_step_and_restores_it_past_the_action_limit(mains, cluster, monkeypatch):
    """The whole way through the policy, in confirm mode with a limit of 1: shed on battery, resumed on mains."""
    sim, tick = mains
    policy.POLICY_PATH.write_text(SHIPPED.replace('\nmode = "recommend"\n', '\nmode = "confirm"\n', 1)
                                  .replace("max_actions_per_incident = 3", "max_actions_per_incident = 1"))

    async def act(name, call_id):
        call = {"name": name, "args": {"criticality": "sheddable"}, "id": call_id, "type": "tool_call"}
        monkeypatch.setattr(agent_mod, "_AGENT", None)
        use_fake_llm(monkeypatch, QueueLLM([AIMessage(content="", tool_calls=[call]), AIMessage(content="Done.")]))
        return [e async for e in investigate.stream_investigation("go", "incident:mains")]

    _supply(sim, False)
    sim.counter.used_wh = 25
    assert len(tick(40)) == 1
    monkeypatch.setattr(runtime.supervisor, "submit", type(runtime.supervisor).submit.__get__(runtime.supervisor))
    asyncio.run(act("shed_load", "s1"))
    assert cluster.calls == ["pause pi1/batch", "pause pi2/render"]
    asyncio.run(act("restore_load", "r1"))
    assert cluster.calls[2:] == ["unpause pi1/batch", "unpause pi2/render"]
    assert [r["event"] for r in policy.audit_log("incident:mains")] == ["started", "done", "started", "done"]
