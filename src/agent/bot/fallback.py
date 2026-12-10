"""The safe default while the model is unreachable in an outage (power plan, section 5).

An outage may take the campus link or the model's own server down with it. While mains has
been off for longer than the policy's ``ride_through_sec`` and the model's endpoint has failed
two checks in a row, the bot runs the policy's ``[[power.fallback]]`` steps as the charge falls
below each threshold, each once per outage, and logs them to the audit log under thread
``fallback``. Once mains has been back for ``ride_through_sec``, it undoes its own steps in
reverse; an undo that fails stays queued and is tried again at every check until it works.

The fallback does only what the policy lets run without a person: a step runs only where the
verdict for its target is ``run``, since nobody can approve while the model is down. Listing a
step doesn't override observe, recommend or a protecting rule. No step touches the agent's own
host (``ctl``). The undo runs in any mode: it only puts back what the fallback itself changed.

What has fired and what is left to undo are kept in ``fallback.json`` beside the database, so
a bot restart mid-outage (every auto-deploy) neither runs a step again nor loses an undo.
"""

import json
import logging
import os
import uuid
from collections.abc import Callable
from pathlib import Path

import httpx2 as httpx

import agent.policy
from agent.config.settings import settings
from agent.policy import FallbackStep, Policy, _target, decide, load_policy, record
from agent.tools.actions import own_host, power_cap, resume, shed
from agent.tools.power import power_json

logger = logging.getLogger(__name__)

THREAD = "fallback"
GOOGLE_MODELS = "https://generativelanguage.googleapis.com/v1beta/models"

_failures = 0  # failed model checks in a row; a restart only delays the next step by two checks


def _path() -> Path:
    return agent.policy.DB_PATH.with_name("fallback.json")


def _load() -> dict:
    """``{"fired": [step key], "undo": [{"id", "action", "args"}]}``; a missing file is a clean start."""
    try:
        return json.loads(_path().read_text())
    except FileNotFoundError:
        return {"fired": [], "undo": []}


def _save(state: dict) -> None:
    path = _path()
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state, indent=1))
    os.replace(tmp, path)  # atomic: a crash leaves the old file or the new one, never half


def _key(step: FallbackStep) -> str:
    """A step's identity, so editing policy.toml mid-outage can't run one twice or skip one."""
    args = ", ".join(f"{k}={v}" for k, v in sorted(step.args))
    return f"{step.action}({args}) below {step.below_soc:g}"


async def model_reachable() -> bool:
    """True when the model's server answers at all; an auth error still means it is up."""
    url = GOOGLE_MODELS if settings.llm_provider == "google" else f"{settings.llm_base_url.rstrip('/')}/models"
    try:
        async with httpx.AsyncClient(timeout=4.0) as client:
            return (await client.get(url)).status_code < 500
    except (httpx.HTTPError, OSError):
        return False


def _call(action: str, args: dict, call_id: str = "") -> dict:
    return {"id": call_id or uuid.uuid4().hex, "name": action, "args": args}


async def _do(policy: Policy, step: FallbackStep, soc: float, state: dict) -> None:
    args = dict(step.args)
    call = _call(step.action, args)
    node = args.get("node")
    refusal = ""
    if step.action == "power_off_node":
        refusal = "power_off_node needs the relay board, which is not wired yet"
    elif node and own_host(node):
        refusal = f"`{node}` runs the agent itself"
    elif (verdict := decide(policy, step.action, _target(call)))[0] != "run":
        refusal = f"{verdict[2]}; the fallback does only what runs without a person"
    if refusal:
        logger.warning("fallback: skipped %s %s: %s", step.action, args, refusal)
        record(THREAD, call, "refused", policy.mode, refusal)
        return
    record(THREAD, call, "started", policy.mode, f"charge {soc:.0%} is below {step.below_soc:.0%}, on battery with the model unreachable")
    try:
        if step.action == "shed_load":
            changed, skipped = await shed(args["criticality"], pause=True)
            undo = {"criticality": args["criticality"], "containers": changed}
            detail = f"paused {', '.join(changed) or 'nothing'}" + (f"; skipped {'; '.join(skipped)}" if skipped else "")
        else:
            # Queued before the call: a timed-out SSH may still have capped the node.
            state["undo"].append({"id": uuid.uuid4().hex, "action": "set_node_power_cap",
                                  "args": {"node": node, "level": "full" if args["level"] == "low" else "low"}})
            _save(state)
            undo = None
            detail = f"{node} set to {args['level']} (was: {await power_cap(node, args['level'])})"
    except Exception as exc:  # noqa: BLE001 - logged, and the next step still runs
        logger.warning("fallback: %s %s failed: %s", step.action, args, exc)
        record(THREAD, call, "failed", policy.mode, str(exc))
        return
    if undo and undo["containers"]:
        state["undo"].append({"id": uuid.uuid4().hex, "action": "restore_load", "args": undo})
        _save(state)
    logger.warning("fallback: %s %s: %s", step.action, args, detail)
    record(THREAD, call, "done", policy.mode, detail)


async def _undo(policy: Policy, entry: dict) -> bool:
    """Try one undo; True once it is done. A partly failed restore keeps only what is left."""
    action, args = entry["action"], entry["args"]
    call = _call(action, args, entry["id"])  # one id per undo: the audit keeps its first failure and its done
    record(THREAD, call, "started", policy.mode, "mains is back")
    try:
        if action == "restore_load":
            left = await resume(args["containers"])
            if left:
                args["containers"] = list(left)
                raise RuntimeError("; ".join(f"`{n}`: {why}" for n, why in left.items()))
            detail = f"resumed {', '.join(entry['args']['containers'])}"
        else:
            detail = f"{args['node']} set to {args['level']} (was: {await power_cap(args['node'], args['level'])})"
    except Exception as exc:  # noqa: BLE001 - stays queued for the next check
        logger.warning("fallback: undo %s %s failed, will retry: %s", action, args, exc)
        record(THREAD, call, "failed", policy.mode, str(exc))
        return False
    logger.warning("fallback: undo %s: %s", action, detail)
    record(THREAD, call, "done", policy.mode, detail)
    return True


async def step(power: dict, policy_now: Callable[[], Policy] = load_policy) -> None:
    """One check against the power service's ``/state``."""
    global _failures
    policy = policy_now()
    mains, soc = power["mains"], power["battery"]["soc"]
    state = _load()
    if mains["up"]:
        if mains["for_sec"] >= policy.ride_through_sec:
            _failures = 0
            if state["fired"] or state["undo"]:
                left = [e for e in reversed(state["undo"]) if not await _undo(policy, e)]
                _save({"fired": [], "undo": left[::-1]})
        return
    if mains["for_sec"] <= policy.ride_through_sec or policy.mode == "observe" or not policy.fallback:
        return
    _failures = 0 if await model_reachable() else _failures + 1
    if _failures < 2:
        return
    for s in policy.fallback:
        if _key(s) not in state["fired"] and soc < s.below_soc:
            # Read again before each step: a stop (observe) mid-check stops the steps left.
            if (current := policy_now()).mode == "observe":
                return
            state["fired"].append(_key(s))
            _save(state)  # before acting: a crash mid-step must not run it again
            await _do(current, s, soc, state)


_last_error = ""


async def tick() -> None:
    """The monitor's 5 s check; never raises, so the loop keeps running. Logs a failure once, not every 5 s."""
    global _last_error
    try:
        await step(await power_json("/state"))
        _last_error = ""
    except Exception as exc:  # noqa: BLE001
        if str(exc) != _last_error:
            logger.warning("power fallback check failed: %s", exc)
        _last_error = str(exc)
