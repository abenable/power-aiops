"""The actions the agent may take: a bounded set of Docker calls that change the cluster.

None of them runs except through ``agent.policy.PolicyMiddleware``, which checks each
call against the operating policy first. They take a container's exact name, as
list_services gives it, because the policy matches its rules on that name: a looser
match could reach a container the policy was never asked about.
"""

from langchain_core.tools import tool

from agent.tools import docker, network

# Every action the agent may take, and whether it can be undone. The policy reads the
# flag; a reversible action's result says how to undo it.
ACTIONS = {
    "restart_container": False,  # work in progress inside the container is lost
    "pause_container": True,
    "unpause_container": True,
    "set_cpu_limit": True,
    "stop_container": False,  # work in progress inside the container is lost
    "start_container": True,
    # Network actions (tools/network.py), offered only at the access level they need.
    "router_block_address": True,
    "router_unblock_address": True,
    "tailnet_deauthorize_device": True,
    "tailnet_authorize_device": True,
}

# Actions a person approves at every call, in every mode above observe, whatever the rules say.
APPROVAL_ONLY: set[str] = {t.name for t in network.NETWORK_ACTION_TOOLS}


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
    return f"Restarted `{container}`. This cannot be undone."


@tool
async def pause_container(container: str) -> str:
    """Pause a container's processes to defer its work and cut its CPU use; its memory is kept. Undo with unpause_container. Give the exact name from list_services."""
    if (c := await _exact(container)) is None:
        return _unknown(container)
    await _call(c, "POST", f"/containers/{c['Id']}/pause")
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
    return f'Started `{container}`. Undo with stop_container(container="{container}").'


ACTION_TOOLS = [
    restart_container,
    pause_container,
    unpause_container,
    set_cpu_limit,
    stop_container,
    start_container,
    *network.NETWORK_ACTION_TOOLS,
]
assert {t.name for t in ACTION_TOOLS} == set(ACTIONS)
