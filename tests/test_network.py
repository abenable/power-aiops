"""Network tools: probe and interface parsing, path checks, the tailnet, the router, and access levels."""

import asyncio
import functools
import hashlib
import json
import sys

import pytest

from agent import policy
from agent.config.settings import settings
from agent.policy import MODES, Policy, Rule, decide
from agent.tools import configured_tools, network
from agent.tools.actions import ACTIONS, APPROVAL_ONLY

NETWORK_ACTIONS = [t.name for t in network.NETWORK_ACTION_TOOLS]


@pytest.fixture
def testbed(monkeypatch):
    for name, value in {
        "nodes": "ctl=unix:///var/run/docker.sock pi1=192.168.88.11 pi2=192.168.88.12 jetson=tcp://192.168.88.14:2375 pi4=admin@192.168.88.15",
        "node_ssh_user": "admin",
        "node_ssh_key": "",
        "prometheus_url": "",
        "router_access": "off",
        "router_host": "192.168.88.1",
        "router_user": "power-aiops",
        "router_password": "secret",
        "protected_addresses": "192.168.88.31, 192.168.88.33/32 192.168.88.112/28",
        "tailnet_access": "off",
        "tailscale_client_id": "",
        "tailscale_client_secret": "",
        "tailnet_protected": "ctl",
        "llm_base_url": "https://llm.marconilab.org/v1",
    }.items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(network, "_own_address", lambda: "192.168.88.10")
    monkeypatch.setattr(network.socket, "gethostname", lambda: "agent-host")


def run(tool, **args):
    return asyncio.run(tool.ainvoke(args))


def _prom(answers: dict[str, list[tuple[dict, float]]]):
    """A prometheus.query stand-in: each query's series, or none."""

    async def query(promql):
        result = [{"metric": labels, "value": [0, str(v)]} for labels, v in answers.get(promql, [])]
        return {"status": "success", "data": {"result": result}}

    return query


# --- Probes and interfaces ---


def test_network_status_lists_failing_paths_first(monkeypatch):
    q = network.PROBE_QUERIES
    ok, down = {"node": "ctl", "path": "pi2", "module": "icmp"}, {"node": "ctl", "path": "pi2-wifi", "module": "icmp"}
    llm = {"node": "ctl", "path": "llm", "module": "http_2xx"}
    monkeypatch.setattr(network.prometheus, "query", _prom({
        q["up"]: [(ok, 1), (down, 0), (llm, 1)],
        q["loss"]: [(ok, 0), (down, 100), (llm, 0)],
        q["rtt_ms"]: [(ok, 0.42)],
        q["time_ms"]: [(ok, 1.2), (llm, 230)],
    }))
    lines = run(network.network_status).splitlines()
    assert lines[0] == "`ctl` → `pi2-wifi` (icmp): DOWN, 100% failed over 5 min"
    assert "`ctl` → `pi2` (icmp): up, rtt 0.4 ms, 0% failed over 5 min" in lines
    assert "`ctl` → `llm` (http_2xx): up, probe took 230 ms, 0% failed over 5 min" in lines


def test_network_status_says_when_there_are_no_probes(monkeypatch):
    monkeypatch.setattr(network.prometheus, "query", _prom({}))
    assert "blackbox_exporter" in run(network.network_status)


def test_interface_status_joins_metrics_by_device_and_orders_routes(testbed, monkeypatch):
    q = network._iface_queries(f'node="pi1",{network._SKIP_DEVICES}')
    eth, wlan = {"device": "eth0"}, {"device": "wlan0"}
    monkeypatch.setattr(network.prometheus, "query", _prom({
        q["up"]: [(eth, 1), (wlan, 1)],
        q["carrier"]: [(eth, 0), (wlan, 1)],
        q["mbit"]: [(eth, 1000)],
        q["rx_kBps"]: [(wlan, 12.34)],
        q["signal_dbm"]: [(wlan, -61)],
        f'node_network_address_info{{node="pi1",{network._SKIP_DEVICES},scope="global"}}': [({"device": "wlan0", "address": "192.168.88.21", "netmask": "24"}, 1)],
        'node_network_route_info{node="pi1",dest="default"}': [
            ({"device": "wlan0", "gw": "192.168.88.1", "priority": "600"}, 1),
            ({"device": "eth0", "gw": "192.168.88.1", "priority": "100"}, 1),
        ],
    }))

    async def power_save(node, argv, timeout):
        assert argv == ["iw", "dev", "wlan0", "get", "power_save"]
        return 0, "Power save: off\n", ""

    monkeypatch.setattr(network, "run_on_node", power_save)
    lines = run(network.interface_status, node="pi1").splitlines()
    assert lines[0] == "`eth0`: up, NO CARRIER, 1000 Mbit/s"
    assert lines[1] == "`wlan0`: up, carrier, 192.168.88.21/24, rx 12.3 kB/s, signal -61 dBm"
    assert lines[2:] == [
        "default route via 192.168.88.1 dev eth0 metric 100",
        "default route via 192.168.88.1 dev wlan0 metric 600",
        "wlan0 power save: off",
    ]


def test_interface_status_takes_only_a_plain_node_name(monkeypatch):
    seen = []
    monkeypatch.setattr(network.prometheus, "query", lambda q: seen.append(q))
    assert "node name" in run(network.interface_status, node='pi1"} or vector(1) or {x="')
    assert seen == []


# --- path_check and tailnet_status ---


def test_path_check_targets_come_from_a_fixed_list(testbed, monkeypatch):
    targets = network.path_targets()
    assert targets["pi1"] == "192.168.88.11" and targets["pi1-wifi"] == "192.168.88.21"
    assert targets["router"] == "192.168.88.1" and targets["internet"] == "1.1.1.1"
    assert targets["llm"] == "llm.marconilab.org" and "ctl" not in targets
    spawned = []
    monkeypatch.setattr(asyncio, "create_subprocess_exec", lambda *a, **k: spawned.append(a))
    assert "unknown target" in run(network.path_check, node="pi1", target="8.8.8.8; reboot")
    assert "no node named exactly" in run(network.path_check, node="pi9", target="router")
    assert spawned == []


def test_path_check_runs_fixed_commands_and_reads_an_ssh_failure(testbed, monkeypatch):
    seen, real_exec = [], asyncio.create_subprocess_exec
    ping = "5 packets transmitted, 4 received, 20% packet loss, time 4005ms\nrtt min/avg/max/mdev = 0.3/0.4/0.6/0.1 ms"

    async def fake_exec(*argv, **kw):
        seen.append(argv[-1])
        out = ping if argv[-1].startswith("ping") else " 1:  192.168.88.1  0.5ms reached"
        return await real_exec(sys.executable, "-c", f"print({out!r})", **kw)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    text = run(network.path_check, node="ctl", target="pi2-wifi")
    assert sorted(seen) == ["ping -c 5 -W 2 -q 192.168.88.22", "tracepath -n -m 10 192.168.88.22"]
    assert "20% packet loss" in text and "rtt min/avg" in text and "reached" in text

    async def ssh_fails(*argv, **kw):
        return await real_exec(sys.executable, "-c", "import sys; sys.stderr.write('No route to host'); sys.exit(255)", **kw)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", ssh_fails)
    assert run(network.path_check, node="pi1", target="router") == "(could not reach `pi1` over SSH: No route to host)"


TAILSCALE_STATUS = {
    "BackendState": "Running",
    "CurrentTailnet": {"Name": "example.ts.net"},
    "Self": {"DNSName": "ctl.example.ts.net.", "HostName": "ctl", "TailscaleIPs": ["100.64.0.10"]},
    "Health": ["some peers are relayed"],
    "Peer": {
        "k1": {"DNSName": "laptop.example.ts.net.", "OS": "linux", "Online": True, "Active": True,
               "CurAddr": "192.168.88.105:41641", "Relay": "jnb", "LastHandshake": "2026-12-10T09:00:00Z"},
        "k2": {"DNSName": "cloud.example.ts.net.", "OS": "linux", "Online": True, "Active": True,
               "CurAddr": "", "Relay": "fra", "LastHandshake": "2026-12-10T09:01:00Z"},
        "k3": {"DNSName": "phone.example.ts.net.", "OS": "android", "Online": False, "Active": False,
               "CurAddr": "", "Relay": "jnb", "LastHandshake": "0001-01-01T00:00:00Z"},
    },
}


def test_tailnet_status_summarises_peers(testbed, monkeypatch):
    async def fake(node, argv, timeout):
        assert (node, argv) == ("ctl", ["tailscale", "status", "--json"])
        return 0, json.dumps(TAILSCALE_STATUS), ""

    monkeypatch.setattr(network, "run_on_node", fake)
    assert run(network.tailnet_status, node="ctl").splitlines() == [
        "Tailscale on `ctl`: Running, tailnet example.ts.net, self ctl 100.64.0.10",
        "health: some peers are relayed",
        "- cloud (linux): online, relayed through DERP fra, last handshake 2026-12-10T09:01:00Z",
        "- laptop (linux): online, direct 192.168.88.105:41641, last handshake 2026-12-10T09:00:00Z",
        "- phone (android): offline, idle, last handshake never",
    ]


# --- The router ---


class FakeRouter:
    """Stands in for a logged-in RouterOS session: records every command, answers each from ``rows``."""

    def __init__(self, rows=None):
        self.calls, self.rows, self.logins = [], rows or {}, 0

    def __call__(self, cmd, **words):
        self.calls.append((cmd, words))

        async def reply():
            for row in self.rows.get(cmd, []):
                yield row

        return reply()

    async def close(self):
        pass


@pytest.fixture
def router(monkeypatch):
    fake = FakeRouter()

    async def connect(*args, **kw):
        fake.logins += 1
        return fake

    monkeypatch.setattr(network, "async_connect", connect)
    return fake


LEASES = "/ip/dhcp-server/lease/print"
LIST = "/ip/firewall/address-list"


def test_router_view_keeps_the_tables_columns_and_tags_nodes(testbed, router):
    router.rows[LEASES] = [
        {".id": "*1", "address": "192.168.88.11", "mac-address": "E4:5F:01:A0:3E:A7", "host-name": "pi1", "status": "bound", "dynamic": False},
        {".id": "*2", "address": "192.168.88.104", "mac-address": "D8:3A:DD:38:DE:BE", "host-name": "pi2", "status": "bound", "dynamic": True},
    ]
    assert run(network.router_view, table="leases").splitlines() == [
        "address=192.168.88.11 mac-address=E4:5F:01:A0:3E:A7 host-name=pi1 status=bound dynamic=False node=pi1",
        "address=192.168.88.104 mac-address=D8:3A:DD:38:DE:BE host-name=pi2 status=bound dynamic=True",
    ]
    assert router.calls == [(LEASES, {})]
    assert "unknown table" in run(network.router_view, table="user")
    assert router.logins == 1


@pytest.mark.parametrize("address", [
    "192.168.88.1",      # the router
    "192.168.88.11",     # pi1's cable address
    "192.168.88.22",     # pi2's wifi address
    "192.168.88.14",     # jetson, reached over tcp://
    "192.168.88.24",     # jetson's wifi address
    "192.168.88.15",     # pi4, a bare user@host
    "192.168.88.10",     # ctl, the host the agent runs on
    "192.168.88.20",     # ctl's wifi address
    "192.168.88.31",     # PROTECTED_ADDRESSES, a single host
    "192.168.88.33",     # PROTECTED_ADDRESSES, a /32
    "192.168.88.120",    # PROTECTED_ADDRESSES, inside a /28
    "192.168.88.0/24",   # not a single host
    "192.168.88.50/32",
    " 192.168.88.50",    # not canonical, so the policy target would differ from the address
    "192.168.88.255",    # broadcast
    "10.120.12.42",      # outside the LAN
    "fe80::1",
    "pi3",
])
def test_router_block_refuses_before_any_router_call(testbed, router, address):
    assert run(network.router_block_address, address=address).startswith("(refused:")
    assert router.logins == 0


@pytest.mark.parametrize("own", ["192.168.88.20", "192.168.88.10"])
def test_ctl_is_protected_whichever_link_it_uses(testbed, router, monkeypatch, own):
    monkeypatch.setattr(network, "_own_address", lambda: own)
    for address in ("192.168.88.10", "192.168.88.20"):
        assert run(network.router_block_address, address=address).startswith("(refused:")
    assert router.logins == 0


@pytest.mark.parametrize("own", ["", "10.120.12.42"])
def test_every_block_is_refused_when_ctls_lan_address_is_unknown(testbed, router, monkeypatch, own):
    monkeypatch.setattr(network, "_own_address", lambda: own)
    assert "own LAN address" in run(network.router_block_address, address="192.168.88.50")
    assert router.logins == 0


def test_router_block_refuses_when_nodes_are_named_not_numbered(testbed, router, monkeypatch):
    monkeypatch.setattr(settings, "nodes", "pi1=pi1.lan")
    assert "use IP addresses in NODES" in run(network.router_block_address, address="192.168.88.50")
    assert router.logins == 0


def test_protected_addresses_fail_closed(testbed, router, monkeypatch):
    monkeypatch.setattr(settings, "protected_addresses", "192.168.88.30 laptop")
    assert "does not parse" in run(network.router_block_address, address="192.168.88.50")
    assert router.logins == 0


def test_router_block_refuses_an_address_leased_to_a_node(testbed, router):
    # pi2's lease is not reserved yet, so it can sit on a pool address NODES does not name.
    router.rows[LEASES] = [{"address": "192.168.88.104", "host-name": "PI2", "status": "bound"}]
    assert "leased to `PI2`, a node" in run(network.router_block_address, address="192.168.88.104")
    assert [c for c, _ in router.calls] == [LEASES]


def test_router_block_adds_an_expiring_entry_in_one_login_and_unblock_removes_it(testbed, router):
    router.rows[LEASES] = [{"address": "192.168.88.50", "host-name": "unknown-laptop"}]
    text = run(network.router_block_address, address="192.168.88.50", minutes=90)
    assert router.calls == [
        (LEASES, {}),
        (f"{LIST}/add", {"list": "power-aiops-blocked", "address": "192.168.88.50", "timeout": "90m", "comment": "power-aiops"}),
    ]
    assert router.logins == 1
    assert 'router_unblock_address(address="192.168.88.50")' in text
    assert "1 to 1440" in run(network.router_block_address, address="192.168.88.50", minutes=1441)

    router.rows[f"{LIST}/print"] = [
        {".id": "*7", "list": "power-aiops-blocked", "address": "192.168.88.50", "timeout": "59m"},
        {".id": "*8", "list": "other", "address": "192.168.88.50"},
    ]
    run(network.router_unblock_address, address="192.168.88.50")
    assert router.calls[-1] == (f"{LIST}/remove", {".id": "*7"})
    assert router.logins == 2
    router.rows[f"{LIST}/print"] = []
    assert "not blocked" in run(network.router_unblock_address, address="192.168.88.50")
    assert "written plainly" in run(network.router_unblock_address, address="192.168.88.50 ")


def test_a_login_error_never_carries_the_password(testbed, monkeypatch):
    monkeypatch.setattr(settings, "router_password", "pässwört")

    async def connect(host, user, password, **kw):
        password.encode("ascii")  # what librouteros does; the error quotes the character

    monkeypatch.setattr(network, "async_connect", connect)
    text = run(network.router_view, table="resource")
    assert text.startswith("(router 192.168.88.1: login failed")
    assert not any(part in text for part in ("ä", "ö", "\\xe4", "\\xf6", "position"))


def test_the_router_client_uses_the_pre_6_43_login(testbed, monkeypatch):
    """A fake RouterOS 6.42 API: it answers /login with a challenge and accepts only the MD5 response."""
    challenge = "ebddd18303a54111e2dea05a92ab46b4"
    response = "00" + hashlib.md5(b"\x00secret" + bytes.fromhex(challenge)).hexdigest()

    async def serve(reader, writer):
        async def sentence():
            words = []
            while n := (await reader.readexactly(1))[0]:  # every word here is under 128 bytes
                words.append((await reader.readexactly(n)).decode())
            return words

        def send(*words):
            writer.write(b"".join(bytes([len(w)]) + w.encode() for w in words) + b"\x00")

        try:
            assert await sentence() == ["/login"]
            send("!done", f"=ret={challenge}")
            if await sentence() != ["/login", "=name=power-aiops", f"=response={response}"]:
                send("!trap", "=message=invalid user name or password (6)")
                send("!done")
                return
            send("!done")
            assert await sentence() == ["/system/resource/print"]
            send("!re", "=uptime=3d4h", "=cpu-load=7", "=version=6.42.3")
            send("!done")
        finally:
            await writer.drain()
            writer.close()

    async def main():
        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        monkeypatch.setattr(network, "async_connect", functools.partial(network.async_connect, port=port))
        monkeypatch.setattr(settings, "router_host", "127.0.0.1")
        async with server:
            good = await network.router_view.ainvoke({"table": "resource"})
            monkeypatch.setattr(settings, "router_password", "wrong")
            bad = await network.router_view.ainvoke({"table": "resource"})
        return good, bad

    good, bad = asyncio.run(main())
    assert good == "version=6.42.3 uptime=3d4h cpu-load=7"
    assert bad == "(router 127.0.0.1: invalid user name or password (6))"


# --- The tailnet API ---

DEVICES = [
    {"id": "11", "name": "ctl.example.ts.net", "hostname": "ctl", "os": "linux", "authorized": True,
     "lastSeen": "2026-12-10T09:00:00Z", "keyExpiryDisabled": True, "addresses": ["100.64.0.10"]},
    {"id": "12", "name": "laptop.example.ts.net", "hostname": "pentium", "os": "linux", "authorized": True,
     "lastSeen": "2026-12-10T09:00:00Z", "expires": "2027-06-01T00:00:00Z", "addresses": ["100.64.0.11"],
     "tags": ["tag:ops"], "advertisedRoutes": ["192.168.88.0/24"], "enabledRoutes": []},
    {"id": "13", "name": "unknown.example.ts.net", "hostname": "unknown", "os": "windows", "authorized": False,
     "lastSeen": "2026-12-10T08:00:00Z", "expires": "2027-01-01T00:00:00Z", "addresses": ["100.64.0.12"]},
]


class FakeTailscale:
    def __init__(self):
        self.calls = []

    async def __call__(self, method, path, **kw):
        self.calls.append((method, path, kw))
        return {"devices": DEVICES} if method == "GET" else {}


def test_tailnet_devices_lists_routes_tags_and_authorization(testbed, monkeypatch):
    api = FakeTailscale()
    monkeypatch.setattr(network, "_tailscale", api)
    lines = run(network.tailnet_devices).splitlines()
    assert api.calls == [("GET", "/tailnet/-/devices", {"params": {"fields": "all"}})]
    assert lines[1] == (
        "`laptop` (linux), authorized, last seen 2026-12-10T09:00:00Z, key expires 2027-06-01T00:00:00Z, "
        "100.64.0.11, hostname pentium, tags tag:ops, routes advertised 192.168.88.0/24, enabled none"
    )
    assert "`unknown` (windows), NOT AUTHORIZED" in lines[2]


@pytest.mark.parametrize("device", ["ctl", "CTL", "ctl.springbok-shade.ts.net", "this-host"])
def test_a_protected_device_is_refused_before_any_api_call(testbed, monkeypatch, device):
    api = FakeTailscale()
    monkeypatch.setattr(network, "_tailscale", api)
    monkeypatch.setattr(network.socket, "gethostname", lambda: "this-host")
    assert run(network.tailnet_deauthorize_device, device=device).startswith("(refused:")
    assert api.calls == []


def test_deauthorize_resolves_the_name_and_refuses_a_protected_hostname(testbed, monkeypatch):
    api = FakeTailscale()
    monkeypatch.setattr(network, "_tailscale", api)
    # Protected names compare on their first label, in any case, and split on commas or spaces.
    monkeypatch.setattr(settings, "tailnet_protected", "ctl.springbok-shade.ts.net PENTIUM.hornbill-monitor.ts.net")
    assert run(network.tailnet_deauthorize_device, device="laptop").startswith("(refused:")  # its hostname is protected
    assert [m for m, _, _ in api.calls] == ["GET"]

    monkeypatch.setattr(settings, "tailnet_protected", "ctl")
    text = run(network.tailnet_deauthorize_device, device="laptop")
    assert api.calls[-1] == ("POST", "/device/12/authorized", {"json": {"authorized": False}})
    assert 'tailnet_authorize_device(device="laptop")' in text
    assert "already authorized" in run(network.tailnet_authorize_device, device="pentium")
    run(network.tailnet_authorize_device, device="unknown")
    assert api.calls[-1] == ("POST", "/device/13/authorized", {"json": {"authorized": True}})
    assert "no device named exactly" in run(network.tailnet_authorize_device, device="12")


def test_tailscale_takes_a_token_then_calls_with_it(testbed, monkeypatch):
    monkeypatch.setattr(settings, "tailscale_client_id", "client-id")
    monkeypatch.setattr(settings, "tailscale_client_secret", "client-secret")
    seen = []

    def handler(request):
        seen.append(request)
        if request.url.path == "/api/v2/oauth/token":
            return network.httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        return network.httpx.Response(200, json={"devices": DEVICES})

    client = functools.partial(network.httpx.AsyncClient, transport=network.httpx.MockTransport(handler))
    monkeypatch.setattr(network.httpx, "AsyncClient", client)
    assert [d["id"] for d in asyncio.run(network._devices())] == ["11", "12", "13"]
    token, listing = seen
    assert str(token.url) == "https://api.tailscale.com/api/v2/oauth/token" and token.method == "POST"
    assert token.content.decode() == "grant_type=client_credentials&client_id=client-id&client_secret=client-secret"
    assert str(listing.url) == "https://api.tailscale.com/api/v2/tailnet/-/devices?fields=all"
    assert listing.headers["authorization"] == "Bearer tok"
    assert "client-secret" not in str(listing.headers)


# --- Access levels and the policy ---


def _offered():
    return {t.name for t in configured_tools()}


ROUTER_TOOLS = {"router_view", "router_block_address", "router_unblock_address"}
TAILNET_TOOLS = {"tailnet_status", "tailnet_devices", "tailnet_deauthorize_device", "tailnet_authorize_device"}


@pytest.mark.parametrize(("level", "expected"), [
    ("off", set()),
    ("read", {"router_view"}),
    ("write", ROUTER_TOOLS),
    ("WRITE", set()),  # an unknown value is off
])
def test_router_tools_come_only_at_their_level(testbed, monkeypatch, level, expected):
    policy.POLICY_PATH.write_text('mode = "confirm"\n')
    monkeypatch.setattr(settings, "router_access", level)
    assert _offered() & ROUTER_TOOLS == expected


def test_a_protected_entry_that_does_not_parse_turns_the_router_write_tools_off(testbed, monkeypatch, caplog):
    policy.POLICY_PATH.write_text('mode = "confirm"\n')
    monkeypatch.setattr(settings, "router_access", "write")
    monkeypatch.setattr(settings, "protected_addresses", "192.168.88.30, the-laptop")
    assert _offered() & ROUTER_TOOLS == {"router_view"}
    assert "the-laptop" in caplog.text
    monkeypatch.setattr(settings, "protected_addresses", "192.168.88.30, 192.168.88.96/28")
    assert _offered() & ROUTER_TOOLS == ROUTER_TOOLS


def test_router_tools_need_the_login_and_actions_need_a_mode_above_observe(testbed, monkeypatch):
    monkeypatch.setattr(settings, "router_access", "write")
    assert _offered() & ROUTER_TOOLS == {"router_view"}  # observe: no actions
    policy.POLICY_PATH.write_text('mode = "confirm"\n')
    monkeypatch.setattr(settings, "router_password", "")
    assert _offered() & ROUTER_TOOLS == set()


@pytest.mark.parametrize(("level", "creds", "expected"), [
    ("off", True, set()),
    ("local", True, {"tailnet_status"}),
    ("read", False, {"tailnet_status"}),
    ("read", True, {"tailnet_status", "tailnet_devices"}),
    ("write", True, TAILNET_TOOLS),
])
def test_tailnet_tools_come_only_at_their_level(testbed, monkeypatch, level, creds, expected):
    policy.POLICY_PATH.write_text('mode = "confirm"\n')
    monkeypatch.setattr(settings, "tailnet_access", level)
    if creds:
        monkeypatch.setattr(settings, "tailscale_client_id", "id")
        monkeypatch.setattr(settings, "tailscale_client_secret", "secret")
    assert _offered() & TAILNET_TOOLS == expected


def test_probe_and_path_tools_need_prometheus_and_nodes(testbed, monkeypatch):
    assert {"path_check"} <= _offered() and not {"network_status", "interface_status"} & _offered()
    monkeypatch.setattr(settings, "prometheus_url", "http://prom:9090")
    monkeypatch.setattr(settings, "nodes", "")
    assert {"network_status", "interface_status"} <= _offered() and "path_check" not in _offered()


@pytest.mark.parametrize("action", NETWORK_ACTIONS)
@pytest.mark.parametrize("mode", MODES)
def test_network_actions_need_a_person_in_every_mode_above_observe(action, mode):
    assert action in ACTIONS and ACTIONS[action] and action in APPROVAL_ONLY
    named = Policy(mode, 3, (Rule(action, "*", "self-heal"),))
    assert decide(named, action, "address:192.168.88.50")[0] == ("refuse" if mode == "observe" else "ask")


def test_network_actions_are_matched_on_the_address_or_the_device():
    target = {t.name: policy._target({"name": t.name, "id": "1", "args": dict.fromkeys(t.args, "x")})
              for t in network.NETWORK_ACTION_TOOLS}
    assert target == {
        "router_block_address": "address:x",
        "router_unblock_address": "address:x",
        "tailnet_deauthorize_device": "tailnet:x",
        "tailnet_authorize_device": "tailnet:x",
    }
