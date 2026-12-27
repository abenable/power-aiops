"""The actions the agent may take: a bounded set of Docker calls that change the cluster.

None of them runs except through ``agent.policy.PolicyMiddleware``, which checks each
call against the operating policy first. They take a container's exact name, as
list_services gives it, because the policy matches its rules on that name: a looser
match could reach a container the policy was never asked about.
"""

from contextvars import ContextVar

from langchain_core.tools import tool

from agent.tools import docker, network, nodes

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
}

# Actions a person approves at every call, in every mode above observe, whatever the rules say.
APPROVAL_ONLY: set[str] = {t.name for t in network.NETWORK_ACTION_TOOLS}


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
        r = await client.request(method, f"/v1.40{path}", timeout=60, **kw)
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
]
assert {t.name for t in ACTION_TOOLS} == set(ACTIONS)
