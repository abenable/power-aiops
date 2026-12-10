"""Time left on battery, as the power plan's section 4 sets it out.

The power service computes it, and the benchmark's backup-runtime scorer imports this same
module, so the agent, the web card, the alert rules and the score all use one number.
"""

import json
import statistics
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

NAMEPLATE_SHARE = 0.5  # usable share of the nameplate until the discharge runs give a curve
GUARD_VOLTS = 0.4  # within this of cut-off, a falling voltage can cut the estimate
FULL_HOLD_SEC = 600  # at float with charge current below 0.02 C for this long means full


@dataclass(frozen=True)
class Battery:
    nameplate_wh: float = 84.0  # the budget's 12 V 7 Ah AGM
    capacity_ah: float = 7.0
    cutoff_volts: float = 10.5
    float_volts: float = 13.6
    # Set from the full-discharge check runs (proposal 3.7); it also absorbs ageing.
    capacity_factor: float = 1.0
    charge_efficiency: float = 0.85
    # (load W, Wh delivered from full to cut-off) from the discharge runs (proposal 3.5).
    curve: tuple[tuple[float, float], ...] = ()


def usable_wh(battery: Battery, load_w: float) -> tuple[float, str]:
    """Usable energy from full to cut-off at ``load_w``, and where the figure comes from.

    Linear between the curve's points, held at its end values beyond them.
    """
    if not battery.curve:
        return battery.nameplate_wh * NAMEPLATE_SHARE, "nameplate estimate"
    points = sorted(battery.curve)
    if load_w <= points[0][0]:
        return points[0][1], "runtime curve"
    for (w0, e0), (w1, e1) in zip(points, points[1:], strict=False):
        if load_w <= w1:  # here load_w > w0, so w1 > w0
            return e0 + (e1 - e0) * (load_w - w0) / (w1 - w0), "runtime curve"
    return points[-1][1], "runtime curve"


def runtime_left(
    battery: Battery, load_w: float, used_wh: float, volts: Sequence[tuple[float, float]] = ()
) -> tuple[float | None, float, str]:
    """``(seconds left at load_w, state of charge, source)``; seconds is None at zero load.

    ``volts`` is the last 5 minutes of ``(seconds, battery volts)`` while discharging. Once
    the battery is within ``GUARD_VOLTS`` of cut-off, a straight-line fit of it down to
    cut-off replaces the energy figure when it is shorter.
    """
    usable, source = usable_wh(battery, load_w)
    soc = min(1.0, max(0.0, 1 - used_wh / (usable * battery.capacity_factor)))
    if load_w <= 0:
        return None, soc, source
    left = max(0.0, (usable * battery.capacity_factor - used_wh) / load_w * 3600)
    if len(volts) >= 2 and volts[-1][1] - battery.cutoff_volts < GUARD_VOLTS:
        slope, intercept = statistics.linear_regression(*zip(*volts, strict=True))
        if slope < 0:
            fit = max(0.0, (intercept + slope * volts[-1][0] - battery.cutoff_volts) / -slope)
            if fit < left:
                return fit, soc, f"{source}, cut by the voltage trend"
    return left, soc, source


@dataclass
class EnergyCounter:
    """Energy taken from the battery since it was last full, kept across restarts."""

    path: Path | None = None
    used_wh: float = 0.0
    full_for: float = 0.0

    @classmethod
    def load(cls, path: Path) -> "EnergyCounter":
        """The saved counter; a missing file is a fresh install, taken as full."""
        try:
            return cls(path, float(json.loads(path.read_text())["used_wh"]))
        except FileNotFoundError:
            return cls(path)

    def add(self, battery: Battery, volts: float, amps: float, dt: float) -> None:
        """One reading, ``dt`` seconds long. Amps are positive while discharging."""
        wh = volts * amps * dt / 3600
        self.used_wh = max(0.0, self.used_wh + (wh if amps > 0 else wh * battery.charge_efficiency))
        at_float = volts >= battery.float_volts and 0 <= -amps < 0.02 * battery.capacity_ah
        self.full_for = self.full_for + dt if at_float else 0.0
        if self.full_for >= FULL_HOLD_SEC:
            self.used_wh = 0.0

    def save(self) -> None:
        if self.path is None:
            return
        tmp = self.path.with_suffix(".tmp")  # a crash mid-write must not lose the count
        tmp.write_text(json.dumps({"used_wh": round(self.used_wh, 4)}))
        tmp.replace(self.path)
