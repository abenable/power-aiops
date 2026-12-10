import json
import shutil
import sqlite3
import sys
import tomllib
from contextlib import closing
from pathlib import Path

HERE = Path(__file__).parent
TASKS = HERE / "tasks"
LIVE = HERE / "live"  # failed live runs (export_runs), apart from the frozen dataset in tasks/
INFRA_ENV = {
    "PROMETHEUS_URL": "http://dind:9090",
    "LOKI_URL": "http://dind:3100",
    # A task's own policy; a task without one leaves the agent observe-only (read-only).
    "POLICY_FILE": "/scenario/policy.toml",
}
# How the reference solution reaches each expected end state through the Engine API.
FIX_CALLS = {"running": "restart", "paused": "pause"}


def write(path: Path, text: str, executable: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    if executable:
        path.chmod(0o755)


def toml_table(values: dict) -> str:
    # Not ASCII-escaped: TOML refuses the surrogate pairs json writes for an emoji in a live question.
    return "".join(f"{k} = {json.dumps(v, ensure_ascii=False)}\n" for k, v in values.items())


def reference_fix(expect: dict) -> str:
    """Python that puts the lab in the expected end state through its Docker API, as a correct agent would."""
    calls = [
        ("POST", f"/containers/{name}/{FIX_CALLS[state]}", None)
        for name, state in expect.get("state", {}).items()
        if state in FIX_CALLS
    ] + [("POST", f"/containers/{name}/update", {"NanoCpus": int(cap * 1e9)}) for name, cap in expect.get("cpus_max", {}).items()]
    if not calls:
        return ""
    return (
        "python3 - <<'EOF'\n"
        "import json, os, urllib.request\n"
        "base = os.environ['DOCKER_HOST'].replace('tcp://', 'http://', 1) + '/v1.40'\n"
        f"CALLS = {calls!r}\n"
        "for method, path, body in CALLS:\n"
        "    data = json.dumps(body).encode() if body else b''\n"
        "    headers = {'Content-Type': 'application/json'}\n"
        "    urllib.request.urlopen(urllib.request.Request(base + path, data, headers, method=method), timeout=60).read()\n"
        "EOF\n"
    )


def reference_solution(question: str, expect: dict) -> str:
    """A canned answer that satisfies the grader: proves environment + grader, not difficulty."""
    answer = "**Likely Cause**\n" + "; ".join(g[0] for g in expect.get("mention_all", []))
    answer += "\n\n**Recommended Action**\nSee above.\n"
    tools = expect.get("tools_any", [])[:1]
    trajectory = [
        {"type": "human", "data": {"content": question}},
        {"type": "ai", "data": {"content": "", "tool_calls": [{"name": t, "args": {}} for t in tools]}},
    ]
    return reference_fix(expect) + (
        "mkdir -p /logs/agent/power-aiops\n"
        f"cat > /logs/agent/power-aiops/answer.md <<'EOF'\n{answer}EOF\n"
        f"cat > /logs/agent/power-aiops/trajectory.json <<'EOF'\n{json.dumps(trajectory)}\nEOF\n"
    )


def write_step(root: Path, question: str, expect: dict) -> None:
    write(root / "instruction.md", question + "\n")
    write(root / "tests/expected.json", json.dumps(expect, indent=2))
    shutil.copy(HERE / "grade.py", root / "tests/grade.py")
    write(
        root / "tests/test.sh",
        "#!/bin/bash\npython3 /tests/grade.py /tests/expected.json /logs/agent/power-aiops\n",
        executable=True,
    )
    write(root / "solution/solve.sh", "#!/bin/bash\n" + reference_solution(question, expect), executable=True)


def build(task: dict, tasks: Path | None = None) -> None:
    root = (tasks or TASKS) / task["id"]
    shutil.rmtree(root, ignore_errors=True)
    shutil.copytree(HERE / "env", root / "environment")
    scenario = root / "environment/scenario"
    write(scenario / "compose.yaml", task.get("overlay") or "services: {}\n")
    write(scenario / "inject.sh", task.get("inject", "") + "\n")
    write(
        scenario / "env.sh",
        f"BASELINE_SEC={task.get('baseline_sec', 20)}\nSETTLE_SEC={task.get('settle_sec', 60)}\n",
    )

    steps = task.get("step")
    if policy := task.get("policy"):
        write(scenario / "policy.toml", policy)
        if tomllib.loads(policy).get("mode", "observe") != "observe":
            for expect in [s["expect"] for s in steps] if steps else [task["expect"]]:
                expect.setdefault("can_act", True)  # the grader then counts the actions as real tools
    config = (
        'schema_version = "1.3"\n'
        + ('multi_step_reward_strategy = "mean"\n' if steps else "")
        + "\n[task]\n"
        + toml_table({
            "name": f"marconi/{task['id']}",
            "description": task.get("question") or steps[0]["question"],
            "keywords": [task["category"], task["difficulty"]],
        })
        + "\n[metadata]\n"
        + toml_table({"category": task["category"], "difficulty": task["difficulty"]})
        + "\n[agent]\ntimeout_sec = 300\n\n[verifier]\ntimeout_sec = 60\n"
        + "\n[environment]\nbuild_timeout_sec = 1800\ncpus = 2\nmemory_mb = 4096\n"
        + "\n[environment.env]\n"
        + toml_table(INFRA_ENV | task.get("env", {}))
    )
    if steps:
        for i, step in enumerate(steps, 1):
            config += f'\n[[steps]]\nname = "step-{i}"\n'
            write_step(root / f"steps/step-{i}", step["question"], step["expect"])
    else:
        write_step(root, task["question"], task["expect"])
    write(root / "task.toml", config)


# Live runs worth a case: failed, or an answer the online checks marked errored or calling a tool it was not
# given, or an action the operator rejected (the run's outcome says the proposal was wrong).
FAILED = "status = 'failed' OR errored = 1 OR valid_tools = 0 OR outcome LIKE '%rejected `%'"


def export_runs(db: Path, out: Path | None = None) -> list[str]:
    """A Harbor task in ``out`` (``eval/live/``) for each failed live run in the agent's ``agent.db``; returns their ids.

    The instruction is the run's question, scrubbed as the agent scrubs what it stores (a run that resumed
    one, as an approval does, takes the question before it on its thread). ``available_tools`` is every
    tool its turn's model calls were offered, so ``valid_tools`` knows the node, network, security and
    power tools; an incident run must end with the two sections. What the answer should say is left for
    a person to add (``mention_all``): the lab is the frozen one in ``env/``, not the cluster the run saw.
    Needs the agent's package (``uv run``); building the frozen tasks does not.
    """
    from agent.scrub import scrub  # here: the frozen tasks build with the standard library alone
    from agent.traces import TURN

    with closing(sqlite3.connect(db)) as conn:
        runs = conn.execute(
            "SELECT id, kind, COALESCE(message, (SELECT p.message FROM runs p WHERE p.thread_id = r.thread_id "
            "AND p.message IS NOT NULL AND p.rowid < r.rowid ORDER BY p.rowid DESC LIMIT 1)) FROM runs r "
            f"WHERE {FAILED} ORDER BY rowid"
        ).fetchall()
        built = []
        for run_id, kind, question in runs:
            if not question:
                continue
            offered = sorted({t for (args,) in conn.execute(
                f"SELECT args FROM run_steps WHERE kind = 'model' AND args != '' AND run_id IN ({TURN})", (run_id,)
            ) for t in json.loads(args)})
            expect = {"sections": kind == "incident"} | ({"available_tools": offered} if offered else {})
            task_id = f"live-{run_id[:8]}"
            build({"id": task_id, "category": "live", "difficulty": "live", "question": scrub(question), "expect": expect},
                  out or LIVE)
            built.append(task_id)
    return built


def main() -> None:
    if sys.argv[1:2] == ["--runs"]:  # uv run python eval/build_tasks.py --runs data/agent.db
        built = export_runs(Path(sys.argv[2]))
        print(f"exported {len(built)} live runs into {LIVE}")
        return
    spec = tomllib.loads((HERE / "scenarios.toml").read_text())
    for task in spec["task"]:
        build(task)
    print(f"built {len(spec['task'])} tasks in {TASKS}")


if __name__ == "__main__":
    main()
