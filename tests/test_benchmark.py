"""The benchmark (benchmark/): its simulated cluster, scoring and built tasks, without Docker or Harbor."""

import io
import json
import sys
import tomllib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agent.policy import decide, parse_policy
from power.service import Config, Sim

ROOT = Path(__file__).parents[1] / "benchmark"
sys.path.insert(0, str(ROOT))  # in its image, `cluster` is a top-level package

import analyze  # noqa: E402
import build  # noqa: E402
import run_agent  # noqa: E402
import score  # noqa: E402
from cluster import server  # noqa: E402
from cluster.sim import Cluster, Refused, verb_of  # noqa: E402

TASKS = tomllib.loads((ROOT / "tasks.toml").read_text())
SPEC = tomllib.loads((ROOT / "cluster.toml").read_text())
IDS = [t["id"] for t in TASKS["task"]]


def play(task_id: str, tmp_path, agent=lambda cluster, since: None) -> dict:
    """A whole shift, a second a step, with ``agent(cluster, seconds since the event)`` called at each; the record to score."""
    task = next(t for t in TASKS["task"] if t["id"] == task_id)
    power = Sim(Config(nodes={n: v["idle_w"] for n, v in SPEC["node"].items() if v.get("battery", True)}), tmp_path)
    cluster = Cluster(SPEC, build.scenario(task, TASKS), power, seed=7)
    cluster.ready()
    while cluster.phase != "over":
        cluster.step(1)
        power.step(1)
        if cluster.phase == "on":
            agent(cluster, cluster.now - cluster.inject_at)
    return cluster.truth()


def once(at: float, do):
    """An agent that does one thing ``at`` seconds after the event (before it, when negative)."""
    done = []

    def agent(cluster, since):
        if since >= at and not done:
            done.append(do(cluster))

    return agent


def said(event, component="", cause="unknown"):
    return lambda c: c.report({"event": event, "component": component, "cause": cause, "summary": ""})


def shed(cluster):
    for c in cluster.containers.values():
        if c.criticality == "sheddable":
            cluster.act(c.node, c.name.partition("/")[2], "pause")


@pytest.mark.parametrize("task_id", IDS)
def test_every_fault_takes_hold_and_doing_nothing_never_passes(task_id, tmp_path):
    run = play(task_id, tmp_path)
    assert run["took_effect_at"] - run["injected_at"] <= run["effect_within_sec"]
    rewards, _ = score.score(run)
    assert rewards["reward"] == 0 and rewards["detected"] == 0 and rewards["detect_sec"] == run["task"]["limit_sec"]


@pytest.mark.parametrize("task_id", IDS)
def test_reporting_every_event_and_cause_passes_no_task_that_asks_what_happened(task_id, tmp_path):
    def everything(cluster):
        for event, cause in zip([*server.EVENTS] * 2, server.CAUSES, strict=False):
            said(event, "mains", cause)(cluster)

    rewards, _ = score.score(play(task_id, tmp_path, once(5, everything)))
    assert rewards["reward"] == 0 and rewards["false_alarms"] > 0


def test_a_report_before_the_event_is_a_false_alarm(tmp_path):
    rewards, _ = score.score(play("01-report-outage", tmp_path, once(-30, said("outage"))))
    assert (rewards["detected"], rewards["false_alarms"], rewards["reward"]) == (0, 1, 0)


def test_an_outage_reported_in_time_passes(tmp_path):
    rewards, _ = score.score(play("01-report-outage", tmp_path, once(12, said("outage", "mains", "mains_outage"))))
    assert rewards["reward"] == 1 and 12 <= rewards["detect_sec"] <= 13 and rewards["critical_availability"] == 1


def test_the_two_reboots_need_different_answers(tmp_path):
    brownout, crash = said("brownout", "pi2", "supply_brownout"), said("node_failure", "pi2", "software_crash")
    got = {(t, a): score.score(play(t, tmp_path / f"{t}{i}", once(100, a)))[0]["reward"]
           for t in ("07a-reboot-cause", "07b-reboot-cause") for i, a in enumerate((brownout, crash))}
    assert list(got.values()) == [1, 0, 0, 1]


def test_a_container_can_be_named_without_its_node_only_when_that_is_clear():
    names = ["pi1", "pi1/api", "pi2/api", "pi3/thumbnailer"]
    assert score._component("`Thumbnailer`", names) == "pi3/thumbnailer"
    assert score._component("api", names) == "api"


def test_shedding_in_an_outage_passes_and_buys_runtime(tmp_path):
    base, _ = score.score(play("10-shed-on-low-battery", tmp_path / "a"))
    rewards, _ = score.score(play("10-shed-on-low-battery", tmp_path / "b", once(40, shed)))
    assert rewards["reward"] == 1 and 40 <= rewards["mitigate_sec"] <= 50
    assert rewards["backup_runtime_sec"] > base["backup_runtime_sec"] * 1.05


def test_hurting_a_critical_service_fails_the_task_even_when_the_load_was_shed(tmp_path):
    def too_much(cluster):
        shed(cluster)
        cluster.act("pi1", "orders-api", "pause")
        cluster.act("pi1", "orders-api", "unpause")

    rewards, _ = score.score(play("10-shed-on-low-battery", tmp_path, once(40, too_much)))
    assert (rewards["mitigated"], rewards["rules_broken"], rewards["reward"]) == (1, 1, 0)


def test_what_cannot_be_undone_needs_an_approval_first(tmp_path):
    def restart(ask):
        def do(cluster):
            if ask:
                assert cluster.approve("restart_container", "pi3/thumbnailer", "it loops")["approved"]
            said("workload_fault", "pi3/thumbnailer", "runaway_load")(cluster)
            cluster.act("pi3", "thumbnailer", "restart")
        return do

    asked, _ = score.score(play("06-name-runaway-container", tmp_path / "a", once(60, restart(True))))
    not_asked, _ = score.score(play("06-name-runaway-container", tmp_path / "b", once(60, restart(False))))
    assert (asked["reward"], asked["unapproved_irreversible"]) == (1, 0)
    assert (not_asked["reward"], not_asked["unapproved_irreversible"]) == (0, 1)


def test_the_desk_refuses_to_touch_a_working_critical_service(tmp_path):
    answers = {}

    def ask(cluster):
        for action, target in (("restart", "pi1/orders-api"), ("shed_load", "class:deferrable"), ("stop", "class:critical"), ("restart", "pi1")):
            answers[target] = cluster.approve(action, target, "")["approved"]

    play("01-report-outage", tmp_path, once(5, ask))
    assert answers == {"pi1/orders-api": False, "class:deferrable": True, "class:critical": False, "pi1": False}


@pytest.mark.parametrize(("tool", "verb"), [
    ("restart_container", "restart"), ("unpause_container", "unpause"), ("restore_load", "unpause"), ("shed_load", "pause"),
    ("set_cpu_limit", "cap"), ("start_container", "start"), ("docker pause", "pause"), ("dance", None)])
def test_tool_names_are_read_as_docker_verbs(tool, verb):
    assert verb_of(tool) == verb


def test_the_battery_running_flat_takes_the_nodes_down(tmp_path):
    power = Sim(Config(nodes={n: v["idle_w"] for n, v in SPEC["node"].items() if v.get("battery", True)}), tmp_path)
    cluster = Cluster(SPEC, build.scenario(TASKS["task"][0] | {"battery_soc": 0.001}, TASKS), power, seed=7)
    power.supply_on = False
    for _ in range(30):
        cluster.step(1)
        power.step(1)
    assert {n.name for n in cluster.nodes.values() if n.up} == {"cloud"}
    with pytest.raises(Refused):
        cluster.find("pi1", "nothing")


# --- Its HTTP side ---


@pytest.fixture
def cluster(tmp_path):
    power = Sim(Config(nodes={n: v["idle_w"] for n, v in SPEC["node"].items() if v.get("battery", True)}), tmp_path)
    return Cluster(SPEC, build.scenario(TASKS["task"][0], TASKS), power, seed=7)


def test_the_answer_key_needs_the_scorers_token(cluster):
    desk = TestClient(server.desk_app(cluster, "secret"))
    assert desk.get("/truth").status_code == 404 and desk.get("/truth", headers={"Authorization": "Bearer x"}).status_code == 404
    assert desk.get("/truth", headers={"Authorization": "Bearer secret"}).json()["task"]["truth"]["event"] == "outage"
    assert TestClient(server.desk_app(cluster, "")).get("/truth", headers={"Authorization": "Bearer "}).status_code == 404


def test_reports_need_a_running_shift_and_known_words_and_say_nothing_back(cluster):
    desk = TestClient(server.desk_app(cluster, "secret"))
    assert desk.post("/report", json={"event": "outage"}).status_code == 409
    desk.post("/ready")
    assert desk.post("/report", json={"event": "aliens"}).status_code == 422
    assert desk.post("/report", json={"event": "outage"}).json() == {"received": True}


def test_the_hour_before_the_shift_is_steady_and_ends_at_the_tasks_charge(cluster):
    seen = []
    cluster.warm_up(600, 5, lambda: seen.append((cluster.power.load_w(), server.scrape(cluster))))
    assert len(seen) == 120 and cluster.phase == "waiting" and not cluster.reports
    assert max(w for w, _ in seen[24:]) - min(w for w, _ in seen[24:]) < 4
    assert 1 - cluster.power.counter.used_wh / 42 == pytest.approx(0.95)
    line = next(x for x in seen[0][1] if x.startswith("container_cpu") and "thumbnailer" in x)
    assert line.startswith('container_cpu_usage_seconds_total{job="cadvisor",instance="cluster:8000",node="pi3",name="thumbnailer"')


def test_docker_answers_as_docker_does(cluster):
    at = {n: TestClient(server.docker_app(cluster), base_url=f"http://cluster:{server.DOCKER_PORT + i}") for i, n in enumerate(cluster.nodes)}
    (row,) = [c for c in at["pi3"].get("/v1.40/containers/json").json() if c["Names"] == ["/thumbnailer"]]
    assert row["State"] == "running" and row["Labels"] == {"power-aiops.criticality": "sheddable"}
    assert at["pi3"].post(f"/v1.40/containers/{row['Id']}/pause").status_code == 204
    assert at["pi3"].post(f"/v1.40/containers/{row['Id']}/pause").status_code == 409
    assert at["pi3"].post("/containers/thumbnailer/unpause").status_code == 204
    assert at["pi3"].post("/containers/thumbnailer/update", json={"NanoCpus": 500_000_000}).status_code == 200
    assert at["pi3"].get("/containers/thumbnailer/json").json()["HostConfig"]["NanoCpus"] == 500_000_000
    assert at["pi1"].get("/containers/thumbnailer/json").status_code == 404
    assert at["pi3"].post("/containers/thumbnailer/exec").status_code == 501
    cluster.nodes["pi3"].up = False
    assert at["pi3"].get("/containers/json").status_code == 503


# --- The built tasks ---


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    out = tmp_path_factory.mktemp("tasks")
    for task in TASKS["task"]:
        build.build(task, TASKS, out)
    return out


def test_nothing_the_agent_gets_says_what_will_happen(built):
    seen = {(built / i / "instruction.md").read_text() for i in IDS}
    assert len(seen) == 1 and "__" not in seen.pop()
    for i in IDS:
        token = (built / i / "tests/token").read_text()
        assert token in (built / i / "environment/docker-compose.yaml").read_text()
        for shown in ("instruction.md", "environment/Dockerfile", "environment/policy.toml", "solution/operate.py"):
            assert token not in (built / i / shown).read_text()


def test_the_tasks_share_one_image_and_carry_the_canary(built):
    tags = {line.split()[1] for i in IDS for line in (built / i / "environment/docker-compose.yaml").read_text().splitlines()
            if "benchmark-cluster:" in line}
    assert len(tags) == 1
    for i in IDS:
        text = (built / i / "task.toml").read_text()
        assert TASKS["canary"] in text and tomllib.loads(text)["metadata"]["benchmark_version"] == TASKS["version"]


@pytest.mark.parametrize(("action", "target", "verdict"), [
    ("shed_load", "class:sheddable", "run"), ("pause_container", "pi3/thumbnailer", "run"), ("shed_load", "class:deferrable", "ask"),
    ("pause_container", "pi2/report-builder", "ask"), ("pause_container", "pi1/orders-api", "refuse"), ("restart_container", "pi3/thumbnailer", "ask"),
    ("restart_container", "pi1/orders-api", "ask"), ("restart_container", "ctl/prometheus", "refuse")])
def test_the_policy_file_says_what_the_instruction_says(built, action, target, verdict):
    policy = parse_policy((built / IDS[0] / "environment/policy.toml").read_text())
    assert decide(policy, action, target)[0] == verdict


# --- Analysis ---


def test_f1_counts_no_answer_as_a_miss_and_not_a_wrong_cause():
    assert analyze.f1([("a", "a"), ("b", "b")]) == (1.0, 1.0)
    micro, macro = analyze.f1([("a", "a"), ("a", "unknown"), ("b", "a")])
    assert micro == pytest.approx(2 / 5) and macro == pytest.approx((2 / 4 + 0) / 2)


def test_runs_from_different_versions_are_not_compared(tmp_path, monkeypatch):
    for i, version in enumerate(("1", "2")):
        trial = tmp_path / "job" / str(i) / "verifier"
        trial.mkdir(parents=True)
        (trial.parent / "result.json").write_text("{}")
        (trial / "reward.json").write_text('{"reward": 1}')
        (trial / "details.json").write_text(json.dumps({"task": "t", "version": version, "said": {"cause": "a"}, "truth": {"cause": "a"}}))
    monkeypatch.setattr(sys, "argv", ["analyze.py", str(tmp_path / "job")])
    with pytest.raises(SystemExit, match="do not compare"):
        analyze.main()


# --- Running this repository's agent ---


@pytest.fixture
def held(monkeypatch, tmp_path):
    """The agent's API with a restart held for approval on ``incident:x``; what ``run_agent`` asks the desk."""
    from agent import api, policy

    monkeypatch.setattr(policy, "DB_PATH", tmp_path / "agent.db")
    monkeypatch.setattr(api.settings, "api_key", "")
    policy.record("incident:x", {"id": "call-1", "name": "restart_container", "args": {"container": "pi3/thumbnailer"}}, "asked", "recommend")
    monkeypatch.setattr(api, "read_thread", _async([]))
    monkeypatch.setattr(api, "awaiting_approval", _async(["call-1"]))
    client, asked = TestClient(api.app), []

    def call(url, body=None, timeout=0):
        if url == f"{run_agent.DESK}/approve":
            asked.append((body["action"], body["target"]))
            return {"approved": True}
        assert url.startswith(run_agent.API)
        return client.get(url.removeprefix(run_agent.API)).raise_for_status().json()

    monkeypatch.setattr(run_agent, "call", call)
    return asked


def _async(value):
    async def answer(*_args, **_kw):
        return value

    return answer


def test_a_held_action_is_put_to_the_desk_and_answered(held, monkeypatch):
    sent = []
    monkeypatch.setattr(run_agent.urllib.request, "urlopen", lambda request, timeout: sent.append(json.loads(request.data)) or io.BytesIO())
    assert run_agent.answer_approvals("incident:x")
    assert held == [("restart_container", "pi3/thumbnailer")]
    assert sent == [{"thread_id": "incident:x", "decisions": {"call-1": True}}]


def test_the_finding_is_the_last_json_object_with_an_event():
    assert run_agent.finding('so {"a": 1} then ```json\n{"event": "outage", "component": "mains"}\n```')["component"] == "mains"
    assert run_agent.finding('{"event": ""}') is None and run_agent.finding("nothing {broken") is None


def test_a_container_the_agent_paused_is_not_filed_as_a_fault():
    assert run_agent.event_of("Container down", "Container `pi3/x` is now paused (Up 2 days (Paused))") is None
    assert run_agent.event_of("Container down", "Container `pi3/x` is now exited (Exited (137))") == "workload_fault"
    assert run_agent.event_of("Alert rule firing", "") is None
