"""The actions the agent may take: a bounded set of Docker and node calls that change the cluster.

None of them runs except through ``agent.policy.PolicyMiddleware``, which checks each
call against the operating policy first. They take a container's exact name, as
list_services gives it, or a node's exact name from ``NODES``, because the policy matches
its rules on that name: a looser match could reach a target the policy was never asked about.
"""

import asyncio
import json
import re
import shlex
import time
from contextvars import ContextVar

from langchain_core.tools import tool

from agent.tools import docker, network, nodes, security

# Every action the agent may take, and whether it can be undone. The policy reads the
# flag; a reversible action's result says how to undo it.
ACTIONS = {
    "restart_container": False,  # work in progress inside the container is lost
    "pause_container": True,
    "unpause_container": True,
    "set_cpu_limit": True,
    "stop_container": False,  # work in progress inside the container is lost
    "start_container": False,  # runs the entrypoint again; may start one stopped on purpose
    # Network actions (tools/network.py), offered only at the access level they need.
    "router_block_address": True,
    "router_unblock_address": True,
    "tailnet_deauthorize_device": True,
    "tailnet_authorize_device": True,
    "set_node_power_cap": True,  # the other level undoes it
    "shed_load": True,  # restore_load undoes it
    "restore_load": True,
    # Node actions (target node:<name>, or node:<name>/<unit>), offered only with NODES set.
    "restart_unit": False,  # restarting docker.service restarts every container on the node
    "vacuum_journal": False,  # the deleted journal files are gone (older lines are in Loki)
    "prune_images": False,  # a rebuild or pull brings them back, but not the same objects
    "update_packages": False,  # apt has no downgrade path
    "exclude_node": True,  # include_node undoes it
    "include_node": True,  # exclude_node undoes it
    "reboot_node": False,
    # Security responses (tools/security.py), each on one node: target node:<name>.
    "block_address": True,  # unblock_address undoes it, and it expires
    "unblock_address": True,
    "remove_authorized_key": True,  # restore_authorized_key puts it back from quarantine
    "restore_authorized_key": True,
    "lock_account": True,  # unlock_account
    "unlock_account": True,
    "kill_session": False,  # the session's processes are gone
    "isolate_node": True,  # release_node undoes it, and it expires
    "release_node": True,
}

# Actions that act on a node's host, offered only with NODES.
NODE_ACTIONS = (
    "restart_unit", "vacuum_journal", "prune_images", "update_packages", "exclude_node", "include_node", "reboot_node",
    *(t.name for t in security.SECURITY_ACTION_TOOLS),
)

# Actions a person approves at every call, in every mode above observe, whatever the rules say.
APPROVAL_ONLY: set[str] = {t.name for t in network.NETWORK_ACTION_TOOLS} | security.SECURITY_APPROVAL_ONLY


# The call the policy's gate is running: ``approved`` if a person approved it, and ``did``, which the tool fills in
# once it has changed something, for ``agent.verify``. None when an action runs outside the gate (the fallback).
CALL: ContextVar[dict | None] = ContextVar("call", default=None)


def _did(**did) -> None:
    """What the action left (``names`` and their ``state``) and its ``undo``, a tool and its arguments."""
    if (call := CALL.get()) is not None:
        call["did"] = did


async def _exact(container: str) -> dict | None:
    containers = await docker.list_containers(all_containers=True)
    return next((c for c in containers if docker.container_name(c) == container), None)


def _unknown(container: str) -> str:
    return f"(no container named exactly '{container}'; use a full name from list_services)"


async def _call(c: dict, method: str, path: str, **kw) -> dict | None:
    """One Engine API call on the container's own node (``path`` from ``/v1.40``); Docker's error on failure."""
    target = docker.docker_nodes().get(c["Node"]) if c.get("Node") else None
    async with docker._docker_client(target) as client:
        r = await client.request(method, f"/v1.40{path}", **{"timeout": 60, **kw})
    if r.is_error:
        raise RuntimeError(f"Docker refused it ({r.status_code}): {r.text.strip()}")
    if r.status_code == 304:  # Docker's answer to stop or start when the container is already so
        return {"unchanged": True}
    return r.json() if r.content else None


@tool
async def restart_container(container: str) -> str:
    """Restart a container: stop it (waiting up to 10 s) and start it again. Work in progress inside it is lost, so this cannot be undone. Give the exact name from list_services."""
    if (c := await _exact(container)) is None:
        return _unknown(container)
    await _call(c, "POST", f"/containers/{c['Id']}/restart", params={"t": 10})
    _did(names=[container], state="running")
    return f"Restarted `{container}`. This cannot be undone."


@tool
async def pause_container(container: str) -> str:
    """Pause a container's processes to defer its work and cut its CPU use; its memory is kept. Undo with unpause_container. Give the exact name from list_services."""
    if (c := await _exact(container)) is None:
        return _unknown(container)
    await _call(c, "POST", f"/containers/{c['Id']}/pause")
    _did(names=[container], state="paused", undo=("unpause_container", {"container": container}))
    return f'Paused `{container}`. Undo with unpause_container(container="{container}").'


@tool
async def unpause_container(container: str) -> str:
    """Resume a container paused with pause_container. Undo with pause_container. Give the exact name from list_services."""
    if (c := await _exact(container)) is None:
        return _unknown(container)
    await _call(c, "POST", f"/containers/{c['Id']}/unpause")
    return f'Resumed `{container}`. Undo with pause_container(container="{container}").'


@tool
async def set_cpu_limit(container: str, cpus: float) -> str:
    """Cap a container's CPU use at `cpus` cores (e.g. 0.5) to lower its power draw; 0 lifts the cap to all of the node's CPUs. The result gives the previous limit, to restore it. Give the exact name from list_services."""
    if cpus < 0:
        return "(cpus must be 0 or more)"
    if (c := await _exact(container)) is None:
        return _unknown(container)
    path = f"/containers/{c['Id']}"
    was = (((await _call(c, "GET", f"{path}/json")).get("HostConfig") or {}).get("NanoCpus") or 0) / 1e9
    if cpus == 0:
        # Docker reads a zero as "leave unchanged", so the cap is lifted by allowing every CPU.
        cpus = float((await _call(c, "GET", "/info"))["NCPU"])
    await _call(c, "POST", f"{path}/update", json={"NanoCpus": int(cpus * 1e9)})
    _did(names=[container], cpus=cpus, undo=("set_cpu_limit", {"container": container, "cpus": was}))
    return (
        f"Set `{container}` CPU limit to {cpus} (was {was or 'none'}). "
        f'Undo with set_cpu_limit(container="{container}", cpus={was}).'
    )


@tool
async def stop_container(container: str) -> str:
    """Stop a container (it gets 10 s to exit, then is killed), to shed work that can wait during a power outage or overload. Work in progress inside it is lost, so this cannot be undone; bring it back with start_container when power or load allows. Give the exact name from list_services."""
    if (c := await _exact(container)) is None:
        return _unknown(container)
    if (await _call(c, "POST", f"/containers/{c['Id']}/stop", params={"t": 10}) or {}).get("unchanged"):
        return f"`{container}` was already stopped; nothing changed."
    _did(names=[container], state="stopped")
    return (
        f"Stopped `{container}`. Work in progress inside it is lost, so this cannot be undone; "
        f'bring it back with start_container(container="{container}").'
    )


@tool
async def start_container(container: str) -> str:
    """Start a stopped container, e.g. one shed with stop_container once power or load allows. Undo with stop_container. Give the exact name from list_services."""
    if (c := await _exact(container)) is None:
        return _unknown(container)
    if (await _call(c, "POST", f"/containers/{c['Id']}/start") or {}).get("unchanged"):
        return f"`{container}` was already running; nothing changed."
    _did(names=[container], state="running")
    return f'Started `{container}`. Undo with stop_container(container="{container}").'


# --- Power: the power plan's actions that need no new hardware. ---

CAP_HELPER = "/usr/local/sbin/power-aiops-cap"  # power/power-aiops-cap, installed on each node
CRITICALITY = "power-aiops.criticality"  # container label; unlabelled counts as critical
SHEDDABLE = ("sheddable", "deferrable")


async def power_cap(node: str, level: str) -> str:
    """Run the node's cap helper at ``level``; the setting it replaced."""
    code, out, err = await nodes.run_on_node(node, ["sudo", "-n", CAP_HELPER, level])
    if code != 0:
        raise RuntimeError(f"{CAP_HELPER} {level} failed on {node} (exit {code}): {(err or out).strip()[:500]}")
    return out.strip() or "unknown"


@tool
async def set_node_power_cap(node: str, level: str) -> str:
    """Cap a node's power draw: level "low" puts a Jetson in its 5 W mode or caps a Pi's CPU clock, "full" lifts the cap. The result gives the old setting; undo with the other level. A Pi's cap clears on reboot, a Jetson's mode does not. Use a node name from list_nodes."""
    if level not in ("low", "full"):
        return '(level must be "low" or "full")'
    try:
        old = await power_cap(node, level)
    except ValueError as exc:  # not a node in NODES, or not reached over SSH
        return f"({exc})"
    other = "full" if level == "low" else "low"
    _did(undo=("set_node_power_cap", {"node": node, "level": other}))
    return f'Set `{node}` to {level} power (was: {old}). Undo with set_node_power_cap(node="{node}", level="{other}").'


def own_host(node: str | None) -> bool:
    """The agent's own host (``ctl``): the ``NODES`` entry on the local Docker socket or, with
    ``NODES`` unset (``node`` None), the one Docker host when it is local."""
    target = docker.docker_nodes().get(node, "") if node else docker._docker_host()
    return target.startswith("unix://")


async def shed(criticality: str, pause: bool) -> tuple[list[str], list[str]]:
    """Pause the running (or unpause the paused) containers labelled ``criticality`` on every node.

    Containers on the agent's own host are never touched, whatever their labels. Each other
    one is checked as ``pause_container`` (``unpause_container``) against the policy and
    skipped unless that would run, so a mislabelled ``prometheus`` stays up. When a person
    approved the call, that covers the containers the policy would ask about, never the ones it refuses.
    Returns ``(changed, skipped with the reason)``.
    """
    from agent.policy import decide, load_policy  # here: the policy imports this module

    action, verb, state = ("pause_container", "pause", "running") if pause else ("unpause_container", "unpause", "paused")
    policy, allowed = load_policy(), ("run", "ask") if (CALL.get() or {}).get("approved") else ("run",)
    changed, skipped = [], []
    for c in await docker.list_containers(all_containers=True):
        name = docker.container_name(c)
        if (c.get("Labels") or {}).get(CRITICALITY) != criticality or c.get("State") != state:
            continue
        if own_host(c.get("Node")):
            skipped.append(f"`{name}` (on the agent's own host)")
            continue
        if (verdict := decide(policy, action, name))[0] not in allowed:
            skipped.append(f"`{name}` ({verdict[2]})")
            continue
        try:
            await _call(c, "POST", f"/containers/{c['Id']}/{verb}")
        except Exception as exc:  # noqa: BLE001 - one container's failure must not stop the rest
            skipped.append(f"`{name}` ({exc})")
            continue
        changed.append(name)
    return changed, skipped


async def by_node() -> dict[str | None, list[dict] | None]:
    """Every container by node (under None with ``NODES`` unset); None for a node Docker can't reach."""
    return await docker.containers_by_node() if docker.docker_nodes() else {None: await docker._list(None, True)}


async def resume(names: list[str]) -> dict[str, str]:
    """Unpause exactly these containers, which the outage fallback paused itself, with no policy check.

    Returns the ones to try again, with the reason: on a node Docker can't reach now, or
    whose unpause failed. One that is gone or no longer paused needs nothing.
    """
    nodes_now = await by_node()
    left = {}
    for name in names:
        containers = nodes_now.get(None if None in nodes_now else name.partition("/")[0])
        if containers is None:
            left[name] = "its node can't be reached"
            continue
        c = next((c for c in containers if docker.container_name(c) == name), None)
        if c is None or c.get("State") != "paused":
            continue
        try:
            await _call(c, "POST", f"/containers/{c['Id']}/unpause")
        except Exception as exc:  # noqa: BLE001 - tried again at the next check
            left[name] = str(exc)
    return left


def _shed_result(criticality: str, pause: bool, changed: list[str], skipped: list[str]) -> str:
    verb, state, undo = ("Paused", "running", "restore_load") if pause else ("Resumed", "paused", "shed_load")
    if changed:
        text = (
            f"{verb} {len(changed)} {criticality} container(s): {', '.join(f'`{n}`' for n in changed)}. "
            f'Undo with {undo}(criticality="{criticality}").'
        )
    else:
        text = f"No {state} {criticality} container was changed."
    if skipped:
        text += f"\nSkipped {len(skipped)}: " + "; ".join(skipped)
    return text[:4000]


@tool
async def shed_load(criticality: str) -> str:
    """Pause every running container labelled power-aiops.criticality=`criticality` ("sheddable" or "deferrable") on every node, to cut the cluster's draw on battery. Unlabelled and critical containers, and anything on the agent's own host, are never touched, and a container is skipped unless the policy would let pause_container run on it. Undo with restore_load."""
    if criticality not in SHEDDABLE:
        return '(criticality must be "sheddable" or "deferrable"; critical and unlabelled containers are never shed)'
    changed, skipped = await shed(criticality, pause=True)
    if changed:
        _did(names=changed, state="paused", undo=("restore_load", {"criticality": criticality}))
    return _shed_result(criticality, True, changed, skipped)


@tool
async def restore_load(criticality: str) -> str:
    """Resume the paused containers labelled power-aiops.criticality=`criticality` ("sheddable" or "deferrable"), e.g. once mains is back. A container is skipped unless the policy would let unpause_container run on it. Undo with shed_load."""
    if criticality not in SHEDDABLE:
        return '(criticality must be "sheddable" or "deferrable")'
    return _shed_result(criticality, False, *await shed(criticality, pause=False))


# --- Nodes: act on a node's host (docs/tool-plans/node.md, sections 2 and 4). ---
# Root commands run as `sudo -n <fixed argv>` over the agent's SSH login (`admin`, which has
# passwordless sudo; Tailscale SSH on the tailnet). ponytail: that login has a shell and sudo
# for everything, so the limits are here and in the policy: an exact node from NODES, a fixed
# unit list, fixed argv quoted by ssh_command, never a shell string. The forced-command wrapper
# and a narrow sudoers file (node.md, section 3) are deferred, not dropped.

UNITS = ("docker.service", "chrony.service", "power-metrics.service")
MONITORING = re.compile(r"node[-_]exporter|cadvisor|alloy|blackbox")  # exclude_node never pauses these


def _node_refusal(node: str) -> str | None:
    """Why a node action may not run on ``node`` at all: not an exact NODES name, or the agent's own host."""
    if refusal := nodes._unknown_node(node):
        return refusal
    if node == "ctl" or own_host(node):
        return f"(`{node}` is the agent's own host, which runs the agent, Prometheus and Loki: no node action runs on it)"
    return None


async def _sudo(node: str, argv: list[str], timeout: float = 60) -> str:
    """Run a fixed argv as root on the node (``sudo -n``: fail rather than ask for a password); its output."""
    code, out, err = await nodes.run_on_node(node, ["sudo", "-n", *argv], timeout)
    if code:
        raise RuntimeError(f"`{shlex.join(argv)}` failed on `{node}` (exit {code}): {(err or out).strip()[-500:]}")
    return out + err


@tool
async def restart_unit(node: str, unit: str) -> str:
    """Restart (or start) one host service on a node: exactly docker.service, chrony.service or power-metrics.service. Restarting docker.service restarts every container on the node, and its metrics drop for a scrape or two. Cannot be undone. The result says whether the unit is still up 5 s later. Use the exact node name from list_nodes."""
    if refusal := _node_refusal(node):
        return refusal
    if unit not in UNITS:
        return f"(unit must be exactly one of {', '.join(UNITS)}, not '{unit}')"
    await _sudo(node, ["systemctl", "restart", unit], timeout=150)
    await asyncio.sleep(5)  # a unit that dies on start shows it within a few seconds
    _, out, _ = await nodes.run_on_node(node, ["systemctl", "show", "-p", "ActiveState,SubState,NRestarts", unit])
    state = dict(line.partition("=")[::2] for line in out.splitlines())
    now = f"{state.get('ActiveState', '?')} ({state.get('SubState', '?')}, {state.get('NRestarts', '?')} automatic restarts)"
    if state.get("ActiveState") != "active":
        raise RuntimeError(f"restarted `{unit}` on `{node}`, but 5 s later it is {now}")
    return f"Restarted `{unit}` on `{node}`; 5 s later it is {now}. This cannot be undone."


@tool
async def vacuum_journal(node: str) -> str:
    """Free disk on a node by shrinking its systemd journal to 200 MB (the oldest archived files go). Lines older than Alloy's 12 h window are already in Loki. Cannot be undone. Use the exact node name from list_nodes."""
    if refusal := _node_refusal(node):
        return refusal
    out = await _sudo(node, ["journalctl", "--vacuum-size=200M"], timeout=300)
    deleted = sum(line.startswith("Deleted archived journal") for line in out.splitlines())
    done = next((line for line in out.splitlines() if line.startswith("Vacuuming done")), "").strip()
    return f"Vacuumed the journal on `{node}` to 200 MB: {deleted} archived file(s) deleted. {done} This cannot be undone."


@tool
async def prune_images(node: str) -> str:
    """Free disk on a node by removing its dangling (untagged) Docker images and unused build cache. Tagged images, and anything a container uses, stay. Cannot be undone (a rebuild or pull brings them back). Use the exact node name from list_nodes."""
    if refusal := _node_refusal(node):
        return refusal
    host = {"Node": node}  # _call reaches the node's own Docker
    dangling = json.dumps({"dangling": ["true"]})
    images = await _call(host, "POST", "/images/prune", params={"filters": dangling}, timeout=600) or {}
    cache = await _call(host, "POST", "/build/prune", timeout=600) or {}
    removed = sum("Deleted" in i for i in images.get("ImagesDeleted") or [])
    return (
        f"Pruned `{node}`: {removed} dangling image layer(s), {nodes._gb(images.get('SpaceReclaimed'))}; "
        f"{len(cache.get('CachesDeleted') or [])} build cache entr(ies), {nodes._gb(cache.get('SpaceReclaimed'))}. "
        "Tagged images were kept. This cannot be undone."
    )


# --- update_packages: apt over SSH, non-interactive, keeping every changed config file. ---

LOCK_WAIT = 1200  # s: unattended-upgrades holds apt for many minutes on a fresh card
_APT = ["apt-get", "-q", "-y", "-o", f"DPkg::Lock::Timeout={LOCK_WAIT}"]
_CONFOLD = ["-o", "Dpkg::Options::=--force-confdef", "-o", "Dpkg::Options::=--force-confold"]
_VERSIONS = ["dpkg-query", "-W", "--showformat=${binary:Package} ${Version}\\n"]
_REBOOT_FILES = ["cat", "/var/run/reboot-required", "/var/run/reboot-required.pkgs"]
_SHOWN = 30  # package names in a result, at most


def _versions(out: str) -> dict[str, str]:
    return {p: v for p, _, v in (line.partition(" ") for line in out.splitlines()) if v}


def _names(items: list[str]) -> str:
    return ", ".join(items[:_SHOWN]) + (f" and {len(items) - _SHOWN} more" if len(items) > _SHOWN else "")


async def _apt_update(node: str) -> None:
    """``apt-get update``, waiting while something else holds the package lists' lock.

    ``DPkg::Lock::Timeout`` waits only for dpkg's own locks, not ``/var/lib/apt/lists/lock``.
    """
    for _ in range(LOCK_WAIT // 20):
        code, out, err = await nodes.run_on_node(node, ["sudo", "-n", *_APT, "update"], 600)
        if code == 0:
            return
        if "Could not get lock" not in err:
            break
        await asyncio.sleep(20)
    raise RuntimeError(f"`apt-get update` failed on `{node}` (exit {code}): {(err or out).strip()[-800:]}")


@tool
async def update_packages(node: str) -> str:
    """Install a node's pending package updates: apt-get update, then apt-get upgrade, non-interactive, keeping every config file changed on the node. Waits up to 20 min for apt if unattended-upgrades is busy, and can take many minutes on a Pi. Installs no new packages and removes none, so some may stay pending (phased updates, or a kernel that needs a new package). The result lists what was upgraded and whether a reboot is now required; it never reboots (reboot_node is a separate action). Cannot be undone. Use the exact node name from list_nodes."""
    if refusal := _node_refusal(node):
        return refusal
    before = _versions((await nodes.run_on_node(node, _VERSIONS))[1])
    await _apt_update(node)
    # In a transient unit, so a dropped SSH session or a timeout here can't kill dpkg halfway.
    unit = f"power-aiops-upgrade-{int(time.time())}"
    systemd_run = ["systemd-run", f"--unit={unit}", "--wait", "--collect", "--setenv=DEBIAN_FRONTEND=noninteractive"]
    try:
        code, out, err = await nodes.run_on_node(
            node, ["sudo", "-n", *systemd_run, *_APT, *_CONFOLD, "upgrade"], LOCK_WAIT + 2400
        )
    except TimeoutError:
        raise RuntimeError(
            f"the upgrade on `{node}` was still running after an hour; it goes on as {unit}.service. "
            "Check it later with node_inspect(check='updates')."
        ) from None
    if code:
        _, log, _ = await nodes.run_on_node(node, ["journalctl", "--no-pager", "-o", "cat", "-n", "25", "-u", f"{unit}.service"])
        raise RuntimeError(f"`apt-get upgrade` failed on `{node}` (exit {code}): {(log or err or out).strip()[-1500:]}")
    after, pending, reboot = await asyncio.gather(
        nodes.run_on_node(node, _VERSIONS),
        nodes.run_on_node(node, ["apt", "list", "--upgradable"]),
        nodes.run_on_node(node, _REBOOT_FILES),
    )
    after = _versions(after[1])
    changed = [f"{p} ({before.get(p, 'new')} → {v})" for p, v in sorted(after.items()) if before.get(p) != v]
    left = [line.split("/", 1)[0] for line in pending[1].splitlines() if "/" in line]
    lines = reboot[1].splitlines()
    text = f"Upgraded {len(changed)} package(s) on `{node}`" + (f": {_names(changed)}." if changed else ".")
    if left:
        # apt holds back phased updates, and any that need a new package (upgrade never installs one).
        text += f"\nStill pending ({len(left)}, held back by apt: phased, or needing a new package): {_names(left)}."
    if any("restart required" in line for line in lines):
        needs = [line for line in lines if "***" not in line]
        text += "\nA reboot is now required" + (f", by {_names(needs)}" if needs else "") + "; reboot_node is a separate action."
    else:
        text += "\nNo reboot is required."
    return (text + "\nThis cannot be undone.")[:4000]


# --- exclude_node / include_node: pause a node's workloads, then resume exactly those. ---


def _excluded_path():
    from agent import policy  # here: the policy imports this module

    return policy.DB_PATH.with_name("excluded-nodes.json")


def _excluded() -> dict[str, list[str]]:
    """The containers exclude_node paused, by node; include_node resumes exactly these."""
    try:
        return json.loads(_excluded_path().read_text())
    except FileNotFoundError:
        return {}


def _save_excluded(state: dict[str, list[str]]) -> None:
    tmp = _excluded_path().with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1))
    tmp.replace(_excluded_path())


def forget_excluded(node: str, names: list[str]) -> None:
    """These containers were resumed, so include_node has nothing left to do for them."""
    state = _excluded()
    if left := [n for n in state.get(node, []) if n not in names]:
        state[node] = left
    else:
        state.pop(node, None)
    _save_excluded(state)


@tool
async def exclude_node(node: str) -> str:
    """Take a node out of service: pause every running container on it except its monitoring (node-exporter, cAdvisor, Alloy, blackbox), any labelled power-aiops.criticality=critical, and any the policy protects. For a node whose disk went read-only, whose clock is lost, or that runs hot. Undo with include_node, which resumes exactly the containers this paused. Use the exact node name from list_nodes."""
    from agent.policy import decide, load_policy  # here: the policy imports this module

    if refusal := _node_refusal(node):
        return refusal
    found = await docker._list(docker.docker_nodes()[node], True)
    if found is None:
        raise RuntimeError(f"`{node}`'s Docker could not be reached, so nothing was paused")
    # As in shed(): a person's approval covers the containers the policy would ask about, never the ones it refuses.
    policy, allowed = load_policy(), ("run", "ask") if (CALL.get() or {}).get("approved") else ("run",)
    paused, kept = [], []
    for c in ({**c, "Node": node} for c in found if c.get("State") == "running"):
        name = docker.container_name(c)
        if MONITORING.search(name) or (c.get("Labels") or {}).get(CRITICALITY) == "critical":
            kept.append(f"`{name}` (monitoring or critical)")
        elif (verdict := decide(policy, "pause_container", name))[0] not in allowed:
            kept.append(f"`{name}` ({verdict[2]})")
        else:
            try:
                await _call(c, "POST", f"/containers/{c['Id']}/pause")
            except Exception as exc:  # noqa: BLE001 - one container's failure must not stop the rest
                kept.append(f"`{name}` ({exc})")
                continue
            paused.append(name)
    state = _excluded()
    if merged := sorted({*state.get(node, []), *paused}):
        state[node] = merged
        _save_excluded(state)
    if paused:
        _did(names=paused, state="paused", undo=("include_node", {"node": node}))
    text = f"Excluded `{node}`: paused {len(paused)} container(s)" + (f": {', '.join(f'`{n}`' for n in paused)}" if paused else "")
    text += f'. Undo with include_node(node="{node}").'
    if kept:
        text += f"\nLeft running {len(kept)}: " + "; ".join(kept)
    return text[:4000]


@tool
async def include_node(node: str) -> str:
    """Put a node back in service after exclude_node: resume exactly the containers exclude_node paused on it, nothing else. Undo with exclude_node. Use the exact node name from list_nodes."""
    if refusal := _node_refusal(node):
        return refusal
    state = _excluded()
    if not (names := state.get(node)):
        return f"`{node}` has no containers paused by exclude_node; nothing changed."
    left = await resume(names)  # any gone or no longer paused needs nothing
    forget_excluded(node, [n for n in names if n not in left])
    text = f"Included `{node}`: resumed what exclude_node paused ({', '.join(f'`{n}`' for n in names if n not in left)})"
    text += f'. Undo with exclude_node(node="{node}").'
    if left:
        text += "\nNot resumed yet (call include_node again): " + "; ".join(f"`{n}` ({why})" for n, why in left.items())
    return text[:4000]


# --- reboot_node: last, with its own checks whatever the policy says. ---

MIN_UPTIME = 1800  # s: no reboot within 30 min of the last (no reboot loops)
_BOOT_ID = ["cat", "/proc/sys/kernel/random/boot_id"]


async def _boot_id(node: str) -> str:
    """The node's current boot id; blank while it can't be reached."""
    try:
        code, out, _ = await nodes.run_on_node(node, _BOOT_ID, 15)
    except (TimeoutError, OSError):
        return ""
    return out.strip() if code == 0 else ""


async def _config_check(node: str) -> tuple[bool, str]:
    """``node_inspect``'s config check: passes, or is not set up by bootstrap.sh yet (also a pass)."""
    name, host, manifest = await asyncio.gather(*(nodes.run_on_node(node, a) for a in nodes.CHECKS["config"]))
    if name[0] and "No such file" in name[2]:
        return True, "the config check is not set up by bootstrap.sh yet (no /etc/testbed/name), so it was skipped"
    drift = [] if name[1].strip() == host[1].strip() else [f"hostname is '{host[1].strip()}', not '{name[1].strip()}'"]
    if manifest[0]:
        drift.append((manifest[1] or manifest[2]).strip()[:500])
    return not drift, "; ".join(drift) or "the config check passed"


@tool
async def reboot_node(node: str) -> str:
    """Reboot a node's host and wait up to 5 min for it to come back. It refuses, whatever the policy says, when the node is ctl, another node in NODES is down, the node booted less than 30 min ago, or its config has drifted from what bootstrap.sh set (a reboot would bring back the hostname reset and the stuck clock). Cannot be undone. Use the exact node name from list_nodes."""
    if refusal := _node_refusal(node):
        return refusal
    code, uptime, err = await nodes.run_on_node(node, ["cat", "/proc/uptime"])
    if code or not uptime.strip():
        raise RuntimeError(f"could not read `{node}`'s uptime, so it was not rebooted: {err.strip()[:300]}")
    if (up := float(uptime.split()[0])) < MIN_UPTIME:
        return f"(not rebooting `{node}`: it booted {up / 60:.0f} min ago, and a reboot within 30 min of the last could be a reboot loop)"
    # Only nodes in NODES: Prometheus also lists targets that are offline or not built yet.
    cluster = docker.docker_nodes()
    if down := [r["name"] for r in await nodes.node_rows() if r["down"] and r["name"] in cluster and r["name"] != node]:
        return f"(not rebooting `{node}` while {', '.join(f'`{n}`' for n in down)} is down)"
    ok, config = await _config_check(node)
    if not ok:
        return f"(not rebooting `{node}`: its config has drifted from what bootstrap.sh set: {config}. Re-run `sudo ./bootstrap.sh {node}` first.)"
    if not (old := await _boot_id(node)):
        raise RuntimeError(f"could not read `{node}`'s boot id, so it was not rebooted")
    # Detached, so the SSH call returns before the link drops.
    await _sudo(node, ["systemd-run", "--on-active=5", "systemctl", "reboot"])
    started = time.monotonic()
    for _ in range(30):  # 30 × 10 s: 5 min
        await asyncio.sleep(10)
        if (now := await _boot_id(node)) and now != old:
            return (
                f"Rebooted `{node}`: back {time.monotonic() - started:.0f} s later with a new boot id. "
                f"Self-checks before it: booted {up / 3600:.1f} h ago, no other node down, {config}. This cannot be undone."
            )
    raise RuntimeError(f"rebooted `{node}`, but it has not come back after 5 min: check its power and network")


ACTION_TOOLS = [
    restart_container,
    pause_container,
    unpause_container,
    set_cpu_limit,
    stop_container,
    start_container,
    *network.NETWORK_ACTION_TOOLS,
    set_node_power_cap,
    shed_load,
    restore_load,
    restart_unit,
    vacuum_journal,
    prune_images,
    update_packages,
    exclude_node,
    include_node,
    reboot_node,
    *security.SECURITY_ACTION_TOOLS,
]
assert {t.name for t in ACTION_TOOLS} == set(ACTIONS)
assert set(NODE_ACTIONS) <= set(ACTIONS)
