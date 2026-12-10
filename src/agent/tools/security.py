"""Security tools: SSH logins and privilege changes from the nodes' journals in Loki, containers
nobody expected, each node's access inventory, and the responses (block an address, remove a
key, lock an account, end a session, isolate a node) with their rollbacks.

The read tools return parsed fields, never raw log lines: an SSH username is free text that anyone who
can reach port 22 writes into the journal, so a name sshd calls invalid comes back hashed
(``unknown#<6 hex>``). The alert rules the monitor polls (``log_rules``) live here too.
The responses are actions: the policy decides whether each runs, and the protect rules
below refuse anything that could cut off the agent, ctl or an operator, whatever the mode.
See docs/tool-plans/security.md.
"""

import asyncio
import base64
import fnmatch
import hashlib
import ipaddress
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse

import httpx2 as httpx
from langchain_core.tools import tool

from agent.config.settings import settings
from agent.scrub import hash_user, scrub
from agent.tools import docker, loki, network, nodes

# sshd runs as ssh.service (Debian, Ubuntu) or sshd.service, and logs as `sshd` or, from
# OpenSSH 9.8, `sshd-session`. The unit is set by journald, so a local `logger` cannot fake it.
SSHD_UNIT = "sshd?(@.+)?.service"
SSHD = f'unit=~"{SSHD_UNIT}"'
NOT_SSHD = f'unit!~"{SSHD_UNIT}"'
_FAILED = "Failed |Invalid user |(Connection closed by|Connection reset by|Disconnected from) (invalid|authenticating) user "
SSH_LINES = f"|~ `^(Accepted |{_FAILED})`"
# Privilege lines are matched only from the start of the message, as sudo, useradd, usermod,
# gpasswd, userdel and pam_unix write them, and never from sshd's unit: anyone who can reach
# port 22 chooses text that sshd logs (a username, a disconnect reason). Where Alloy labels
# the syslog identifier as `ident`, only those programs' lines count.
_PRIVILEGE_START = (
    r"^\s*\S+ : .*COMMAND=|^new user: name=|^new group: name=|^delete user '|^(add|delete) '[^']+' (to|from) group '"
    r"|^user \S+ (added|removed) by \S+ (to|from) group |^pam_unix\(\S+:chauthtok\): password changed for "
)
_PRIVILEGE_IDENTS = '| ident="" or ident=~"sudo|sudo-rs|useradd|usermod|userdel|groupadd|groupdel|gpasswd|passwd|chpasswd"'
PRIVILEGE_LINES = f"|~ `{_PRIVILEGE_START}` {_PRIVILEGE_IDENTS}"

_NODE = re.compile(r"[\w.-]{1,64}")
_ACCOUNT = re.compile(r"[A-Za-z_][\w.-]{0,31}\$?")
_FINGERPRINT = re.compile(r"SHA256:[A-Za-z0-9+/]{43}")
_ADMIN_GROUPS = {"sudo", "docker", "adm", "wheel", "root"}

_ADDR = r" (?P<addr>[0-9A-Fa-f.:]+) port (?P<port>\d+)"
# The name is greedy, so it runs to the last address on the line: a name that fakes one is still one name.
_SSHD = (
    re.compile(rf"^Accepted (?P<method>[\w/-]+) for (?P<user>.*) from{_ADDR} ssh2(?:: (?P<keytype>[\w-]+) (?P<fp>{_FINGERPRINT.pattern}))?"),
    re.compile(rf"^Failed (?P<method>[\w/-]+) for (?P<invalid>invalid user )?(?P<user>.*) from{_ADDR} ssh2"),
    re.compile(rf"^(?P<invalid>Invalid) user (?P<user>.*) from{_ADDR}$"),
    re.compile(rf"^(?:Connection closed by|Connection reset by|Disconnected from) (?:(?P<invalid>invalid)|authenticating) user (?P<user>.*){_ADDR} \[preauth\]$"),
)
_PRIVILEGE = (
    # sudo, and sudo-rs (Ubuntu 25.10 on), which writes TTY=/dev/pts/N and leaves the field out without a terminal.
    ("sudo", re.compile(r"^\s*(?P<user>\S+) :\s+(?:(?P<problem>[^;=]*?) ;\s*)?(?:TTY=\S+ ;\s*)?PWD=.*? ; USER=(?P<runas>\S+) ;.*?COMMAND=(?P<command>.*)$")),
    ("new user", re.compile(r"new user: name=(?P<user>[^,]+),")),
    ("new group", re.compile(r"new group: name=(?P<group>[^,]+),")),
    ("deleted user", re.compile(r"delete user '(?P<user>[^']+)'$")),
    ("added to group", re.compile(r"add '(?P<user>[^']+)' to group '(?P<group>[^']+)'$")),
    ("added to group", re.compile(r"user (?P<user>\S+) added by \S+ to group (?P<group>\S+)$")),
    ("removed from group", re.compile(r"delete '(?P<user>[^']+)' from group '(?P<group>[^']+)'$")),
    ("removed from group", re.compile(r"user (?P<user>\S+) removed by \S+ from group (?P<group>\S+)$")),
    ("password changed", re.compile(r"pam_unix\(\S+:chauthtok\): password changed for (?P<user>\S+)$")),
)  # each matched from the start of the line (re.match)


def _account(name: str, invalid: bool = False) -> str:
    """A real account name as is; anything sshd calls invalid, or that could not be an account, hashed."""
    return name if not invalid and _ACCOUNT.fullmatch(name) else hash_user(name)


def parse_sshd(line: str) -> dict | None:
    """One sshd journal line as fields (``accepted``, ``user``, ``addr``, ``port``, ``method``, ``key``); None for other lines."""
    for i, pattern in enumerate(_SSHD):
        if m := pattern.match(line):
            f = m.groupdict()
            key = f"{f['keytype']} {f['fp']}" if f.get("fp") else ""
            return {
                "accepted": i == 0,
                "user": _account(f["user"], bool(f.get("invalid"))),
                "addr": f["addr"],
                "port": f["port"],
                "method": f.get("method") or "",
                "key": key,
                "fp": f.get("fp") or "",
            }
    return None


def parse_privilege(line: str) -> dict | None:
    """One sudo, useradd, usermod, gpasswd or passwd journal line as fields; None for other lines."""
    for kind, pattern in _PRIVILEGE:
        if m := pattern.match(line):
            f = {k: v for k, v in m.groupdict().items() if v}
            if "user" in f:
                f["user"] = _account(f["user"])
            if f.get("problem"):
                kind = "sudo refused"
            # Any local user writes the command line, so only the program is kept, scrubbed, and its arguments counted.
            program, *args = f.get("command", "").split() or [""]
            f["command"] = scrub(program[:120]) + (f" (+{len(args)} args)" if args else "")
            return {"kind": kind, **f}
    return None


def agent_fingerprint() -> str | None:
    """The SHA256 fingerprint sshd logs for the agent's key (NODE_SSH_KEY); None if it cannot be read."""
    if not settings.node_ssh_key:
        return None
    key = Path(settings.node_ssh_key)
    try:
        if key.with_name(key.name + ".pub").exists():
            blob = base64.b64decode(key.with_name(key.name + ".pub").read_text().split()[1])
        else:
            # An OpenSSH private key carries its public key in the clear, after cipher, kdf and kdf options.
            data = base64.b64decode("".join(key.read_text().strip().splitlines()[1:-1]))
            magic = b"openssh-key-v1\0"
            if not data.startswith(magic):
                return None
            pos = len(magic)
            for _ in range(3):
                pos += 4 + int.from_bytes(data[pos : pos + 4], "big")
            pos += 4  # the number of keys
            blob = data[pos + 4 : pos + 4 + int.from_bytes(data[pos : pos + 4], "big")]
    except (OSError, ValueError, IndexError):
        return None
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


def known_fingerprints() -> set[str]:
    """The operators' keys, KNOWN_KEY_FINGERPRINTS (any separator; anything not shaped like a fingerprint is ignored)."""
    return set(_FINGERPRINT.findall(settings.known_key_fingerprints))


def agent_addresses() -> set[str]:
    """AGENT_SOURCE_ADDRESSES: where the agent's own logins come from. Anything that is not an IP address is ignored."""
    out = set()
    for word in re.split(r"[\s,]+", settings.agent_source_addresses.strip()):
        try:
            out.add(str(ipaddress.ip_address(word)))
        except ValueError:
            continue
    return out


def own_logins(own: str | None) -> str | None:
    """A regex for sshd's line when the agent's key logs in from one of the agent's addresses; None if neither is known.

    The key from any other address is not the agent's login: someone has a copy of it.
    """
    addresses = "|".join(sorted(re.escape(a) for a in agent_addresses()))
    if not (own and addresses):
        return None
    return rf"^Accepted publickey for \S+ from ({addresses}) port [0-9]+ ssh2: [A-Z0-9-]+ {re.escape(own)}$"


def _journal(node: str = "", *matchers: str) -> str:
    return "{" + ", ".join(['job="journal"', *([f'node="{node}"'] if node else []), *matchers]) + "}"


def log_rules() -> dict[str, str]:
    """The security alert rules, ``name -> LogQL``. Each fires when its query returns anything over the last 5 minutes."""
    sshd = _journal("", SSHD)
    known = "".join(f' != "{fp}"' for fp in sorted(known_fingerprints()))
    if own := own_logins(agent_fingerprint()):
        known += f" !~ `{own}`"
    # Connections, not lines: each attempt logs two or three lines, all with the same source port.
    per_connection = r"| regexp `^.* (?P<addr>[0-9A-Fa-f.:]+) port (?P<port>[0-9]+)( ssh2.*| \[preauth\])?$`"
    return {
        "ssh_failed_logins_burst": (
            f"count by (node, addr) (sum by (node, addr, port) (count_over_time({sshd} |~ `^({_FAILED})` "
            f"{per_connection} [5m]))) > 20"
        ),
        "ssh_login_unknown_key": f"{sshd} |~ `^Accepted `{known}",
        "user_or_admin_group_change": (
            f"{_journal('', NOT_SSHD)} |~ `^new user: name=|^(add|delete) '[^']+' (to|from) group '(sudo|docker)'$"
            rf"|^user \S+ (added|removed) by \S+ (to|from) group (sudo|docker)$` {_PRIVILEGE_IDENTS}"
        ),
    }


def rule_sources(result: list[dict]) -> str:
    """The nodes, and source addresses where the rule has them, in a firing rule's result: labels only, never a line."""

    def label(value) -> str:  # Loki takes labels from whoever pushes, so only plain names pass
        return value if isinstance(value, str) and re.fullmatch(r"[\w.:-]{1,64}", value) else "?"

    found = set()
    for series in result:
        labels = series.get("metric") or series.get("stream") or {}
        found.add(label(labels.get("node")) + (f" from {label(labels['addr'])}" if labels.get("addr") else ""))
    return ", ".join(sorted(found)) or "?"


def _bad_node(node: str) -> str | None:
    return None if not node or _NODE.fullmatch(node) else "(not a node name: use one from list_nodes)"


def _minutes(minutes: int) -> int:
    return max(1, min(minutes, settings.range_max_hours * 60))


def _at(ns: str) -> str:
    return datetime.fromtimestamp(int(ns) / 1e9, UTC).strftime("%H:%M UTC")


def _lines(payload: dict):
    """``(node, timestamp, line)`` for every line in a Loki streams result."""
    for stream in (payload.get("data") or {}).get("result") or []:
        node = (stream.get("stream") or {}).get("node", "?")
        for ts, line in stream.get("values") or []:
            yield node, ts, line


def _where(node: str, minutes: int) -> str:
    return f"{'on ' + node if node else 'on every node'}, last {minutes} min"


@tool
async def ssh_logins(node: str = "", minutes: int = 60) -> str:
    """SSH logins on one node (a name from list_nodes), or on every node if `node` is empty, over the last `minutes`: accepted logins by user, source address and key fingerprint, flagging keys that are not known and logins without a key; failed logins grouped by source address. The agent's own logins from its own addresses are counted, not listed; its key from any other address is flagged. Usernames sshd calls invalid come back as unknown#<hash>, never as written."""
    if error := _bad_node(node):
        return error
    minutes, limit = _minutes(minutes), settings.loki_max_limit
    own, known, here = agent_fingerprint(), known_fingerprints(), agent_addresses()
    own_re = own_logins(own)
    sshd = _journal(node, SSHD)
    payload = await loki.query_range(f"{sshd} {SSH_LINES}" + (f" !~ `{own_re}`" if own_re else ""), minutes, limit)
    accepted: dict[tuple, list] = {}
    failed: dict[tuple, dict] = {}
    read = 0
    for where, ts, line in _lines(payload):
        read += 1
        if (e := parse_sshd(line)) is None or (e["fp"] == own and e["addr"] in here):  # counted below instead
            continue
        if e["accepted"]:
            seen = accepted.setdefault((where, e["user"], e["addr"], e["method"], e["key"], e["fp"]), [0, ts])
            seen[0], seen[1] = seen[0] + 1, max(seen[1], ts)
        else:
            seen = failed.setdefault((where, e["addr"]), {"ports": set(), "users": set(), "last": ts})
            seen["ports"].add(e["port"])
            seen["users"].add(e["user"])
            seen["last"] = max(seen["last"], ts)

    out = [f"SSH logins {_where(node, minutes)}:"]
    if own_re:
        counted = await loki.instant(f"sum(count_over_time({sshd} |~ `{own_re}` [{minutes}m]))")
        result = (counted.get("data") or {}).get("result") or []
        total = int(float(result[0]["value"][1])) if result else 0
        out.append(f"The agent's key ({own}) from the agent's addresses ({', '.join(sorted(here))}): {total} logins, not listed.")
    out.append("Accepted:" if accepted else "Accepted: none besides the agent's.")
    for (where, user, addr, method, key, fp), (count, last) in sorted(accepted.items(), key=lambda kv: kv[1][1], reverse=True):
        if method != "publickey":
            flag = " [LOGIN WITHOUT A KEY]"
        elif fp == own:
            flag = " [THE AGENT'S KEY FROM ANOTHER ADDRESS]"
        else:
            flag = "" if fp in known else " [UNKNOWN KEY]"
        out.append(f"- {where}: {user} from {addr} by {method}{' ' + key if key else ''}: {count}, last {_at(last)}{flag}")
    out.append("Failed, by source:" if failed else "Failed: none.")
    for (where, addr), seen in sorted(failed.items(), key=lambda kv: len(kv[1]["ports"]), reverse=True):
        users = sorted(seen["users"])
        tried = ", ".join(users[:5]) + (f" and {len(users) - 5} more" if len(users) > 5 else "")
        out.append(f"- {where}: {addr}: {len(seen['ports'])} connections, users tried: {tried}; last {_at(seen['last'])}")
    if read >= limit:
        out.append(f"(Only the latest {limit} lines were read; ask for fewer minutes to see the rest.)")
    return "\n".join(out)[:4000]


@tool
async def privilege_events(node: str = "", minutes: int = 60) -> str:
    """Privilege changes on one node (a name from list_nodes), or on every node if `node` is empty, over the last `minutes`: sudo commands and refusals, new users and groups, users added to or removed from groups (sudo, docker and adm are flagged), deleted users and password changes. Read from the journal in Loki."""
    if error := _bad_node(node):
        return error
    minutes, limit = _minutes(minutes), settings.loki_max_limit
    payload = await loki.query_range(f"{_journal(node, NOT_SSHD)} {PRIVILEGE_LINES}", minutes, limit)
    seen: dict[tuple, list] = {}
    read = 0
    for where, ts, line in _lines(payload):
        read += 1
        if (e := parse_privilege(line)) is None:
            continue
        key = (where, e["kind"], e.get("user", ""), e.get("group", ""), e.get("runas", ""), e.get("problem", ""), e["command"])
        entry = seen.setdefault(key, [0, ts])
        entry[0], entry[1] = entry[0] + 1, max(entry[1], ts)
    out = [f"Privilege events {_where(node, minutes)}:" if seen else f"No privilege events {_where(node, minutes)}."]
    for (where, kind, user, group, runas, problem, command), (count, last) in sorted(
        seen.items(), key=lambda kv: kv[1][1], reverse=True
    )[:40]:
        what = " ".join(filter(None, [user, f"group {group}" if group else "", f"as {runas}" if runas else ""]))
        detail = "".join([f" ({problem})" if problem else "", f": {command}" if command else ""])
        flag = " [ADMIN GROUP]" if group in _ADMIN_GROUPS else ""
        out.append(f"- {where}: {kind}: {what}{detail}; {count}x, last {_at(last)}{flag}")
    if read >= limit:
        out.append(f"(Only the latest {limit} lines were read; ask for fewer minutes to see the rest.)")
    return "\n".join(out)[:4000]


def expected_containers() -> dict[str, list[str]]:
    """EXPECTED_CONTAINERS as ``node -> name patterns``; ``*`` applies to every node."""
    out: dict[str, list[str]] = {}
    for part in settings.expected_containers.split(";"):
        node, _, names = part.partition("=")
        if node.strip():
            out.setdefault(node.strip(), []).extend(n.strip() for n in names.split(",") if n.strip())
    return out


def risks(info: dict) -> list[str]:
    """What gives a container (Engine API inspect) control of its host."""
    host = info.get("HostConfig") or {}
    sources = {m.get("Source") for m in info.get("Mounts") or []}
    return [
        flag
        for flag, on in (
            ("privileged", host.get("Privileged")),
            ("host PID namespace", host.get("PidMode") == "host"),
            ("mounts /", "/" in sources),
            ("mounts the Docker socket", bool(sources & {"/var/run/docker.sock", "/run/docker.sock", "/var/run", "/run"})),
        )
        if on
    ]


async def _check_node(node: str, target: str | None, expected: list[str]) -> list[str]:
    """One Docker host's unexpected containers; ``target`` None is the local DOCKER_HOST (NODES unset)."""
    label = node or "this host"
    if (containers := await docker._list(target, True)) is None:
        return [f"{label}: Docker could not be reached"]
    found = [docker.container_name(c) for c in containers]
    odd = [(c, n) for c, n in zip(containers, found, strict=True) if not any(fnmatch.fnmatchcase(n, p) for p in expected)]
    lines: list[str] = []
    try:
        async with docker._docker_client(target) as client:  # one connection for every inspect
            for c, name in odd:
                inspected = await client.get(f"/v1.40/containers/{c['Id']}/json")
                inspected.raise_for_status()
                flags = risks(inspected.json())
                shown = f"{node}/{name}" if node else name
                lines.append(f"- `{shown}` ({c.get('Image')}, {c.get('State')}): not expected" + (f"; {', '.join(flags)}" if flags else ""))
    except (httpx.HTTPError, OSError, TimeoutError):
        return [f"{label}: Docker could not be reached"]
    if absent := [p for p in expected if not any(ch in p for ch in "*?[") and p not in found]:
        lines.append(f"- {label}: expected but absent: {', '.join(absent)}")
    return lines or [f"{label}: nothing unexpected ({len(found)} containers)"]


@tool
async def unexpected_containers(node: str = "") -> str:
    """Containers on one node (a name from list_nodes), or on every node if `node` is empty, that are not in the expected list for that node, and whether each is privileged, shares the host's PID namespace, or mounts / or the Docker socket (any of which gives it control of the host). Also names expected containers that are absent."""
    nodes = docker.docker_nodes()
    if node and node not in nodes:
        return f"(no node named exactly '{node}'; known: {', '.join(nodes) or 'none, NODES is not set'})"
    expected = expected_containers()
    # Without NODES: the one local Docker host, as the other Docker tools see it.
    picked = {n: t for n, t in nodes.items() if not node or n == node} if nodes else {"": None}
    results = await asyncio.gather(
        *(_check_node(n, t, expected.get("*", []) + expected.get(n, [])) for n, t in picked.items())
    )
    out = [] if expected else ["(EXPECTED_CONTAINERS is not set, so every container is listed.)"]
    return "\n".join(out + [line for lines in results for line in lines])[:4000]


# --- The access inventory and the responses (plan phases 3 and 4): on one node, over SSH. ---
# The agent logs in to the nodes as `admin` over Tailscale SSH. Root commands run as
# `sudo -n <fixed argv>`, every argument checked here first; nothing is a shell string built
# from what the model sent. ponytail: no forced-command wrapper or `power-aiops` user yet
# (plan, section 4), so these checks and the protect rules are the limit. They bind a mistaken
# or misled model, not someone who controls ctl.

USER_NAME = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
# logind's session ids: numeric with an audit session, `c<N>` without (Tailscale SSH's, on pi2).
SESSION_ID = re.compile(r"c?[0-9]{1,10}")
TAILNET = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))
LOOPBACK = (ipaddress.ip_network("127.0.0.0/8"), ipaddress.ip_network("::1/128"))
MAX_MINUTES = 1440  # blocks and isolation expire within a day at most, in the kernel
_HELPER = Path(__file__).with_name("security_node.py").read_text()

# One nftables table of the agent's own; it never touches ufw's, Docker's or Tailscale's.
# Blocks and isolation are elements of `flags timeout` sets, so the kernel lifts them on time
# even if the agent dies; a reboot clears them too. Isolation is the element 0.0.0.0/0 (::/0),
# which every address matches while it lasts.
TABLE = "inet power_aiops"
TAILSCALE_PORT = 41641  # tailscaled's default UDP port
# tailscaled marks its own sockets (DERP, control, its UDP) with 0x80000; seen on pi2 as fwmark:0x80000.
TAILSCALE_MARK = "0x80000"


def _chain(name: str, hook: str, priority: str, *rules: str) -> list[str]:
    return [
        f"add chain {TABLE} {name} {{ type filter hook {hook} priority {priority}; policy accept; }}",
        f"flush chain {TABLE} {name}",
        *(f"add rule {TABLE} {name} {rule}" for rule in rules),
    ]


_NFT_SETS = {
    "blocked4": "type ipv4_addr; flags timeout;",
    "blocked6": "type ipv6_addr; flags timeout;",
    "isolated4": "type ipv4_addr; flags interval, timeout;",
    "isolated6": "type ipv6_addr; flags interval, timeout;",
    "keep4": "type ipv4_addr; flags interval;",  # kept through isolation: ctl, operators, the agent's own path
    "keep6": "type ipv6_addr; flags interval;",
    "dns4": "type ipv4_addr;",  # the node's gateways, for DNS through isolation
    "dns6": "type ipv6_addr;",
}
_TAILSCALE_OUT = f"meta mark & {TAILSCALE_MARK} == {TAILSCALE_MARK} accept"
# Created if missing, the same at every call: chains are flushed and refilled, sets keep their elements.
NFT_TABLE = [
    f"add table {TABLE}",
    *(f"add set {TABLE} {name} {{ {spec} }}" for name, spec in _NFT_SETS.items()),
    # A block drops what comes from an address and what goes to it, ahead of Docker's DNAT, so
    # published ports are covered too. Tailscale's own traffic passes: replies to the node's own
    # connections (tailscaled's to DERP and control) and its UDP port.
    *_chain(
        "block_in", "prerouting", "mangle",
        "ct direction reply accept", f"udp dport {TAILSCALE_PORT} accept",
        "ip saddr @blocked4 drop", "ip6 saddr @blocked6 drop",
    ),
    *_chain("block_out", "output", "mangle", _TAILSCALE_OUT, "ip daddr @blocked4 drop", "ip6 daddr @blocked6 drop"),
    *_chain("block_fwd", "forward", "mangle", "ip daddr @blocked4 drop", "ip6 daddr @blocked6 drop"),
    # Isolation keeps loopback, flows already open, ctl and the protected addresses, Tailscale,
    # DHCP and IPv6 neighbour discovery (or the node loses its address), DNS to its gateway,
    # and traffic between the node and its own containers.
    *_chain(
        "iso_in", "input", "filter",
        "iif lo accept", "ct state established,related accept",
        "ip saddr @keep4 accept", "ip6 saddr @keep6 accept",
        f"udp dport {TAILSCALE_PORT} accept",
        "udp sport 67 udp dport 68 accept", "udp sport 547 udp dport 546 accept",
        "icmpv6 type { nd-router-advert, nd-neighbor-solicit, nd-neighbor-advert, nd-redirect } accept",
        'iifname "docker0" accept', 'iifname "br-*" accept',
        "ip saddr @isolated4 drop", "ip6 saddr @isolated6 drop",
    ),
    *_chain(
        "iso_out", "output", "filter",
        "oif lo accept", "ct state established,related accept", _TAILSCALE_OUT,
        "ip daddr @keep4 accept", "ip6 daddr @keep6 accept",
        f"udp sport {TAILSCALE_PORT} accept",
        "ip daddr @dns4 meta l4proto { tcp, udp } th dport 53 accept",
        "ip6 daddr @dns6 meta l4proto { tcp, udp } th dport 53 accept",
        "udp sport 68 udp dport 67 accept", "udp sport 546 udp dport 547 accept",
        "icmpv6 type { nd-router-solicit, nd-neighbor-solicit, nd-neighbor-advert } accept",
        'oifname "docker0" accept', 'oifname "br-*" accept',
        "ip daddr @isolated4 drop", "ip6 daddr @isolated6 drop",
    ),
    *_chain(
        "iso_fwd", "forward", "filter",
        "ct state established,related accept",
        'iifname "docker0" oifname "docker0" accept', 'iifname "br-*" oifname "br-*" accept',
        "ip saddr @keep4 accept", "ip daddr @keep4 accept", "ip6 saddr @keep6 accept", "ip6 daddr @keep6 accept",
        "ip saddr @isolated4 drop", "ip6 saddr @isolated6 drop",
    ),
]  # fmt: skip


def _upsert(name: str, element: str, minutes: int) -> list[str]:
    """Add ``element`` to a timeout set for ``minutes``, replacing any earlier timeout (add first, so the delete cannot fail)."""
    return [
        f"add element {TABLE} {name} {{ {element} }}",
        f"delete element {TABLE} {name} {{ {element} }}",
        f"add element {TABLE} {name} {{ {element} timeout {minutes}m }}",
    ]


def _remove(name: str, element: str) -> list[str]:
    return [f"add element {TABLE} {name} {{ {element} }}", f"delete element {TABLE} {name} {{ {element} }}"]


async def _nft(node: str, commands: list[str]) -> None:
    """The table (created if missing) and ``commands`` in one nft transaction: all of it or none."""
    rc, out, err = await nodes.run_on_node(node, ["sudo", "-n", "nft", "; ".join(NFT_TABLE + commands)])
    if rc:
        raise RuntimeError(f"nft on `{node}` failed (exit {rc}): {(err or out).strip()[:500]}")


async def _helper(node: str, verb: str, *args: str, root: bool = True) -> dict:
    """One verb of security_node.py on the node; its JSON. RuntimeError if it fails or refuses."""
    argv = [*(["sudo", "-n"] if root else []), "python3", "-I", "-c", _HELPER, verb, *args]
    rc, out, err = await nodes.run_on_node(node, argv, timeout=60)
    try:
        data = json.loads(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise RuntimeError(f"the security helper on `{node}` failed (exit {rc}): {(err or out).strip()[:300]}") from None
    if not isinstance(data, dict):
        raise RuntimeError(f"the security helper on `{node}` gave no result")  # noqa: TRY004 - a bad answer, not a bad type
    if "error" in data:
        raise RuntimeError(f"on `{node}`: {data['error']}")
    return data


def _ip(value) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(str(value).split("%")[0])
    except ValueError:
        return None


def _unknown(node: str) -> str:
    return "" if node in docker.docker_nodes() else f"no node named exactly '{node}'; use a name from list_nodes"


def _minutes_ok(minutes) -> str:
    ok = isinstance(minutes, int) and not isinstance(minutes, bool) and 1 <= minutes <= MAX_MINUTES
    return "" if ok else f"minutes must be a whole number from 1 to {MAX_MINUTES}, which is 24 hours"


def protected_networks() -> tuple[list, str]:
    """What no response may touch, from the settings: loopback, ctl (AGENT_SOURCE_ADDRESSES), the
    router (ROUTER_HOST) and PROTECTED_ADDRESSES (operators' devices). ``([], reason)`` if one does not parse."""
    extra = network._protected_networks(settings.router_host, settings.protected_addresses)
    if extra is None:
        return [], "ROUTER_HOST or PROTECTED_ADDRESSES has an entry that is not an address, so nothing can be checked against it"
    return [*LOOPBACK, *extra, *(ipaddress.ip_network(a) for a in agent_addresses())], ""


def _node_ips() -> tuple[set, str]:
    """Every NODES address but the agent's own socket; ``(set(), reason)`` if one is a host name."""
    out = set()
    for name, target in docker.docker_nodes().items():
        if target.startswith("unix://"):
            continue
        if (ip := _ip(urlparse(target).hostname or "")) is None:
            return set(), f"NODES names `{name}` by host name, so its address cannot be checked; use IP addresses in NODES"
        out.add(ip)
    return out, ""


def _own_host(node: str) -> str:
    """Why ``node`` is, or may be, the host the agent runs on (ctl); "" if it is another."""
    target = docker.docker_nodes().get(node, "")
    if target.startswith("unix://"):
        return f"`{node}` is the host the agent runs on"
    ip = _ip(urlparse(target).hostname or "")
    if ip is None:
        return f"NODES names `{node}` by host name, so the agent cannot tell it from its own host"
    if ip.is_loopback or str(ip) in agent_addresses():
        return f"`{node}` is reached at one of the agent's own addresses"
    return ""


def login_users(node: str) -> set[str]:
    """admin and the account the agent logs in as: each keeps at least one key."""
    login = urlparse(docker.docker_nodes().get(node, "")).username
    return {"admin", settings.node_ssh_user, login or ""} - {""}


def protected_users(node: str) -> set[str]:
    """Accounts never locked: root, admin, and the one the agent logs in as."""
    return {"root"} | login_users(node)


def protected_keys() -> set[str]:
    return known_fingerprints() | ({own} if (own := agent_fingerprint()) else set())


async def _facts(node: str) -> tuple[dict, str]:
    """The node's gateways, own addresses and the address the agent reaches it from; ``({}, reason)`` if they cannot be read."""
    try:
        facts = await _helper(node, "facts", root=False)
    except (RuntimeError, ValueError, TimeoutError, OSError) as exc:
        return {}, f"could not read `{node}`'s routes and addresses ({exc})"
    gateways = [ip for g in facts.get("gateways") or [] if (ip := _ip(g))]
    if not gateways:
        return {}, f"could not find `{node}`'s default gateway"
    client = _ip(facts.get("client") or "")
    if client is None:
        return {}, f"could not tell which address the agent reaches `{node}` from"
    own = [ip for a in facts.get("addresses") or [] if (ip := _ip(a))]
    return {"gateways": gateways, "client": client, "own": own}, ""


def _refuse_block(ip, node: str, facts: dict) -> str:
    """Why ``ip`` may not be blocked on ``node``; "" if it may."""
    if ip.is_loopback or ip.is_unspecified or ip.is_multicast or ip.is_link_local or ip.is_reserved:
        return f"{ip} is not a host's address (loopback, multicast, link-local or reserved)"
    if ip.version == 4 and ip == ipaddress.ip_address("255.255.255.255") or ip.version == 6 and ip.ipv4_mapped:
        return f"{ip} is not a host's address"
    if any(ip in net for net in TAILNET):
        return (
            f"{ip} is on the tailnet (100.64.0.0/10 or fd7a:115c:a1e0::/48), which carries ctl's and the "
            "operators' access; a tailnet device is shut out by a tailnet ACL change, never by a block on a node"
        )
    protected, reason = protected_networks()
    if reason:
        return reason
    if any(ip in net for net in protected):
        return f"{ip} is protected: ctl (AGENT_SOURCE_ADDRESSES), the router or PROTECTED_ADDRESSES"
    node_ips, reason = _node_ips()
    if reason:
        return reason
    if ip in node_ips:
        return f"{ip} is a node's address; isolate a node that misbehaves instead"
    if ip in facts["gateways"]:
        return f"{ip} is `{node}`'s default gateway"
    if ip == facts["client"]:
        return f"{ip} is the address the agent reaches `{node}` from"
    if ip in facts["own"]:
        return f"{ip} is `{node}`'s own address"
    return ""


def _until(minutes: int) -> str:
    return (datetime.now(UTC) + timedelta(minutes=minutes)).strftime("%H:%M UTC")


@tool
async def block_address(node: str, address: str, minutes: int = 60) -> str:
    """Drop all traffic from and to one IP address on one node for `minutes` (1 to 1440, default 60), e.g. a source of failed SSH logins seen by ssh_logins. The kernel lifts it when the time is up, or at a reboot. Refused for loopback, tailnet addresses (100.64.0.0/10), ctl, the router, protected addresses, other nodes, the node's own gateway and addresses, and the address the agent reaches the node from. Tailscale's own traffic is never dropped. Give the node name from list_nodes and one plain address, not a network. Undo with unblock_address."""
    if reason := _unknown(node) or _minutes_ok(minutes):
        return f"(refused: {reason})"
    ip = _ip(address)
    if ip is None or str(ip) != address:
        return f"(refused: `{address}` is not one IP address written plainly, e.g. 192.0.2.10; networks are never blocked)"
    if reason := _refuse_block(ip, node, {"gateways": [], "client": None, "own": []}):
        return f"(refused: {reason})"  # before any SSH: the checks that need nothing from the node
    facts, reason = await _facts(node)
    if reason or (reason := _refuse_block(ip, node, facts)):
        return f"(refused: {reason})"
    await _nft(node, _upsert(f"blocked{ip.version}", str(ip), minutes))
    return (
        f"Blocked {ip} on `{node}` for {minutes} min, until {_until(minutes)}; it lifts itself then, or at a reboot. "
        f'Undo with unblock_address(node="{node}", address="{ip}").'
    )


@tool
async def unblock_address(node: str, address: str) -> str:
    """Lift a block that block_address put on one node, before it expires. Give the node and the address as block_address had them. Undo with block_address."""
    if reason := _unknown(node):
        return f"(refused: {reason})"
    ip = _ip(address)
    if ip is None or str(ip) != address:
        return f"(refused: `{address}` is not one IP address written plainly)"
    await _nft(node, _remove(f"blocked{ip.version}", str(ip)))
    return f'Unblocked {ip} on `{node}`. Undo with block_address(node="{node}", address="{ip}").'


def _comment(text: str) -> str:
    """A key's comment, shown only when it is a plain name of one or two words: anyone who can add a key writes it."""
    plain = len(text) <= 40 and re.fullmatch(r"[\w.@+-]+( [\w.@+-]+)?", text)
    return text if plain else ("(comment hidden)" if text else "")


@tool
async def node_access_inventory(node: str) -> str:
    """Who can get into one node (read-only, run as root over SSH): accounts with a login shell and their password state, members of sudo, docker, adm and wheel, every authorized_keys and authorized_keys2 key by fingerprint (root's too; keys not in the protect list are flagged), keys held in quarantine by remove_authorized_key, sshd's password, root and key login settings, sockets listening on non-loopback addresses with their process, and login sessions with where each comes from. Use the exact node name from list_nodes."""
    if reason := _unknown(node):
        return f"({reason})"
    try:
        inv = await _helper(node, "inventory")
    except (RuntimeError, TimeoutError, OSError) as exc:
        return f"(could not read `{node}`: {exc})"
    protected, own = protected_keys(), agent_fingerprint()
    out = [f"Access on `{node}`:", "Accounts with a login shell:"]
    for u in inv.get("users", []):
        flags = [f"password {u.get('password')}"] + (["EXPIRED"] if u.get("expired") else [])
        if u.get("password") == "EMPTY":
            flags[0] = "EMPTY PASSWORD"
        out.append(f"- {_account(str(u.get('name')))} (uid {u.get('uid')}, {u.get('shell')}): {', '.join(flags)}")
    groups = inv.get("groups") or {}
    out.append("Admin groups: " + ("; ".join(f"{g}: {', '.join(_account(m) for m in ms) or 'none'}" for g, ms in groups.items()) or "none"))
    out.append("Authorized keys:" if inv.get("keys") else "Authorized keys: none")
    for k in inv.get("keys", []):
        if k.get("error"):
            out.append(f"- {_account(str(k.get('user')))}: could not read ({str(k['error'])[:100]})")
            continue
        fp = str(k.get("fp"))
        flag = " [THE AGENT'S KEY]" if fp == own else "" if fp in protected else " [NOT IN KNOWN_KEY_FINGERPRINTS]"
        extra = " with options" if k.get("options") else ""
        comment = _comment(str(k.get("comment") or ""))
        out.append(f"- {_account(str(k.get('user')))} {k.get('file')}: {k.get('type')} {fp}{' ' + comment if comment else ''}{extra}{flag}")
    if q := inv.get("quarantined"):
        out.append("In quarantine (restore with restore_authorized_key): " + "; ".join(f"{e['user']} {e['fp']}" for e in q))
    sshd = inv.get("sshd") or {}
    if sshd:
        warn = " [PASSWORD LOGIN ON]" if sshd.get("passwordauthentication") == "yes" else ""
        out.append("sshd: " + ", ".join(f"{k} {v}" for k, v in sshd.items()) + warn)
    else:
        out.append("sshd: not installed or its settings could not be read")
    listening = inv.get("listening") or []
    out.append("Listening beyond loopback: " + (", ".join(f"{s['proto']} {s['local']} {s['process'] or '?'}" for s in listening) or "nothing"))
    nets, _ = protected_networks()
    out.append("Sessions:" if inv.get("sessions") else "Sessions: none")
    for s in inv.get("sessions", []):
        host = s.get("RemoteHost") or ""
        where = f"from {host}" if s.get("Remote") == "yes" else "local"
        mark = " [protected address]" if (ip := _ip(host)) and any(ip in n for n in nets) else ""
        out.append(f"- {s.get('Id')}: {_account(s.get('Name') or '?')} {where} via {s.get('Service') or '?'} ({s.get('Class')}, {s.get('State')}){mark}")
    return "\n".join(out)[:4000]


async def _inventory(node: str) -> tuple[dict, str]:
    try:
        return await _helper(node, "inventory"), ""
    except (RuntimeError, TimeoutError, OSError) as exc:
        return {}, f"could not read `{node}`'s accounts and keys ({exc})"


def _bad_user(user: str) -> str:
    return "" if USER_NAME.fullmatch(user) else f"`{user}` is not an account name (lowercase letters, digits, _ and -)"


@tool
async def remove_authorized_key(node: str, user: str, fingerprint: str) -> str:
    """Take one SSH key away from one account on one node: its lines in the account's authorized_keys and authorized_keys2 move to a root-only quarantine, so it no longer logs in over OpenSSH (Tailscale SSH logins use no keys). Refused for the agent's key, keys in KNOWN_KEY_FINGERPRINTS and the last key of admin or of the account the agent logs in as. `fingerprint` is the SHA256:... value node_access_inventory or ssh_logins shows. Undo with restore_authorized_key."""
    if reason := _unknown(node) or _bad_user(user):
        return f"(refused: {reason})"
    if not _FINGERPRINT.fullmatch(fingerprint):
        return "(refused: the fingerprint must be SHA256: and 43 base64 characters, as ssh-keygen -l shows it)"
    if fingerprint in protected_keys():
        return f"(refused: {fingerprint} is the agent's key or in KNOWN_KEY_FINGERPRINTS)"
    inv, reason = await _inventory(node)
    if reason:
        return f"(refused: {reason})"
    held = {k.get("fp") for k in inv.get("keys", []) if k.get("user") == user and not k.get("error")}
    if fingerprint not in held:
        return f"(`{user}` on `{node}` has no key {fingerprint}; see node_access_inventory)"
    keep = 1 if user in login_users(node) else 0  # root may lose its last key: it is not how anyone gets in
    if keep and len(held) <= 1:
        return f"(refused: {fingerprint} is `{user}`'s last key, and {user} must keep one)"
    try:  # the helper checks the count again as it edits, in case the file changed meanwhile
        done = await _helper(node, "remove", user, fingerprint, str(keep))
    except RuntimeError as exc:
        if "refused:" in str(exc):
            return f"({exc})"
        raise
    return (
        f"Moved {done.get('removed')} line(s) with key {fingerprint} out of `{user}`'s authorized keys on `{node}` "
        f"into quarantine; {done.get('left')} other key(s) left. "
        f'Undo with restore_authorized_key(node="{node}", user="{user}", fingerprint="{fingerprint}").'
    )


@tool
async def restore_authorized_key(node: str, user: str, fingerprint: str) -> str:
    """Put a key that remove_authorized_key quarantined back into the account's key file on one node. Undo with remove_authorized_key."""
    if reason := _unknown(node) or _bad_user(user):
        return f"(refused: {reason})"
    if not _FINGERPRINT.fullmatch(fingerprint):
        return "(refused: the fingerprint must be SHA256: and 43 base64 characters)"
    done = await _helper(node, "restore", user, fingerprint)
    if not done.get("restored"):
        return f"(nothing in `{node}`'s quarantine for `{user}` with key {fingerprint}; nothing changed)"
    return (
        f"Restored {done['restored']} line(s) with key {fingerprint} to `{user}`'s authorized keys on `{node}`. "
        f'Undo with remove_authorized_key(node="{node}", user="{user}", fingerprint="{fingerprint}").'
    )


@tool
async def lock_account(node: str, user: str) -> str:
    """Stop new logins to one account on one node: its password is locked and the account expired, which also stops key logins. Sessions already open stay; end one with kill_session. Refused for root, admin, the account the agent logs in as, system accounts (uid below 1000) and any account holding a key in KNOWN_KEY_FINGERPRINTS. Undo with unlock_account."""
    if reason := _unknown(node) or _bad_user(user):
        return f"(refused: {reason})"
    if user in protected_users(node):
        return f"(refused: `{user}` is root, admin or the account the agent logs in as)"
    inv, reason = await _inventory(node)
    if reason:
        return f"(refused: {reason})"
    account = next((u for u in inv.get("users", []) if u.get("name") == user), None)
    if account is None:
        return f"(`{user}` is not an account with a login shell on `{node}`; see node_access_inventory)"
    if not isinstance(account.get("uid"), int) or account["uid"] < 1000:
        return f"(refused: `{user}` is a system account, uid {account.get('uid')})"
    keys = {k.get("fp") for k in inv.get("keys", []) if k.get("user") == user}
    if bad := keys & protected_keys():
        return f"(refused: `{user}` holds {', '.join(sorted(bad))}, the agent's key or one in KNOWN_KEY_FINGERPRINTS)"
    if any(k.get("error") for k in inv.get("keys", []) if k.get("user") == user):
        return f"(refused: `{user}`'s key files could not be read, so its keys cannot be checked)"
    if account.get("password") == "locked" and account.get("expired"):
        return f"(`{user}` on `{node}` is already locked; nothing changed)"
    rc, out, err = await nodes.run_on_node(node, ["sudo", "-n", "usermod", "--lock", "--expiredate", "1", user])
    if rc:
        raise RuntimeError(f"usermod on `{node}` failed (exit {rc}): {(err or out).strip()[:300]}")
    return f'Locked `{user}` on `{node}` (password locked, account expired). Undo with unlock_account(node="{node}", user="{user}").'


@tool
async def unlock_account(node: str, user: str) -> str:
    """Let an account that lock_account locked log in again on one node: its password lock is lifted and it no longer expires. Undo with lock_account."""
    if reason := _unknown(node) or _bad_user(user):
        return f"(refused: {reason})"
    rc, out, err = await nodes.run_on_node(node, ["sudo", "-n", "usermod", "--unlock", "--expiredate", "", user])
    if rc:
        raise RuntimeError(f"usermod on `{node}` failed (exit {rc}): {(err or out).strip()[:300]}")
    return f'Unlocked `{user}` on `{node}`. Undo with lock_account(node="{node}", user="{user}").'


@tool
async def kill_session(node: str, session: str) -> str:
    """End one remote login session on one node and every process in it, e.g. an intruder's. This cannot be undone. Refused for local sessions (someone at the node's keyboard), sessions from ctl, the router, a protected address or the node's gateway, and the agent's own. `session` is the id node_access_inventory lists (e.g. 12 or c34)."""
    if reason := _unknown(node):
        return f"(refused: {reason})"
    if not SESSION_ID.fullmatch(session):
        return f"(refused: `{session}` is not a session id such as 12 or c34)"
    facts, reason = await _facts(node)
    if reason:
        return f"(refused: {reason})"
    props = ["Id", "Name", "Remote", "RemoteHost", "Class", "State"]
    rc, out, err = await nodes.run_on_node(node, ["loginctl", "show-session", session, *[f"--property={p}" for p in props]])
    shown = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    if rc or shown.get("Id") != session:
        return f"(no session {session} on `{node}`: {(err or out).strip()[:200]}; see node_access_inventory)"
    if shown.get("Remote") != "yes":
        return f"(refused: session {session} is local, not a remote login)"
    host = _ip(shown.get("RemoteHost") or "")
    if host is None:
        return f"(refused: session {session} does not say where it comes from)"
    protected, reason = protected_networks()
    if reason:
        return f"(refused: {reason})"
    if host == facts["client"]:
        return f"(refused: session {session} comes from {host}, where the agent itself reaches `{node}` from)"
    if host in facts["gateways"] or any(host in net for net in protected):
        return f"(refused: session {session} comes from {host}: ctl, the router, the gateway or a protected address)"
    rc, out, err = await nodes.run_on_node(node, ["sudo", "-n", "loginctl", "terminate-session", session])
    if rc:
        raise RuntimeError(f"loginctl on `{node}` failed (exit {rc}): {(err or out).strip()[:300]}")
    who = _account(shown.get("Name") or "?")
    return f"Ended session {session} ({who} from {host}) on `{node}` and its processes. This cannot be undone."


def _keep(facts: dict) -> tuple[dict[int, list], str]:
    """What isolation keeps, by IP version: loopback, ctl, the router, PROTECTED_ADDRESSES and the agent's own path."""
    protected, reason = protected_networks()
    if reason:
        return {}, reason
    nets = [*protected, ipaddress.ip_network(facts["client"])]
    return {v: list(ipaddress.collapse_addresses(n for n in nets if n.version == v)) for v in (4, 6)}, ""


@tool
async def isolate_node(node: str, minutes: int = 30) -> str:
    """Cut one node off the network for `minutes` (1 to 1440, default 30), e.g. one that looks compromised: it keeps only loopback, connections already open, ctl, the router and protected addresses, Tailscale (so it stays on the tailnet and reachable), DHCP, DNS to its gateway, and its own containers. The kernel lifts it when the time is up, or at a reboot. Refused for ctl, the host the agent runs on. Use the exact node name from list_nodes. Undo with release_node."""
    if reason := _unknown(node) or _minutes_ok(minutes) or _own_host(node):
        return f"(refused: {reason})"
    facts, reason = await _facts(node)
    if reason:
        return f"(refused: {reason})"
    keep, reason = _keep(facts)
    if reason:
        return f"(refused: {reason})"
    commands = [f"flush set {TABLE} {s}" for s in ("keep4", "keep6", "dns4", "dns6")]
    for v in (4, 6):
        if keep[v]:
            commands.append(f"add element {TABLE} keep{v} {{ {', '.join(map(str, keep[v]))} }}")
        if dns := sorted({str(g) for g in facts["gateways"] if g.version == v}):
            commands.append(f"add element {TABLE} dns{v} {{ {', '.join(dns)} }}")
    commands += _upsert("isolated4", "0.0.0.0/0", minutes) + _upsert("isolated6", "::/0", minutes)
    await _nft(node, commands)
    until = _until(minutes)
    try:  # a fresh login, as the agent's next call will make
        rc, _, err = await nodes.run_on_node(node, ["true"])
    except (TimeoutError, OSError, ValueError) as exc:
        rc, err = 255, str(exc)
    if rc:
        return (
            f"Isolated `{node}` until {until}, but it did not answer a new login afterwards ({err.strip()[:200]}). "
            f'It lifts itself at {until}; try release_node(node="{node}") meanwhile.'
        )
    kept = ", ".join(str(n) for v in (4, 6) for n in keep[v])
    return (
        f"Isolated `{node}` for {minutes} min, until {until}; it lifts itself then, or at a reboot. Kept: {kept}, "
        f"Tailscale, DHCP, DNS to {', '.join(map(str, facts['gateways']))}, open connections and its containers. "
        f'Undo with release_node(node="{node}").'
    )


@tool
async def release_node(node: str) -> str:
    """Lift isolate_node's isolation of one node before it expires. Undo with isolate_node."""
    if reason := _unknown(node):
        return f"(refused: {reason})"
    await _nft(node, _remove("isolated4", "0.0.0.0/0") + _remove("isolated6", "::/0"))
    return f'Released `{node}` from isolation. Undo with isolate_node(node="{node}").'


SECURITY_ACTION_TOOLS = [
    block_address,
    unblock_address,
    remove_authorized_key,
    restore_authorized_key,
    lock_account,
    unlock_account,
    kill_session,
    isolate_node,
    release_node,
]
# Responses that cut access and do not expire, or cut a whole node: a person approves every call,
# whatever the mode or the rules (plan, section 3). block_address asks by a rule in policy.toml instead,
# since it is bounded and expires, so Able can raise it to confirm once he has reviewed its tests.
SECURITY_APPROVAL_ONLY = {"remove_authorized_key", "lock_account", "kill_session", "isolate_node"}
