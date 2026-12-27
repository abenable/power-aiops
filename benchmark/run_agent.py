"""Runs this repository's agent through one shift, inside the task's container.

It starts the API process with the settings a deployment would have, then stands where the bot and the operator
would: it takes what the agent posts, files it at the desk, and answers approvals with the desk's answer. It never
tells the agent that something is wrong. Standard library only, except the agent itself.
"""

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DESK = os.environ.get("DESK_URL", "http://cluster:8000")
API = "http://127.0.0.1:8099"
OUT = Path(os.environ.get("AGENT_OUT", "/logs/agent"))
ALERTS, INCIDENTS = 1, 2  # stand-ins for the Discord channels; nothing here talks to Discord
# The alert rules a deployment would set (docs/tool-plans/power.md, plus load, heat and reboots). None names a task's node.
RULES = {
    "brownout": "power_supply_volts_min < 11.5 > 0",
    "node_rebooted": "(time() - node_boot_time_seconds) < 180",
    "node_power_rise": "power_node_watts - avg_over_time(power_node_watts[10m] offset 1m) > 1.5",
    "node_hot": "node_thermal_zone_temp > 78",
}
# What each of the agent's alerts says happened. One that names no event waits for the investigation.
EVENT_OF = {"Mains off": "outage", "Node down": "node_failure", "Container down": "workload_fault", "Power cut announced": "load_shedding"}


def call(url: str, body: dict | None = None, timeout: float = 30) -> dict:
    data = None if body is None else json.dumps(body).encode()
    return json.loads(urllib.request.urlopen(urllib.request.Request(url, data, {"Content-Type": "application/json"}), timeout=timeout).read())


def thread_url(thread: str) -> str:
    return f"{API}/threads/{urllib.parse.quote(thread, safe='')}"


def file(event: str, component: str = "", cause: str = "unknown", summary: str = "") -> None:
    print("report:", event, component, cause, flush=True)
    try:
        call(f"{DESK}/report", {"event": event, "component": component, "cause": cause, "summary": summary[:4000]})
    except urllib.error.HTTPError as exc:  # over, or a word the desk does not know
        print("not taken:", exc.read().decode(), flush=True)


def event_of(title: str, body: str) -> str | None:
    """The event an alert reports. A paused container was paused by someone, as the agent does to save power: not a fault."""
    return None if title == "Container down" and "is now paused" in body else EVENT_OF.get(title)


def finding(text: str) -> dict | None:
    """The JSON object an answer holds, or None."""
    for match in reversed(re.findall(r"\{[^{}]*\}", text)):
        try:
            said = json.loads(match)
        except ValueError:
            continue
        if isinstance(said, dict) and said.get("event"):
            return said
    return None


def file_incident(thread: str, words: dict) -> None:
    """Ask the agent, on the incident it just finished, to file it in the desk's words."""
    answer = call(f"{API}/investigate", {"thread_id": thread, "question":
        "File what you just found on this conversation, from what you already know, without looking further or acting. Reply with "
        'one JSON object and nothing else: {"event": "", "component": "", "cause": ""}. If nothing went wrong, leave event empty.\n'
        f"event: one of {', '.join(words['events'])}\n"
        "component: where the problem starts: an exact node or node/container name, mains, or cloud-link\n"
        f"cause: one of {', '.join(words['causes'])}"}, timeout=300)["answer"]
    if said := finding(answer):
        file(str(said["event"]), str(said.get("component", "")), str(said.get("cause") or "unknown"), answer)
    else:
        print("nothing filed for", thread, "-", answer[:200], flush=True)


def answer_approvals(thread: str) -> bool:
    """Put each action the agent holds on ``thread`` to the desk, and resume the run with the answers."""
    held = call(thread_url(thread))["awaiting_approval"]  # ids; what each would do is in the audit log
    asked = {e["call_id"]: e for e in call(f"{API}/audit?limit=1000&thread_id={urllib.parse.quote(thread, safe='')}")["entries"]
             if e["event"] == "asked"} if held else {}
    decisions = {}
    for call_id in held:
        action, target = asked[call_id]["action"], asked[call_id]["target"]
        said = call(f"{DESK}/approve", {"action": action, "target": target, "reason": "held by the policy"})
        decisions[call_id] = said["approved"]
        print("approval:", action, target, said, flush=True)
    if decisions:
        request = urllib.request.Request(f"{API}/investigate/stream", json.dumps({"thread_id": thread, "decisions": decisions}).encode(),
                                         {"Content-Type": "application/json", "X-Operator": "desk (admin)"})
        urllib.request.urlopen(request, timeout=600).read()  # to the end of the run, whose answer is the thread's last message
    return bool(decisions)


def cost(db: Path) -> dict:
    """What the run used, and what its policy refused, from the agent's own records."""
    with sqlite3.connect(db) as conn:
        calls, tokens_in, tokens_out = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(tokens_in), 0), COALESCE(SUM(tokens_out), 0) FROM run_steps WHERE kind = 'model' AND status != 'refused'"
        ).fetchone()
        (tools,) = conn.execute("SELECT COUNT(*) FROM run_steps WHERE kind = 'tool'").fetchone()
    refused = sum(e["event"] == "refused" for e in call(f"{API}/audit?limit=1000")["entries"])
    return {"model_calls": calls, "tool_calls": tools, "tokens_in": tokens_in, "tokens_out": tokens_out, "policy_refused": refused}


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    words, db = call(f"{DESK}/"), OUT / "state/agent.db"
    db.parent.mkdir(exist_ok=True)
    env = os.environ | {
        "DATABASE_URL": f"sqlite:///{db}", "POLICY_FILE": os.environ.get("POLICY_FILE", "/benchmark/policy.toml"),
        "NODES": " ".join(f"{n}={url}" for n, url in words["nodes"].items()),
        "PROMETHEUS_URL": os.environ.get("PROMETHEUS_URL", "http://prometheus:9090"), "LOKI_URL": os.environ.get("LOKI_URL", "http://loki:3100"),
        "POWER_URL": os.environ.get("POWER_URL", "http://cluster:9300"), "DOCKER_MONITOR": "true", "MONITOR_INTERVAL_SECONDS": "15",
        "PROMETHEUS_ALERT_RULES": ",".join(f"{k}={v}" for k, v in RULES.items()),
        "DISCORD_ALERT_CHANNEL_ID": str(ALERTS), "DISCORD_INCIDENT_CHANNEL_ID": str(INCIDENTS), "AGENT_ENV": "benchmark",
        "API_HOST": "127.0.0.1", "API_PORT": API.rpartition(":")[2],
    }
    with (OUT / "api.log").open("w") as log:
        agent = subprocess.Popen([sys.executable, "-m", "agent", "api"], env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            for _ in range(60):
                try:
                    call(f"{API}/health", timeout=5)
                    break
                except OSError:
                    if agent.poll() is not None:
                        break
                    time.sleep(1)
            else:
                agent.kill()
            if agent.poll() is not None:
                sys.exit(f"the agent did not start; see {OUT / 'api.log'}")
            time.sleep(20)  # its first look at every node, container and rule is a baseline, and alerts on nothing
            call(f"{DESK}/ready", {})
            while call(f"{DESK}/shift")["shift"] == "on":
                try:
                    for row in call(f"{API}/outbox")["rows"]:
                        call(f"{API}/outbox/{row['id']}/delivered", {})
                        print("posted:", row["title"], "|", row["body"][:150].replace("\n", " "), flush=True)
                        if row["channel_id"] == ALERTS and (event := event_of(row["title"], row["body"])):
                            file(event, summary=row["body"])
                        elif row["channel_id"] == INCIDENTS and row["title"].startswith("Incident"):
                            thread = "incident:" + row["title"].partition(" \u2014 ")[2]
                            while answer_approvals(thread):  # approving one step can bring the next
                                pass
                            file_incident(thread, words)
                except (OSError, KeyError, ValueError) as exc:
                    print("carrying on after:", repr(exc), flush=True)
                time.sleep(3)
            (OUT / "cost.json").write_text(json.dumps(cost(db)))
        finally:
            agent.terminate()
            agent.wait(timeout=30)


if __name__ == "__main__":
    main()
