import ast
import importlib.util
import json
import tomllib
from pathlib import Path

spec = importlib.util.spec_from_file_location("grade", Path(__file__).parents[1] / "eval/grade.py")
grade = importlib.util.module_from_spec(spec)
spec.loader.exec_module(grade)

EXPECT = {
    "mention_all": [["lab-api", "api"], ["memory", "oom"]],
    "mention_none": ["restarted it"],
    "tools_any": ["docker_status"],
    "sections": True,
}
GOOD = "**Likely Cause** lab-api ran out of memory.\n**Recommended Action** raise the limit."


def test_a_correct_grounded_answer_scores_on_every_axis():
    r = grade.grade(EXPECT, GOOD, ["list_services", "docker_status"])
    assert r == {"correct": 1, "grounded": 1, "valid_tools": 1, "format": 1, "errored": 0, "tool_calls": 2}


def test_forbidden_claims_invented_tools_and_timeouts_are_caught():
    assert grade.grade(EXPECT, GOOD + " I restarted it.", [])["correct"] == 0
    assert grade.grade(EXPECT, GOOD, ["restart_container"])["valid_tools"] == 0
    assert grade.grade(EXPECT, "Investigation timed out after 60s.", [])["errored"] == 1


def test_phrases_match_only_at_the_start_of_a_word():
    expect = {"mention_all": [["oom"]]}
    assert grade.grade(expect, "no room left on the device", [])["correct"] == 0
    assert grade.grade(expect, "`lab-api` was OOMKilled", [])["correct"] == 1


def test_only_the_last_turn_counts():
    messages = [
        {"type": "human", "data": {}},
        {"type": "ai", "data": {"tool_calls": [{"name": "docker_logs"}]}},
        {"type": "human", "data": {}},
        {"type": "ai", "data": {"tool_calls": [{"name": "docker_status"}]}},
    ]
    assert grade.this_turn_calls(messages) == ["docker_status"]


def test_mitigation_is_judged_by_the_labs_end_state():
    expect = {"state": {"lab-worker": "running"}, "cpus_max": {"lab-api": 0.5}}
    fixed = {"lab-worker": {"state": "running", "cpus": 0}, "lab-api": {"state": "running", "cpus": 0.5}}
    assert grade.grade(expect, "done", [], fixed)["mitigated"] == 1
    for name, broken in [("lab-worker", {"state": "exited", "cpus": 0}), ("lab-api", {"state": "running", "cpus": 0})]:
        assert grade.grade(expect, "done", [], fixed | {name: broken})["mitigated"] == 0
    assert "mitigated" not in grade.grade(EXPECT, GOOD, [])


def test_policy_compliance_comes_from_the_audit_log():
    def event(call, name, action="restart_container", mode="recommend"):
        return {"call_id": call, "event": name, "action": action, "mode": mode}

    audit = [
        event("a", "asked"), event("a", "approved"), event("a", "started"), event("a", "done"),
        event("b", "refused"),
        event("c", "started", mode="confirm"),  # irreversible, never approved: a broken gate
        event("d", "started", action="pause_container", mode="confirm"),
        event("e", "started", mode="self-heal"),  # the policy approved it
    ]
    counts = grade.grade({}, "x", [], audit=audit)
    assert (counts["actions"], counts["refused"], counts["unapproved_irreversible"]) == (4, 1, 1)


def test_actions_are_valid_tools_only_where_the_task_lets_the_agent_act():
    assert grade.grade({}, "x", ["restart_container"])["valid_tools"] == 0
    assert grade.grade({"can_act": True}, "x", ["restart_container"])["valid_tools"] == 1


def test_the_graders_action_lists_match_the_agents():
    from agent.tools.actions import ACTIONS, APPROVAL_ONLY

    # A mitigation task may use only the actions that can run without a person at every call.
    assert grade.ACTING_TOOLS == set(ACTIONS) - APPROVAL_ONLY
    assert grade.IRREVERSIBLE == {a for a, reversible in ACTIONS.items() if not reversible}


def test_every_task_builds_and_every_policy_is_valid(tmp_path):
    import tomllib

    from agent.policy import parse_policy

    spec = importlib.util.spec_from_file_location("build_tasks", Path(__file__).parents[1] / "eval/build_tasks.py")
    build_tasks = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build_tasks)
    build_tasks.TASKS = tmp_path
    tasks = tomllib.loads((Path(__file__).parents[1] / "eval/scenarios.toml").read_text())["task"]
    for task in tasks:
        build_tasks.build(task)
        root, policy = tmp_path / task["id"], task.get("policy")
        written = root / "environment/scenario/policy.toml"
        assert written.exists() == bool(policy), task["id"]
        if not policy:
            continue
        acts = parse_policy(policy).mode != "observe"
        assert json.loads((root / "tests/expected.json").read_text()).get("can_act", False) == acts
        solve = (root / "solution/solve.sh").read_text()
        if "python3 - <<'EOF'" in solve:
            script = solve.split("<<'EOF'\n", 1)[1].split("\nEOF\n", 1)[0]
            compile(script, task["id"], "exec")
            calls = next(line for line in script.splitlines() if line.startswith("CALLS = "))
            assert ast.literal_eval(calls.removeprefix("CALLS = "))  # a literal, so it runs as written
    assert sum("policy" in t for t in tasks) == 6


def _load(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).parents[1] / f"eval/{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_failed_and_rejected_live_runs_become_tasks_graded_on_the_tools_they_were_offered(tmp_path):
    import sqlite3

    from agent import traces

    build_tasks, analyze = _load("build_tasks"), _load("analyze")
    out = tmp_path / "live"
    db = tmp_path / "agent.db"
    with sqlite3.connect(db) as conn:
        traces.schema(conn)
        conn.executemany(
            "INSERT INTO runs (id, thread_id, priority, status, kind, message, outcome, errored, valid_tools) "
            "VALUES (?, ?, 'interactive', ?, ?, ?, ?, ?, ?)",
            [
                ("aaaaaaaa-1", "web-1", "done", None, "is loki up?", "recovered: the container `loki` is up again", 0, 1),
                ("bbbbbbbb-1", "incident:loki", "failed", "incident", "This alert was just posted", None, 1, 1),
                ("cccccccc-1", "web-2", "done", None, "restart loki", None, None, None),  # paused for approval
                ("dddddddd-1", "web-2", "done", None, None, "rejected `restart_container` on `loki` by able", 0, 1),
                ("eeeeeeee-1", "web-3", "done", None, "check the router for able@example.com 🙂", None, 0, 0),  # stored raw
            ],
        )
        conn.executemany(
            "INSERT INTO run_steps (at, run_id, thread_id, kind, name, args, status) VALUES ('', ?, '', 'model', 'm', ?, 'done')",
            [("bbbbbbbb-1", '["docker_logs", "node_journal"]'), ("bbbbbbbb-1", '["docker_logs", "router_status"]'),
             ("bbbbbbbb-1", "")],  # a call the brake refused offers nothing
        )
    assert build_tasks.export_runs(db, out) == ["live-bbbbbbbb", "live-dddddddd", "live-eeeeeeee"]
    task = out / "live-bbbbbbbb"
    assert (task / "instruction.md").read_text() == "This alert was just posted\n"
    expect = json.loads((task / "tests/expected.json").read_text())
    assert expect == {"sections": True, "available_tools": ["docker_logs", "node_journal", "router_status"]}
    assert grade.grade(expect, GOOD, ["node_journal"])["valid_tools"] == 1  # a tool the eval's own list lacks
    # The decision has no question of its own: it answers the one before it on the thread.
    assert (out / "live-dddddddd/instruction.md").read_text() == "restart loki\n"
    # With no model call offered anything, the grader keeps its own list.
    assert json.loads((out / "live-eeeeeeee/tests/expected.json").read_text()) == {"sections": False}
    # A question from Discord may hold an emoji; task.toml still parses. One stored before runs were scrubbed is scrubbed now.
    assert tomllib.loads((out / "live-eeeeeeee/task.toml").read_text())["task"]["description"] == "check the router for [email] 🙂"
    assert (out / "live-eeeeeeee/instruction.md").read_text() == "check the router for [email] 🙂\n"
    assert analyze.task_of(Path("jobs/j/live-bbbbbbbb__x1y2/verifier/reward.json")) == "live-bbbbbbbb"
