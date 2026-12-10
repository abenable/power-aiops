"""Read-only security tools: SSH logins and privilege changes from the nodes' journals in Loki, and containers nobody expected.

They return parsed fields, never raw log lines: an SSH username is free text that anyone who
can reach port 22 writes into the journal, so a name sshd calls invalid comes back hashed
(``unknown#<6 hex>``). The alert rules the monitor polls (``log_rules``) live here too.
See docs/tool-plans/security.md, phase 1.
"""

import asyncio
import base64
import fnmatch
import hashlib
import ipaddress
import re
from datetime import UTC, datetime
from pathlib import Path

import httpx2 as httpx
from langchain_core.tools import tool

from agent.config.settings import settings
from agent.scrub import hash_user, scrub
from agent.tools import docker, loki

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
