"""Whether an action worked, checked after its run has ended, and undone if it did not.

The gate (``agent.policy``) stores each action that changed something; the runtime's poll calls ``check``.
No model is asked: an action worked when what it changed still holds and, on an incident's thread, the
target the incident is about is up again. If not, a reversible action is undone when the policy lets the
undo run without a person, an alert goes out, and the agent is told, so it can diagnose again.
"""

import json
import logging
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

from agent import inbox, outbox, policy, traces
from agent.config.settings import DB_PATH, SERVICE, settings
from agent.tools import actions, docker

logger = logging.getLogger(__name__)

SETTLE = timedelta(seconds=60)  # nothing counts as working before this: a crash loop looks up for a moment
FAIL_AFTER = timedelta(minutes=5)
UNDO_AFTER = timedelta(minutes=10)  # longer for an undo: a rule over a 5-minute window is slow to clear


@contextmanager
def _db():
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS checks (thread_id TEXT NOT NULL, call_id TEXT NOT NULL, run_id TEXT NOT NULL, "
            "at TEXT NOT NULL, action TEXT NOT NULL, args TEXT NOT NULL, target TEXT NOT NULL, did TEXT NOT NULL, "
            "PRIMARY KEY (thread_id, call_id))"
        )
        with conn:
            yield conn
    finally:
        conn.close()


def _capped(call: dict, target: str) -> bool:
    """Whether the node was already at this level by the agent's last cap, so undoing this one would lift that one."""
    rows = [r for r in policy.audit_log() if r["event"] in ("done", "undone") and r["action"] == call["name"]
            and r["target"] == target and r["call_id"] != call["id"]]
    return bool(rows) and json.loads(rows[-1]["args"]).get("level") == call["args"].get("level")


def watch(thread: str, run_id: str, call: dict, target: str, did: dict) -> None:
    """Store an action that just changed something. Never raises: the action has happened."""
    try:
        if call["name"] == "set_node_power_cap" and _capped(call, target):
            did = {**did, "undo": None}
        with _db() as db:
            db.execute("INSERT OR REPLACE INTO checks VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                       (thread, call["id"], run_id, datetime.now(UTC).isoformat(timespec="seconds"), call["name"],
                        json.dumps(call["args"]), target, json.dumps(did)))
    except sqlite3.Error:
        logger.exception("could not store the check of %s on %s", call["name"], target)


async def _holds(did: dict) -> tuple[bool, str]:
    """Whether what the action left is still so, and if not, what is there instead."""
    if not did.get("names"):  # a power cap: only its helper knows the level, and reading it sets it
        return True, ""
    by_node, wrong = await actions.by_node(), []
    for name in did["names"]:
        containers = by_node.get(None if None in by_node else name.partition("/")[0])
        c = next((c for c in containers or [] if docker.container_name(c) == name), None)
        if containers is None:
            wrong.append(f"`{name}` could not be checked, its node can't be reached")
        elif c is None:
            wrong.append(f"`{name}` is gone")
        elif "cpus" in did:
            now = ((await actions._call(c, "GET", f"/containers/{c['Id']}/json")).get("HostConfig") or {}).get("NanoCpus")
            if (now or 0) != int(did["cpus"] * 1e9):
                wrong.append(f"`{name}` has another CPU limit now")
        elif did["state"] == "running" and "(unhealthy)" in (c.get("Status") or ""):
            wrong.append(f"`{name}` is running but unhealthy")
        elif (c.get("State") == "running") != (did["state"] == "running") or (
            did["state"] == "paused" and c.get("State") != "paused"
        ):
            wrong.append(f"`{name}` is {c.get('State')}, not {did['state']}")
    return not wrong, "; ".join(wrong)


def _incident(row: dict, now: datetime) -> dict | None:
    """The last transition of the target the action was to bring back: one still down, if any is. None on a thread that
    is not an incident, and for mains, which no action of the agent brings back."""
    if row["thread_id"] == policy.MAINS:
        return None
    last = policy.last_transitions(row["thread_id"], now, row["target"])
    return next((e for e in last if e["state"] == "down"), last[-1] if last else None)


async def _undo(row: dict, did: dict) -> str:
    """Undo the action if the policy lets that run without a person. What happened, for the alert and the agent."""
    name, args = did["undo"]
    call = {"id": row["call_id"], "name": name, "args": args}
    how = f"`{name}` with {', '.join(f'{k}={v}' for k, v in args.items())}"
    if policy.halted():
        return f"It was left in place, because the agent is halted. Undo it with {how}."
    decision, mode, reason = policy.verdict(call)
    if decision != "run":
        return f"It was left in place, because undoing it needs a person: {reason}. Undo it with {how}."
    try:
        if did.get("state") == "paused":  # exactly the ones it paused, not every one of the class
            left = await actions.resume(did["names"])
            if name == "include_node":
                actions.forget_excluded(args["node"], [n for n in did["names"] if n not in left])
            if left:
                raise RuntimeError("; ".join(f"{n}: {why}" for n, why in left.items()))
        elif name == "set_node_power_cap":
            await actions.power_cap(args["node"], args["level"])
        else:
            result = await actions.set_cpu_limit.ainvoke(args)
            if not result.startswith("Set "):
                raise RuntimeError(result)
    except Exception as exc:  # noqa: BLE001 - told to a person instead
        policy.record(row["thread_id"], call, "undo_failed", mode, str(exc), actor=SERVICE)
        return f"Undoing it failed ({exc}), so it is still in place. Undo it with {how}."
    policy.record(row["thread_id"], call, "undone", mode, "the action did not fix the incident", actor=SERVICE)
    return f"It was undone with {how}."


async def _check(row: dict, now: datetime) -> tuple[str, str] | None:
    did, age = json.loads(row["did"]), now - datetime.fromisoformat(row["at"])
    if age < timedelta(0):  # the clock stepped back (no RTC on the Pis): wait from now
        with _db() as db:
            db.execute("UPDATE checks SET at = ? WHERE thread_id = ? AND call_id = ?",
                       (now.isoformat(timespec="seconds"), row["thread_id"], row["call_id"]))
        return None
    if age < SETTLE:
        return None
    holds, why = await _holds(did)
    event = _incident(row, now)
    down = event is not None and event["state"] == "down"
    undo = holds and down and did.get("undo")
    if (not holds or down) and age < (UNDO_AFTER if undo else FAIL_AFTER):
        return None
    call = {"id": row["call_id"], "name": row["action"], "args": json.loads(row["args"])}
    what, follow_up = f"`{row['action']}` on `{row['target']}`", None
    if holds and not down:
        text = f"worked: {what}" + (f", and `{event['target']}` is up" if event else "")
        policy.record(row["thread_id"], call, "verified", detail=text, actor=SERVICE)
    else:
        evidence = "; ".join(filter(None, [why, down and f"`{event['target']}` is still down"]))
        if undo:
            undone = await _undo(row, did)
        elif did.get("undo"):
            undone = "There was nothing to undo: it is no longer as the action left it."
        else:
            undone = "It cannot be undone."
        text = f"did not work: {what} ({evidence}). {undone}"
        policy.record(row["thread_id"], call, "no_effect", detail=text, actor=SERVICE)
        if settings.discord_alert_channel_id:
            outbox.put(settings.discord_alert_channel_id, f"{what} {text.removeprefix(f'did not work: {what} ')}",
                       title="Fix did not work", severity="critical")
        if row["thread_id"].startswith("incident:"):
            follow_up = (row["thread_id"], (
                f"Your {what} at {row['at'][11:16]} UTC did not work: {evidence}. {undone}\n\n"
                "Diagnose again from what the logs and metrics show now. Do not take the same action again. If it was "
                "left in place and does no good, call the undo above. If you find no fix, say plainly that a person "
                "is needed and what they should check first."))
    traces.outcome(row["run_id"], text)
    with inbox.transaction() as db:  # last: a crash before here checks it again, and an undo done twice changes nothing
        if follow_up and settings.discord_incident_channel_id:
            inbox.put(row["thread_id"], "incident", follow_up[1], key=f"check:{row['thread_id']}:{row['call_id']}", conn=db)
        db.execute("DELETE FROM checks WHERE thread_id = ? AND call_id = ?", (row["thread_id"], row["call_id"]))
    return follow_up


async def check(now: datetime | None = None) -> list[tuple[str, str]]:
    """Settle every action that can be judged by now: ``(thread, message)`` for each incident run now in the inbox."""
    now = now or datetime.now(UTC)
    with _db() as db:
        db.row_factory = sqlite3.Row
        rows = [dict(r) for r in db.execute("SELECT * FROM checks ORDER BY at, rowid")]
    out = []
    for row in rows:
        try:
            if follow_up := await _check(row, now):
                out.append(follow_up)
        except Exception:  # noqa: BLE001 - one check failing leaves the others, and is tried at the next poll
            logger.exception("could not check %s on %s", row["action"], row["target"])
    return out
