"""The safe default while the agent cannot act in an outage (power plan, section 5).

An outage may take the campus link or the model's own server down with it. The agent is as absent
when its key is refused, when it is halted, or when it has spent its model calls for the hour
(``agent_down``). While mains has been off for longer than the policy's ``ride_through_sec`` and the
agent has been found down two checks in a row, the API's tick runs the policy's ``[[power.fallback]]`` steps as the charge falls
below each threshold, each once per outage, and logs them to the audit log under thread
``fallback``. Once mains has been back for ``ride_through_sec``, it undoes its own steps in
reverse; an undo that fails stays queued and is tried again at every check until it works.
An undo that works is added to the outcome of the recent incident run on each target it put back.

The fallback does only what the policy lets run without a person: a step runs only where the
verdict for its target is ``run``, since it cannot ask anyone. Listing a
step doesn't override observe, recommend or a protecting rule. No step touches the agent's own
host (``ctl``). The undo runs in any mode: it only puts back what the fallback itself changed.
The halt does not stop it, but stands in for the agent it stopped: to stop every action, set observe.

It is a ``StateGraph`` with no model, checkpointed by the agent's own saver on the thread
``fallback``. Its state is the steps fired this outage and the undos still owed. Each step is
marked fired in one node and run in the next, so a restart mid-outage (every auto-deploy)
neither runs a step again nor loses an undo: a run cut off mid-step is not continued, and the
next check starts from the last checkpoint.
"""

import json
import logging
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import TypedDict

import httpx2 as httpx
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command

from agent import traces
from agent.config.settings import SERVICE, settings
from agent.memory import checkpointer, thread_config
from agent.policy import FallbackStep, Policy, _target, decide, load_policy, model_blocked, record
from agent.tools.actions import own_host, power_cap, resume, shed
from agent.tools.power import power_json

logger = logging.getLogger(__name__)

THREAD = "fallback"
GOOGLE_MODELS = "https://generativelanguage.googleapis.com/v1beta/models"

_failures = 0  # checks in a row that found the agent down; a restart only delays the next step by two checks


class State(TypedDict, total=False):
    power: dict  # the power service's /state this check acts on
    fired: list[str]  # the keys of the steps run this outage
    undo: list[dict]  # {"id", "action", "args"} to put back once mains is back, oldest first
    pending: dict | None  # the step marked fired and not yet run: {"call", "mode"}
    why: str  # what keeps the agent from acting (``agent_down``), for the audit log


def _key(step: FallbackStep) -> str:
    """A step's identity, so editing policy.toml mid-outage can't run one twice or skip one."""
    args = ", ".join(f"{k}={v}" for k, v in sorted(step.args))
    return f"{step.action}({args}) below {step.below_soc:g}"


async def model_reachable() -> bool:
    """True when the model's server answers and takes the agent's key. A server with no ``/models`` still answers."""
    if settings.llm_provider == "google":
        url, headers = GOOGLE_MODELS, {"x-goog-api-key": settings.google_api_key}
    else:
        url, headers = f"{settings.llm_base_url.rstrip('/')}/models", {"Authorization": f"Bearer {settings.llm_api_key}"}
    try:
        async with httpx.AsyncClient(timeout=4.0) as client:
            status = (await client.get(url, headers=headers)).status_code
    except (httpx.HTTPError, OSError):
        return False
    return status < 500 and status not in (400, 401, 403)  # Google answers 400 to a key it does not know


async def agent_down() -> str:
    """Why no run of the agent could act on this outage now, or "" when one could."""
    if rule := model_blocked():
        return "the agent halted" if rule == "halt" else "the agent out of model calls for the hour"
    if not await model_reachable():
        return "the model unreachable or refusing the agent's key"
    return "the model failing every call" if traces.model_failing() else ""


def _call(action: str, args: dict, call_id: str = "") -> dict:
    return {"id": call_id or uuid.uuid4().hex, "name": action, "args": args}


def _refusal(policy: Policy, step: FallbackStep, call: dict) -> str:
    """Why the fallback may not run this step, or ""."""
    node = call["args"].get("node")
    if step.action == "power_off_node":
        return "power_off_node needs the relay board, which is not wired yet"
    if node and own_host(node):
        return f"`{node}` runs the agent itself"
    if (verdict := decide(policy, step.action, _target(call)))[0] != "run":
        return f"{verdict[2]}; the fallback does only what runs without a person"
    return ""


async def _undo(mode: str, entry: dict) -> bool:
    """Try one undo; True once it is done. A partly failed restore keeps only what is left."""
    action, args = entry["action"], entry["args"]
    call = _call(action, args, entry["id"])  # one id per undo: the audit keeps its first failure and its done
    record(THREAD, call, "started", mode, "mains is back", actor=SERVICE)
    try:
        if action == "restore_load":
            left = await resume(args["containers"])
            for name in args["containers"]:  # each as it comes back: a partial restore keeps only the rest
                if name not in left:
                    traces.incident_outcome(name, f"undone by the outage fallback: resumed {name}")
            if left:
                args["containers"] = list(left)
                raise RuntimeError("; ".join(f"`{n}`: {why}" for n, why in left.items()))
            detail = f"resumed {', '.join(entry['args']['containers'])}"
        else:
            detail = f"{args['node']} set to {args['level']} (was: {await power_cap(args['node'], args['level'])})"
            traces.incident_outcome(args["node"], f"undone by the outage fallback: {detail}")
    except Exception as exc:  # noqa: BLE001 - stays queued for the next check
        logger.warning("fallback: undo %s %s failed, will retry: %s", action, args, exc)
        record(THREAD, call, "failed", mode, str(exc), actor=SERVICE)
        return False
    logger.warning("fallback: undo %s: %s", action, detail)
    record(THREAD, call, "done", mode, detail, actor=SERVICE)
    return True


def _graph(policy_now: Callable[[], Policy]) -> StateGraph:
    async def check(state: State) -> Command:
        """Undo once mains is back, or count a check that found the agent down and go for the next step.
        ``step`` runs the graph only for a reading past the ride-through that may need one of them."""
        global _failures
        if state["power"]["mains"]["up"]:
            return Command(goto="restore")
        why = await agent_down()
        _failures = _failures + 1 if why else 0
        return Command(goto="pick" if _failures >= 2 else END, update={"why": why})

    def pick(state: State) -> Command:
        """Mark the next due step fired, before it runs: a crash mid-step must not run it again."""
        # Read again before each step: a stop (observe) mid-check stops the steps left.
        policy, soc = policy_now(), state["power"]["battery"]["soc"]
        fired = state.get("fired", [])
        due = next((s for s in policy.fallback if _key(s) not in fired and soc < s.below_soc), None)
        if policy.mode == "observe" or due is None:
            return Command(goto=END, update={"pending": None})
        fired = [*fired, _key(due)]
        args = dict(due.args)
        call = _call(due.action, args)
        if refusal := _refusal(policy, due, call):
            logger.warning("fallback: skipped %s %s: %s", due.action, args, refusal)
            record(THREAD, call, "refused", policy.mode, refusal, actor=SERVICE)
            return Command(goto="pick", update={"fired": fired, "pending": None})
        record(THREAD, call, "started", policy.mode,
               f"charge {soc:.0%} is below {due.below_soc:.0%}, on battery with {state['why']}", actor=SERVICE)
        undo = state.get("undo", [])
        if due.action == "set_node_power_cap":
            # Queued before the call: a timed-out SSH may still have capped the node.
            undo = [*undo, {"id": uuid.uuid4().hex, "action": "set_node_power_cap",
                            "args": {"node": args["node"], "level": "full" if args["level"] == "low" else "low"}}]
        return Command(goto="act", update={"fired": fired, "undo": undo, "pending": {"call": call, "mode": policy.mode}})

    async def act(state: State) -> Command:
        """Run the step ``pick`` marked, and queue the undo of what it changed."""
        call, mode = state["pending"]["call"], state["pending"]["mode"]
        args, undo = call["args"], state.get("undo", [])
        try:
            if call["name"] == "shed_load":
                changed, skipped = await shed(args["criticality"], pause=True)
                if changed:
                    undo = [*undo, {"id": uuid.uuid4().hex, "action": "restore_load",
                                    "args": {"criticality": args["criticality"], "containers": changed}}]
                detail = f"paused {', '.join(changed) or 'nothing'}" + (f"; skipped {'; '.join(skipped)}" if skipped else "")
            else:
                detail = f"{args['node']} set to {args['level']} (was: {await power_cap(args['node'], args['level'])})"
        except Exception as exc:  # noqa: BLE001 - logged, and the next step still runs
            logger.warning("fallback: %s %s failed: %s", call["name"], args, exc)
            record(THREAD, call, "failed", mode, str(exc), actor=SERVICE)
            return Command(goto="pick", update={"pending": None})
        logger.warning("fallback: %s %s: %s", call["name"], args, detail)
        record(THREAD, call, "done", mode, detail, actor=SERVICE)
        return Command(goto="pick", update={"undo": undo, "pending": None})

    async def restore(state: State) -> dict:
        """Undo in reverse; what fails stays queued for the next check."""
        mode = policy_now().mode
        owed = [{**e, "args": dict(e["args"])} for e in reversed(state.get("undo", []))]  # _undo trims a partial restore
        left = [e for e in owed if not await _undo(mode, e)]
        return {"fired": [], "undo": left[::-1]}

    graph = StateGraph(State)
    graph.add_node("check", check, destinations=("restore", "pick", END))
    graph.add_node("pick", pick, destinations=("act", "pick", END))
    graph.add_node("act", act, destinations=("pick",))
    graph.add_node("restore", restore)
    graph.add_edge(START, "check")
    graph.add_edge("restore", END)
    return graph


async def owed() -> State:
    """The steps fired this outage and the undos still owed, from the last checkpoint."""
    graph = _graph(load_policy).compile(checkpointer=await checkpointer())
    return (await graph.aget_state(thread_config(THREAD))).values


async def migrate(path: Path) -> None:
    """Carry what the fallback kept in ``fallback.json`` before it was a graph (the steps fired, the undos owed)
    into the graph's state, once, at startup; the file is then renamed ``fallback.json.migrated``."""
    if not path.exists():
        return
    old = json.loads(path.read_text())
    graph = _graph(load_policy).compile(checkpointer=await checkpointer())
    config, now = thread_config(THREAD), await owed()
    fired = now.get("fired", [])
    state = {"fired": [*fired, *(k for k in old.get("fired", []) if k not in fired)],
             "undo": [*now.get("undo", []), *old.get("undo", [])]}
    # As the last node's write: the next check starts a run of its own, as after any check.
    await graph.aupdate_state(config, state, as_node="restore")
    path.rename(path.with_name(path.name + ".migrated"))
    logger.warning("fallback: carried %d fired step(s) and %d undo(s) over from %s",
                   len(old.get("fired", [])), len(old.get("undo", [])), path.name)


async def step(power: dict, policy_now: Callable[[], Policy] = load_policy) -> None:
    """One check against the power service's ``/state``: one run of the graph on the thread ``fallback``,
    when the reading may call for a step or an undo. A quiet reading writes no checkpoint: at one
    check every 5 s, three checkpoints each would grow ``memory.db`` for good."""
    global _failures
    # ponytail: compiled per check (every 5 s, a few ms); cache it if that ever shows up in a profile
    graph = _graph(policy_now).compile(checkpointer=await checkpointer())
    config, policy, mains = thread_config(THREAD), policy_now(), power["mains"]
    if mains["up"]:
        if mains["for_sec"] < policy.ride_through_sec:
            return
        _failures = 0
        owed = (await graph.aget_state(config)).values
        if not (owed.get("fired") or owed.get("undo")):
            return
    elif mains["for_sec"] <= policy.ride_through_sec or policy.mode == "observe" or not policy.fallback:
        return
    await graph.ainvoke({"power": power}, config)


_last_error = ""


async def tick() -> dict | None:
    """The runtime's 5 s check, and the reading it made; never raises, so the tick keeps running. Logs a failure
    once, not every 5 s."""
    global _last_error
    power = None
    try:
        power = await power_json("/state")
        await step(power)
        _last_error = ""
    except Exception as exc:  # noqa: BLE001
        if str(exc) != _last_error:
            logger.warning("power fallback check failed: %s", exc)
        _last_error = str(exc)
    return power
