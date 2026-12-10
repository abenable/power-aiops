"""Tests for multi-node Docker access and the node tools."""

import asyncio
import sys
from unittest.mock import AsyncMock, MagicMock

import httpx2 as httpx
import pytest

from agent.bot import monitor
from agent.config.settings import Settings, settings
from agent.tools import configured_tools, docker, nodes

# A one-shot HTTP server on stdin/stdout, standing in for `docker system dial-stdio`.
FAKE_DAEMON = (
    "import sys\n"
    "while sys.stdin.buffer.readline() not in (b'\\r\\n', b''): pass\n"
    "body = b'[{\"Names\": [\"/web\"], \"State\": \"running\"}]'\n"
    "sys.stdout.buffer.write(b'HTTP/1.1 200 OK\\r\\nContent-Type: application/json\\r\\n'\n"
    "    + b'Content-Length: %d\\r\\n\\r\\n' % len(body) + body)\n"
    "sys.stdout.flush()\n"
)


@pytest.fixture
def cluster(monkeypatch):
    monkeypatch.setattr(settings, "nodes", "ctl=unix:///var/run/docker.sock pi1=192.168.88.11")
    monkeypatch.setattr(settings, "node_ssh_user", "admin")
    monkeypatch.setattr(settings, "node_ssh_key", "")


def test_nodes_parse_like_hosts_env(cluster, monkeypatch):
    assert docker.docker_nodes() == {"ctl": "unix:///var/run/docker.sock", "pi1": "ssh://admin@192.168.88.11"}
    monkeypatch.setattr(settings, "nodes", "a=root@h1, b=ssh://u@h2:2222,,=x")
    assert docker.docker_nodes() == {"a": "ssh://root@h1", "b": "ssh://u@h2:2222"}
    monkeypatch.setattr(settings, "nodes", "")
    assert docker.docker_nodes() == {}


def test_ssh_command_reaches_docker_through_dial_stdio(monkeypatch):
    monkeypatch.setattr(settings, "node_ssh_key", "/app/data/ssh/id_ed25519")
    argv = docker.ssh_command("ssh://admin@pi1:2222")
    assert argv[0] == "ssh" and "BatchMode=yes" in argv
    assert argv[argv.index("-p") + 1] == "2222"
    assert "UserKnownHostsFile=/app/data/ssh/known_hosts" in argv
    assert argv[-4:] == ["admin@pi1", "docker", "system", "dial-stdio"]


def test_ssh_command_quotes_a_fixed_remote_argv():
    argv = docker.ssh_command("ssh://admin@pi1", ["journalctl", "-u", "a b;id"])
    assert argv[-2:] == ["admin@pi1", "journalctl -u 'a b;id'"]


def test_run_on_node_reaches_ctl_over_loopback_and_refuses_unknown_names(cluster, monkeypatch):
    seen, real_exec = [], asyncio.create_subprocess_exec

    async def fake_exec(*argv, **kw):
        seen.append(argv)
        return await real_exec(sys.executable, "-c", "print('ok')", **kw)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    assert asyncio.run(nodes.run_on_node("ctl", ["uptime"])) == (0, "ok\n", "")
    assert seen[-1][-2:] == ("admin@127.0.0.1", "uptime")
    asyncio.run(nodes.run_on_node("pi1", ["uptime"]))
    assert seen[-1][-2:] == ("admin@192.168.88.11", "uptime")
    with pytest.raises(ValueError, match="no node named exactly"):
        asyncio.run(nodes.run_on_node("pi", ["uptime"]))


def test_command_transport_speaks_http_over_a_pipe():
    async def run(argv):
        async with httpx.AsyncClient(base_url="http://docker", transport=docker.command_transport(argv)) as client:
            return (await client.get("/v1.40/containers/json")).json()

    assert asyncio.run(run([sys.executable, "-c", FAKE_DAEMON])) == [{"Names": ["/web"], "State": "running"}]
    # A command that fails (ssh refused, docker missing) is a connection error carrying its stderr.
    fail = [sys.executable, "-c", "import sys; sys.stderr.write('no route to host'); sys.exit(255)"]
    with pytest.raises(httpx.ConnectError, match="no route to host"):
        asyncio.run(run(fail))


def test_containers_are_named_by_node_and_unreachable_nodes_skipped(cluster, monkeypatch):
    async def fake_list(target, all_containers):
        return None if target.startswith("ssh://") else [{"Names": ["/loki"], "State": "running"}]

    monkeypatch.setattr(docker, "_list", fake_list)
    by_node = asyncio.run(docker.containers_by_node())
    assert by_node["pi1"] is None
    found = asyncio.run(docker.list_containers())
    assert [docker.container_name(c) for c in found] == ["ctl/loki"]
    out = asyncio.run(docker.list_services.ainvoke({}))
    assert "ctl/loki" in out and "could not be reached: pi1" in out


def test_watching_a_bare_name_covers_it_on_every_node(monkeypatch):
    monkeypatch.setattr(monitor, "settings", Settings(_env_file=None, docker_name_filter="nomatch"))
    assert monitor.in_scope("pi1/loki", {"loki"})
    assert monitor.in_scope("pi1/loki", {"pi1/loki"})
    assert not monitor.in_scope("pi1/loki", {"pi2/loki"})


def _prom(values: dict[str, dict[str, float]]):
    """A prometheus.query stand-in answering each node query with ``values[column]``."""
    by_query = {q: values.get(col, {}) for col, q in nodes.QUERIES.items()}

    async def query(promql):
        result = [{"metric": {"node": n}, "value": [0, str(v)]} for n, v in by_query[promql].items()]
        return {"status": "success", "data": {"result": result}}

    return query


def test_node_rows_join_docker_and_metrics(cluster, monkeypatch):
    monkeypatch.setattr(settings, "prometheus_url", "http://prom:9090")
    monkeypatch.setattr(
        nodes.docker,
        "containers_by_node",
        AsyncMock(return_value={"ctl": [{"State": "running"}, {"State": "exited"}], "pi1": None}),
    )
    monkeypatch.setattr(
        nodes.prometheus,
        "query",
        _prom({"up": {"ctl": 1, "pi1": 0, "jetson": 1}, "undervoltage": {"ctl": 1}, "temperature_c": {"ctl": 61.234}}),
    )
    rows = {r["name"]: r for r in asyncio.run(nodes.node_rows())}
    assert list(rows) == ["ctl", "pi1", "jetson"]  # NODES order, then nodes only Prometheus knows
    assert rows["ctl"]["running"] == 1 and rows["ctl"]["containers"] == 2 and not rows["ctl"]["down"]
    assert rows["ctl"]["temperature_c"] == 61.2
    assert rows["pi1"]["down"] and rows["pi1"]["docker_reachable"] is False
    assert rows["jetson"]["docker_reachable"] is None and not rows["jetson"]["down"]
    text = asyncio.run(nodes.list_nodes.ainvoke({}))
    assert "`pi1`: DOWN" in text and "UNDERVOLTAGE" in text


def test_without_prometheus_a_node_is_down_when_docker_is_unreachable():
    assert nodes.is_down({"up": None, "docker_reachable": False})
    assert not nodes.is_down({"up": None, "docker_reachable": True})
    assert not nodes.is_down({"up": True, "docker_reachable": False})


def test_node_tools_are_offered_only_on_a_cluster(cluster, monkeypatch):
    assert "list_nodes" in [t.name for t in configured_tools()]
    monkeypatch.setattr(settings, "nodes", "")
    assert "list_nodes" not in [t.name for t in configured_tools()]


def test_monitor_alerts_once_when_a_node_goes_down(monkeypatch):
    monkeypatch.setattr(
        monitor, "settings", Settings(_env_file=None, nodes="pi1=h", discord_alert_channel_id=1, discord_status_channel_id=2)
    )
    send = AsyncMock()
    monkeypatch.setattr(monitor.discord_alert, "send_alert", send)
    events = []
    monkeypatch.setattr(monitor, "record_event", lambda *a: events.append(a))
    monitor._node_state.clear()

    for down in (False, True, True, False):
        monkeypatch.setattr(monitor.nodes, "node_rows", AsyncMock(return_value=[{"name": "pi1", "down": down}]))
        asyncio.run(monitor._poll_nodes(MagicMock()))

    assert events == [("pi1", "node", "down"), ("pi1", "node", "up")]
    assert [c.kwargs["title"] for c in send.call_args_list] == ["Node down", "Node up"]


def test_host_columns_reach_rows_and_the_line(cluster, monkeypatch):
    monkeypatch.setattr(settings, "prometheus_url", "http://prom:9090")
    monkeypatch.setattr(nodes.docker, "containers_by_node", AsyncMock(return_value={"pi1": []}))
    host = {
        "disk_percent": {"pi1": 91.26},
        "root_readonly": {"pi1": 1},
        "uptime_hours": {"pi1": 3.04},
        "clock_synced": {"pi1": 0},
        "clock_offset_ms": {"pi1": -812.3},
        "oom_kills_1h": {"pi1": 2.0},
        "failed_units": {"pi1": 1},
        "reboot_required": {"pi1": 1},
    }
    monkeypatch.setattr(nodes.prometheus, "query", _prom({"up": {"pi1": 1}, **host}))
    [row] = asyncio.run(nodes.node_rows())
    assert row["disk_percent"] == 91.3 and row["clock_synced"] == 0 and row["oom_kills_1h"] == 2
    line = nodes._line(row)
    for text in (
        "disk 91.3%",
        "booted 3.0 h ago",
        "2 OOM kills in the last hour",
        "1 failed units",
        "ROOT FILESYSTEM READ-ONLY",
        "CLOCK NOT SYNCED (offset -812.3 ms)",
        "reboot required",
    ):
        assert text in line
    # A healthy node says nothing about the clock, OOM kills, units or reboots.
    healthy = {"root_readonly": 0, "clock_synced": 1, "oom_kills_1h": 0, "failed_units": None, "reboot_required": None}
    quiet = nodes._line({**row, **healthy})
    assert not any(word in quiet for word in ("CLOCK", "OOM", "failed", "reboot", "READ-ONLY"))


def _host(monkeypatch, answer=lambda argv: (0, f"{argv[0]} says hi\n", "")):
    """Swap run_on_node for a fake that records each call and answers with ``answer(argv)``."""
    seen = []

    async def run(node, argv, timeout=30):
        seen.append((node, argv))
        return answer(argv)

    monkeypatch.setattr(nodes, "run_on_node", run)
    return seen


@pytest.mark.parametrize("check", list(nodes.CHECKS))
def test_each_host_check_runs_its_fixed_argv(cluster, monkeypatch, check):
    seen = _host(monkeypatch)
    out = asyncio.run(nodes.node_inspect.ainvoke({"node": "pi1", "check": check}))
    assert sorted(a for _, a in seen) == sorted(nodes.CHECKS[check])
    assert {n for n, _ in seen} == {"pi1"}
    assert all(f"{argv[0]} says hi" in out for argv in nodes.CHECKS[check]) and len(out) <= 4000


def test_host_check_output_is_trimmed_and_failures_shown(cluster, monkeypatch):
    ps = "PID USER COMMAND %CPU %MEM RSS\n" + "".join(f"{i} root proc{i} 1.0 0.1 100\n" for i in range(40))
    _host(monkeypatch, lambda argv: (0, ps, ""))
    out = asyncio.run(nodes.node_inspect.ainvoke({"node": "pi1", "check": "processes"}))
    assert "proc14 " in out and "proc15 " not in out  # the header and the top 15, per list

    def no_chrony(argv):
        if argv[0] == "chronyc":
            return 127, "", "bash: chronyc: command not found"
        return 0, "NTPSynchronized=no\n", ""

    _host(monkeypatch, no_chrony)
    out = asyncio.run(nodes.node_inspect.ainvoke({"node": "pi1", "check": "time"}))
    assert "NTPSynchronized=no" in out and "(exit 127: bash: chronyc: command not found)" in out

    _host(monkeypatch, lambda argv: (0, "x\n" * 5000, ""))
    out = asyncio.run(nodes.node_inspect.ainvoke({"node": "pi1", "check": "updates"}))
    assert out.count("(cut)") == 4 and len(out) <= 4000


def test_config_check_says_when_bootstrap_has_not_set_it_up(cluster, monkeypatch):
    _host(monkeypatch, lambda argv: (1, "", f"{argv[0]}: /etc/testbed/name: No such file or directory"))
    out = asyncio.run(nodes.node_inspect.ainvoke({"node": "pi1", "check": "config"}))
    assert "not set up by bootstrap.sh yet" in out

    def drifted(argv):
        return (1, "/etc/hosts: FAILED\n", "") if argv[0] == "sha256sum" else (0, "pi1\n", "")

    _host(monkeypatch, drifted)
    out = asyncio.run(nodes.node_inspect.ainvoke({"node": "pi1", "check": "config"}))
    assert "/etc/hosts: FAILED" in out and "bootstrap.sh yet" not in out


def test_docker_check_reads_info_and_disk_use_from_the_engine_api(cluster, monkeypatch):
    info = {
        "ServerVersion": "27.5.1",
        "Driver": "overlay2",
        "CgroupVersion": "2",
        "CgroupDriver": "systemd",
        "NCPU": 4,
        "MemTotal": 4e9,
        "ContainersRunning": 3,
        "ContainersPaused": 0,
        "ContainersStopped": 1,
        "Warnings": ["WARNING: No memory limit support"],
    }
    df = {
        "LayersSize": 2.5e9,
        "Images": [{"Size": 1e9, "SharedSize": 2e8, "Containers": 0}, {"Size": 5e8, "SharedSize": -1, "Containers": 2}],
        "Containers": [{"SizeRw": 1e7}],
        "Volumes": [{"UsageData": {"Size": 3e8}}, {"UsageData": {"Size": -1}}],
        "BuildCache": [{"Size": 1e9, "InUse": False}, {"Size": 5e8, "InUse": True}],
    }
    paths, targets = [], []

    def handler(request):
        paths.append(request.url.path)
        return httpx.Response(200, json=info if request.url.path.endswith("/info") else df)

    def client(target=None):
        targets.append(target)
        return httpx.AsyncClient(base_url="http://docker", transport=httpx.MockTransport(handler))

    monkeypatch.setattr(nodes.docker, "_docker_client", client)
    out = asyncio.run(nodes.node_inspect.ainvoke({"node": "pi1", "check": "docker"}))
    assert targets == ["ssh://admin@192.168.88.11"] and paths == ["/v1.40/info", "/v1.40/system/df"]
    for text in (
        "Docker 27.5.1",
        "storage driver overlay2, cgroup v2 (systemd)",
        "3 running",
        "2.50 GB on disk; 1 used by no container, about 0.80 GB reclaimable",
        "Volumes: 2, 0.30 GB",
        "Build cache: 1.50 GB, 1.00 GB of it not in use",
        "Warning: WARNING: No memory limit support",
    ):
        assert text in out


def test_journal_builds_a_fixed_argv_and_keeps_the_newest_lines(cluster, monkeypatch):
    seen = _host(monkeypatch, lambda argv: (0, "".join(f"line {i}\n" for i in range(1000)), ""))
    args = {"node": "ctl", "unit": "chrony.service", "boot": -1, "lines": 200, "priority": "warning"}
    out = asyncio.run(nodes.node_journal.ainvoke(args))
    argv = ["journalctl", "--no-pager", "-o", "short-iso", "--boot=-1", "-n", "200", "-u", "chrony.service", "-p", "warning"]
    assert seen == [("ctl", argv)]
    assert out.endswith("line 999\n") and len(out) <= 4000
    asyncio.run(nodes.node_journal.ainvoke({"node": "ctl"}))
    assert seen[-1][1] == ["journalctl", "--no-pager", "-o", "short-iso", "--boot=0", "-n", "50"]


@pytest.mark.parametrize(
    "args, refusal",
    [
        ({"node": "pi"}, "no node named exactly 'pi'"),
        ({"node": "pi1 "}, "no node named exactly"),
        ({"node": "pi1", "unit": "chrony.service; id"}, "unit must be"),
        ({"node": "pi1", "unit": "-o.service"}, "unit must be"),
        ({"node": "pi1", "unit": "x$(id).service"}, "unit must be"),
        ({"node": "pi1", "unit": "chrony.service\n"}, "unit must be"),
        ({"node": "pi1", "boot": 1}, "boot must be"),
        ({"node": "pi1", "boot": -2}, "boot must be"),
        ({"node": "pi1", "lines": 201}, "lines must be 1 to 200"),
        ({"node": "pi1", "lines": 0}, "lines must be 1 to 200"),
        ({"node": "pi1", "priority": "loud"}, "priority must be"),
    ],
)
def test_journal_refuses_bad_arguments_before_any_ssh(cluster, monkeypatch, args, refusal):
    seen = _host(monkeypatch)
    assert refusal in asyncio.run(nodes.node_journal.ainvoke(args))
    assert seen == []


def test_inspect_refuses_unknown_nodes_and_checks_before_any_ssh(cluster, monkeypatch):
    seen = _host(monkeypatch)
    assert "no node named exactly 'PI1'" in asyncio.run(nodes.node_inspect.ainvoke({"node": "PI1", "check": "units"}))
    assert "unknown check" in asyncio.run(nodes.node_inspect.ainvoke({"node": "pi1", "check": "units; id"}))
    assert seen == []


@pytest.mark.parametrize(
    "path",
    [
        "/etc/../etc/shadow",
        "/etc/shadow",
        "/etc/chrony/../../etc/shadow",
        "/etc/chrony/./chrony.conf",
        "//etc/hosts",
        "/etc/hosts/",
        "etc/hosts",
        "/etc/hosts\n",
        "/etc/hosts;id",
        "/etc/chrony/chrony.keys",
        "/etc/testbed/id_ed25519",
        "/etc/testbed/.env",
        "/home/admin/agent/.env",
        "/etc/systemd/system/multi-user.target.wants/docker.service",
        "/etc/cloud/cloud.cfg.d/a/b.cfg",
        "/etc/ssh/sshd_config",
    ],
)
def test_read_node_file_refuses_paths_off_the_list_before_any_ssh(cluster, monkeypatch, path):
    seen = _host(monkeypatch)
    assert "not a file this tool may read" in asyncio.run(nodes.read_node_file.ainvoke({"node": "pi1", "path": path}))
    assert seen == []


def test_read_node_file_resolves_on_the_node_then_reads_the_resolved_path(cluster, monkeypatch):
    def answer(argv):
        if argv[0] == "realpath":
            return 0, {"/etc/os-release": "/usr/lib/os-release\n", "/etc/hosts": "/etc/shadow\n"}[argv[-1]], ""
        return 0, "NAME=Ubuntu\n" + "x" * 20000, ""

    seen = _host(monkeypatch, answer)
    out = asyncio.run(nodes.read_node_file.ainvoke({"node": "pi1", "path": "/etc/os-release"}))
    assert [a for _, a in seen] == [
        ["realpath", "-e", "--", "/etc/os-release"],
        ["head", "-c", "16385", "--", "/usr/lib/os-release"],
    ]
    assert out.startswith("NAME=Ubuntu") and out.endswith("(cut at 16 KB)")
    # A link that leaves the list is refused before anything is read.
    seen.clear()
    out = asyncio.run(nodes.read_node_file.ainvoke({"node": "pi1", "path": "/etc/hosts"}))
    assert "resolves to '/etc/shadow'" in out and [a[0] for _, a in seen] == ["realpath"]
    assert "no node named exactly" in asyncio.run(nodes.read_node_file.ainvoke({"node": "pi9", "path": "/etc/hosts"}))


def test_host_tools_are_offered_only_on_a_cluster(cluster, monkeypatch):
    host_tools = {"node_inspect", "node_journal", "read_node_file"}
    assert host_tools <= {t.name for t in configured_tools()}
    monkeypatch.setattr(settings, "nodes", "")
    assert not host_tools & {t.name for t in configured_tools()}
