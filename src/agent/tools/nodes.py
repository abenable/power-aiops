"""Read-only view of the cluster's nodes: Docker reachability plus node metrics from Prometheus.

A node's name is its ``NODES`` name, the ``node`` label on its Prometheus targets and
its Loki streams, and the prefix of its containers' names (``pi1/cadvisor``).
"""

import asyncio
import re
import shlex
from pathlib import PurePosixPath

from langchain_core.tools import tool

from agent.config.settings import settings
from agent.normalize import AmbiguousName, resolve_one
from agent.tools import docker, prometheus

# One instant query per column; each returns a vector labelled by `node`.
QUERIES = {
    "up": 'up{job="node"}',
    "cpu_percent": '100 * (1 - avg by (node) (rate(node_cpu_seconds_total{mode="idle"}[2m])))',
    "memory_percent": "100 * (1 - node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes)",
    "temperature_c": "max by (node) (node_thermal_zone_temp)",
    "undervoltage": "max by (node) (rpi_undervoltage_now)",
    "throttled": "max by (node) (rpi_throttled_now)",
    # The power board's branch reading where it is wired, else the Jetson's own input rail.
    "power_mw": 'sum by (node) (power_node_watts * 1000) or sum by (node) (jetson_rail_power_mw{rail=~"POM_5V_IN|VDD_IN"})',
    "disk_percent": 'max by (node) (100 * (1 - node_filesystem_avail_bytes{mountpoint="/"} / node_filesystem_size_bytes{mountpoint="/"}))',
    "root_readonly": 'max by (node) (node_filesystem_readonly{mountpoint="/"})',
    "uptime_hours": "max by (node) (time() - node_boot_time_seconds) / 3600",
    "clock_synced": "min by (node) (node_timex_sync_status)",
    # The node's clock against Prometheus's scrape time on ctl. node_timex_offset_seconds is the
    # kernel's pending correction, which reads about 0 when chrony never synced at all.
    "clock_offset_s": "max by (node) (node_time_seconds - timestamp(node_time_seconds))",
    "oom_kills_1h": "max by (node) (increase(node_vmstat_oom_kill[1h]))",
    # These two need node-exporter's systemd collector and a node_reboot_required textfile gauge.
    # The collector's unit-include filter limits failed_units to the units in _FAILED_UNITS.
    "failed_units": 'sum by (node) (node_systemd_unit_state{state="failed"})',
    "reboot_required": "max by (node) (node_reboot_required)",
    "cpu_mhz": "max by (node) (node_cpu_scaling_frequency_hertz) / 1e6",
    "power_mode": "max by (node) (jetson_power_mode)",
}
_FAILED_UNITS = "docker, containerd, chrony, power-metrics, unattended-upgrades"


async def _per_node(promql: str) -> dict[str, float]:
    try:
        payload = await prometheus.query(promql)
    except Exception:  # noqa: BLE001 - a missing metric is a blank column, not a failure
        return {}
    out: dict[str, float] = {}
    for series in (payload.get("data") or {}).get("result") or []:
        if name := series.get("metric", {}).get("node"):
            out[name] = round(float(series["value"][1]), 1)
    return out


async def node_rows(by_node: dict[str, list[dict] | None] | None = None) -> list[dict]:
    """One row per node: Docker reachability, container counts and the latest metrics.

    A value is None when it is unknown (no Prometheus, or the node has no such sensor).
    """
    metrics: dict[str, dict[str, float]] = {}
    if settings.prometheus_url:
        results = await asyncio.gather(*(_per_node(q) for q in QUERIES.values()))
        metrics = dict(zip(QUERIES, results, strict=True))
    if by_node is None:
        by_node = await docker.containers_by_node()
    names = list(by_node) + sorted({n for col in metrics.values() for n in col} - set(by_node))
    rows = []
    for name in names:
        containers = by_node.get(name)
        row = {
            "name": name,
            "docker_reachable": None if name not in by_node else containers is not None,
            "containers": None if containers is None else len(containers),
            "running": None if containers is None else sum(c.get("State") == "running" for c in containers),
        }
        for column, values in metrics.items():
            row[column] = values.get(name)
        if "up" in row and row["up"] is not None:
            row["up"] = row["up"] == 1
        row["down"] = is_down(row)
        rows.append(row)
    return rows


async def run_on_node(node: str, remote: list[str], timeout: float = 30) -> tuple[int, str, str]:
    """Run a fixed argv on a node's host over SSH: ``(exit code, stdout, stderr)``.

    ``node`` is an exact ``NODES`` name. The node whose target is the local Docker socket
    (``ctl``, where the agent runs with host networking) is reached at 127.0.0.1.
    """
    target = docker.docker_nodes().get(node)
    if target is None:
        raise ValueError(f"no node named exactly '{node}'; use a name from list_nodes")
    if target.startswith("unix://"):
        user = settings.node_ssh_user
        target = f"ssh://{user}@127.0.0.1" if user else "ssh://127.0.0.1"
    elif not target.startswith("ssh://"):
        raise ValueError(f"node '{node}' is not reached over SSH ({target})")
    proc = await asyncio.create_subprocess_exec(
        *docker.ssh_command(target, remote),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise TimeoutError(f"`{node}` did not answer within {timeout:.0f} s") from None
    return proc.returncode, out.decode(errors="replace"), err.decode(errors="replace")


def is_down(row: dict) -> bool:
    """Down when Prometheus can't scrape node-exporter, or, without Prometheus, Docker can't be reached."""
    if row.get("up") is not None:
        return not row["up"]
    return row.get("docker_reachable") is False


def _line(row: dict) -> str:
    parts = [f"`{row['name']}`: {'DOWN' if row['down'] else 'up'}"]
    if row["docker_reachable"] is False:
        parts.append("docker unreachable")
    elif row["containers"] is not None:
        parts.append(f"{row['running']}/{row['containers']} containers running")
    units = {"cpu_percent": "CPU {}%", "memory_percent": "memory {}%", "temperature_c": "{} °C", "power_mw": "{} mW",
             "cpu_mhz": "CPU at {:.0f} MHz", "power_mode": "nvpmodel mode {:.0f}"}
    parts += [fmt.format(row[k]) for k, fmt in units.items() if row.get(k) is not None]
    if row.get("undervoltage"):
        parts.append("UNDERVOLTAGE now")
    if row.get("throttled"):
        parts.append("THROTTLED now")
    host = {
        "disk_percent": "disk {}%",
        "uptime_hours": "booted {} h ago",
        "oom_kills_1h": "{:g} OOM kills in the last hour",
        "failed_units": "{:g} failed among the watched units (" + _FAILED_UNITS + ")",
    }
    parts += [fmt.format(row[k]) for k, fmt in host.items() if row.get(k)]  # zero or blank: nothing to say
    if row.get("root_readonly"):
        parts.append("ROOT FILESYSTEM READ-ONLY")
    if row.get("clock_synced") == 0:
        offset = row.get("clock_offset_s")
        parts.append("CLOCK NOT SYNCED" + ("" if offset is None else f" ({offset:+.1f} s vs ctl)"))
    if row.get("reboot_required"):
        parts.append("reboot required")
    return ", ".join(parts)


@tool
async def list_nodes() -> str:
    """List the cluster's nodes (machines) with health: up or down, Docker reachable, containers running, CPU, memory, temperature, Pi undervoltage/throttling, power draw, CPU clock, Jetson power mode, root disk use, time since boot, clock sync, OOM kills and failed units among docker, containerd, chrony, power-metrics and unattended-upgrades. Call this when containers are missing or several fail at once, to tell a node fault from a container fault."""
    rows = await node_rows()
    return "\n".join(_line(r) for r in rows) or "(no nodes configured)"


@tool
async def node_status(node: str) -> str:
    """One node's health (as in list_nodes) plus every container on it with its state. Use a node name from list_nodes."""
    by_node = await docker.containers_by_node()
    rows = await node_rows(by_node)
    try:
        row = resolve_one(node, rows, lambda r: r["name"], kind="nodes")
    except AmbiguousName as exc:
        return f"({exc})"
    if row is None:
        return f"(no node matching '{node}'; known: {', '.join(r['name'] for r in rows)})"
    lines = [_line(row)]
    containers = by_node.get(row["name"]) or []
    lines += [f"- `{docker.container_name(c)}`: {c.get('State')} ({c.get('Status', '')})" for c in containers]
    return "\n".join(lines)[:4000]


# Host reads: fixed argv over run_on_node, every argument checked here before the argv is built.
# ponytail: the agent logs in as `admin` over Tailscale SSH (Able, 10 Dec), a login with a shell
# and passwordless sudo, so these argv and the node actions' (tools/actions.py) are the only
# limit. The forced-command wrapper and a dedicated user (docs/tool-plans/node.md, section 3)
# are deferred, not dropped: add them when the agent's login must not be a full shell.
_WATCHED_UNITS = [
    "docker.service",
    "containerd.service",
    "chrony.service",
    "systemd-timesyncd.service",
    "power-metrics.service",
    "unattended-upgrades.service",
]
_PS = ["ps", "-eo", "pid,user,comm,pcpu,pmem,rss"]
CHECKS = {
    "units": [
        ["systemctl", "list-units", "--failed", "--plain", "--no-legend"],
        ["systemctl", "show", "-p", "Id,LoadState,ActiveState,SubState,NRestarts,ExecMainStatus", *_WATCHED_UNITS],
    ],
    "processes": [[*_PS, "--sort=-pcpu"], [*_PS, "--sort=-rss"]],
    "disk": [
        ["df", "-hT", "-x", "tmpfs", "-x", "devtmpfs", "-x", "overlay", "-x", "squashfs"],
        ["journalctl", "--disk-usage"],
    ],
    "time": [["timedatectl", "show"], ["chronyc", "-n", "tracking"], ["chronyc", "-n", "sources"]],
    "updates": [
        ["apt", "list", "--upgradable"],
        ["cat", "/var/run/reboot-required.pkgs"],
        ["pgrep", "-a", "apt|dpkg|unattended"],
        ["tail", "-n", "20", "/var/log/unattended-upgrades/unattended-upgrades.log"],
    ],
    "config": [["cat", "/etc/testbed/name"], ["hostname"], ["sha256sum", "--quiet", "-c", "/etc/testbed/manifest"]],
}


def _unknown_node(node: str) -> str | None:
    if node not in docker.docker_nodes():
        return f"(no node named exactly '{node}'; use a name from list_nodes)"
    return None


def _block(argv: list[str], result: tuple[int, str, str] | BaseException, budget: int) -> str:
    if isinstance(result, BaseException):  # a timeout or ssh failure loses this command only
        lines = [f"(failed: {result or type(result).__name__})"]
    else:
        rc, out, err = result
        lines = out.strip().splitlines()[: 16 if argv[0] == "ps" else None]  # ps: header and the top 15
        if rc:
            lines.append(f"(exit {rc}{': ' + err.strip()[:300] if err.strip() else ''})")
    block = f"$ {shlex.join(argv)}\n" + ("\n".join(lines) or "(no output)")
    return block if len(block) <= budget else block[: budget - 6].rsplit("\n", 1)[0] + "\n(cut)"


def _gb(n) -> str:
    return f"{(n or 0) / 1e9:.2f} GB"


async def _docker_check(node: str) -> str:
    """The node's Docker daemon from the Engine API ``/info`` and ``/system/df``."""
    async with docker._docker_client(docker.docker_nodes()[node]) as client:
        info = await client.get("/v1.40/info", timeout=30)
        df = await client.get("/v1.40/system/df", timeout=60)  # sizes every layer: slow on an SD card
    info.raise_for_status()
    df.raise_for_status()
    i, d = info.json(), df.json()
    images = d.get("Images") or []
    unused = [im for im in images if im.get("Containers") == 0]
    reclaimable = sum(im.get("Size", 0) - max(im.get("SharedSize", 0), 0) for im in unused)
    writable = sum(c.get("SizeRw") or 0 for c in d.get("Containers") or [])
    volumes = d.get("Volumes") or []
    volume_bytes = sum(max((v.get("UsageData") or {}).get("Size", 0), 0) for v in volumes)
    cache = d.get("BuildCache") or []
    idle_cache = sum(b.get("Size", 0) for b in cache if not b.get("InUse"))
    lines = [
        f"Docker {i.get('ServerVersion')} on {i.get('OperatingSystem')} (kernel {i.get('KernelVersion')}), "
        + f"storage driver {i.get('Driver')}, cgroup v{i.get('CgroupVersion', '?')} ({i.get('CgroupDriver')}), "
        + f"{i.get('NCPU')} CPUs, {_gb(i.get('MemTotal'))} memory",
        f"Containers: {i.get('ContainersRunning')} running, {i.get('ContainersPaused')} paused, "
        + f"{i.get('ContainersStopped')} stopped; writable layers {_gb(writable)}",
        f"Images: {len(images)}, {_gb(d.get('LayersSize'))} on disk; {len(unused)} used by no container, "
        + f"about {_gb(reclaimable)} reclaimable",
        f"Volumes: {len(volumes)}, {_gb(volume_bytes)}",
        f"Build cache: {_gb(sum(b.get('Size', 0) for b in cache))}, {_gb(idle_cache)} of it not in use",
        *[f"Warning: {w}" for w in i.get("Warnings") or []],
    ]
    return "\n".join(lines)[:4000]


@tool
async def node_inspect(node: str, check: str) -> str:
    """Look at a node's host under its containers (read-only). `check` is one of: docker (daemon version, storage driver, cgroups, warnings, space held by images, build cache and volumes); units (failed systemd units, and state, restarts and last exit of docker, containerd, chrony, timesyncd, power-metrics, unattended-upgrades); processes (top 15 host processes by CPU and by memory); disk (filesystems and journal size); time (clock sync, offset, NTP sources); updates (pending upgrades, packages asking for a reboot (a missing reboot-required.pkgs means none), apt running now, the unattended-upgrades log); config (hostname against what bootstrap.sh set, then any file bootstrap.sh wrote that has changed since; no output means none). Use the exact node name from list_nodes. Use it to tell a dead Docker daemon from a dead node, or to find what outside the containers is using the node."""
    if refusal := _unknown_node(node):
        return refusal
    if check == "docker":
        return await _docker_check(node)
    if check not in CHECKS:
        return f"(unknown check '{check}'; use one of: docker, {', '.join(CHECKS)})"
    argvs = CHECKS[check]
    results = await asyncio.gather(*(run_on_node(node, argv) for argv in argvs), return_exceptions=True)
    if check == "config" and isinstance(results[0], tuple) and "No such file" in results[0][2]:
        return f"(`{node}` has no /etc/testbed/name or manifest: the config check is not set up by bootstrap.sh yet)"
    budget = 4000 // len(argvs) - 2  # each block's share, less the blank line between blocks
    return "\n\n".join(_block(a, r, budget) for a, r in zip(argvs, results, strict=True))


_UNIT = re.compile(r"[A-Za-z0-9][A-Za-z0-9@_.:-]{0,95}\.(service|socket|timer|mount|target|scope)")
_PRIORITIES = ("emerg", "alert", "crit", "err", "warning", "notice", "info", "debug")


@tool
async def node_journal(node: str, unit: str = "", boot: int = 0, lines: int = 50, priority: str = "") -> str:
    """Read a node's systemd journal over SSH (read-only). Journal logs are normally in Loki, e.g. query_loki('{node="pi1", job="journal", unit="chrony.service"}'); use this when Loki or the node's Alloy is down, or for the last lines of the previous boot (boot=-1) that never reached Loki. `unit`: a unit name such as chrony.service, blank for every unit and the kernel. `boot`: 0 (this boot) or -1 (the one before). `lines`: 1 to 200, newest last. `priority`: emerg, alert, crit, err, warning, notice, info or debug keeps that level and worse; blank keeps all. Use the exact node name from list_nodes."""
    if refusal := _unknown_node(node):
        return refusal
    if unit and not _UNIT.fullmatch(unit):
        return f"(unit must be a systemd unit name such as chrony.service, not '{unit}')"
    if boot not in (0, -1):
        return "(boot must be 0, this boot, or -1, the one before)"
    if not 1 <= lines <= 200:
        return "(lines must be 1 to 200)"
    if priority and priority not in _PRIORITIES:
        return f"(priority must be one of {', '.join(_PRIORITIES)}, or blank)"
    argv = ["journalctl", "--no-pager", "-o", "short-iso", f"--boot={boot}", "-n", str(lines)]
    argv += ["-u", unit] if unit else []
    argv += ["-p", priority] if priority else []
    rc, out, err = await run_on_node(node, argv)
    if rc:
        return f"(journalctl on `{node}` exited {rc}: {err.strip()[:500]})"
    return docker.printable(out)[-4000:] or "(no journal lines)"  # keep the end: newest lines are last


# The plan's list: config that bootstrap.sh and the OS keep, no secrets. Ubuntu's
# /etc/os-release is a link to /usr/lib/os-release, so the target is listed too.
_READABLE = (
    "/etc/hostname",
    "/etc/hosts",
    "/etc/os-release",
    "/usr/lib/os-release",
    "/etc/chrony/**",
    "/etc/cloud/cloud.cfg.d/*",
    "/etc/docker/daemon.json",
    "/etc/alloy/config.alloy",
    # Units by name, not *.service: a unit added later may carry secrets in Environment= lines.
    "/etc/systemd/system/power-metrics.service",
    "/etc/systemd/system/power-aiops-deploy.service",
    "/etc/systemd/system/power-aiops-deploy.timer",
    "/boot/firmware/cmdline.txt",
    "/etc/testbed/*",
)
_PATH = re.compile(r"(/[A-Za-z0-9_.@+-]+)+")
_SECRET = re.compile(r"\.(env|key|keys|pem)$|/\.env|shadow|/id_[^/]*$", re.IGNORECASE)
_FILE_CAP = 4000  # characters, like every other tool's result


def _readable(path: str) -> bool:
    """On the list, with no `..`, `.`, `//` or odd characters, and not named like a secret."""
    return bool(
        _PATH.fullmatch(path)
        and not {".", ".."} & set(path.split("/"))
        and not _SECRET.search(path)
        and any(PurePosixPath(path).full_match(p) for p in _READABLE)
    )


@tool
async def read_node_file(node: str, path: str) -> str:
    """Read one config file on a node's host (read-only, first 4000 characters). Only these paths: /etc/hostname, /etc/hosts, /etc/os-release, /etc/chrony/**, /etc/cloud/cloud.cfg.d/*, /etc/docker/daemon.json, /etc/alloy/config.alloy, /etc/systemd/system/power-metrics.service, /etc/systemd/system/power-aiops-deploy.service and .timer (ctl only), /boot/firmware/cmdline.txt, /etc/testbed/*. A link is followed only if it ends on the list too. Use the exact node name from list_nodes."""
    if refusal := _unknown_node(node):
        return refusal
    if not _readable(path):
        return f"(not a file this tool may read: '{path}'; see the list in its description)"
    # Resolve on the node itself, so a link out of the list is caught, then read the resolved path.
    rc, real, err = await run_on_node(node, ["realpath", "-e", "--", path])
    real = real.strip()
    if rc:
        return f"(could not resolve '{path}' on `{node}`: {err.strip()[:300]})"
    if not _readable(real):
        return f"('{path}' on `{node}` resolves to '{real}', which is not on the list)"
    # 16 KB read, so a file cut at 4000 characters is seen to be cut whatever its encoding.
    rc, out, err = await run_on_node(node, ["head", "-c", "16384", "--", real])
    if rc:
        return f"(could not read '{real}' on `{node}`: {err.strip()[:300]})"
    text = docker.printable(out)
    return text[:_FILE_CAP] + ("\n(truncated)" if len(text) > _FILE_CAP else "") or "(empty file)"
