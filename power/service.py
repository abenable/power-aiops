"""The power service: mains, battery and relays as Prometheus metrics and a small JSON API.

One process on ctl (power plan, section 3). Only the sim backend exists yet: it models the
battery, takes mains on/off and volts from ``POST /supply`` and keeps relays as state, with a
speed-up knob so an hour on battery can pass in a minute. Every change is appended to
``power-log.jsonl``, the injection log a benchmark treats as ground truth.

``/state``, ``/runtime``, ``GET /schedule`` and ``/metrics`` are open (bind to loopback).
Everything that changes the lab, and ``/log``, needs ``Authorization: Bearer $POWER_TOKEN``,
which only the operator and the injection scripts hold; without a token they are refused.

Run: ``python -m power.service`` (``POWER_HOST``, ``POWER_PORT``, ``POWER_TOKEN``,
``POWER_CONFIG``, ``POWER_DATA_DIR``; see power/README.md).
"""

import asyncio
import json
import os
import secrets
import time
import tomllib
from collections import deque
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field, model_validator

from power.runtime import Battery, EnergyCounter, runtime_left


@dataclass(frozen=True)
class Config:
    battery: Battery = Battery()
    nominal_volts: float = 13.6  # the supply's setpoint after /reset
    protected: tuple[str, ...] = ("ctl",)  # no relay: never switched
    # Simulated draw per node, W. Every node here except the protected ones has a relay.
    nodes: dict[str, float] = field(default_factory=lambda: {"ctl": 6.0, "pi1": 5.0, "pi2": 5.0, "pi3": 5.0, "jetson": 8.0})
    speedup: float = 1.0  # simulated seconds per real second
    capacity_wh: float = 42.0  # the simulated battery's real usable energy, which the estimate may get wrong
    full_volts: float = 12.8  # resting volts when full; falls linearly to cut-off when empty
    charge_amps: float = 0.7  # 0.1 C


def load_config(path: Path) -> Config:
    """``power.toml``; built-in defaults when missing. An unknown key is an error, so a typo never passes."""
    try:
        raw = tomllib.loads(path.read_text())
    except FileNotFoundError:
        return Config()
    try:
        battery = dict(raw.pop("battery", {}))
        battery["curve"] = tuple(tuple(map(float, p)) for p in battery.get("curve", ()))
        raw["protected"] = tuple(raw.get("protected", Config.protected))
        return Config(battery=Battery(**battery), **raw)
    except TypeError as exc:
        raise ValueError(f"{path}: {exc}") from exc


def _duration(sec: float) -> str:
    minutes = round(sec / 60)
    if minutes < 1:
        return "under a minute"
    return f"{minutes // 60} h {minutes % 60} min" if minutes >= 60 else f"{minutes} min"


def runtime_text(left: float | None, soc: float, source: str) -> str:
    if left is None:
        return f"nothing drawn from the battery, {soc:.0%} charge"
    return f"about {_duration(left)} left ({source}), {soc:.0%} charge"


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class Sim:
    """The sim backend: a battery, a supply and relays, stepped once a second."""

    def __init__(self, config: Config, data_dir: Path):
        self.config = config
        self.counter = EnergyCounter.load(data_dir / "power-energy.json")
        self.log_path = data_dir / "power-log.jsonl"
        self.t = 0.0  # simulated seconds since start
        self.losses = 0  # mains losses, a Prometheus counter: never reset
        self.supply_min: float | None = None  # lowest supply reading since the last scrape
        # Each node's draw now, W. Fixed at the config's figures unless whatever simulates the nodes updates it,
        # as the benchmark's cluster does, so that pausing work lowers the draw.
        self.watts = dict(config.nodes)
        self.reset(full=False)

    def reset(self, full: bool = True) -> None:
        """Supply at nominal, every relay closed, no notices; with ``full``, a full battery."""
        self.supply_on, self.supply_volts = True, self.config.nominal_volts
        self.relays = {n: True for n in self.config.nodes if n not in self.config.protected}
        self.schedule: list[dict] = []
        if full:
            self.counter.used_wh = 0.0
        self.mains_up, self.mains_since = True, self.t
        self.transitions: deque[tuple[float, bool]] = deque(maxlen=200)
        self.loads: deque[tuple[float, float]] = deque()
        self.volts: deque[tuple[float, float]] = deque()
        self.step(0)

    def step(self, dt: float) -> None:
        """Advance ``dt`` simulated seconds and take one reading."""
        c, b = self.config, self.config.battery
        self.t += dt
        load = sum(w for n, w in self.watts.items() if self.relays.get(n, True))
        soc = max(0.0, 1 - self.counter.used_wh / c.capacity_wh)
        rest = b.cutoff_volts + (c.full_volts - b.cutoff_volts) * soc
        supply = self.supply_volts if self.supply_on else 0.0
        up = supply > rest  # supply and battery are diode-ORed: the higher one carries the bus
        if up:
            charging = supply >= b.float_volts
            volts = b.float_volts if charging else rest
            amps = (-c.charge_amps if self.counter.used_wh > 0 else -0.01) if charging else 0.0
        elif soc > 0:
            volts, amps = rest, load / rest
        else:  # the battery's own low-voltage cut-off has opened: the bus is dead
            volts, amps, load = b.cutoff_volts, 0.0, 0.0
        self.counter.add(b, volts, amps, dt)
        if up != self.mains_up:
            self.mains_up, self.mains_since = up, self.t
            self.transitions.append((self.t, up))
            self.losses += not up
        self.reading = {
            "supply_volts": round(supply, 2),
            "supply_amps": round((load + max(0.0, -amps) * volts) / supply, 2) if up else 0.0,
            "battery_volts": round(volts, 2),
            "battery_amps": round(amps, 3),
        }
        self.supply_min = supply if self.supply_min is None else min(self.supply_min, supply)
        # Step 3 of the plan: discharge power on battery, the bus load on mains, over 60 s.
        self.loads.append((self.t, load))
        while self.t - self.loads[0][0] > 60:
            self.loads.popleft()
        if up:
            self.volts.clear()
        elif dt > 0:
            self.volts.append((self.t, volts))
            while self.t - self.volts[0][0] > 300:
                self.volts.popleft()

    def load_w(self) -> float:
        return sum(w for _, w in self.loads) / len(self.loads)

    def runtime(self, load_w: float | None = None) -> tuple[float | None, float, str]:
        """At the present load (with the voltage guard), or at ``load_w``."""
        if load_w is None:
            return runtime_left(self.config.battery, self.load_w(), self.counter.used_wh, list(self.volts))
        return runtime_left(self.config.battery, load_w, self.counter.used_wh)

    def next_notice(self) -> dict | None:
        now = datetime.now(UTC)
        return min((n for n in self.schedule if n["end"] > now), key=lambda n: n["start"], default=None)

    def state(self) -> dict:
        """What a real lab could observe: never setpoints, and never who changed what."""
        left, soc, source = self.runtime()
        load, r = self.load_w(), self.reading
        since = self.t - self.mains_since
        where = "on mains" if self.mains_up else "on battery"
        cut = "if mains failed now, " if self.mains_up else ""
        return {
            "backend": "sim",
            "mains": {"up": self.mains_up, "for_sec": round(since), "losses": self.losses,
                      "volts": r["supply_volts"], "amps": r["supply_amps"]},
            "battery": {"volts": r["battery_volts"], "amps": r["battery_amps"], "soc": round(soc, 3),
                        "runtime_sec": None if left is None else round(left), "source": source},
            "load_w": round(load, 1),
            "relays": dict(self.relays),
            # Observed changes of mains in the last hour, newest first; never the commands behind them.
            "transitions": [{"up": up, "ago_sec": round(self.t - t)} for t, up in reversed(self.transitions) if self.t - t <= 3600],
            "next_shedding": self.next_notice(),
            "summary": f"{where} for {_duration(since)}, drawing {load:.0f} W, {cut}{runtime_text(left, soc, source)}",
        }

    def metrics(self) -> str:
        """Prometheus text format. ``_min`` is the lowest supply reading since the last scrape."""
        left, soc, _ = self.runtime()
        r, notice = self.reading, self.next_notice()
        lines = [
            "# TYPE power_mains_loss_total counter",
            f"power_mains_loss_total {self.losses}",
            f"power_mains_up {int(self.mains_up)}",
            f"power_supply_volts {r['supply_volts']}",
            f"power_supply_volts_min {r['supply_volts'] if self.supply_min is None else self.supply_min}",
            f"power_supply_amps {r['supply_amps']}",
            f"power_battery_volts {r['battery_volts']}",
            f"power_battery_amps {r['battery_amps']}",
            f"power_battery_soc_ratio {round(soc, 4)}",
            f"power_battery_runtime_seconds {'+Inf' if left is None else round(left)}",
            'power_backend_info{backend="sim"} 1',
            # ponytail: no power_node_watts from the sim, so it can't mask the Jetson's real rail readings.
            *(f'power_relay_on{{node="{n}"}} {int(on)}' for n, on in self.relays.items()),
        ]
        if notice:
            lines += [
                f"power_shedding_next_start_timestamp_seconds {notice['start'].timestamp():.0f}",
                f"power_shedding_next_end_timestamp_seconds {notice['end'].timestamp():.0f}",
            ]
        self.supply_min = None
        return "\n".join(lines) + "\n"

    def log(self, caller: str, change: str, reason: str, **detail) -> dict:
        entry = {"at": _now(), "caller": caller, "change": change, "reason": reason, **detail}
        with self.log_path.open("a") as f:
            f.write(json.dumps(entry, default=str) + "\n")
        return entry


class RelayRequest(BaseModel):
    on: bool
    reason: str = Field(default="", max_length=500)


class SupplyRequest(BaseModel):
    on: bool
    volts: float | None = Field(default=None, ge=0, le=60)
    reason: str = Field(default="", max_length=500)


class Notice(BaseModel):
    start: datetime
    end: datetime
    source: str = Field(default="", max_length=200)
    reason: str = Field(default="", max_length=500)

    @model_validator(mode="after")
    def _ordered(self):
        if self.start.tzinfo is None or self.end.tzinfo is None:
            raise ValueError("start and end need a time zone, e.g. 2026-12-11T08:00:00+03:00")
        if self.end <= self.start:
            raise ValueError("end must be after start")
        return self


class Reason(BaseModel):
    reason: str = Field(default="", max_length=500)


def create_app(config: Config, data_dir: Path, token: str) -> FastAPI:
    data_dir.mkdir(parents=True, exist_ok=True)
    sim = Sim(config, data_dir)

    async def tick() -> None:
        last = saved = time.monotonic()
        while True:
            await asyncio.sleep(1)
            now = time.monotonic()
            sim.step((now - last) * config.speedup)
            last = now
            if now - saved >= 60:
                sim.counter.save()
                saved = now

    @asynccontextmanager
    async def lifespan(_app):
        task = asyncio.create_task(tick())
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            sim.counter.save()

    app = FastAPI(title="power-aiops power service", lifespan=lifespan)
    app.state.sim = sim

    def operator(request: Request, authorization: str = Header(default="")) -> str:
        """The caller's name (``X-Caller``, else its address), once the token checks out."""
        if not token:
            raise HTTPException(503, "POWER_TOKEN is not set, so no change is accepted")
        if not secrets.compare_digest(authorization.encode(), f"Bearer {token}".encode()):
            raise HTTPException(401, "this needs the operator's token")
        return (request.headers.get("x-caller") or (request.client.host if request.client else "unknown"))[:64]

    @app.get("/metrics", response_class=PlainTextResponse)
    async def metrics() -> str:
        return sim.metrics()

    @app.get("/state")
    async def state() -> dict:
        return sim.state()

    @app.get("/runtime")
    async def runtime(load_w: float = Query(ge=0, le=10000)) -> dict:
        left, soc, source = sim.runtime(load_w)
        return {"load_w": load_w, "runtime_sec": None if left is None else round(left), "soc": round(soc, 3),
                "source": source, "summary": f"At {load_w:g} W: {runtime_text(left, soc, source)}"}

    @app.post("/relays/{node}")
    async def relay(node: str, body: RelayRequest, caller: str = Depends(operator)) -> dict:
        if node in config.protected:
            raise HTTPException(403, f"{node} is protected: its branch has no relay")
        if node not in sim.relays:
            raise HTTPException(404, f"no relay for {node!r}; relays: {', '.join(sim.relays)}")
        was, sim.relays[node] = sim.relays[node], body.on
        sim.step(0)
        sim.log(caller, "relay", body.reason, node=node, on=body.on, was=was)
        return {"node": node, "on": body.on, "was": was}

    @app.get("/schedule")
    async def schedule() -> dict:
        return {"notices": sim.schedule}

    @app.post("/schedule")
    async def add_notice(body: Notice, caller: str = Depends(operator)) -> dict:
        notice = {"start": body.start, "end": body.end, "source": body.source}
        sim.schedule.append(notice)
        sim.log(caller, "schedule", body.reason, **notice)
        return {"notices": sim.schedule}

    @app.delete("/schedule")
    async def clear_schedule(caller: str = Depends(operator)) -> dict:
        sim.log(caller, "schedule cleared", "", removed=len(sim.schedule))
        sim.schedule.clear()
        return {"notices": []}

    @app.post("/supply")
    async def supply(body: SupplyRequest, caller: str = Depends(operator)) -> dict:
        sim.supply_on = body.on
        if body.volts is not None:
            sim.supply_volts = body.volts
        sim.step(0)
        sim.log(caller, "supply", body.reason, on=body.on, volts=sim.supply_volts)
        return {"on": sim.supply_on, "volts": sim.supply_volts}

    @app.post("/reset")
    async def reset(body: Reason | None = None, caller: str = Depends(operator)) -> dict:
        sim.reset()
        sim.log(caller, "reset", body.reason if body else "")
        return sim.state()

    @app.get("/log")
    async def log(since: datetime | None = None, caller: str = Depends(operator)) -> dict:
        try:
            lines = sim.log_path.read_text().splitlines()
        except FileNotFoundError:
            lines = []
        if since is not None:
            since = since if since.tzinfo else since.replace(tzinfo=UTC)
        entries = []
        for line in lines:
            try:
                entry = json.loads(line)
                at = datetime.fromisoformat(entry["at"])
            except (ValueError, KeyError, TypeError):
                continue  # a line torn by a crash mid-write
            if since is None or at >= since:
                entries.append(entry)
        return {"entries": entries}

    return app


def main() -> None:
    import uvicorn

    data = Path(os.environ.get("POWER_DATA_DIR", "data"))
    app = create_app(load_config(Path(os.environ.get("POWER_CONFIG", data / "power.toml"))), data, os.environ.get("POWER_TOKEN", ""))
    uvicorn.run(app, host=os.environ.get("POWER_HOST", "127.0.0.1"), port=int(os.environ.get("POWER_PORT", "9300")))


if __name__ == "__main__":
    main()
