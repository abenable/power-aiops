"""Network tools: probed paths, interfaces, path checks from a node, the tailnet and the router.

The probe and interface tools read Prometheus; ``path_check`` and ``tailnet_status`` run a
fixed command on a node over SSH. The router and tailnet API tools are offered only at the
access level the agent's credential grants (``ROUTER_ACCESS``, ``TAILNET_ACCESS``). That
credential is the hard limit, enforced by RouterOS or Tailscale; the operating policy still
decides every action, and a person approves each one (``APPROVAL_ONLY``).
"""

import asyncio
import ipaddress
import json
import re
import socket
from urllib.parse import quote, urlparse

import httpx2 as httpx
from langchain_core.tools import tool
from librouteros import async_connect
from librouteros.exceptions import LibRouterosError
from librouteros.login import async_token

from agent.config.settings import settings
from agent.tools import docker, prometheus
from agent.tools.nodes import run_on_node

# ponytail: the testbed's LAN (MikroTik's default); make it a setting if another network needs it.
LAN = ipaddress.ip_network("192.168.88.0/24")
BLOCK_LIST = "power-aiops-blocked"
_LIST_MENU = "/ip/firewall/address-list"
TAILSCALE_API = "https://api.tailscale.com/api/v2"

ROUTER_LEVELS = ("off", "read", "write")
TAILNET_LEVELS = ("off", "local", "read", "write")


def _cap(lines: list[str]) -> str:
    return "\n".join(lines)[:4000]


# --- Probes and interfaces, from Prometheus ---

# One instant query per column. blackbox_exporter runs on every node (Prometheus job
# `probe`); each series carries `node` (the vantage node), `path` (what was probed: a
# node such as `pi2`, its wifi address `pi2-wifi`, `router`, `internet`, `dns`, `llm`)
# and `module` (`icmp`, `dns` or `http_2xx`).
PROBE_QUERIES = {
    "up": 'probe_success{job="probe"}',
    "loss": '100 * (1 - avg_over_time(probe_success{job="probe"}[5m]))',
    "rtt_ms": '1000 * probe_icmp_duration_seconds{job="probe",phase="rtt"}',
    "time_ms": '1000 * probe_duration_seconds{job="probe"}',
}


async def _series(promql: str) -> list[tuple[dict, float]]:
    """``(labels, value)`` per series; empty when the query fails or the metric is missing."""
    try:
        payload = await prometheus.query(promql)
    except Exception:  # noqa: BLE001 - a missing metric is a blank column, not a failure
        return []
    result = (payload.get("data") or {}).get("result") or []
    return [(s.get("metric", {}), float(s["value"][1])) for s in result]


async def probe_rows() -> list[dict]:
    """One row per (node, path, module), failing paths first."""
    columns = await asyncio.gather(*(_series(q) for q in PROBE_QUERIES.values()))
    rows: dict[tuple, dict] = {}
    for column, series in zip(PROBE_QUERIES, columns, strict=True):
        for labels, value in series:
            key = (labels.get("node", "?"), labels.get("path", labels.get("instance", "?")), labels.get("module", ""))
            rows.setdefault(key, {"node": key[0], "path": key[1], "module": key[2]})[column] = value
    return sorted(rows.values(), key=lambda r: (r.get("up", 0) == 1, -(r.get("loss") or 0), r["node"], r["path"]))


def _probe_line(r: dict) -> str:
    parts = [f"`{r['node']}` → `{r['path']}` ({r['module'] or '?'}): {'up' if r.get('up') == 1 else 'DOWN'}"]
    if r.get("rtt_ms") is not None:
        parts.append(f"rtt {r['rtt_ms']:.1f} ms")
    elif r.get("time_ms") is not None:
        parts.append(f"probe took {r['time_ms']:.0f} ms")
    if r.get("loss") is not None:
        parts.append(f"{r['loss']:.0f}% failed over 5 min")
    return ", ".join(parts)


@tool
async def network_status() -> str:
    """Every probed network path, per vantage node: up or DOWN, round-trip time, and the share of probes that failed over 5 min. Paths are the other nodes (`pi2`; `pi2-wifi` is its wifi address), `router`, `internet`, `dns` and `llm`. Use it to tell a dead node from a dead path: if every node fails to reach `pi2` but `pi2-wifi` answers, look at pi2's cable."""
    rows = await probe_rows()
    if not rows:
        return "(no probe results: is blackbox_exporter running and scraped as job `probe`?)"
    return _cap([_probe_line(r) for r in rows])


def _iface_queries(sel: str) -> dict[str, str]:
    s = "{" + sel + "}"
    return {
        "up": f"node_network_up{s}",
        "carrier": f"node_network_carrier{s}",
        "mbit": f"node_network_speed_bytes{s} * 8 / 1e6",
        "rx_kBps": f"rate(node_network_receive_bytes_total{s}[2m]) / 1e3",
        "tx_kBps": f"rate(node_network_transmit_bytes_total{s}[2m]) / 1e3",
        "errors_5m": f"increase(node_network_receive_errs_total{s}[5m]) + increase(node_network_transmit_errs_total{s}[5m])",
        "drops_5m": f"increase(node_network_receive_drop_total{s}[5m]) + increase(node_network_transmit_drop_total{s}[5m])",
        "signal_dbm": f"node_wifi_station_signal_dbm{s}",
    }


_SKIP_DEVICES = 'device!~"lo|veth.*|docker.*|br-.*|tailscale.*"'


async def _power_save(node: str) -> str:
    """wlan0's power saving, read over SSH: on drops broadcast frames, so ARP to the wifi address fails."""
    if node not in docker.docker_nodes():
        return ""
    try:
        code, out, _ = await run_on_node(node, ["iw", "dev", "wlan0", "get", "power_save"], 10)
    except (TimeoutError, ValueError):
        return ""
    return f"wlan0 {out.strip().lower()}" if code == 0 and out.strip() else ""


@tool
async def interface_status(node: str) -> str:
    """One node's network interfaces: up, carrier, speed, address, traffic in kB/s, errors and drops over 5 min, wifi signal and power saving; and its default routes in order of preference (lowest metric is used). Use a node name from list_nodes."""
    if not re.fullmatch(r"[\w.-]+", node):
        return "(give a node name from list_nodes)"
    sel = f'node="{node}",{_SKIP_DEVICES}'
    queries = _iface_queries(sel)
    columns, addresses, routes = await asyncio.gather(
        asyncio.gather(*(_series(q) for q in queries.values())),
        _series(f'node_network_address_info{{{sel},scope="global"}}'),
        _series(f'node_network_route_info{{node="{node}",dest="default"}}'),
    )
    devices: dict[str, dict] = {}
    for column, series in zip(queries, columns, strict=True):
        for labels, value in series:
            devices.setdefault(labels.get("device", "?"), {})[column] = value
    for labels, _ in addresses:
        devices.setdefault(labels.get("device", "?"), {}).setdefault("addr", []).append(
            f"{labels.get('address')}/{labels.get('netmask')}"
        )
    if not devices:
        return f"(no interface metrics for '{node}'; use a node name from list_nodes)"
    lines = []
    for name, d in sorted(devices.items()):
        parts = [f"`{name}`: {({1: 'up', 0: 'down'}).get(d.get('up'), 'state unknown')}"]
        if d.get("carrier") is not None:
            parts.append("carrier" if d["carrier"] == 1 else "NO CARRIER")
        if d.get("mbit"):
            parts.append(f"{d['mbit']:.0f} Mbit/s")
        parts += d.get("addr", [])
        fmt = {"rx_kBps": "rx {:.1f} kB/s", "tx_kBps": "tx {:.1f} kB/s", "errors_5m": "{:.0f} errors", "drops_5m": "{:.0f} drops", "signal_dbm": "signal {:.0f} dBm"}
        parts += [f.format(d[k]) for k, f in fmt.items() if d.get(k) is not None]
        lines.append(", ".join(parts))
    for labels, _ in sorted(routes, key=lambda r: int(r[0].get("priority") or 0)):
        lines.append(f"default route via {labels.get('gw') or '?'} dev {labels.get('device')} metric {labels.get('priority', '?')}")
    if "wlan0" in devices and (saving := await _power_save(node)):
        lines.append(saving)
    return _cap(lines)


# --- Commands on a node: path_check and tailnet_status ---


def node_hosts() -> dict[str, str]:
    """Each SSH-reached node's host from ``NODES``; the local-socket node (``ctl``) has none."""
    return {n: h for n, t in docker.docker_nodes().items() if t.startswith("ssh://") and (h := urlparse(t).hostname)}


def _wifi(host: str) -> str:
    """A node's wifi address: its cable address + 10 on the testbed LAN, else none."""
    # ponytail: the AGENTS.md convention; a wifi list in hosts.env would replace this.
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return ""
    return str(ip + 10) if ip in LAN and (ip + 10) in LAN else ""


def path_targets() -> dict[str, str]:
    """The names ``path_check`` accepts, named as the probes name paths, and the host each stands for."""
    out: dict[str, str] = {}
    for name, host in node_hosts().items():
        out[name] = host
        if wifi := _wifi(host):
            out[f"{name}-wifi"] = wifi
    if settings.router_host:
        out["router"] = settings.router_host
    out["internet"] = "1.1.1.1"
    if llm := urlparse(settings.llm_base_url).hostname:
        out["llm"] = llm
    return out


async def _run(node: str, argv: list[str], timeout: float) -> tuple[int | None, str, str]:
    try:
        return await run_on_node(node, argv, timeout)
    except TimeoutError:
        return None, "", f"timed out after {timeout:.0f} s"


@tool
async def path_check(node: str, target: str) -> str:
    """From `node`, ping `target` 5 times and trace the route to it (at most 10 hops), to see where on the path loss starts. Works when Prometheus is down. `target` is a node name, `<node>-wifi` for its wifi address, `router`, `internet` or `llm`."""
    targets = path_targets()
    if target not in targets:
        return f"(unknown target '{target}'; use one of: {', '.join(targets)})"
    if node not in docker.docker_nodes():
        return f"(no node named exactly '{node}'; use a name from list_nodes)"
    host = targets[target]
    (pc, pout, perr), (tc, tout, terr) = await asyncio.gather(
        _run(node, ["ping", "-c", "5", "-W", "2", "-q", host], 20),
        _run(node, ["tracepath", "-n", "-m", "10", host], 40),
    )
    if pc == 255 or tc == 255:  # ssh's own exit code: the node itself was not reached
        return f"(could not reach `{node}` over SSH: {(perr or terr).strip()[:300]})"
    ping = [ln for ln in pout.splitlines() if "packets transmitted" in ln or ln.startswith(("rtt", "round-trip"))]
    lines = [f"`{node}` → `{target}` ({host})", "ping: " + ("; ".join(ping) or (perr or pout).strip()[:300])]
    lines += ["tracepath:", (tout.strip() or terr.strip())[:3000]]
    return _cap(lines)


def _peer_name(p: dict) -> str:
    return (p.get("DNSName") or "").split(".")[0] or p.get("HostName") or "?"


def tailscale_summary(node: str, st: dict) -> str:
    """``tailscale status --json`` as one line per peer, online peers first."""
    me = st.get("Self") or {}
    tailnet = (st.get("CurrentTailnet") or {}).get("Name") or "?"
    addresses = " ".join(me.get("TailscaleIPs") or [])
    lines = [f"Tailscale on `{node}`: {st.get('BackendState', '?')}, tailnet {tailnet}, self {_peer_name(me)} {addresses}"]
    lines += [f"health: {h}" for h in st.get("Health") or []]
    for p in sorted((st.get("Peer") or {}).values(), key=lambda p: (not p.get("Online"), _peer_name(p))):
        if not p.get("Active"):
            link = "idle"
        elif p.get("CurAddr"):
            link = f"direct {p['CurAddr']}"
        elif p.get("PeerRelay"):
            link = f"through peer relay {p['PeerRelay']}"
        else:
            link = f"relayed through DERP {p.get('Relay') or '?'}"
        handshake = p.get("LastHandshake") or ""
        handshake = "never" if handshake.startswith("0001") else handshake
        lines.append(
            f"- {_peer_name(p)} ({p.get('OS') or '?'}): {'online' if p.get('Online') else 'offline'}, "
            f"{link}, last handshake {handshake or '?'}"
        )
    return _cap(lines)


@tool
async def tailnet_status(node: str) -> str:
    """The node's Tailscale state as `tailscale status` sees it: running or not, its tailnet and address, health warnings, and each peer: online or not, direct or relayed, last handshake. Use a node name from list_nodes."""
    if node not in docker.docker_nodes():
        return f"(no node named exactly '{node}'; use a name from list_nodes)"
    code, out, err = await _run(node, ["tailscale", "status", "--json"], 20)
    if code != 0:
        return f"(tailscale status failed on `{node}`: {(err or out).strip()[:300]})"
    try:
        return tailscale_summary(node, json.loads(out))
    except ValueError:
        return "(tailscale status did not return JSON)"


# --- The router: RouterOS API ---

# Each table router_view shows: the RouterOS print command and the columns kept.
ROUTER_TABLES = {
    "leases": ("/ip/dhcp-server/lease/print", ("address", "mac-address", "host-name", "status", "dynamic", "comment", "last-seen")),
    "arp": ("/ip/arp/print", ("address", "mac-address", "interface", "dynamic", "complete")),
    "interfaces": (
        "/interface/print",
        ("name", "type", "running", "disabled", "rx-byte", "tx-byte", "rx-error", "tx-error", "rx-drop", "tx-drop", "link-downs"),
    ),
    "routes": ("/ip/route/print", ("dst-address", "gateway", "distance", "active", "dynamic", "disabled", "gateway-status")),
    "resource": ("/system/resource/print", ("board-name", "version", "uptime", "cpu-load", "free-memory", "total-memory")),
    "address-list": (f"{_LIST_MENU}/print", ("list", "address", "timeout", "dynamic", "comment", "creation-time")),
}


async def _router_call(cmd: str, **words) -> list[dict]:
    """Run one RouterOS API command as the agent's router user and return the reply rows."""
    # ponytail: RouterOS 6.42.3 on the testbed takes the pre-6.43 challenge login; after an
    # upgrade to 6.43 or later, use librouteros.login.async_plain instead.
    api = await async_connect(
        settings.router_host,
        settings.router_user,
        settings.router_password,
        login_method=async_token,
        encoding="latin-1",
        timeout=10,
    )
    try:
        return [row async for row in api(cmd, **words)]
    finally:
        await api.close()


_ROUTER_ERRORS = (LibRouterosError, OSError, TimeoutError, KeyError)


def _router_error(exc: Exception) -> str:
    return f"(router {settings.router_host} refused or failed: {getattr(exc, 'message', '') or str(exc) or type(exc).__name__})"


@tool
async def router_view(table: str) -> str:
    """Read one table from the testbed's MikroTik router: `leases` (DHCP leases, tagged with the node at each address; a node on another address has drifted), `arp`, `interfaces` (with traffic and error counters), `routes`, `resource` (CPU load, memory, uptime) or `address-list` (including hosts blocked with router_block_address)."""
    if table not in ROUTER_TABLES:
        return f"(unknown table '{table}'; use one of: {', '.join(ROUTER_TABLES)})"
    cmd, columns = ROUTER_TABLES[table]
    try:
        rows = await _router_call(cmd)
    except _ROUTER_ERRORS as exc:
        return _router_error(exc)
    by_address = {h: n for n, h in node_hosts().items()}
    lines = []
    for row in rows:
        parts = [f"{c}={row[c]}" for c in columns if row.get(c) not in (None, "")]
        if table == "leases" and (node := by_address.get(str(row.get("address")))):
            parts.append(f"node={node}")
        lines.append(" ".join(parts))
    return _cap(lines) or f"(the router's {table} table is empty)"


def _own_address() -> str:
    """The address this host uses to reach the router: ``ctl``'s, which ``NODES`` names only as a socket."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect((settings.router_host, 8728))  # UDP: picks the route, sends nothing
            return s.getsockname()[0]
        except OSError:
            return ""


def _refuse_address(address: str) -> str:
    """Why ``address`` may not be blocked, or "" if it may. Decided here, before any router call."""
    try:
        ip = ipaddress.ip_address(address.strip())
    except ValueError:
        return f"`{address}` is not a single IP address"
    if ip not in LAN or ip in (LAN.network_address, LAN.broadcast_address):
        return f"{ip} is not a host on the testbed LAN {LAN}"
    hosts = list(node_hosts().values())
    if bad := [h for h in hosts if not _is_ip(h)]:
        return f"NODES names {', '.join(bad)} by name, so the nodes' addresses cannot be checked; use IP addresses in NODES"
    # Each node's cable address (ctl's is the one this host reaches the router from) and its wifi address, cable + 10.
    nodes = {ipaddress.ip_address(h) for h in [*hosts, _own_address()] if _is_ip(h)}
    protected = {p.strip() for p in [settings.router_host, *settings.protected_addresses.split(",")]}
    if ip in nodes or (ip - 10) in nodes or str(ip) in protected:
        return f"{ip} is protected: the router, a node's cable or wifi address, or in PROTECTED_ADDRESSES"
    return ""


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


async def _blocked(ip: str) -> list[dict]:
    return [r for r in await _router_call(f"{_LIST_MENU}/print") if r.get("list") == BLOCK_LIST and r.get("address") == ip]


@tool
async def router_block_address(address: str, minutes: int = 60) -> str:
    """Block one host on the testbed LAN at the router for `minutes` (1 to 1440, default 60): its address joins the router's `power-aiops-blocked` list, which the router drops, and leaves it by itself when the time is up. Refused for the router, any node (cable or wifi address), protected addresses, and anything that is not one host on the LAN. Undo with router_unblock_address."""
    if reason := _refuse_address(address):
        return f"(refused: {reason})"
    if not 1 <= minutes <= 1440:
        return "(minutes must be from 1 to 1440, which is 24 hours)"
    ip = str(ipaddress.ip_address(address.strip()))
    try:
        if found := await _blocked(ip):
            return f"`{ip}` is already blocked ({found[0].get('timeout', 'no timeout')} left); nothing changed."
        await _router_call(f"{_LIST_MENU}/add", list=BLOCK_LIST, address=ip, timeout=f"{minutes}m", comment="power-aiops")
    except _ROUTER_ERRORS as exc:
        return _router_error(exc)
    return f'Blocked `{ip}` at the router for {minutes} min; it expires by itself. Undo with router_unblock_address(address="{ip}").'


@tool
async def router_unblock_address(address: str) -> str:
    """Lift a block made with router_block_address before it expires. Undo with router_block_address."""
    if not _is_ip(address.strip()):
        return f"(`{address}` is not a single IP address)"
    ip = str(ipaddress.ip_address(address.strip()))
    try:
        found = await _blocked(ip)
        for entry in found:
            await _router_call(f"{_LIST_MENU}/remove", **{".id": entry[".id"]})
    except _ROUTER_ERRORS as exc:
        return _router_error(exc)
    if not found:
        return f"`{ip}` is not blocked at the router; nothing changed."
    return f'Unblocked `{ip}`. Undo with router_block_address(address="{ip}").'


# --- The tailnet: Tailscale API v2 with an OAuth client ---


async def _tailscale(method: str, path: str, **kw) -> dict:
    """One Tailscale API call, with a fresh OAuth access token (client credentials, valid one hour)."""
    async with httpx.AsyncClient(base_url=TAILSCALE_API, timeout=15) as client:
        r = await client.post(
            "/oauth/token",
            data={
                "grant_type": "client_credentials",
                "client_id": settings.tailscale_client_id,
                "client_secret": settings.tailscale_client_secret,
            },
        )
        r.raise_for_status()
        r = await client.request(method, path, headers={"Authorization": f"Bearer {r.json()['access_token']}"}, **kw)
        r.raise_for_status()
        return r.json() if r.content else {}


async def _devices() -> list[dict]:
    tailnet = quote(settings.tailscale_tailnet or "-", safe="")
    return (await _tailscale("GET", f"/tailnet/{tailnet}/devices", params={"fields": "all"})).get("devices") or []


def _short(d: dict) -> str:
    return (d.get("name") or "").split(".")[0] or d.get("hostname") or d.get("id", "?")


def _device_line(d: dict) -> str:
    expiry = "key expiry off" if d.get("keyExpiryDisabled") else f"key expires {d.get('expires') or '?'}"
    parts = [
        f"`{_short(d)}` ({d.get('os') or '?'})",
        "authorized" if d.get("authorized") else "NOT AUTHORIZED",
        f"last seen {d.get('lastSeen') or '?'}",
        expiry,
        " ".join(d.get("addresses") or []),
    ]
    if d.get("hostname") and d["hostname"] != _short(d):
        parts.append(f"hostname {d['hostname']}")
    if d.get("tags"):
        parts.append("tags " + " ".join(d["tags"]))
    if d.get("advertisedRoutes"):
        parts.append(f"routes advertised {' '.join(d['advertisedRoutes'])}, enabled {' '.join(d.get('enabledRoutes') or []) or 'none'}")
    if d.get("updateAvailable"):
        parts.append("client update available")
    return ", ".join(p for p in parts if p)


@tool
async def tailnet_devices() -> str:
    """Every device on the tailnet, from the Tailscale API: OS, authorized or not, last seen, key expiry, addresses, tags, and the subnet routes it advertises and which are enabled. Unlike tailnet_status, it covers devices no node can see."""
    try:
        devices = await _devices()
    except (httpx.HTTPError, KeyError) as exc:
        return f"(Tailscale API failed: {exc})"
    return _cap([_device_line(d) for d in sorted(devices, key=_short)]) or "(no devices on the tailnet)"


def _protected_devices() -> set[str]:
    """``TAILNET_PROTECTED`` and the device the agent runs on, lowercased."""
    names = {n.strip().lower() for n in settings.tailnet_protected.split(",") if n.strip()}
    return names | {socket.gethostname().split(".")[0].lower()}


async def _set_authorized(device: str, authorized: bool) -> str:
    verb, undo = ("Authorized", "tailnet_deauthorize_device") if authorized else ("Deauthorized", "tailnet_authorize_device")
    protected = _protected_devices()
    if device.strip().lower() in protected:
        return f"(refused: `{device}` is protected, in TAILNET_PROTECTED or the device the agent runs on)"
    try:
        found = [d for d in await _devices() if device in (_short(d), d.get("hostname"))]
        if len(found) != 1:
            return f"({'no' if not found else 'more than one'} device named exactly '{device}'; use a name from tailnet_devices)"
        d = found[0]
        if {_short(d).lower(), (d.get("hostname") or "").lower()} & protected:
            return f"(refused: `{device}` is protected, in TAILNET_PROTECTED or the device the agent runs on)"
        if bool(d.get("authorized")) == authorized:
            return f"`{device}` is already {verb.lower()}; nothing changed."
        await _tailscale("POST", f"/device/{quote(str(d['id']), safe='')}/authorized", json={"authorized": authorized})
    except (httpx.HTTPError, KeyError) as exc:
        return f"(Tailscale API failed: {exc})"
    return f'{verb} `{device}` on the tailnet. Undo with {undo}(device="{device}").'


@tool
async def tailnet_deauthorize_device(device: str) -> str:
    """Revoke one tailnet device's authorization, e.g. an unknown or compromised device. Refused for protected devices (TAILNET_PROTECTED and the device the agent runs on). Give the name tailnet_devices shows. Undo with tailnet_authorize_device."""
    return await _set_authorized(device, False)


@tool
async def tailnet_authorize_device(device: str) -> str:
    """Authorize one tailnet device again, e.g. one deauthorized with tailnet_deauthorize_device. Give the name tailnet_devices shows. Undo with tailnet_deauthorize_device."""
    return await _set_authorized(device, True)


# --- What is offered at each access level ---


def _rank(value: str, levels: tuple[str, ...]) -> int:
    """A level's rank; an unknown value counts as off, so a typo never grants access."""
    return levels.index(value) if value in levels else 0


def _router_at(level: str) -> bool:
    has_login = all((settings.router_host, settings.router_user, settings.router_password))
    return has_login and _rank(settings.router_access, ROUTER_LEVELS) >= ROUTER_LEVELS.index(level)


def _tailnet_at(level: str) -> bool:
    has_client = level == "local" or bool(settings.tailscale_client_id and settings.tailscale_client_secret)
    return has_client and _rank(settings.tailnet_access, TAILNET_LEVELS) >= TAILNET_LEVELS.index(level)


# What each network tool needs to work here. A tool whose need is unmet is not offered.
_NEEDS = {
    "network_status": lambda: bool(settings.prometheus_url),
    "interface_status": lambda: bool(settings.prometheus_url),
    "path_check": lambda: bool(settings.nodes),
    "tailnet_status": lambda: bool(settings.nodes) and _tailnet_at("local"),
    "tailnet_devices": lambda: _tailnet_at("read"),
    "tailnet_deauthorize_device": lambda: _tailnet_at("write"),
    "tailnet_authorize_device": lambda: _tailnet_at("write"),
    "router_view": lambda: _router_at("read"),
    "router_block_address": lambda: _router_at("write"),
    "router_unblock_address": lambda: _router_at("write"),
}


def bound(name: str) -> bool:
    """Whether a tool may be offered: any tool but a network tool whose level or settings are missing."""
    need = _NEEDS.get(name)
    return need is None or need()


NETWORK_TOOLS = [network_status, interface_status, path_check, tailnet_status, tailnet_devices, router_view]
NETWORK_ACTION_TOOLS = [router_block_address, router_unblock_address, tailnet_deauthorize_device, tailnet_authorize_device]
