"""Tests for multi-node Docker access and the node tools."""

import asyncio
import sys
from unittest.mock import AsyncMock

import httpx2 as httpx
import pytest

from agent import policy
from agent.bot import monitor
from agent.config.settings import Settings, settings
from agent.tools import actions, configured_tools, docker, nodes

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
    from agent import outbox

    monkeypatch.setattr(
        monitor, "settings", Settings(_env_file=None, nodes="pi1=h", discord_alert_channel_id=1, discord_status_channel_id=2)
    )
    events = []
    monkeypatch.setattr(monitor, "record_event", lambda *a: events.append(a[:3]))

    downs = []
    for down in (False, True, True, False):
        monkeypatch.setattr(monitor.nodes, "node_rows", AsyncMock(return_value=[{"name": "pi1", "down": down}]))
        downs += asyncio.run(monitor._poll_nodes())

    assert events == [("pi1", "node", "down"), ("pi1", "node", "up")]
    assert [(r["channel_id"], r["title"]) for r in outbox.pending()] == [(1, "Node down"), (2, "Node up")]
    assert [name for name, _ in downs] == ["pi1"]


HOST_COLUMNS = (
    "disk_percent",
    "root_readonly",
    "uptime_hours",
    "clock_synced",
    "clock_offset_s",
    "oom_kills_1h",
    "failed_units",
    "reboot_required",
)


def test_host_columns_land_on_the_right_node_rows(cluster, monkeypatch):
    monkeypatch.setattr(settings, "prometheus_url", "http://prom:9090")
    monkeypatch.setattr(nodes.docker, "containers_by_node", AsyncMock(return_value={"ctl": [], "pi1": []}))
    pi1 = {
        "disk_percent": 91.26,
        "root_readonly": 1,
        "uptime_hours": 3.04,
        "clock_synced": 0,
        "clock_offset_s": -1814400.04,  # three weeks behind ctl: the 21 Nov case
        "oom_kills_1h": 2.0,
        "failed_units": 1,
        "reboot_required": 1,
    }
    # ctl reports only some columns; pi1 reports every one.
    ctl = {"disk_percent": 40.0, "clock_synced": 1, "clock_offset_s": 0.0}
    values = {col: {"pi1": v, **({"ctl": ctl[col]} if col in ctl else {})} for col, v in pi1.items()}
    monkeypatch.setattr(nodes.prometheus, "query", _prom({"up": {"ctl": 1, "pi1": 1}, **values}))
    rows = {r["name"]: r for r in asyncio.run(nodes.node_rows())}
    assert {c: rows["pi1"][c] for c in HOST_COLUMNS} == {**pi1, "disk_percent": 91.3, "uptime_hours": 3.0, "clock_offset_s": -1814400.0}
    assert {c: rows["ctl"][c] for c in HOST_COLUMNS} == {c: ctl.get(c) for c in HOST_COLUMNS}

    line = nodes._line(rows["pi1"])
    for text in (
        "disk 91.3%",
        "booted 3.0 h ago",
        "2 OOM kills in the last hour",
        "1 failed among the watched units (docker, containerd, chrony, power-metrics, unattended-upgrades)",
        "ROOT FILESYSTEM READ-ONLY",
        "CLOCK NOT SYNCED (-1814400.0 s vs ctl)",
        "reboot required",
    ):
        assert text in line
    # A healthy node says nothing about the clock, OOM kills, units or reboots.
    quiet = nodes._line(rows["ctl"])
    assert "disk 40.0%" in quiet
    assert not any(word in quiet for word in ("CLOCK", "OOM", "failed", "reboot", "READ-ONLY", "None"))
    # Unsynced with no offset reading: no "None" in the line.
    assert "CLOCK NOT SYNCED," in nodes._line({**rows["ctl"], "clock_synced": 0, "clock_offset_s": None}) + ","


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


def test_a_hung_command_loses_only_its_own_block(cluster, monkeypatch):
    def answer(argv):
        if argv[0] == "apt":
            raise TimeoutError("`pi1` did not answer within 30 s")
        return 0, f"{argv[0]} says hi\n", ""

    _host(monkeypatch, answer)
    out = asyncio.run(nodes.node_inspect.ainvoke({"node": "pi1", "check": "updates"}))
    assert "$ apt list --upgradable\n(failed: `pi1` did not answer within 30 s)" in out
    assert "cat says hi" in out and "pgrep says hi" in out and "tail says hi" in out


def test_run_on_node_names_the_node_that_timed_out(cluster, monkeypatch):
    real_exec = asyncio.create_subprocess_exec

    async def hang(*argv, **kw):
        return await real_exec(sys.executable, "-c", "import time; time.sleep(30)", **kw)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", hang)
    with pytest.raises(TimeoutError, match="`pi1` did not answer within 0 s"):
        asyncio.run(nodes.run_on_node("pi1", ["uptime"], timeout=0.2))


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
        "/etc/systemd/system/some-later-unit.service",  # unit files only by name: Environment= may hold secrets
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
        ["head", "-c", "16384", "--", "/usr/lib/os-release"],
    ]
    assert out.startswith("NAME=Ubuntu") and out.endswith("\n(truncated)") and len(out) == 4000 + len("\n(truncated)")
    # A link that leaves the list is refused before anything is read.
    seen.clear()
    out = asyncio.run(nodes.read_node_file.ainvoke({"node": "pi1", "path": "/etc/hosts"}))
    assert "resolves to '/etc/shadow'" in out and [a[0] for _, a in seen] == ["realpath"]
    assert nodes._readable("/etc/systemd/system/power-metrics.service")
    assert nodes._readable("/etc/systemd/system/power-aiops-deploy.timer")
    assert "no node named exactly" in asyncio.run(nodes.read_node_file.ainvoke({"node": "pi9", "path": "/etc/hosts"}))


def test_host_tools_are_offered_only_on_a_cluster(cluster, monkeypatch):
    host_tools = {"node_inspect", "node_journal", "read_node_file"}
    assert host_tools <= {t.name for t in configured_tools()}
    monkeypatch.setattr(settings, "nodes", "")
    assert not host_tools & {t.name for t in configured_tools()}


# --- Node actions (tools/actions.py): fixed argv over run_on_node, every name checked first. ---


@pytest.fixture
def no_sleep(monkeypatch):
    async def instant(_seconds):
        return None

    monkeypatch.setattr(actions.asyncio, "sleep", instant)


NODE_ACTION_CALLS = [
    ("restart_unit", {"unit": "chrony.service"}),
    ("vacuum_journal", {}),
    ("prune_images", {}),
    ("update_packages", {}),
    ("exclude_node", {}),
    ("include_node", {}),
    ("reboot_node", {}),
]


@pytest.mark.parametrize(("name", "extra"), NODE_ACTION_CALLS)
@pytest.mark.parametrize("node", ["pi", "PI1", "pi1 ", "pi1;id", "ctl"])
def test_node_actions_refuse_inexact_nodes_and_ctl_before_any_ssh(cluster, monkeypatch, name, extra, node):
    seen = _host(monkeypatch)
    tool = next(t for t in actions.ACTION_TOOLS if t.name == name)
    out = asyncio.run(tool.ainvoke({"node": node, **extra}))
    assert ("agent's own host" if node == "ctl" else "no node named exactly") in out
    assert seen == []


def test_ctl_is_refused_by_name_even_when_reached_over_ssh(cluster, monkeypatch):
    monkeypatch.setattr(settings, "nodes", "ctl=100.69.79.54 pi1=192.168.88.11")
    seen = _host(monkeypatch)
    assert "agent's own host" in asyncio.run(actions.reboot_node.ainvoke({"node": "ctl"}))
    assert seen == []


@pytest.mark.parametrize(
    "unit", ["chrony", "Chrony.service", "chrony.service ", "ssh.service", "containerd.service", "docker.service;id", ""]
)
def test_restart_unit_takes_only_its_three_units(cluster, monkeypatch, unit):
    seen = _host(monkeypatch)
    assert "unit must be exactly one of" in asyncio.run(actions.restart_unit.ainvoke({"node": "pi1", "unit": unit}))
    assert seen == []


def test_restart_unit_restarts_then_checks_the_unit_stayed_up(cluster, monkeypatch, no_sleep):
    state = {"ActiveState": "active", "SubState": "running"}

    def answer(argv):
        if argv[0] == "systemctl":
            return 0, "".join(f"{k}={v}\n" for k, v in {**state, "NRestarts": "0"}.items()), ""
        return 0, "", ""

    seen = _host(monkeypatch, answer)
    out = asyncio.run(actions.restart_unit.ainvoke({"node": "pi1", "unit": "power-metrics.service"}))
    assert [a for _, a in seen] == [
        ["sudo", "-n", "systemctl", "restart", "power-metrics.service"],
        ["systemctl", "show", "-p", "ActiveState,SubState,NRestarts", "power-metrics.service"],
    ]
    assert "Restarted `power-metrics.service` on `pi1`; 5 s later it is active (running" in out and "cannot be undone" in out

    state.update(ActiveState="failed", SubState="failed")
    with pytest.raises(RuntimeError, match="5 s later it is failed"):
        asyncio.run(actions.restart_unit.ainvoke({"node": "pi1", "unit": "chrony.service"}))
    _host(monkeypatch, lambda argv: (1, "", "sudo: a password is required"))
    with pytest.raises(RuntimeError, match="password is required"):
        asyncio.run(actions.restart_unit.ainvoke({"node": "pi1", "unit": "docker.service"}))


def test_vacuum_journal_runs_its_fixed_argv_and_reports_what_it_freed(cluster, monkeypatch):
    log = (
        "Deleted archived journal /var/log/journal/x/system@a.journal (8.0M).\n"
        "Deleted archived journal /var/log/journal/x/system@b.journal (8.0M).\n"
        "Vacuuming done, freed 16.0M of archived journals from /var/log/journal/x.\n"
    )
    seen = _host(monkeypatch, lambda argv: (0, "", log))
    out = asyncio.run(actions.vacuum_journal.ainvoke({"node": "pi1"}))
    assert seen == [("pi1", ["sudo", "-n", "journalctl", "--vacuum-size=200M"])]
    assert "2 archived file(s) deleted" in out and "freed 16.0M" in out


def test_prune_images_removes_only_dangling_images_and_unused_cache(cluster, monkeypatch):
    requests, targets = [], []

    def handler(request):
        requests.append((request.method, request.url.path, dict(request.url.params)))
        if request.url.path.endswith("/images/prune"):
            body = {"ImagesDeleted": [{"Untagged": "x"}, {"Deleted": "sha256:a"}, {"Deleted": "sha256:b"}], "SpaceReclaimed": 1.5e9}
        else:
            body = {"CachesDeleted": ["c1", "c2", "c3"], "SpaceReclaimed": 5e8}
        return httpx.Response(200, json=body)

    def client(target=None):
        targets.append(target)
        return httpx.AsyncClient(base_url="http://docker", transport=httpx.MockTransport(handler))

    monkeypatch.setattr(docker, "_docker_client", client)
    out = asyncio.run(actions.prune_images.ainvoke({"node": "pi1"}))
    assert targets == ["ssh://admin@192.168.88.11"] * 2
    assert requests == [
        ("POST", "/v1.40/images/prune", {"filters": '{"dangling": ["true"]}'}),
        ("POST", "/v1.40/build/prune", {}),
    ]
    assert "2 dangling image layer(s), 1.50 GB; 3 build cache entr(ies), 0.50 GB" in out


UPGRADE = [
    "sudo", "-n", "systemd-run", "--wait", "--collect", "--setenv=DEBIAN_FRONTEND=noninteractive",
    "apt-get", "-q", "-y", "-o", "DPkg::Lock::Timeout=1200",
    "-o", "Dpkg::Options::=--force-confdef", "-o", "Dpkg::Options::=--force-confold", "upgrade",
]


def _apt_node(monkeypatch, upgrade=(0, "", ""), update=None, changed=2):
    """A node with ``changed`` packages to upgrade; ``update`` answers apt-get update in turn."""
    before = {f"pkg{i}": "1.0" for i in range(40)}
    after = {**before, **{f"pkg{i}": "1.1" for i in range(changed)}}
    versions = iter([before, after])
    updates = iter(update or [(0, "", "")])

    def answer(argv):
        if argv[0] == "dpkg-query":
            return 0, "".join(f"{p} {v}\n" for p, v in next(versions).items()) + "removed-pkg \n", ""
        if argv[-1] == "update":
            return next(updates)
        if argv[-1] == "upgrade":
            if isinstance(upgrade, BaseException):
                raise upgrade
            return upgrade
        if argv[:2] == ["apt", "list"]:
            return 0, "Listing...\nlinux-image-raspi/questing-updates 6.17.0.1010 arm64 [upgradable from: 6.17.0.1009]\n", ""
        if argv[0] == "cat":
            return 0, "*** System restart required ***\nlinux-image-6.17.0-1010-raspi\nlibc6\n", ""
        if argv[0] == "journalctl":
            return 0, "E: Sub-process /usr/bin/dpkg returned an error code (1)\n", ""
        raise AssertionError(argv)

    return _host(monkeypatch, answer)


def test_update_packages_runs_fixed_apt_argv_and_reports_what_changed(cluster, monkeypatch, no_sleep):
    lock = (100, "", "E: Could not get lock /var/lib/apt/lists/lock. It is held by process 812 (apt-get)")
    seen = _apt_node(monkeypatch, update=[lock, lock, (0, "", "")])
    out = asyncio.run(actions.update_packages.ainvoke({"node": "pi1"}))
    argvs = [a for _, a in seen]
    update = ["sudo", "-n", "apt-get", "-q", "-y", "-o", "DPkg::Lock::Timeout=1200", "update"]
    assert argvs[1:4] == [update] * 3  # waited twice for the lists' lock, which DPkg::Lock::Timeout does not cover
    [upgrade] = [a for a in argvs if a[-1] == "upgrade"]
    assert upgrade[3].startswith("--unit=power-aiops-upgrade-") and upgrade[:3] + upgrade[4:] == UPGRADE
    assert not any("reboot" in a for argv in argvs for a in argv if not a.startswith("/var/run"))  # never chained
    assert "Upgraded 2 package(s) on `pi1`: pkg0 (1.0 → 1.1), pkg1 (1.0 → 1.1)." in out
    assert "Still pending (1, held back by apt: phased, or needing a new package): linux-image-raspi." in out
    assert "A reboot is now required, by linux-image-6.17.0-1010-raspi, libc6; reboot_node is a separate action." in out
    assert "cannot be undone" in out


def test_update_packages_caps_the_list_and_says_when_no_reboot_is_needed(cluster, monkeypatch):
    seen = _apt_node(monkeypatch, changed=40)
    monkeypatch.setattr(nodes, "run_on_node", _without_reboot(nodes.run_on_node))
    out = asyncio.run(actions.update_packages.ainvoke({"node": "pi1"}))
    assert "Upgraded 40 package(s)" in out and "and 10 more." in out and "No reboot is required." in out
    assert len(seen) == 6  # dpkg-query, update, upgrade, dpkg-query, apt list, cat


def _without_reboot(run):
    async def wrapped(node, argv, timeout=30):
        code, out, err = await run(node, argv, timeout)
        return (1, "", "cat: /var/run/reboot-required: No such file or directory") if argv[0] == "cat" else (code, out, err)

    return wrapped


def test_update_packages_reports_apt_errors_and_a_long_upgrade(cluster, monkeypatch, no_sleep):
    _apt_node(monkeypatch, update=[(100, "", "E: Release file for http://ports.ubuntu.com is not valid yet")])
    with pytest.raises(RuntimeError, match="apt-get update` failed on `pi1` \\(exit 100\\): E: Release file"):
        asyncio.run(actions.update_packages.ainvoke({"node": "pi1"}))

    seen = _apt_node(monkeypatch, upgrade=(100, "", ""))
    with pytest.raises(RuntimeError, match="apt-get upgrade` failed on `pi1` \\(exit 100\\): E: Sub-process"):
        asyncio.run(actions.update_packages.ainvoke({"node": "pi1"}))
    assert seen[-1][1][:3] == ["journalctl", "--no-pager", "-o"] and seen[-1][1][-1].startswith("power-aiops-upgrade-")

    _apt_node(monkeypatch, upgrade=TimeoutError("`pi1` did not answer within 3600 s"))
    with pytest.raises(RuntimeError, match="still running after an hour; it goes on as power-aiops-upgrade-"):
        asyncio.run(actions.update_packages.ainvoke({"node": "pi1"}))


def test_apt_and_dpkg_arguments_reach_the_node_quoted_not_interpolated():
    remote = docker.ssh_command("ssh://admin@pi1", actions._VERSIONS)[-1]
    assert remote == "dpkg-query -W '--showformat=${binary:Package} ${Version}\\n'"


LAB = [
    {"Id": "1", "Names": ["/node-exporter"], "State": "running"},
    {"Id": "2", "Names": ["/cadvisor"], "State": "running"},
    {"Id": "3", "Names": ["/alloy"], "State": "running"},
    {"Id": "4", "Names": ["/blackbox"], "State": "running"},
    {"Id": "5", "Names": ["/lab-api"], "State": "running"},
    {"Id": "6", "Names": ["/lab-db"], "State": "running", "Labels": {"power-aiops.criticality": "critical"}},
    {"Id": "7", "Names": ["/lab-batch"], "State": "running", "Labels": {"power-aiops.criticality": "sheddable"}},
    {"Id": "8", "Names": ["/api"], "State": "running"},
    {"Id": "9", "Names": ["/old"], "State": "exited"},
]


def test_exclude_pauses_the_workloads_and_include_resumes_exactly_those(cluster, monkeypatch):
    policy.POLICY_PATH.write_text('mode = "recommend"\n[[rule]]\ntarget = "*/api"\nmode = "observe"\n')
    calls = AsyncMock(return_value=None)
    monkeypatch.setattr(actions, "_call", calls)
    monkeypatch.setattr(docker, "_list", AsyncMock(return_value=LAB))
    # Without a person's approval, exclude_node pauses nothing that pause_container would ask about.
    out = asyncio.run(actions.exclude_node.ainvoke({"node": "pi1"}))
    assert calls.call_args_list == [] and "paused 0 container(s)" in out and actions._excluded() == {}
    actions.CALL.set({"approved": True, "did": None})
    out = asyncio.run(actions.exclude_node.ainvoke({"node": "pi1"}))
    actions.CALL.set(None)
    assert [c.args[1:] for c in calls.call_args_list] == [("POST", "/containers/5/pause"), ("POST", "/containers/7/pause")]
    assert "paused 2 container(s): `pi1/lab-api`, `pi1/lab-batch`" in out and 'include_node(node="pi1")' in out
    for kept in ("pi1/node-exporter", "pi1/cadvisor", "pi1/alloy", "pi1/blackbox", "pi1/lab-db", "pi1/api"):
        assert f"`{kept}`" in out.split("Left running")[1]
    assert actions._excluded() == {"pi1": ["pi1/lab-api", "pi1/lab-batch"]}

    # Something else paused pi1/other meanwhile: include_node leaves it paused.
    paused = [{**c, "Node": "pi1", "State": "paused"} for c in LAB if c["Id"] in "57"]
    paused.append({"Id": "10", "Names": ["/other"], "Node": "pi1", "State": "paused"})
    monkeypatch.setattr(docker, "containers_by_node", AsyncMock(return_value={"ctl": [], "pi1": paused}))
    calls.reset_mock()
    out = asyncio.run(actions.include_node.ainvoke({"node": "pi1"}))
    assert [c.args[1:] for c in calls.call_args_list] == [("POST", "/containers/5/unpause"), ("POST", "/containers/7/unpause")]
    assert "resumed what exclude_node paused (`pi1/lab-api`, `pi1/lab-batch`)" in out and actions._excluded() == {}
    assert "nothing changed" in asyncio.run(actions.include_node.ainvoke({"node": "pi1"}))


def test_exclude_fails_when_docker_is_unreachable_and_include_keeps_what_it_could_not_resume(cluster, monkeypatch):
    monkeypatch.setattr(docker, "_list", AsyncMock(return_value=None))
    with pytest.raises(RuntimeError, match="could not be reached, so nothing was paused"):
        asyncio.run(actions.exclude_node.ainvoke({"node": "pi1"}))
    actions._save_excluded({"pi1": ["pi1/lab-api"]})
    monkeypatch.setattr(docker, "containers_by_node", AsyncMock(return_value={"ctl": [], "pi1": None}))
    out = asyncio.run(actions.include_node.ainvoke({"node": "pi1"}))
    assert "Not resumed yet" in out and "its node can't be reached" in out
    assert actions._excluded() == {"pi1": ["pi1/lab-api"]}


def _rebootable(monkeypatch, uptime="7200.00 1000.00", config=None, boot_ids=("old", "", "new"), rows=None):
    ids = iter(boot_ids)
    config = config or {"cat": (1, "", "cat: /etc/testbed/name: No such file or directory")}

    def answer(argv):
        if argv == ["cat", "/proc/uptime"]:
            return 0, uptime, ""
        if argv == actions._BOOT_ID:
            boot_id = next(ids, "")
            return (0, boot_id + "\n", "") if boot_id else (255, "", "ssh: connect to host: Connection refused")
        if argv in nodes.CHECKS["config"]:
            return config.get(argv[0], (0, "pi1\n", ""))
        return 0, "", "Running timer as unit: run-u7.timer"

    monkeypatch.setattr(nodes, "node_rows", AsyncMock(return_value=rows or [{"name": "pi1", "down": False}]))
    return _host(monkeypatch, answer)


REBOOT = ["sudo", "-n", "systemd-run", "--on-active=5", "systemctl", "reboot"]


def test_reboot_checks_itself_reboots_detached_and_waits_for_a_new_boot(cluster, monkeypatch, no_sleep):
    # jetson is down but not in NODES (Prometheus lists targets that are offline or not built): no refusal.
    seen = _rebootable(monkeypatch, rows=[{"name": "pi1", "down": True}, {"name": "jetson", "down": True}])
    out = asyncio.run(actions.reboot_node.ainvoke({"node": "pi1"}))
    argvs = [a for _, a in seen]
    assert argvs.count(REBOOT) == 1 and argvs.index(REBOOT) == argvs.index(actions._BOOT_ID) + 1
    assert argvs[argvs.index(REBOOT) + 1 :] == [actions._BOOT_ID] * 2  # down once, then back with a new id
    assert "Rebooted `pi1`: back" in out and "booted 2.0 h ago" in out
    assert "the config check is not set up by bootstrap.sh yet" in out  # skipped, and said so

    seen = _rebootable(monkeypatch, config={"sha256sum": (0, "", "")})
    assert "the config check passed" in asyncio.run(actions.reboot_node.ainvoke({"node": "pi1"}))


@pytest.mark.parametrize(
    ("setup", "refusal"),
    [
        ({"uptime": "600.0 10.0"}, "booted 10 min ago"),
        ({"rows": [{"name": "pi1", "down": False}, {"name": "ctl", "down": True}]}, "while `ctl` is down"),
        ({"config": {"hostname": (0, "ubuntu\n", "")}}, "hostname is 'ubuntu', not 'pi1'"),
        ({"config": {"sha256sum": (1, "/etc/hosts: FAILED\n", "")}}, "drifted from what bootstrap.sh set: /etc/hosts: FAILED"),
    ],
)
def test_reboot_refuses_whatever_the_policy_says(cluster, monkeypatch, no_sleep, setup, refusal):
    seen = _rebootable(monkeypatch, **setup)
    assert refusal in asyncio.run(actions.reboot_node.ainvoke({"node": "pi1"}))
    assert REBOOT not in [a for _, a in seen]


def test_reboot_escalates_when_the_node_does_not_come_back(cluster, monkeypatch, no_sleep):
    seen = _rebootable(monkeypatch, boot_ids=("old",))
    with pytest.raises(RuntimeError, match="has not come back after 5 min"):
        asyncio.run(actions.reboot_node.ainvoke({"node": "pi1"}))
    assert [a for _, a in seen].count(actions._BOOT_ID) == 31


def test_node_actions_are_offered_only_on_a_cluster_and_above_observe(cluster, monkeypatch):
    policy.POLICY_PATH.write_text('mode = "recommend"')
    assert set(actions.NODE_ACTIONS) <= {t.name for t in configured_tools()}
    monkeypatch.setattr(settings, "nodes", "")
    offered = {t.name for t in configured_tools()}
    assert not set(actions.NODE_ACTIONS) & offered and "restart_container" in offered
    monkeypatch.setattr(settings, "nodes", "pi1=h")
    policy.POLICY_PATH.write_text('mode = "observe"')
    assert not set(actions.NODE_ACTIONS) & {t.name for t in configured_tools()}
