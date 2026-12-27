"""The monitor's polls: containers, nodes, endpoints, and the PromQL and LogQL rules.

The runtime's tick (``agent/runtime.py``) runs them. Each target's last state is a row in
``monitor_state``, so a restart sees what was already down and alerts only on the next
transition. A transition goes to the event log and its alert to the outbox, with no model
call, so it still goes out while the model is unreachable or the agent is halted. Each poll
returns its down transitions, ``(name, alert text)``, for the tick to open incidents on.
"""

import logging
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime

import httpx2 as httpx

from agent import outbox, traces
from agent.config.settings import DB_PATH, settings
from agent.policy import Policy
from agent.tools import docker, loki, nodes, prometheus, security
from agent.watchlist.repository import list_watched_containers, record_event

logger = logging.getLogger(__name__)

RULE_INTERVAL_SECONDS = 5  # PromQL rules and the power fallback, apart from the slower polls
INCIDENT_COOLDOWN_SECONDS = 600  # a rule flapping on the 5 s loop opens one investigation, not one per flap


@contextmanager
def _db():
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS monitor_state (kind TEXT NOT NULL, target TEXT NOT NULL, "
            "state TEXT NOT NULL, PRIMARY KEY (kind, target))"
        )
        with conn:
            yield conn
    finally:
        conn.close()


def _changed(kind: str, target: str, state: str) -> str | None:
    """Store ``target``'s state and return the one before it when it changed; None when it did not,
    or the first time the target is seen, which records a baseline and alerts on nothing."""
    with _db() as db:
        row = db.execute("SELECT state FROM monitor_state WHERE kind = ? AND target = ?", (kind, target)).fetchone()
        db.execute(
            "INSERT INTO monitor_state VALUES (?, ?, ?) ON CONFLICT (kind, target) DO UPDATE SET state = excluded.state",
            (kind, target, state),
        )
    return row[0] if row and row[0] != state else None


def _prune(kind: str, keep: set[str]) -> None:
    """Forget the targets of ``kind`` that are gone, so one that comes back is a first sighting."""
    with _db() as db:
        gone = [(kind, t) for (t,) in db.execute("SELECT target FROM monitor_state WHERE kind = ?", (kind,)) if t not in keep]
        db.executemany("DELETE FROM monitor_state WHERE kind = ? AND target = ?", gone)


def incident_due(name: str, now: datetime) -> bool:
    """Whether ``incident:{name}`` may get a run now, and if so mark it: one run per cooldown, across restarts.

    Keyed on the thread, not the target, so a container and an endpoint of the same name share one.
    """
    with _db() as db:
        row = db.execute("SELECT state FROM monitor_state WHERE kind = 'incident' AND target = ?", (name,)).fetchone()
        # A time after now is from before the clock stepped back (no RTC on the Pis): it does not hold the cooldown.
        if row and 0 <= (now - datetime.fromisoformat(row[0])).total_seconds() < INCIDENT_COOLDOWN_SECONDS:
            return False
        db.execute(
            "INSERT INTO monitor_state VALUES ('incident', ?, ?) ON CONFLICT (kind, target) DO UPDATE SET state = excluded.state",
            (name, now.isoformat(timespec="seconds")),
        )
    return True


def _alert(target: str, kind: str, down: bool, text: str, title: str) -> list[tuple[str, str]]:
    """Log one transition and queue its alert: down to the alert channel, up to the status channel.
    An up is also the outcome of the incident run its down opened, if that run is recent."""
    logger.info("%s %s: %s", kind, target, "down" if down else "up")
    record_event(target, kind, "down" if down else "up")
    channel = settings.discord_alert_channel_id if down else settings.discord_status_channel_id
    if channel:
        outbox.put(channel, text, title=title, severity="critical" if down else "info")
    if not down:  # after the alert: a trace that fails must not hold it back
        traces.incident_outcome(target, f"recovered: the {kind} `{target}` is up again", recovered=True)
    return [(target, text)] if down else []


NOTICE_MINUTES = 30  # how long before an announced cut its run starts


def _post(text: str, title: str) -> None:
    """An alert that is not a transition: nothing for the event log."""
    if settings.discord_alert_channel_id:
        outbox.put(settings.discord_alert_channel_id, text, title=title, severity="critical")


def _plan(policy: Policy, soc: float) -> str:
    """The policy's battery steps as the agent's tools, each due or not at this charge."""
    lines = [
        f"- below {s.below_soc:.0%} charge: `{s.action}` with {', '.join(f'{k}={v}' for k, v in s.args)}"
        + (" (due now)" if soc < s.below_soc else " (not due yet)")
        for s in policy.fallback if s.action != "power_off_node"  # no tool: the relays are not wired
    ]
    return "\n".join(lines) or "- none set"


def power_events(power: dict, policy: Policy) -> list[str]:
    """The messages of the runs this power reading calls for, on ``incident:mains``, with each alert queued.

    One when mains has been off for longer than ``ride_through_sec``, one as the charge falls below each of the
    policy's steps, one when mains is back for as long, and one ``NOTICE_MINUTES`` before an announced cut.
    The agent acts on them through the policy, as always; ``fallback`` covers a model that can't be reached.
    """
    mains, soc = power["mains"], power["battery"]["soc"]
    out = []
    start = (power.get("next_shedding") or {}).get("start")
    near = bool(start and mains["up"]
                and 0 < (datetime.fromisoformat(start) - datetime.now(UTC)).total_seconds() <= NOTICE_MINUTES * 60)
    # Kept through the outage it announced, so a cut is told once.
    if (near or mains["up"]) and _changed("power", "notice", start if near else "none") and near:
        text = f"Load shedding is announced for {start}. Now {power['summary']}."
        _post(text, "Power cut announced")
        out.append(f"{text}\n\nCheck get_power_state and what is running. Say how long the battery should last, what "
                   "should be saved or finished before the cut, and what to pause first. Pause nothing yet.")
    if mains["for_sec"] <= policy.ride_through_sec:  # a generator cutover, or mains not steady yet
        return out
    with _db() as db:
        row = db.execute("SELECT state FROM monitor_state WHERE kind = 'power' AND target = 'mains'").fetchone()
    was = row[0] if row else "on"
    if mains["up"]:
        _changed("power", "mains", "on")
        if was != "on":
            _alert("mains", "power", False, f"Mains is back. Now {power['summary']}.", "Mains back")
            out.append(f"Mains is back and steady. Now {power['summary']}.\n\nResume what you paused for this outage on "
                       "this conversation (restore_load, or the other level of a power cap), and nothing you did not "
                       "pause. The outage fallback puts back its own steps. Then check that the critical services are "
                       "up, and say in a few lines what the outage did and what is still paused.")
        return out
    level = max(sum(soc < s.below_soc for s in policy.fallback), int(was.removeprefix("off:")) if was != "on" else 0)
    if was == f"off:{level}":
        return out
    _changed("power", "mains", f"off:{level}")
    if was == "on":
        text, title = f"Mains is off. Now {power['summary']}.", "Mains off"
        _alert("mains", "power", True, text, title)
    else:
        text, title = f"The battery is down to {soc:.0%}. Now {power['summary']}.", "Battery low"
        _post(text, title)
    out.append(f"{text}\n\nThe policy's steps for this outage:\n{_plan(policy, soc)}\n\n"
               "Check get_power_state. Take each step that is due and not already taken, if you have its tool; the "
               "policy decides whether it runs or waits for approval. If you do not have the tool, recommend the step. "
               "Take no step that is not due, and never pause a critical or unlabelled service. Then check that the "
               "draw fell, and say what was done, what waits for approval, and how long the battery should last.")
    return out


def _endpoints() -> dict[str, str]:
    out: dict[str, str] = {}
    for pair in settings.monitored_endpoints.split(","):
        if "=" in pair:
            name, url = pair.split("=", 1)
            name = name.strip()
            url = url.strip()
            if name and url:
                out[name] = url
    return out


def _alert_rules() -> dict[str, str]:
    """Parse ``PROMETHEUS_ALERT_RULES`` into ``name -> promql``.

    Split on the first ``=`` only: a PromQL expression frequently contains one
    (``up == 0``), so anything stricter would silently drop the useful rules.
    """
    out: dict[str, str] = {}
    for pair in settings.prometheus_alert_rules.split(","):
        if "=" not in pair:
            continue
        name, expr = pair.split("=", 1)
        name, expr = name.strip(), expr.strip()
        if name and expr:
            out[name] = expr
    return out


def get_alert_rules() -> dict[str, str]:
    """Public accessor for the configured PromQL alert rules."""
    return _alert_rules()


def get_monitored_endpoints() -> dict[str, str]:
    """Public accessor used by commands and the mention handler."""
    return _endpoints()


def in_scope(name: str, watched: set[str]) -> bool:
    """True when a container is alerted on: matches ``docker_name_filter`` or is explicitly watched.

    A watched bare name (``loki``) covers that container on every node (``pi1/loki``).
    """
    name_filter = settings.docker_name_filter.lower()
    bare = name.rsplit("/", 1)[-1]
    return (not name_filter) or (name_filter in name.lower()) or (name in watched) or (bare in watched)


async def _poll_containers() -> list[tuple[str, str]]:
    """Track containers each cycle and alert when one stops running."""
    if not settings.docker_monitor:
        return []
    watched = set(list_watched_containers())
    try:
        containers = await docker.list_containers(all_containers=True)
    except Exception as exc:  # noqa: BLE001
        logger.warning("container poll failed: %s", exc)
        return []

    downs: list[tuple[str, str]] = []
    seen: set[str] = set()
    for c in containers:
        name = docker.container_name(c)
        if not in_scope(name, watched):
            continue
        seen.add(name)
        state = c.get("State", "unknown")
        prev = _changed("container", name, state)
        if prev == "running":
            downs += _alert(name, "container", True, f"Container `{name}` is now {state} ({c.get('Status', '')})", "Container down")
        elif prev and state == "running":
            downs += _alert(name, "container", False, f"Container `{name}` is back running (was {prev})", "Container up")
    _prune("container", seen)
    return downs


async def _poll_nodes() -> list[tuple[str, str]]:
    """Alert when a node goes down or comes back, separately from its containers.

    A node that is down also drops its containers out of the container poll, so this
    alert is the one that says why they went missing.
    """
    if not settings.nodes:
        return []
    try:
        rows = await nodes.node_rows()
    except Exception as exc:  # noqa: BLE001
        logger.warning("node poll failed: %s", exc)
        return []
    downs: list[tuple[str, str]] = []
    for row in rows:
        name, down = row["name"], row["down"]
        if not _changed("node", name, "down" if down else "up"):
            continue
        if down:
            downs += _alert(name, "node", True, f"Node `{name}` is down: its metrics stopped and its containers can't be checked", "Node down")
        else:
            _alert(name, "node", False, f"Node `{name}` is back up", "Node up")
    return downs


async def probe(url: str) -> bool:
    """True when the endpoint answers with a non-error status."""
    try:
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
            response = await client.get(url)
        return response.status_code < 400
    except (httpx.HTTPError, OSError):
        return False


async def _poll_endpoints() -> list[tuple[str, str]]:
    """Probe each configured endpoint and alert on down/recovery transitions."""
    endpoints = _endpoints()
    downs: list[tuple[str, str]] = []
    for name, url in endpoints.items():
        up = await probe(url)
        if not _changed("endpoint", name, "up" if up else "down"):
            continue
        if up:
            _alert(name, "endpoint", False, f"Endpoint `{name}` is reachable again (<{url}>)", "Endpoint up")
        else:
            downs += _alert(name, "endpoint", True, f"Endpoint `{name}` is unreachable (<{url}>)", "Endpoint down")
    _prune("endpoint", set(endpoints))
    return downs


async def _rule_firing(promql: str) -> bool | None:
    """True when the query returns any series; None when it could not be run."""
    try:
        payload = await prometheus.query(promql)
    except Exception as exc:  # noqa: BLE001
        logger.warning("alert rule query failed: %s", exc)
        return None
    if payload.get("status") != "success":
        logger.warning("alert rule query rejected: %s", payload.get("error", payload.get("status")))
        return None
    return bool((payload.get("data") or {}).get("result"))


async def _poll_alert_rules() -> list[tuple[str, str]]:
    """Evaluate each PromQL rule and alert on the transition into firing."""
    if not settings.prometheus_url:
        return []
    rules = _alert_rules()
    downs: list[tuple[str, str]] = []
    for name, promql in rules.items():
        firing = await _rule_firing(promql)
        if firing is None:
            continue
        if not _changed("rule", name, "down" if firing else "up"):
            continue
        if firing:
            downs += _alert(name, "rule", True, f"PromQL rule `{name}` is firing:\n```\n{promql}\n```", "Alert rule firing")
        else:
            _alert(name, "rule", False, f"PromQL rule `{name}` has resolved", "Alert rule resolved")
    _prune("rule", set(rules))
    return downs


async def _poll_log_rules() -> list[tuple[str, str]]:
    """Evaluate the security LogQL rules (``security.log_rules``) over the last 5 minutes and alert on the transition into firing.

    In code, not an env var like PROMETHEUS_ALERT_RULES: LogQL selectors contain commas.
    """
    if not settings.loki_url:
        return []
    downs: list[tuple[str, str]] = []
    for name, logql in security.log_rules().items():
        try:
            result = ((await loki.query_range(logql, 5, timeout=5)).get("data") or {}).get("result") or []
        except httpx.TransportError as exc:
            logger.warning("log rules skipped, Loki unreachable: %s", exc)
            break  # the next rule would wait for the same timeout
        except Exception as exc:  # noqa: BLE001
            logger.warning("log rule %s failed: %s", name, exc)
            continue
        firing = bool(result)
        # Stored, so a restart (every deploy) mid-event neither repeats the alert nor drops one.
        if not _changed("log_rule", name, "down" if firing else "up"):
            continue
        if firing:
            text = f"Security rule `{name}` is firing on {security.rule_sources(result)}:\n```\n{logql}\n```"
            downs += _alert(name, "rule", True, text, "Security rule firing")
        else:
            _alert(name, "rule", False, f"Security rule `{name}` has resolved", "Security rule resolved")
    return downs
