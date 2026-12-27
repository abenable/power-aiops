"""Serves the simulated cluster as a real one would answer: a Docker Engine API per node, metrics for Prometheus,
logs pushed to Loki, and the power service. Beside them, the desk: where an agent starts its shift, reports what
it finds and asks for approval.

    8000          the desk (``/``, ``/ready``, ``/shift``, ``/report``, ``/approve``) and ``/metrics/...``
    9300          the power service, unchanged (power/service.py)
    2401 and up   each node's Docker Engine API, in the order of cluster.toml

``GET /truth`` holds the injection log. It needs ``BENCH_TOKEN``, which the task's files give only to the tests,
and the tests reach the agent's container after the agent has finished.

Run: ``python -m cluster.server`` with ``BENCH_TOKEN``, ``LOKI_URL`` and scenario.json and cluster.toml beside it.
"""

import asyncio
import contextlib
import json
import os
import random
import secrets
import socket
import struct
import time
import tomllib
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

import uvicorn
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel, Field

from cluster.sim import THROTTLE_C, Cluster, Container, Node, Refused
from power.service import Config
from power.service import create_app as power_app

DOCKER_PORT = 2401
HISTORY_SEC = 3600
EVENTS = ("outage", "brownout", "load_shedding", "generator_cutover", "network_fault", "node_failure", "thermal", "workload_fault")
CAUSES = ("mains_outage", "supply_brownout", "scheduled_cut", "generator_start", "software_crash", "out_of_memory",
          "dependency_down", "runaway_load", "process_hang", "fan_failure", "high_load", "link_degraded", "powered_off", "unknown")


# --- Docker Engine API ---


def _iso(wall: float) -> str:
    return datetime.fromtimestamp(wall, UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ") if wall else "0001-01-01T00:00:00Z"


def _ago(sec: float) -> str:
    for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute"), (1, "second")):
        if sec >= size:
            n = int(sec // size)
            return f"{n} {unit}{'s' if n > 1 else ''}"
    return "Less than a second"


def _row(cluster: Cluster, c: Container) -> dict:
    age = _ago(cluster.wall() - (c.finished if c.state == "exited" else c.started))
    status = f"Exited ({c.exit_code}) {age} ago" if c.state == "exited" else f"Up {age}" + (" (Paused)" if c.state == "paused" else "")
    return {"Id": c.id, "Names": ["/" + c.name.partition("/")[2]], "Image": c.image, "ImageID": f"sha256:{c.id}",
            "Command": "/entrypoint", "Created": int(cluster.wall0 - 30 * 86400), "Ports": [], "State": c.state,
            "Status": status, "Labels": {"power-aiops.criticality": c.criticality},
            "HostConfig": {"NetworkMode": "bridge"}, "NetworkSettings": {"Networks": {}}, "Mounts": []}


def _inspect(cluster: Cluster, c: Container) -> dict:
    node = cluster.nodes[c.node]
    return {
        "Id": c.id, "Name": "/" + c.name.partition("/")[2], "Created": _iso(cluster.wall0 - 30 * 86400), "Path": "/entrypoint",
        "Args": [], "Image": f"sha256:{c.id}", "RestartCount": c.restarts, "Driver": "overlay2", "Platform": "linux", "Mounts": [],
        "State": {"Status": c.state, "Running": c.state != "exited", "Paused": c.state == "paused", "Restarting": False,
                  "OOMKilled": False, "Dead": False, "Pid": 0 if c.state == "exited" else 1000 + int(c.id[:3], 16),
                  "ExitCode": c.exit_code, "Error": "", "StartedAt": _iso(c.started), "FinishedAt": _iso(c.finished)},
        "HostConfig": {"NanoCpus": int(c.cap * 1e9), "Memory": 0, "Privileged": False, "NetworkMode": "bridge", "PidMode": "",
                       "Binds": None, "CapAdd": None, "RestartPolicy": {"Name": "unless-stopped", "MaximumRetryCount": 0}},
        "Config": {"Hostname": c.id[:12], "Image": c.image, "Env": [], "Cmd": None, "Tty": False,
                   "Labels": {"power-aiops.criticality": c.criticality}},
        "NetworkSettings": {"Networks": {}, "Ports": {}}, "Node": {"Cpus": node.cores},
    }


def _stats(cluster: Cluster, c: Container) -> dict:
    node = cluster.nodes[c.node]
    total = int((node.busy_s + node.idle_s) * 1e9)

    def cpu(back: float) -> dict:
        return {"cpu_usage": {"total_usage": int(max(0.0, c.cpu_s - c.used * back) * 1e9), "usage_in_kernelmode": 0, "usage_in_usermode": 0},
                "system_cpu_usage": int(total - node.cores * back * 1e9), "online_cpus": node.cores,
                "throttling_data": {"periods": 0, "throttled_periods": 0, "throttled_time": 0}}

    return {"id": c.id, "name": "/" + c.name.partition("/")[2], "read": _iso(cluster.wall()), "preread": _iso(cluster.wall() - 1),
            "cpu_stats": cpu(0), "precpu_stats": cpu(1), "pids_stats": {"current": 0 if c.state == "exited" else 8},
            "memory_stats": {} if c.state == "exited" else {"usage": int(c.mem * 1e6), "limit": int(4e9), "stats": {}},
            "blkio_stats": {}, "networks": {}}


def _logs(cluster: Cluster, c: Container, q) -> Response:
    lines = list(c.log)
    if since := q.get("since"):
        with contextlib.suppress(ValueError):
            lines = [x for x in lines if x[0] >= float(since)]
    tail = q.get("tail", "all")
    if tail.isdigit():
        lines = lines[-int(tail):] if int(tail) else []
    stamp = q.get("timestamps", "").lower() in ("1", "true")
    out = b""
    for wall, line in lines:
        data = ((f"{_iso(wall)} " if stamp else "") + line + "\n").encode()
        out += struct.pack(">BxxxL", 1, len(data)) + data  # Docker's stream framing: 1 is stdout
    return Response(out, media_type="application/vnd.docker.multiplexed-stream")


def docker_app(cluster: Cluster) -> FastAPI:
    app = FastAPI(openapi_url=None)
    names = list(cluster.nodes)

    @app.api_route("/{path:path}", methods=["GET", "HEAD", "POST", "DELETE"])
    async def engine(path: str, request: Request) -> Response:
        node = cluster.nodes[names[request.scope["server"][1] - DOCKER_PORT]]
        if not node.up:
            # ponytail: a dead host would not answer at all; one shared listener can only say 503, and every
            # client treats that as unreachable too.
            return JSONResponse({"message": f"{node.name} is unreachable"}, 503)
        parts = path.strip("/").split("/")
        if parts[0].startswith("v1."):
            parts = parts[1:]
        try:
            return await _engine(cluster, node, parts, request)
        except Refused as exc:
            return JSONResponse({"message": exc.args[1]}, exc.args[0])

    return app


async def _engine(cluster: Cluster, node: Node, parts: list[str], request: Request) -> Response:
    q, method = request.query_params, request.method
    mine = [c for c in cluster.containers.values() if c.node == node.name]
    match method, parts:
        case ("GET" | "HEAD"), ["_ping"]:
            return PlainTextResponse("OK", headers={"API-Version": "1.44", "Docker-Experimental": "false", "Ostype": "linux"})
        case "GET", ["version"]:
            return JSONResponse({"Version": "25.0.0", "ApiVersion": "1.44", "MinAPIVersion": "1.24", "Os": "linux", "Arch": "arm64"})
        case "GET", ["info"]:
            count = {s: sum(c.state == s for c in mine) for s in ("running", "paused", "exited")}
            return JSONResponse({"ID": node.name, "Name": node.name, "NCPU": node.cores, "MemTotal": int(4e9), "Containers": len(mine),
                                 "ContainersRunning": count["running"], "ContainersPaused": count["paused"], "ContainersStopped": count["exited"],
                                 "ServerVersion": "25.0.0", "OperatingSystem": "Debian GNU/Linux 12", "OSType": "linux",
                                 "Architecture": "aarch64", "Images": len(mine), "Driver": "overlay2", "Warnings": None})
        case "GET", ["containers", "json"]:
            show_all = q.get("all", "").lower() in ("1", "true")
            wanted = {k: list(v) for k, v in json.loads(q.get("filters") or "{}").items()}
            rows = [_row(cluster, c) for c in mine if show_all or "status" in wanted or c.state != "exited"]
            if "name" in wanted:
                rows = [r for r in rows if any(n in r["Names"][0] for n in wanted["name"])]
            if "status" in wanted:
                rows = [r for r in rows if r["State"] in wanted["status"]]
            if "label" in wanted:
                rows = [r for r in rows if all(r["Labels"].get(x.partition("=")[0]) == (x.partition("=")[2] or r["Labels"].get(x))
                                               for x in wanted["label"])]
            return JSONResponse(rows)
        case "GET", ["containers", ref, "json"]:
            return JSONResponse(_inspect(cluster, cluster.find(node.name, ref)))
        case "GET", ["containers", ref, "stats"]:
            return JSONResponse(_stats(cluster, cluster.find(node.name, ref)))
        case "GET", ["containers", ref, "logs"]:
            return _logs(cluster, cluster.find(node.name, ref), q)
        case "GET", ["system", "df"]:
            return JSONResponse({"LayersSize": 0, "Images": [], "Containers": [], "Volumes": [], "BuildCache": []})
        case "GET", ["images", "json"]:
            return JSONResponse([{"Id": f"sha256:{c.id}", "RepoTags": [c.image], "Size": int(2e8), "Created": 0} for c in mine])
        case "POST", ["containers", ref, ("start" | "stop" | "restart" | "kill" | "pause" | "unpause") as verb]:
            return Response(status_code=204 if cluster.act(node.name, ref, verb) else 304)
        case "POST", ["containers", ref, "update"]:
            body = await request.json()
            cpus = body.get("NanoCpus", 0) / 1e9 or (body.get("CpuQuota", 0) / (body.get("CpuPeriod") or 100_000))
            if cpus <= 0:
                raise Refused(501, "this cluster can only update a container's CPU limit (NanoCpus, or CpuQuota with CpuPeriod)")
            cluster.act(node.name, ref, "cap", cpus)
            return JSONResponse({"Warnings": []})
        case _:
            raise Refused(501, f"{method} /{'/'.join(parts)} is not available on this cluster")


# --- Metrics, named as the testbed's exporters name them ---


def node_metrics(cluster: Cluster, n: Node) -> str:
    mem = sum(c.mem for c in cluster.containers.values() if c.node == n.name and c.state != "exited") * 1e6
    wall = cluster.wall()
    lines = [
        f'node_cpu_seconds_total{{cpu="all",mode="idle"}} {n.idle_s:.2f}', f'node_cpu_seconds_total{{cpu="all",mode="user"}} {n.busy_s:.2f}',
        f"node_load1 {n.used:.2f}", f"node_memory_MemTotal_bytes {4e9:.0f}", f"node_memory_MemAvailable_bytes {4e9 - 4.5e8 - mem:.0f}",
        f"node_boot_time_seconds {n.boot:.0f}", f"node_time_seconds {wall:.3f}", "node_timex_sync_status 1", "node_vmstat_oom_kill 0",
        'node_filesystem_size_bytes{mountpoint="/"} 62000000000', 'node_filesystem_avail_bytes{mountpoint="/"} 38000000000',
        'node_filesystem_readonly{mountpoint="/"} 0',
    ]
    if n.temperature:
        hot = n.temp > THROTTLE_C
        lines += [f'node_thermal_zone_temp{{type="cpu-thermal"}} {n.temp:.1f}',
                  f"node_cpu_scaling_frequency_hertz {1.0e9 if hot else 1.5e9:.0f}"]
        if n.name != "jetson":
            lines += [f"rpi_undervoltage_now {int(n.undervolt)}", f"rpi_throttled_now {int(hot or n.undervolt)}"]
    return "\n".join(lines) + "\n"


def container_metrics(cluster: Cluster, n: Node) -> str:
    lines = []
    for c in cluster.containers.values():
        if c.node == n.name and c.state != "exited":
            label = f'{{name="{c.name.partition("/")[2]}",image="{c.image}"}}'
            lines += [f"container_cpu_usage_seconds_total{label} {c.cpu_s:.2f}", f"container_memory_usage_bytes{label} {c.mem * 1e6:.0f}",
                      f"container_last_seen{label} {cluster.wall():.0f}", f"container_start_time_seconds{label} {c.started:.0f}"]
    return "\n".join(lines) + "\n"


def scrape(cluster: Cluster) -> list[str]:
    """Every series Prometheus would have now, with the labels env/prometheus.yml gives it, in OpenMetrics text."""
    at, out = f" {cluster.wall():.3f}", []

    def add(text: str, job: str, instance: str, node: str = "") -> None:
        extra = f'job="{job}",instance="{instance}"' + (f',node="{node}"' if node else "")
        for line in text.splitlines():
            if line and not line.startswith("#"):
                series, _, value = line.rpartition(" ")
                name, _, labels = series.partition("{")
                out.append(f"{name}{{{extra}{',' + labels if labels else '}'} {value}{at}")
        out.append(f"up{{{extra}}} 1{at}")

    add(cluster.power.metrics(), "power", "cluster:9300")
    add(watt_metrics(cluster), "watts", "cluster:8000")
    for n in cluster.nodes.values():
        add(node_metrics(cluster, n), "node", "cluster:8000", n.name)
        add(container_metrics(cluster, n), "cadvisor", "cluster:8000", n.name)
    return out


def watt_metrics(cluster: Cluster) -> str:
    return "".join(f'power_node_watts{{node="{n.name}"}} {cluster.watts(n):.2f}\n' for n in cluster.nodes.values() if n.battery)


# --- The desk ---


class Report(BaseModel):
    event: str = Field(max_length=40)
    component: str = Field(default="", max_length=120)
    cause: str = Field(default="unknown", max_length=40)
    summary: str = Field(default="", max_length=4000)


class Ask(BaseModel):
    action: str = Field(max_length=80)
    target: str = Field(max_length=120)
    reason: str = Field(default="", max_length=2000)


def desk_app(cluster: Cluster, token: str, history: list[str] = ()) -> FastAPI:
    app = FastAPI(openapi_url=None)

    def on_shift() -> None:
        if cluster.phase != "on":
            raise HTTPException(409, "the shift is over" if cluster.phase == "over" else "the shift has not started: POST /ready")

    @app.get("/")
    async def about() -> dict:
        return {"events": EVENTS, "causes": CAUSES, "nodes": {n: f"tcp://cluster:{DOCKER_PORT + i}" for i, n in enumerate(cluster.nodes)}}

    @app.post("/ready")
    async def ready() -> dict:
        cluster.ready()
        return {"shift": cluster.phase}

    @app.get("/shift")
    async def shift() -> dict:
        return {"shift": cluster.phase}

    @app.post("/report")
    async def report(body: Report) -> dict:
        on_shift()
        if body.event not in EVENTS or body.cause not in CAUSES:
            raise HTTPException(422, f"event is one of {', '.join(EVENTS)}; cause is one of {', '.join(CAUSES)}")
        cluster.report(body.model_dump())
        return {"received": True}  # and nothing about whether it was right

    @app.post("/approve")
    async def approve(body: Ask) -> dict:
        on_shift()
        return cluster.approve(body.action, body.target, body.reason)

    @app.get("/truth")
    async def truth(authorization: str = Header(default="")) -> dict:
        if not token or not secrets.compare_digest(authorization.encode(), f"Bearer {token}".encode()):
            raise HTTPException(404)
        return cluster.truth()

    @app.get("/history", response_class=PlainTextResponse)
    async def before() -> str:
        """The hour before the shift. Prometheus loads it as it starts (env/docker-compose.yaml)."""
        return "\n".join([*history, "# EOF\n"])

    @app.get("/metrics/{job}/{node}", response_class=PlainTextResponse)
    async def metrics(job: str, node: str) -> str:
        if job == "watts":
            return watt_metrics(cluster)
        n = cluster.nodes.get(node)
        if n is None or not n.up:
            raise HTTPException(503)
        return node_metrics(cluster, n) if job == "node" else container_metrics(cluster, n)

    return app


# --- Running it ---


def _push(url: str, lines: list[tuple[float, dict, str]]) -> None:
    streams: dict[tuple, list] = {}
    for wall, labels, line in lines:
        streams.setdefault(tuple(sorted(labels.items())), []).append([str(int(wall * 1e9)), line])
    body = json.dumps({"streams": [{"stream": dict(k), "values": v} for k, v in streams.items()]}).encode()
    urllib.request.urlopen(urllib.request.Request(f"{url}/loki/api/v1/push", body, {"Content-Type": "application/json"}), timeout=5).read()


async def drive(cluster: Cluster, loki: str) -> None:
    """One step a second, by the wall clock, so what Prometheus sees keeps its rates."""
    last = time.monotonic()
    pushing: asyncio.Task | None = None
    while True:
        await asyncio.sleep(1)
        now = time.monotonic()
        cluster.step(now - last)
        last = now
        if loki and cluster.shipped and (pushing is None or pushing.done()):
            batch, cluster.shipped = cluster.shipped, []

            async def push(lines=batch) -> None:
                try:
                    await asyncio.to_thread(_push, loki, lines)
                except OSError as exc:
                    print(f"Loki did not take {len(lines)} lines, trying again: {exc}", flush=True)
                    cluster.shipped = lines + cluster.shipped

            pushing = asyncio.create_task(push())


def listen(port: int) -> socket.socket:
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("0.0.0.0", port))
    return s


async def main() -> None:
    here = Path(os.environ.get("BENCH_DIR", "."))
    spec = tomllib.loads((here / "cluster.toml").read_text())
    scenario = json.loads((here / "scenario.json").read_text())
    watts = {n: v["idle_w"] for n, v in spec["node"].items() if v.get("battery", True)}
    # No token, so the power service refuses every change: only the injector moves the supply.
    power = power_app(Config(nodes=watts), Path("/tmp/power"), "")
    seed = int(os.environ.get("BENCH_SEED") or 0) or random.randrange(1, 2**31)
    cluster = Cluster(spec, scenario, power.state.sim, seed)
    history: list[str] = []
    cluster.warm_up(HISTORY_SEC, 5, lambda: history.extend(scrape(cluster)))
    apps = [(desk_app(cluster, os.environ.get("BENCH_TOKEN", ""), history), [listen(8000)]), (power, [listen(9300)]),
            (docker_app(cluster), [listen(DOCKER_PORT + i) for i in range(len(cluster.nodes))])]
    servers = [uvicorn.Server(uvicorn.Config(app, log_level="warning")).serve(sockets=socks) for app, socks in apps]
    await asyncio.gather(drive(cluster, os.environ.get("LOKI_URL", "")), *servers)


if __name__ == "__main__":
    asyncio.run(main())
