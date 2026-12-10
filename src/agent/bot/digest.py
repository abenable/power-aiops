"""The daily and weekly digests and the status snapshot of the watched infrastructure, with no model call.

The runtime's schedules (``agent/runtime.py``) post them: the status snapshot as it is, and each
digest as a run on ``digest:daily`` or ``digest:weekly`` that starts from ``question()``.
"""

from datetime import UTC, datetime, timedelta

from agent.bot.monitor import get_monitored_endpoints, in_scope, probe
from agent.config.settings import settings
from agent.tools import docker
from agent.watchlist.repository import events_since, list_watched_containers

_FLAP_THRESHOLD = 2


async def _containers() -> list[dict]:
    """The containers the monitor watches — the same scope rule it alerts on."""
    watched = set(list_watched_containers())
    containers = await docker.list_containers(all_containers=True)
    return [c for c in containers if in_scope(docker.container_name(c), watched)]


async def _snapshot() -> list[str]:
    """Current state of every watched container and endpoint."""
    containers = await _containers()
    lines = [f"**Containers** ({len(containers)})"]
    if containers:
        for c in sorted(containers, key=docker.container_name):
            state = c.get("State", "unknown")
            mark = "" if state == "running" else " ⚠"
            lines.append(f"- `{docker.container_name(c)}` — {state}{mark} ({c.get('Status', '')})")
    else:
        lines.append("- none in scope (is the Docker socket mounted?)")

    endpoints = get_monitored_endpoints()
    lines.append("")
    lines.append(f"**Endpoints** ({len(endpoints)})")
    if endpoints:
        for name, url in sorted(endpoints.items()):
            up = await probe(url)
            lines.append(f"- `{name}` — {'reachable' if up else 'unreachable ⚠'} (<{url}>)")
    else:
        lines.append("- none configured")
    return lines


def _downtime(events: list[dict]) -> dict[str, dict]:
    """Per-target outage counts and total downtime, from paired down/up events."""
    stats: dict[str, dict] = {}
    opened: dict[str, datetime] = {}
    for event in events:
        target = event["target"]
        at = datetime.strptime(event["at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
        entry = stats.setdefault(target, {"kind": event["kind"], "outages": 0, "downtime": timedelta()})
        if event["state"] == "down":
            if target not in opened:
                entry["outages"] += 1
                opened[target] = at
        elif target in opened:
            entry["downtime"] += at - opened.pop(target)

    now = datetime.now(UTC)
    for target, since in opened.items():
        stats[target]["downtime"] += now - since
        stats[target]["still_down"] = True
    return stats


def _duration(delta: timedelta) -> str:
    minutes = int(delta.total_seconds() // 60)
    if minutes < 60:
        return f"{minutes}m"
    return f"{minutes // 60}h{minutes % 60:02d}m"


def _transitions(events: list[dict]) -> list[str]:
    """Each transition as one line, oldest first."""
    return [
        f"- {e['at'][11:16]} `{e['target']}` {e['state']}"
        for e in events
    ]


async def build_daily(now: datetime | None = None) -> str:
    """The last 24 hours: current state plus every transition since."""
    now = now or datetime.now(UTC)
    cutoff = now - timedelta(days=1)
    events = events_since(cutoff)
    lines = [*await _snapshot(), "", f"**Since {cutoff:%Y-%m-%d %H:%M} UTC**"]
    lines.extend(_transitions(events) or ["- no changes"])
    return "\n".join(lines)


async def build_weekly(now: datetime | None = None) -> str:
    """The lookback window: current state plus per-target outage totals."""
    now = now or datetime.now(UTC)
    days = settings.digest_lookback_days
    stats = _downtime(events_since(now - timedelta(days=days)))
    lines = [*await _snapshot(), "", f"**Last {days} days**"]
    if stats:
        for target, s in sorted(stats.items()):
            still = ", still down" if s.get("still_down") else ""
            lines.append(
                f"- `{target}` — down {s['outages']}×, total {_duration(s['downtime'])}{still}"
            )
    else:
        lines.append("- no transitions recorded")
    return "\n".join(lines)


async def question(kind: str, now: datetime | None = None) -> str:
    """The message a digest run starts from: what to write, in one paragraph, then the facts.

    A weekly run also investigates whatever went down repeatedly, inside that run.
    """
    now = now or datetime.now(UTC)
    if kind == "weekly":
        days = settings.digest_lookback_days
        ask = f"Write the summary of the weekly report, week ending {now:%Y-%m-%d}: a few lines on how the last {days} days went."
        stats = _downtime(events_since(now - timedelta(days=days)))
        if flapping := sorted(t for t, s in stats.items() if s["outages"] >= _FLAP_THRESHOLD):
            names = ", ".join(f"`{t}`" for t in flapping)
            ask += (f" These went down repeatedly: {names}. Check their logs and metrics and say what likely "
                    "caused it and what an operator should do.")
        facts = await build_weekly(now)
    else:
        ask = f"Write the summary of the daily report for {now:%Y-%m-%d}: a few lines on what changed and what an operator should look at."
        facts = await build_daily(now)
    return (f"{ask} Use the tools only for what the facts below leave open. The lists are posted under "
            f"your summary as they are, so do not repeat them.\n\n{facts}")
