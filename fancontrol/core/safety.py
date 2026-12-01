"""Thermal safety decisions, independent of ordinary acoustic shaping."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .models import Config, Control


def number(value, lower: float, upper: float) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and lower <= value <= upper


def validate_safety(config: Config) -> list[str]:
    problems = []
    settings = config.settings
    for name, lower, upper in (
        ("critical_temperature", 0, 200), ("failsafe_percent", 0, 100),
        ("emergency_hysteresis", 0, 30), ("emergency_recovery_seconds", 0, 120),
        ("emergency_step_down", 0.1, 100), ("temperature_timeout_seconds", 0.1, 300),
    ):
        if not number(getattr(settings, name), lower, upper):
            problems.append(f"{name} must be a finite number from {lower:g} to {upper:g}")
    enabled_outputs = set()
    for control in config.controls:
        if control.enabled and control.output_id:
            if control.output_id in enabled_outputs:
                problems.append(f"more than one enabled control uses output {control.output_id!r}")
            enabled_outputs.add(control.output_id)
        low, high = control.safety_min_percent, control.safety_max_percent
        if (low is not None and not number(low, 0, 100)
                or high is not None and not number(high, 1, 100)
                or low is not None and high is not None and number(low, 0, 100)
                and number(high, 1, 100) and low > high):
            problems.append(f"control {control.name!r}: invalid explicit safety PWM limits")
    return problems


def temperature_dependencies(config: Config) -> dict[str, set[str]]:
    curves = {curve.id: curve for curve in config.curves}
    controls = {control.id: control for control in config.controls if control.enabled}

    def dependencies(control: Control) -> set[str]:
        sensors = set()
        pending = [control.curve_id]
        seen = set()
        if control.firmware_below > 0 and control.firmware_sensor_id:
            sensors.add(control.firmware_sensor_id)
        while pending:
            name = pending.pop()
            if name in seen or name not in curves:
                continue
            seen.add(name)
            curve = curves[name]
            sensors.update(s for s in curve.sensor_ids() if s)
            pending.extend(curve.curve_refs())
            for ref in curve.control_refs():
                if ref in controls:
                    pending.append(controls[ref].curve_id)
        return sensors

    return {control.id: dependencies(control) for control in controls.values()}


SAFETY_PREFIX = "safety:"


@dataclass
class RecoveryDwell:
    first: float | None = None
    previous: float | None = None
    observed_at: float | None = None

    def reset(self) -> None:
        self.first = self.previous = self.observed_at = None

    def ready(self, evidence: float, now: float, duration: float, gap: float) -> bool:
        if (self.previous is None or evidence < self.previous or evidence - self.previous > gap
                or now - self.observed_at > gap):
            self.first = evidence
        self.previous = evidence
        self.observed_at = now
        return evidence - self.first >= duration


@dataclass
class CriticalState:
    triggers: dict[str, str] = field(default_factory=dict)
    dwell: RecoveryDwell = field(default_factory=RecoveryDwell)

    def update(self, settings, used, temperatures, sample_times, now: float, gap: float) -> list[str]:
        limit = settings.critical_temperature
        if limit <= 0:
            self.triggers.clear()
            self.dwell.reset()
            return []
        hot = {key: f"{key} is at {temperatures[key]:.1f} °C (limit {limit:.0f} °C)"
               for key in sorted(used) if temperatures.get(key) is not None
               and temperatures[key] >= limit}
        if hot:
            self.triggers.update(hot)
            self.dwell.reset()
        elif self.triggers:
            recovered = all(temperatures.get(key) is not None
                            and temperatures[key] < limit - settings.emergency_hysteresis
                            for key in self.triggers)
            if not recovered:
                self.dwell.reset()
            elif self.dwell.ready(min(sample_times[key] for key in self.triggers), now,
                                  settings.emergency_recovery_seconds, gap):
                self.triggers.clear()
                self.dwell.reset()
        reasons = []
        for key, reason in self.triggers.items():
            if temperatures.get(key) is None:
                reason = f"{key} triggered critical cooling and is now unavailable"
            elif key not in hot:
                reason = f"{key} triggered critical cooling; waiting for confirmed recovery"
            reasons.append(reason)
        return reasons


@dataclass
class OutputSafety:
    reasons: list[str] = field(default_factory=list)
    dwell: RecoveryDwell = field(default_factory=RecoveryDwell)
    phase: str = "normal"
    failures: int = 0
    pwm_settled_at: float | None = None

    def observe(self, reasons: list[str], evidence: float, now: float, duration: float, gap: float) -> None:
        if reasons:
            self.reasons = reasons
            self.dwell.reset()
        elif self.reasons and self.dwell.ready(evidence, now, duration, gap):
            self.reasons = []
            self.dwell.reset()


def quantized_bounds(low: float, high: float, steps: int) -> tuple[int, int]:
    return math.ceil(low * steps / 100 - 1e-9), math.floor(high * steps / 100 + 1e-9)


def limit_target(output, control: Control, demand: float, *, emergency: bool = True) -> tuple[float, dict]:
    lo, hi = output.safety_bounds()
    if not number(lo, 0, 100) or not number(hi, 0, 100) or lo > hi:
        raise OSError("backend reported an invalid safety PWM range")
    low = max(lo, control.safety_min_percent or 0)
    high = min(hi, control.safety_max_percent if control.safety_max_percent is not None else 100)
    # Cooling demands never command zero, even if normal control can stop.
    steps = output.safety_pwm_steps
    floor_raw, ceiling_raw = quantized_bounds(low, high, steps)
    floor_raw = max(int(emergency), floor_raw)
    if floor_raw > ceiling_raw:
        raise OSError("explicit safety limits and backend PWM range do not overlap")
    target = min(ceiling_raw, max(floor_raw, round(demand * steps / 100))) * 100 / steps
    return target, {"backend_min_percent": lo, "backend_max_percent": hi,
                    "configured_min_percent": control.safety_min_percent,
                    "configured_max_percent": control.safety_max_percent,
                    "effective_min_percent": floor_raw * 100 / steps,
                    "effective_max_percent": ceiling_raw * 100 / steps}
