"""The safe default while the model is unreachable in an outage (power plan, section 5).

An outage may take the campus link or the model's own server down with it. While mains has
been off for longer than the policy's ``ride_through_sec`` and the model's endpoint has failed
two checks in a row, the bot runs the policy's ``[[power.fallback]]`` steps as the charge falls
below each threshold, each once per outage, and logs them to the audit log under thread
``fallback``. Listing a step in policy.toml is the operator's standing approval for it. Once
mains has been back for ``ride_through_sec``, it undoes its own steps in reverse.

Nothing runs in observe mode, a step whose target a rule puts in observe is skipped, and no
step acts on the agent's own host (``ctl``). The undo runs in any mode: it only puts back
what the fallback itself changed.
"""

import logging
import uuid

import httpx2 as httpx

from agent.config.settings import settings
from agent.policy import FallbackStep, Policy, _target, decide, load_policy, record
from agent.tools import docker
from agent.tools.actions import power_cap, shed
from agent.tools.power import power_json

logger = logging.getLogger(__name__)

THREAD = "fallback"
GOOGLE_MODELS = "https://generativelanguage.googleapis.com/v1beta/models"

# ponytail: kept in memory; a bot restart mid-outage forgets what to undo. The audit log
# under thread "fallback" still lists every step, to undo by hand.
_failures = 0
_fired: set[int] = set()
_undo: list[tuple[str, dict]] = []


async def model_reachable() -> bool:
    """True when the model's server answers at all; an auth error still means it is up."""
    url = GOOGLE_MODELS if settings.llm_provider == "google" else f"{settings.llm_base_url.rstrip('/')}/models"
    try:
        async with httpx.AsyncClient(timeout=4.0) as client:
            return (await client.get(url)).status_code < 500
    except (httpx.HTTPError, OSError):
        return False


def _own_host(node: str) -> bool:
    target = docker.docker_nodes().get(node, "")
    return node == "ctl" or target.startswith("unix://")


def _call(action: str, args: dict) -> dict:
    return {"id": uuid.uuid4().hex, "name": action, "args": args}


async def _do(policy: Policy, step: FallbackStep, soc: float) -> None:
    args = dict(step.args)
    call = _call(step.action, args)
    node = args.get("node")
    refusal = ""
    if step.action == "power_off_node":
        refusal = "power_off_node needs the relay board, which is not wired yet"
    elif node and _own_host(node):
        refusal = f"`{node}` runs the agent itself"
    elif (verdict := decide(policy, step.action, _target(call)))[0] == "refuse":
        refusal = verdict[2]  # a rule in observe outranks the standing approval
    if refusal:
        logger.warning("fallback: skipped %s %s: %s", step.action, args, refusal)
        record(THREAD, call, "refused", policy.mode, refusal)
        return
    record(THREAD, call, "started", policy.mode, f"charge {soc:.0%} is below {step.below_soc:.0%}, on battery with the model unreachable")
    try:
        if step.action == "shed_load":
            changed, skipped = await shed(args["criticality"], pause=True)
            _undo.append(("restore_load", {"criticality": args["criticality"], "containers": changed}))
            detail = f"paused {', '.join(changed) or 'nothing'}" + (f"; skipped {'; '.join(skipped)}" if skipped else "")
        else:
            old = await power_cap(node, args["level"])
            _undo.append(("set_node_power_cap", {"node": node, "level": "full" if args["level"] == "low" else "low"}))
            detail = f"{node} set to {args['level']} (was: {old})"
    except Exception as exc:  # noqa: BLE001 - logged, and the next step still runs
        logger.warning("fallback: %s %s failed: %s", step.action, args, exc)
        record(THREAD, call, "failed", policy.mode, str(exc))
        return
    logger.warning("fallback: %s %s: %s", step.action, args, detail)
    record(THREAD, call, "done", policy.mode, detail)


async def _undo_all(policy: Policy) -> None:
    while _undo:
        action, args = _undo.pop()
        call = _call(action, args)
        record(THREAD, call, "started", policy.mode, "mains is back")
        try:
            if action == "restore_load":
                changed, skipped = await shed(args["criticality"], pause=False, only=set(args["containers"]))
                detail = f"resumed {', '.join(changed) or 'nothing'}" + (f"; skipped {'; '.join(skipped)}" if skipped else "")
            else:
                detail = f"{args['node']} set to {args['level']} (was: {await power_cap(args['node'], args['level'])})"
        except Exception as exc:  # noqa: BLE001 - logged, and the rest are still undone
            logger.warning("fallback: undo %s %s failed: %s", action, args, exc)
            record(THREAD, call, "failed", policy.mode, str(exc))
            continue
        logger.warning("fallback: undo %s: %s", action, detail)
        record(THREAD, call, "done", policy.mode, detail)


async def step(state: dict, policy: Policy) -> None:
    """One check against the power service's ``/state``."""
    global _failures
    mains, soc = state["mains"], state["battery"]["soc"]
    if mains["up"]:
        if mains["for_sec"] >= policy.ride_through_sec:
            await _undo_all(policy)
            _failures = 0
            _fired.clear()
        return
    if mains["for_sec"] <= policy.ride_through_sec or policy.mode == "observe" or not policy.fallback:
        return
    _failures = 0 if await model_reachable() else _failures + 1
    if _failures < 2:
        return
    for i, s in enumerate(policy.fallback):
        if i not in _fired and soc < s.below_soc:
            _fired.add(i)
            await _do(policy, s, soc)


_last_error = ""


async def tick() -> None:
    """The monitor's 5 s check; never raises, so the loop keeps running. Logs a failure once, not every 5 s."""
    global _last_error
    try:
        await step(await power_json("/state"), load_policy())
        _last_error = ""
    except Exception as exc:  # noqa: BLE001
        if str(exc) != _last_error:
            logger.warning("power fallback check failed: %s", exc)
        _last_error = str(exc)
