"""The operating policy: which autonomy mode applies to each action, enforced in code.

The operator writes the policy in ``policy.toml`` (``POLICY_FILE``). Every call to an
acting tool passes through ``PolicyMiddleware``, which runs it, holds it for the
operator's approval, or refuses it, whatever the model asked for, and writes each
step to the audit log. A missing or invalid policy file means observe-only.
"""

import asyncio
import fnmatch
import functools
import json
import logging
import re
import sqlite3
import time
import tomllib
import uuid
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from langchain.agents.middleware import HumanInTheLoopMiddleware, before_model
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.config import get_config

from agent import inbox, traces
from agent.config.settings import AGENT_ID, DB_PATH, POLICY_PATH, SERVICE, settings
from agent.diagnose import diagnose, fits
from agent.memory import short_thread_id
from agent.scrub import scrub
from agent.tools.actions import ACTIONS, APPROVAL_ONLY, CALL
from agent.tools.network import NETWORK_TOOLS
from agent.watchlist.repository import events_since

logger = logging.getLogger(__name__)

# Lowest to highest. The operator's mode caps every rule.
MODES = ("observe", "recommend", "confirm", "self-heal")

# What `max_actions_per_incident` counts over: this long, or since the thread's incident began if that is
# sooner. A target that was up for INCIDENT_GAP before it went down again is a new incident; one that keeps
# failing right after each fix is the same one, so a crash loop does not earn new actions.
ACTION_WINDOW = timedelta(hours=6)
INCIDENT_GAP = timedelta(minutes=30)
# Putting back what was paused is never counted or held back by the limit (a limit of 0 still stops it).
UNCOUNTED = ("restore_load", "unpause_container", "include_node")
MAINS = "incident:mains"  # the runs of a power cut: its cause is known, and the policy names the steps


@dataclass(frozen=True)
class Rule:
    action: str
    target: str
    mode: str


@dataclass(frozen=True)
class FallbackStep:
    """A ``[[power.fallback]]`` step: run ``action`` with ``args`` once charge falls below ``below_soc``."""

    below_soc: float
    action: str
    args: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class Policy:
    mode: str = "observe"
    max_actions_per_incident: int = 0
    rules: tuple[Rule, ...] = ()
    # [power]: mains gaps shorter than this are a generator cutover. The agent is told which steps are due
    # (monitor.power_events); while the model is unreachable agent/bot/fallback.py runs them.
    ride_through_sec: int = 30
    fallback: tuple[FallbackStep, ...] = ()

    def mode_for(self, action: str, target: str) -> tuple[str, bool]:
        """The mode for ``action`` on ``target``, and whether the matching rule names the action itself.

        The first matching rule wins, capped at the operator's mode; with no match, the operator's mode.
        """
        for rule in self.rules:
            if fnmatch.fnmatchcase(action, rule.action) and fnmatch.fnmatchcase(target, rule.target):
                return min(rule.mode, self.mode, key=MODES.index), rule.action == action
        return self.mode, False


OBSERVE = Policy()


def _mode(value) -> str:
    if value not in MODES:
        raise ValueError(f"unknown mode {value!r}; use one of {', '.join(MODES)}")
    return value


def _keys(table, allowed: set[str], where: str) -> dict:
    if not isinstance(table, dict):
        raise ValueError(f"{where} must be a table")  # noqa: TRY004 - one error type for any malformed policy
    if extra := set(table) - allowed:
        raise ValueError(f"unknown key(s) in {where}: {', '.join(sorted(extra))}")
    return table


# What each fallback step names, and the values it may take (None: any non-empty string).
_FALLBACK = {
    "shed_load": {"criticality": ("sheddable", "deferrable")},
    "set_node_power_cap": {"node": None, "level": ("low", "full")},
    "power_off_node": {"node": None},
}


def _power(table) -> tuple[int, tuple[FallbackStep, ...]]:
    table = _keys(table, {"ride_through_sec", "fallback"}, "[power]")
    ride = table.get("ride_through_sec", 30)
    if not isinstance(ride, int) or isinstance(ride, bool) or ride < 0:
        raise ValueError("power.ride_through_sec must be a whole number of seconds, 0 or more")
    steps = table.get("fallback", [])
    if not isinstance(steps, list):
        raise ValueError("power.fallback must be [[power.fallback]] tables")  # noqa: TRY004 - one error type for any malformed policy
    out = []
    for i, raw in enumerate(steps, 1):
        where = f"power.fallback step {i}"
        action = raw.get("action") if isinstance(raw, dict) else None
        if action not in _FALLBACK:
            raise ValueError(f"{where}: action must be one of {', '.join(_FALLBACK)}")
        raw = _keys(raw, {"below_soc", "action", *_FALLBACK[action]}, where)
        soc = raw.get("below_soc")
        if isinstance(soc, bool) or not isinstance(soc, int | float) or not 0 < soc <= 1:
            raise ValueError(f"{where}: below_soc must be a charge between 0 and 1")
        for key, allowed in _FALLBACK[action].items():
            value = raw.get(key)
            if not (isinstance(value, str) and value) or (allowed and value not in allowed):
                raise ValueError(f"{where}: {key} must be " + (" or ".join(allowed) if allowed else "a name"))
        out.append(FallbackStep(float(soc), action, tuple((k, raw[k]) for k in _FALLBACK[action])))
    return ride, tuple(out)


def parse_policy(text: str) -> Policy:
    """A policy from TOML text; ValueError on anything malformed, so a typo never widens it."""
    data = _keys(tomllib.loads(text), {"mode", "max_actions_per_incident", "rule", "power"}, "the policy")
    limit = data.get("max_actions_per_incident", 3)
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 0:
        raise ValueError("max_actions_per_incident must be a whole number, 0 or more")
    rules = []
    for i, raw in enumerate(data.get("rule", []), 1):
        raw = _keys(raw, {"action", "target", "mode"}, f"rule {i}")
        if "mode" not in raw:
            raise ValueError(f"rule {i} has no mode")
        action, target = raw.get("action", "*"), raw.get("target", "*")
        if not (isinstance(action, str) and isinstance(target, str)):
            raise ValueError(f"rule {i}: action and target must be strings")  # noqa: TRY004 - one error type for any malformed policy
        rules.append(Rule(action, target, _mode(raw["mode"])))
    return Policy(_mode(data.get("mode", "observe")), limit, tuple(rules), *_power(data.get("power", {})))


def load_policy(path: Path | None = None) -> Policy:
    """The policy on disk, read at every check so that a change of mode takes effect at once."""
    path = path or POLICY_PATH
    try:
        return parse_policy(path.read_text())
    except FileNotFoundError:
        return OBSERVE
    except (OSError, ValueError) as exc:
        logger.error("policy %s is invalid, so no action may run: %s", path, exc)
        return OBSERVE


# The operator's `mode = "..."`; TOML puts every top-level key before the first table, here a [[rule]].
_MODE_LINE = re.compile(r"""^([ \t]*mode[ \t]*=[ \t]*)("[^"\n]*"|'[^'\n]*')""", re.MULTILINE)
_FIRST_TABLE = re.compile(r"^[ \t]*\[", re.MULTILINE)


def set_mode(new: str, path: Path | None = None, by: str | None = None) -> Policy:
    """Set the operator's mode in the policy file, change nothing else, and log the change (and ``by`` whom).

    Only the top-level ``mode`` line is rewritten (added at the top if there is none). A file that does not parse is refused, not guessed at. It
    is written in place, not replaced by a rename: on ``ctl`` it is a Docker bind mount,
    which a rename would leave pointing at the old file. A missing file raises FileNotFoundError.
    """
    path = path or POLICY_PATH
    _mode(new)
    # A missing file is refused, not created: a new one would hold the mode and none of the rules that protect.
    text = path.read_text()
    old = parse_policy(text)
    if old.mode == new:
        return old
    split = m.start() if (m := _FIRST_TABLE.search(text)) else len(text)
    head, found = _MODE_LINE.subn(lambda g: f'{g[1]}"{new}"', text[:split], count=1)
    text = head + text[split:] if found else f'mode = "{new}"\n{text}'
    policy = parse_policy(text)
    if policy != replace(old, mode=new):
        raise ValueError("could not change the mode line alone, so the file was left as it was")
    with _audit_db() as conn:
        call = {"id": uuid.uuid4().hex, "name": "set_mode", "args": {"mode": new}}
        detail = f"{old.mode} → {new}" + (f" by {by}" if by else "")
        _insert(conn, "web", call, "mode", new, detail, target="policy", actor=by or "")
        path.write_text(text)  # inside the transaction: if the write fails, the log row is rolled back
    return policy


def decide(policy: Policy, action: str, target: str) -> tuple[str, str, str]:
    """``(verdict, mode, reason)`` for one call. The verdict is ``run``, ``ask`` or ``refuse``.

    observe refuses; recommend asks; confirm runs reversible actions and asks before the
    rest; self-heal runs, except that an irreversible action runs only if a rule names it.
    """
    if action not in ACTIONS:
        return "refuse", "", f"`{action}` is not one of the actions the agent may take"
    if not target:
        # An empty target would match a `*` rule, so a call that names nothing is never run.
        return "refuse", "", f"`{action}` was called without a container, node or other target"
    reversible = ACTIONS[action]
    mode, named = policy.mode_for(action, target)
    what = f"`{action}` on `{target}` is in {mode} mode"
    if mode == "observe":
        return "refuse", mode, what
    if action in APPROVAL_ONLY:
        return "ask", mode, what + ", and a person approves every call of it"
    if mode == "recommend" or not (reversible or (mode == "self-heal" and named)):
        return "ask", mode, what + ("" if reversible else " and cannot be undone")
    return "run", mode, what


# What a rule's `target` matches, by the argument an action takes. The prefixes keep a node,
# a workload class or a tailnet device from matching a container rule of the same name.
_TARGET_ARGS = (("criticality", "class:"), ("device", "tailnet:"), ("address", "address:"))


@functools.cache
def _declared() -> dict[str, frozenset[str]]:
    """The arguments each acting tool takes, by tool name."""
    from agent.tools import ALL_TOOLS  # here: the tools package imports this module's ACTIONS

    return {t.name: frozenset(t.args) for t in ALL_TOOLS if t.name in ACTIONS}


def _target(call: dict) -> str:
    """The name the policy checks an action against; empty when the call names none.

    A container's full name (`pi1/lab-api`); else `node:<name>`, or `node:<name>/<unit>`
    for a unit on it; else `class:<criticality>`, `tailnet:<device>` or `address:<ip>`.
    """
    # Only the arguments the tool takes: the model may add others, which the tool never sees,
    # so a target built from them would not be the one the tool acts on.
    # Not an action, so `decide()` refuses it anyway: all its arguments, for the audit log's target.
    keep = _declared().get(call["name"])
    args = call["args"] if keep is None else {k: v for k, v in call["args"].items() if k in keep}
    if args.get("container"):
        return str(args["container"])
    if args.get("node"):
        unit = args.get("unit")
        return f"node:{args['node']}" + (f"/{unit}" if unit else "")
    return next((f"{prefix}{args[key]}" for key, prefix in _TARGET_ARGS if args.get(key)), "")


def verdict(call: dict, policy: Policy | None = None) -> tuple[str, str, str]:
    """``decide`` for a call, with its three diagnoses if it had them: an action the policy would run is held
    for a person when they do not agree. Either way the person asked is told what they said."""
    decision, mode, reason = decide(policy or load_policy(), call["name"], _target(call))
    if decision != "refuse" and call["name"] in ACTIONS and (said := _diagnosed(call)):
        agreed, detail = said
        return decision if agreed else "ask", mode, f"{reason}; {detail}"
    return decision, mode, reason


# --- Audit log: every request for approval, decision, refusal and action. ---

@contextmanager
def _audit_db():
    """``agent.db`` with the audit log, the halt, and the runs and their steps (where the brake counts model calls)."""
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    try:
        conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS audit (
                at TEXT NOT NULL,
                thread_id TEXT NOT NULL,
                call_id TEXT NOT NULL,
                event TEXT NOT NULL,
                action TEXT NOT NULL,
                target TEXT NOT NULL,
                args TEXT NOT NULL,
                mode TEXT NOT NULL,
                detail TEXT NOT NULL,
                agent_id TEXT NOT NULL DEFAULT '{AGENT_ID}',
                actor TEXT NOT NULL DEFAULT '',
                UNIQUE (thread_id, call_id, event)
            )
            """
        )
        # A log written before these columns existed gets them; all its rows are this agent's.
        have = {row[1] for row in conn.execute("PRAGMA table_info(audit)")}
        for column, default in (("agent_id", AGENT_ID), ("actor", "")):
            if column not in have:
                with suppress(sqlite3.OperationalError):  # the bot's process added it first
                    conn.execute(f"ALTER TABLE audit ADD COLUMN {column} TEXT NOT NULL DEFAULT '{default}'")
        conn.execute("CREATE TABLE IF NOT EXISTS halt (at TEXT NOT NULL, by TEXT NOT NULL)")
        traces.schema(conn)
        with conn:
            yield conn
    finally:
        conn.close()


def _thread() -> str:
    return str(get_config().get("configurable", {}).get("thread_id", ""))


def _actor() -> str:
    """Who the run is for: an action it takes is tagged with that person, or with the service identity."""
    return str(get_config().get("configurable", {}).get("actor", ""))


# A shared Discord channel is not one operator: its runs get no tool that acts, no network tool and no list of who
# can log in to a node. Nor may they write the agent's notes, which runs that can act read later.
_SHARED = frozenset(ACTIONS) | {t.name for t in NETWORK_TOOLS} | {"write_memory", "node_access_inventory"}
# The conversations of the reports and of the memory clean-up only read and write text. No run on one, a follow-up it
# set included, gets a tool that acts, nor the one that hands work to a run elsewhere.
_PASSIVE_THREADS = re.compile(r"digest:.*|dream", re.DOTALL)
_PASSIVE = frozenset(ACTIONS) | {"delegate"}


def withheld(name: str) -> str:
    """Why this run may not have this tool, or "". The agent's tool filter hides it from the model, and the gate
    below refuses a call to it anyway, since the graph would otherwise run any tool it holds."""
    if name not in _SHARED | _PASSIVE:
        return ""
    run = get_config().get("configurable", {})
    if run.get("surface") == "discord-channel" and name in _SHARED:
        return f"`{name}` is not available in a shared Discord channel; ask in a DM or the web chat"
    if name in _PASSIVE and _PASSIVE_THREADS.fullmatch(str(run.get("thread_id", ""))):
        return f"`{name}` is not available on `{run['thread_id']}`, which only reads and reports"
    return ""


# Events whose detail a person wrote (a decision's message, a mode change); kept as written.
_OPERATOR_EVENTS = {"approved", "rejected", "mode", "halt", "unhalt"}

# The web's X-Operator, `email (role)`, which the audit's actor column held before runs carried `user:<email>`,
# and the bot's `/stop`, `discord:<name> (<id>)`, whose runs carry `user:discord:<id>`.
_WEB_OPERATOR = re.compile(r"^(\S+@\S+) \([^()]*\)$")
_DISCORD_OPERATOR = re.compile(r"^discord:.+ \((\d+)\)$")


def person(actor: str) -> str:
    """One name for one person: the web's `email (role)` is `user:<email>` and the bot's `discord:<name> (<id>)` is
    `user:discord:<id>`, the actors that person's runs carry."""
    if m := _WEB_OPERATOR.match(actor):
        return f"user:{m[1]}"
    if m := _DISCORD_OPERATOR.match(actor):
        return f"user:discord:{m[1]}"
    return actor


def _insert(
    conn, thread: str, call: dict, event: str, mode: str, detail: str, target: str | None = None, actor: str = ""
) -> None:
    """One audit row. ``actor`` is the person who acted (a decision, a change of mode), or on the agent's own
    rows the run's actor: the person it is for, or ``service:power-aiops``."""
    # OR IGNORE: a resumed run replays the step that asked, which must not log twice.
    conn.execute(
        "INSERT OR IGNORE INTO audit (at, thread_id, call_id, event, action, target, args, mode, detail, agent_id, actor)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            datetime.now(UTC).isoformat(timespec="seconds"),
            thread,
            call["id"],
            event,
            call["name"],
            _target(call) if target is None else target,
            json.dumps(scrub(call["args"]), sort_keys=True),
            mode,
            (detail if event in _OPERATOR_EVENTS else scrub(detail))[:2000],
            AGENT_ID,
            person(actor),
        ),
    )


def record(thread: str, call: dict, event: str, mode: str = "", detail: str = "", actor: str = "") -> None:
    with _audit_db() as conn:
        _insert(conn, thread, call, event, mode, detail, actor=actor)


def _diagnosed(call: dict) -> tuple[bool, str] | None:
    """Whether the diagnoses made before this call agreed, and what they said; None if it had none."""
    with _audit_db() as conn:
        row = conn.execute("SELECT event, detail FROM audit WHERE call_id = ? AND event IN ('agreed', 'split') "
                           "ORDER BY rowid DESC", (call["id"],)).fetchone()
    return (row[0] == "agreed", row[1]) if row else None


# What ends an approval's wait: a decision, a refusal, the action itself, or that nobody can decide on it any more.
_CLOSED = ("approved", "rejected", "refused", "started", "expired", "superseded")


def held(thread: str | None = None) -> list[dict]:
    """The calls waiting for a person's decision, oldest first; one thread's when given."""
    with _audit_db() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM audit a WHERE event = 'asked' AND (? IS NULL OR thread_id = ?) AND NOT EXISTS (SELECT 1 FROM "
            f"audit b WHERE b.thread_id = a.thread_id AND b.call_id = a.call_id AND b.event IN ({', '.join('?' * len(_CLOSED))})) "
            "ORDER BY rowid", (thread, thread, *_CLOSED)).fetchall()
    return [dict(r) for r in rows]


def given_up(thread: str, call_ids: list[str]) -> bool:
    """Whether nobody can decide on these calls any more: the request expired, or a newer message replaced it."""
    marks = ", ".join("?" * len(call_ids))
    with _audit_db() as conn:
        return conn.execute(f"SELECT 1 FROM audit WHERE thread_id = ? AND event IN ('expired', 'superseded') AND call_id IN ({marks})",
                            (thread, *call_ids)).fetchone() is not None


def last_transitions(thread: str, now: datetime, target: str = "") -> list[dict]:
    """The last up or down of each target the incident on ``thread`` is about; only ``target``'s when it is one of
    them. Empty on any other thread."""
    if not thread.startswith("incident:"):
        return []
    about = inbox.targets(thread)
    if target in about:
        about = [target]
    last = {e["target"]: e for e in events_since(now - timedelta(days=30))
            if (e["target"] in about if about else short_thread_id(f"incident:{e['target']}") == thread)}
    return list(last.values())


def lapsed(thread: str, call: dict, now: datetime | None = None) -> str | None:
    """Why a held call must not run any more though a person approves it, or None while it may: the time for it is
    over, counted from the request and again from the approval, or the incident it was for is. Putting back what was
    paused never lapses: what it is for is still there."""
    if call["name"] in UNCOUNTED:
        return None
    now = now or datetime.now(UTC)
    with _audit_db() as conn:
        at = dict(conn.execute("SELECT event, at FROM audit WHERE thread_id = ? AND call_id = ? AND event IN ('asked', 'approved')",
                               (thread, call["id"])).fetchall())
    if "asked" not in at:
        return None
    minutes, since = settings.approval_expires_minutes, datetime.fromisoformat(at.get("approved", at["asked"]))
    if minutes and now - since > timedelta(minutes=minutes):
        return f"it was {'approved' if 'approved' in at else 'asked for'} more than {minutes} minutes ago (APPROVAL_EXPIRES_MINUTES)"
    after = last_transitions(thread, now, _target(call))
    asked = datetime.fromisoformat(at["asked"]).strftime("%Y-%m-%d %H:%M:%S")
    if after and all(e["state"] == "up" for e in after) and any(e["at"] > asked for e in after):
        return f"`{after[-1]['target']}` is up again since {max(e['at'] for e in after)[11:16]} UTC, after it was asked for"
    return None


def _alone(call: dict) -> bool:
    """Whether the agent chose this action itself, so it needs three diagnoses first: a run nobody asked for, not
    one that puts back what was paused, and not a power cut's."""
    return call["name"] in ACTIONS and call["name"] not in UNCOUNTED and _actor() == SERVICE and _thread() != MAINS


def _logged(thread: str, call: dict, event: str) -> bool:
    with _audit_db() as conn:
        row = conn.execute(
            "SELECT 1 FROM audit WHERE thread_id = ? AND call_id = ? AND event = ?",
            (thread, call["id"], event),
        ).fetchone()
    return row is not None


def _limit_since(thread: str, now: datetime) -> datetime:
    """When the actions that count against ``thread``'s limit begin (``ACTION_WINDOW``, ``INCIDENT_GAP``)."""
    since = now - ACTION_WINDOW
    if not thread.startswith("incident:"):
        return since
    up = None
    for event in events_since(since):
        if short_thread_id(f"incident:{event['target']}") != thread:
            continue
        at = datetime.strptime(event["at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
        if event["state"] == "up":
            up = at
        elif up and at - up >= INCIDENT_GAP:
            since, up = at, None
    return since


def _start(thread: str, call: dict, mode: str, limit: int, actor: str = "") -> bool:
    """Log the action as started, unless the incident has used its limit. Atomic across processes."""
    since = _limit_since(thread, datetime.now(UTC)).isoformat(timespec="seconds")
    with _audit_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        (taken,) = conn.execute(
            "SELECT COUNT(*) FROM audit WHERE thread_id = ? AND event = 'started' AND at >= ? "
            f"AND action NOT IN ({', '.join('?' * len(UNCOUNTED))})",
            (thread, since, *UNCOUNTED),
        ).fetchone()
        if limit < 1 or (taken >= limit and call["name"] not in UNCOUNTED):
            return False
        _insert(conn, thread, call, "started", mode, "", actor=actor)
    return True


def audit_log(thread_id: str | None = None) -> list[dict]:
    """The audit log, oldest first; one thread's when ``thread_id`` is given. A row written before the actor was
    ``user:<email>`` reads as one now (``person``)."""
    with _audit_db() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM audit WHERE ? IS NULL OR thread_id = ? ORDER BY rowid",
            (thread_id, thread_id),
        ).fetchall()
    return [{**dict(r), "actor": person(r["actor"])} for r in rows]


# What a resumed or retried run is told instead of running an action a second time.
RAN_BEFORE = (
    "Not run again: an earlier attempt at this same call started, but the run stopped before its result was "
    "saved, so it may or may not have taken effect. Check the current state with the read tools, and call it "
    "again only if that shows it is still needed."
)


def _refusal(call: dict, reason: str) -> ToolMessage:
    return ToolMessage(
        content=(
            f"Refused by the operating policy: {reason}. The action did not run. "
            "Do not retry it or try to reach the same effect another way; recommend it to the operator instead."
        ),
        name=call["name"],
        tool_call_id=call["id"],
        status="error",
    )


class PolicyMiddleware(HumanInTheLoopMiddleware):
    """Checks every acting tool call against the policy before it runs.

    ``after_model`` (inherited) holds the calls the policy sends for confirmation, with
    approve/reject decisions. ``awrap_tool_call`` is the gate: an action runs only if the policy
    allows it or the operator approved it, and only while the incident is under its action limit.
    The same rule holds on every surface; a shared Discord channel only has fewer tools.
    """

    def __init__(self, tools: list):
        def when(request) -> bool:
            call = request.tool_call
            if call["name"] not in ACTIONS or withheld(call["name"]):  # the gate refuses those without asking
                return False
            # A call once held stays held, so the operator's decision is always taken when the
            # run resumes, even if the policy changed meanwhile; the gate re-checks it anyway.
            return _logged(_thread(), call, "asked") or verdict(call)[0] == "ask"

        # Every action, bound or not: a call held before the mode was lowered to observe (which
        # unbinds the actions) must still take the operator's decision when its run resumes.
        names = {t.name for t in tools} | set(ACTIONS)
        super().__init__({n: {"allowed_decisions": ["approve", "reject"], "when": when} for n in names})

    async def aafter_model(self, state, runtime):
        """Diagnose three times before an action the agent chose itself, then ask or go on as the policy says.
        Logged per call, so a run that resumes after an approval keeps what was found and asks nothing twice."""
        last = next((m for m in reversed(state["messages"]) if isinstance(m, AIMessage)), None)
        calls = [c for c in (last.tool_calls if last else []) if _alone(c) and not withheld(c["name"])
                 and _diagnosed(c) is None and not _logged(_thread(), c, "asked") and verdict(c)[0] != "refuse"]
        if calls:
            agreed, detail, blamed = await diagnose(state["messages"])
            for call in calls:
                # Agreeing on a cause is no reason to act on something else.
                ok = agreed and fits(_target(call), blamed)
                why = detail if ok or not agreed else f"{detail}; but this acts on `{_target(call)}`"
                record(_thread(), call, "agreed" if ok else "split", detail=why, actor=_actor())
        return self.after_model(state, runtime)

    def _create_action_and_config(self, tool_call, config, state, runtime):
        if tool_call["name"] in ACTIONS:
            _, mode, reason = verdict(tool_call)
            record(_thread(), tool_call, "asked", mode, reason, actor=_actor())
            config = {**config, "description": f"Policy: {reason}. Approve it to run."}
        return super()._create_action_and_config(tool_call, config, state, runtime)

    def _process_decision(self, decision, tool_call, config):
        if tool_call["name"] in ACTIONS:
            event = "approved" if decision["type"] == "approve" else "rejected"
            # `by` names the person, when the client said who decided.
            by = decision.get("by") and f"by {decision['by']}"
            detail = ": ".join(filter(None, [by, decision.get("message")]))
            record(_thread(), tool_call, event, detail=detail, actor=decision.get("by") or "")
        return HumanInTheLoopMiddleware._process_decision(decision, tool_call, config)

    async def awrap_tool_call(self, request, handler):
        """The gate below, then every tool's result, read or action, scrubbed before the model reads it, and
        one ``run_steps`` row for the call: its scrubbed arguments, the rule that decided an action, its status."""
        call, step, started = request.tool_call, {"rule": "", "status": "done"}, time.monotonic()
        try:
            result = await self._gate(request, handler, step)
        except BaseException as exc:
            status = "cancelled" if isinstance(exc, asyncio.CancelledError) else "error"
            traces.step("tool", call["name"], status, args=call["args"], rule=step["rule"], detail=str(exc), started=started)
            raise
        if isinstance(getattr(result, "content", None), str):
            result.content = scrub(result.content)
        if step["status"] == "done" and getattr(result, "status", "success") == "error":
            step["status"] = "error"
        traces.step("tool", call["name"], step["status"], args=call["args"], rule=step["rule"],
                    detail=getattr(result, "content", ""), started=started)
        return result

    async def _gate(self, request, handler, step: dict):
        """Run, or refuse, one tool call. Puts the rule that decided it and a refusal in ``step``."""
        call = request.tool_call
        if reason := withheld(call["name"]):
            if call["name"] in ACTIONS:
                record(_thread(), call, "refused", "", reason, actor=_actor())
            step.update(rule=reason, status="refused")
            return _refusal(call, reason)
        if call["name"] not in ACTIONS:
            return await handler(request)
        thread, actor, policy = _thread(), _actor(), load_policy()
        # The audit's `started` row is written before the action runs. A resume or a retry from a checkpoint
        # that reaches the call again never saw its result, so it may have landed: never run it twice.
        if _logged(thread, call, "started"):
            step.update(rule="started before; its result was never saved", status="skipped")
            if not _logged(thread, call, "done"):  # a hard stop (power cut, SIGKILL) wrote no result; a cancel did
                record(thread, call, "failed", "", "the run stopped while this action ran, so it may have taken "
                       "effect; a resumed run did not run it again", actor=actor)
            return ToolMessage(content=RAN_BEFORE, name=call["name"], tool_call_id=call["id"], status="error")
        decision, mode, reason = verdict(call, policy)
        approved = _logged(thread, call, "approved")
        if decision == "run" and _alone(call) and _diagnosed(call) is None:
            decision, reason = "ask", "it was not diagnosed three times"
        if decision == "ask" and not approved:
            decision, reason = "refuse", reason + ", and the operator has not approved it"
        if decision != "refuse" and approved and (over := lapsed(thread, call)):  # a restart or a halt held the run back
            decision, reason = "refuse", f"its approval no longer holds, because {over}"
        step["rule"] = reason
        if decision == "refuse":
            record(thread, call, "refused", mode, reason, actor=actor)
            step["status"] = "refused"
            return _refusal(call, reason)
        if not _start(thread, call, mode, policy.max_actions_per_incident, actor):
            reason = f"this incident has used all {policy.max_actions_per_incident} of its actions"
            record(thread, call, "refused", mode, reason, actor=actor)
            step.update(rule=reason, status="refused")
            return _refusal(call, reason)
        ran = {"approved": approved, "did": None}
        token = CALL.set(ran)
        try:
            result = await handler(request)
        except asyncio.CancelledError:
            # A halt, a shutdown or a client leaving cut the run off mid-action; the call may still have landed.
            record(thread, call, "failed", mode, "the run was cancelled while this action ran; it may have taken effect",
                   actor=actor)
            raise
        except Exception as exc:
            record(thread, call, "failed", mode, str(exc), actor=actor)
            raise
        finally:
            CALL.reset(token)
        failed = getattr(result, "status", "success") == "error"
        record(thread, call, "failed" if failed else "done", mode, str(getattr(result, "content", result)), actor=actor)
        if ran["did"] and not failed:
            from agent import verify  # here: it imports this module

            verify.watch(thread, str(get_config().get("configurable", {}).get("run_id", "")), call, _target(call), ran["did"])
        return result


# --- The halt and the hourly cap: brakes on the model itself, checked before every model call. ---

HALTED = (
    "The agent is halted, so it did not answer. An admin stopped all its runs, and it starts none and "
    "makes no model call until an admin lifts the halt on the web app's Settings page."
)


def halted() -> dict | None:
    """The halt in force, ``{"at": ..., "by": ...}``, or None. It is in ``agent.db``, so a restart stays halted.

    Everything that starts agent work checks it: the supervisor's submit, the model-call hook below, and
    (when they land) the schedule tick and ``delegate``.
    """
    with _audit_db() as conn:
        row = conn.execute("SELECT at, by FROM halt").fetchone()
    return {"at": row[0], "by": row[1]} if row else None


def set_halt(on: bool, by: str | None = None) -> dict | None:
    """Halt the agent, or lift the halt, and log it (and ``by`` whom). Doing it twice changes nothing.

    This only sets the flag; ``Supervisor.halt`` also cancels the runs in flight.
    """
    with _audit_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if (conn.execute("SELECT 1 FROM halt").fetchone() is not None) != on:
            if on:
                conn.execute("INSERT INTO halt VALUES (?, ?)", (datetime.now(UTC).isoformat(timespec="seconds"), by or ""))
            else:
                conn.execute("DELETE FROM halt")
            event = "halt" if on else "unhalt"
            call = {"id": uuid.uuid4().hex, "name": event, "args": {}}
            _insert(conn, "web", call, event, "", f"by {by}" if by else "", target="agent", actor=by or "")
    return halted()


def _ended(conn, rule: str, reason: str) -> str:
    """The brake ends the run: the call it stopped goes in ``run_steps`` with the rule, not counted, and the audit
    gets an ``ended`` row (action ``halt`` or ``spend``) for the run, with the run's actor. Returns ``reason``."""
    traces.step("model", settings.model_id, "refused", rule=rule, conn=conn)
    c = get_config().get("configurable", {})
    call = {"id": str(c.get("run_id") or uuid.uuid4().hex), "name": rule, "args": {}}
    _insert(conn, str(c.get("thread_id", "")), call, "ended", "", reason, target="", actor=str(c.get("actor", "")))
    return reason


def _blocked(conn) -> tuple[str, str] | None:
    """The rule that forbids a model call now (``halt`` or ``spend``) and what to say, or None."""
    limit = settings.max_model_calls_per_hour  # read at every call, so a new value needs no rebuild
    now = datetime.now(UTC)
    if conn.execute("SELECT 1 FROM halt").fetchone():
        return "halt", HALTED
    # A row dated after now is from before the clock stepped back (no RTC on the Pis); it would block the cap.
    (count,) = conn.execute(
        "SELECT COUNT(*) FROM run_steps WHERE kind = 'model' AND status != 'refused' AND at > ? AND at <= ?",
        ((now - timedelta(hours=1)).isoformat(timespec="seconds"), now.isoformat(timespec="seconds")),
    ).fetchone()
    if count < limit:
        return None
    return "spend", (
        f"Stopped: the agent has made {count} model calls in the last hour, its limit "
        f"(MAX_MODEL_CALLS_PER_HOUR = {limit}), so this run ended before its next one. "
        "It can answer again once the oldest of those calls is an hour old."
    )


def model_blocked() -> str | None:
    """Which of the agent's own brakes keeps it from the model now: ``halt``, ``spend`` or None. Logs nothing."""
    with _audit_db() as conn:
        found = _blocked(conn)
    return found and found[0]


def _brake() -> str | None:
    """Why the next model call may not happen, or None once it is logged in ``run_steps``, where the cap counts it.
    A refused call is logged too, with the rule (``halt`` or ``spend``), and is not counted."""
    with _audit_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if found := _blocked(conn):
            return _ended(conn, *found)
        traces.step("model", settings.model_id, "started", conn=conn)  # ``traces.trace`` fills in how it went
    return None


@before_model(can_jump_to=["end"])
def brake(state, runtime) -> dict | None:
    """Before each model call: end the run with a fixed sentence if the agent is halted or out of model calls."""
    reason = _brake()
    if reason is None:
        return None
    logger.warning("ended the run on thread %s: %s", _thread(), reason)
    # Marked, so the runtime does not take it for an answer (``runtime._cut_short``).
    return {"jump_to": "end", "messages": [AIMessage(content=reason, response_metadata={"braked": True})]}
