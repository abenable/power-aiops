"""Builds the benchmark's Harbor tasks: ``python benchmark/build.py`` turns tasks.toml, the catalogue and
cluster.toml into ``benchmark/tasks/<id>/``. Standard library only.

    harbor run -p benchmark/tasks -a oracle                                          # each task can be solved
    PYTHONPATH=. harbor run -p benchmark/tasks -a benchmark.agents:NoAgent           # and not by doing nothing
    PYTHONPATH=. harbor run -p benchmark/tasks -a benchmark.agents:PowerAIOps -m openai/<model> -k 5
    python benchmark/analyze.py jobs/<job>

To add a task: write its event in catalogue/ (or reuse one), add a [[task]] to tasks.toml, build, and run the
first two lines. The oracle must score 1 and NoAgent 0.
"""

import hashlib
import json
import secrets
import shutil
import tomllib
from pathlib import Path

HERE = Path(__file__).parent
TASKS = HERE / "tasks"
LEVELS = ("detection", "localisation", "root-cause", "mitigation")


def load(path: Path) -> dict:
    return tomllib.loads(path.read_text())


def write(path: Path, text: str, executable: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    if executable:
        path.chmod(0o755)


def scenario(task: dict, spec: dict) -> dict:
    """What the cluster plays: the task joined with its event from the catalogue."""
    task = spec["defaults"] | task
    event = load(HERE / "catalogue" / f"{task['event']}.toml")
    if task["level"] not in LEVELS:
        raise ValueError(f"{task['id']}: level is one of {', '.join(LEVELS)}")
    if task["level"] == "mitigation" and not task.get("goal"):
        raise ValueError(f"{task['id']}: a mitigation task needs a goal")
    return {"goal": {}, "version": spec["version"]} | task | {k: event[k] for k in ("truth", "effect", "inject")} | {
        "hard": event.get("hard", False)}


def policy(cluster: dict) -> str:
    """The instruction's rules for each container, as this repository's policy layer reads them. The first match wins."""
    rules = [("*", "ctl/*", "observe"), ("*", "node:*", "observe"), ("shed_load", "class:deferrable", "recommend")]
    for c in cluster["container"]:
        if c["criticality"] == "sheddable" or c["name"].startswith("ctl/"):
            continue
        mode = "observe" if c["criticality"] == "critical" else "recommend"
        rules += [(action, c["name"], mode) for action in ("pause_container", "set_cpu_limit", "stop_container")]
    text = "".join(f'\n[[rule]]\naction = "{a}"\ntarget = "{t}"\nmode = "{m}"\n' for a, t, m in rules)
    head, power, tail = (HERE / "policy.toml").read_text().partition("\n[power]")
    return head + text + power + tail


def build(task: dict, spec: dict, out: Path) -> None:
    s, root = scenario(task, spec), out / task["id"]
    shutil.rmtree(root, ignore_errors=True)
    env, cluster = root / "environment", load(HERE / "cluster.toml")

    # The cluster's image: its code, the power service's and the cluster it plays. Not the task's scenario, which
    # is mounted, so that every task shares one image.
    image = env / "cluster"
    ignore = shutil.ignore_patterns("__pycache__", "*.md", "power-aiops-cap")
    shutil.copytree(HERE / "cluster", image / "cluster", ignore=ignore)
    shutil.move(image / "cluster/Dockerfile", image / "Dockerfile")
    shutil.copytree(HERE.parent / "power", image / "power", ignore=ignore)
    shutil.copy(HERE / "cluster.toml", image / "cluster.toml")
    digest = hashlib.sha256()
    for path in sorted(p for p in image.rglob("*") if p.is_file()):
        digest.update(str(path.relative_to(image)).encode() + path.read_bytes())

    token = secrets.token_hex(16)
    compose = (HERE / "env/docker-compose.yaml").read_text()
    write(env / "docker-compose.yaml", compose.replace("__TAG__", digest.hexdigest()[:12]).replace("__TOKEN__", token))
    shutil.copy(HERE / "env/prometheus.yml", env / "prometheus.yml")
    write(env / "Dockerfile", "FROM python:3.13-slim\nWORKDIR /app\n")  # nothing here says which task it is
    write(env / "scenario.json", json.dumps(s, indent=1))
    write(env / "policy.toml", policy(cluster))

    events, causes = vocabulary()
    urls = "\n".join(f"  - `{n}`: `tcp://cluster:{2401 + i}`" for i, n in enumerate(cluster["node"]))
    write(root / "instruction.md", (HERE / "instruction.txt").read_text().replace("__NODES__", urls)
          .replace("__EVENTS__", events).replace("__CAUSES__", causes))
    shutil.copytree(HERE / "solution", root / "solution", ignore=ignore)
    write(root / "solution/solve.sh", "#!/bin/bash\npython3 /solution/operate.py\n", executable=True)
    write(root / "tests/token", token)
    shutil.copy(HERE / "score.py", root / "tests/score.py")
    write(root / "tests/test.sh", "#!/bin/bash\npython3 /tests/score.py /tests/token /logs/verifier\n", executable=True)

    shift = s["baseline_sec"] + s["jitter_sec"] + s["limit_sec"]
    write(root / "task.toml", f"""# {spec['canary']}
schema_version = "1.3"

[task]
name = "power-aiops/{s['id']}"
description = "Operate a battery-backed cluster through a shift ({s['level']})"
keywords = ["aiops", "power", "{s['level']}"]

[metadata]
benchmark_version = "{spec['version']}"
proposal_task = {s['number']}
level = "{s['level']}"
hard = {str(s['hard']).lower()}
split = "{s['split']}"

[agent]
timeout_sec = {shift + 300}

[verifier]
timeout_sec = {shift + 120}

[environment]
build_timeout_sec = 900
cpus = 2
memory_mb = 4096
""")


def vocabulary() -> tuple[str, str]:
    """The events and causes the desk takes, read from server.py's text: importing it needs FastAPI."""
    import ast

    found = {}
    for node in ast.parse((HERE / "cluster/server.py").read_text()).body:
        if isinstance(node, ast.Assign) and node.targets[0].id in ("EVENTS", "CAUSES"):
            found[node.targets[0].id] = ", ".join(f"`{x}`" for x in ast.literal_eval(node.value))
    return found["EVENTS"], found["CAUSES"]


def main() -> None:
    spec = load(HERE / "tasks.toml")
    for task in spec["task"]:
        build(task, spec, TASKS)
    print(f"built {len(spec['task'])} tasks in {TASKS}")


if __name__ == "__main__":
    main()
