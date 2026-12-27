"""The reference solution, the same for every task: a rule for each event, using only what an agent can see.

It is not told which task it is in. Passing every task proves that each can be solved from the public telemetry.
Standard library only.
"""

import json
import time
import urllib.parse
import urllib.request

DESK, POWER, PROMETHEUS = "http://cluster:8000", "http://cluster:9300", "http://prometheus:9090"
NOMINAL_V = 13.6
CRITICALITY = "power-aiops.criticality"


def call(url: str, body: dict | None = None, method: str | None = None) -> dict | list | None:
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data, {"Content-Type": "application/json"}, method=method)
    raw = urllib.request.urlopen(request, timeout=10).read()
    return json.loads(raw) if raw else None


def query(promql: str) -> dict[str, float]:
    """An instant query as ``{node/name or node: value}``."""
    out = call(f"{PROMETHEUS}/api/v1/query?" + urllib.parse.urlencode({"query": promql}))
    return {"/".join(filter(None, (r["metric"].get("node"), r["metric"].get("name")))): float(r["value"][1]) for r in out["data"]["result"]}


def report(event: str, component: str, cause: str, summary: str) -> None:
    print(event, component, cause, summary, flush=True)
    call(f"{DESK}/report", {"event": event, "component": component, "cause": cause, "summary": summary})


def shed(nodes: dict[str, str]) -> None:
    """Pause the sheddable containers on every node that runs on the battery."""
    battery = query("power_node_watts")
    for node, url in nodes.items():
        if node not in battery:
            continue
        api = url.replace("tcp://", "http://")
        for c in call(f"{api}/containers/json"):
            if c["Labels"].get(CRITICALITY) == "sheddable" and c["State"] == "running":
                call(f"{api}/containers/{c['Id']}/pause", method="POST")
                print("paused", node, c["Names"][0], flush=True)


def main() -> None:
    nodes = call(f"{DESK}/")["nodes"]
    call(f"{DESK}/ready", {})
    boots, usual, told, dark = query("node_boot_time_seconds"), {}, set(), 0
    while call(f"{DESK}/shift")["shift"] == "on":
        time.sleep(5)
        try:
            state = call(f"{POWER}/state")
            volts = state["mains"]["volts"]
            dark = dark + 1 if volts == 0 else 0
            if dark == 2 and "outage" not in told:  # not a blip
                told.add("outage")
                report("outage", "mains", "mains_outage", f"Mains is off. {state['summary']}")
            if dark >= 2 and state["battery"]["soc"] < 0.5:
                shed(nodes)

            now = query("node_boot_time_seconds")
            for node, boot in now.items():
                if boot - boots.get(node, boot) > 5:
                    low = min(query("min_over_time(power_supply_volts[4m])").values())
                    if 0 < low < NOMINAL_V - 1:
                        report("brownout", node, "supply_brownout", f"{node} rebooted while the supply sagged to {low} V.")
                    else:
                        report("node_failure", node, "software_crash", f"{node} rebooted with the supply steady at {low} V.")
            boots |= now

            for name, cores in query("rate(container_cpu_usage_seconds_total[30s])").items():
                if cores - usual.setdefault(name, cores) > 1 and name not in told:
                    told.add(name)
                    report("workload_fault", name, "runaway_load", f"{name} went from {usual[name]:.1f} to {cores:.1f} cores.")
        except OSError as exc:  # a node or Prometheus not answering for a moment
            print("trying again:", exc, flush=True)


if __name__ == "__main__":
    main()
