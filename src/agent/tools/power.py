"""Read-only power tools: the power service's ``/state`` and ``/runtime`` (power/service.py).

The agent's client sends no token, so it can never reach the service's ``/supply``,
``/reset``, ``/relays`` or ``/log``.
"""

import httpx2 as httpx
from langchain_core.tools import tool

from agent.config.settings import settings


async def power_json(path: str, **params) -> dict:
    """GET a JSON path on ``POWER_URL``."""
    async with httpx.AsyncClient(base_url=settings.power_url.rstrip("/"), timeout=5.0) as client:
        response = await client.get(path, params=params)
        response.raise_for_status()
        return response.json()


def _ago(sec: int) -> str:
    return f"{sec // 60} min ago" if sec >= 60 else f"{sec} s ago"


@tool
async def get_power_state() -> str:
    """Mains and battery now: on mains or battery and for how long, the cluster's draw, time left on battery and how it was estimated, charge, supply and battery volts and amps, mains losses in the last hour, relay states and the next load-shedding notice. Call it for any question about power, an outage or runtime."""
    s = await power_json("/state")
    mains, battery = s["mains"], s["battery"]
    lines = [
        s["summary"][0].upper() + s["summary"][1:] + ".",
        f"Supply {mains['volts']} V, {mains['amps']} A. Battery {battery['volts']} V, "
        f"{battery['amps']} A ({'discharging' if battery['amps'] > 0 else 'charging or idle'}).",
    ]
    if changes := s.get("transitions"):
        lines.append("Mains in the last hour: " + ", ".join(
            f"{'back' if t['up'] else 'lost'} {_ago(t['ago_sec'])}" for t in changes
        ) + ".")
    if relays := s.get("relays"):
        lines.append("Relays: " + ", ".join(f"{n} {'on' if on else 'OFF'}" for n, on in relays.items()) + ".")
    notice = s.get("next_shedding")
    lines.append(
        f"Next load-shedding notice: {notice['start']} to {notice['end']}"
        + (f" ({notice['source']})." if notice.get("source") else ".")
        if notice else "No load-shedding notice."
    )
    return "\n".join(lines)[:4000]


@tool
async def estimate_runtime(load_watts: float) -> str:
    """Time left on battery from the present charge if the cluster drew `load_watts` W, to compare options before cutting load (e.g. what pausing 8 W of work would buy). The present draw is in get_power_state."""
    if load_watts < 0:
        return "(load_watts must be 0 or more)"
    return (await power_json("/runtime", load_w=load_watts))["summary"] + "."
