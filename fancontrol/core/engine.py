"""The control loop.

One :meth:`ControlEngine.tick` does the whole job: read every sensor, evaluate
every curve, shape the result for each control and write the PWM values.
Everything that makes fan control safe rather than merely functional lives
here — the failsafe when a sensor disappears, the critical-temperature
override, the slew limiting and the spin-up kick for fans that were stopped.
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from ..hw.base import PwmOutput, StartingPwmError
from ..hw.registry import HardwareRegistry
from .curves import CurveEvaluator, EvalContext
from .models import Config, Control, clamp
from .safety import CriticalState, OutputSafety, limit_target, number, temperature_dependencies, validate_safety

log = logging.getLogger(__name__)

#: How many consecutive ticks a fan may read 0 RPM while being driven before
#: we flag it as stalled.
STALL_TICKS = 5
SAFETY_FAILURE_LIMIT = 3
SAFETY_RPM_GRACE = 3.0


@dataclass
class ControlRuntime:
    """Per-control state that has to survive between ticks."""

    #: Percentage we last wrote to the hardware.
    applied_percent: float = 0.0
    #: Percentage the curve asked for, before slew limiting.
    requested_percent: float = 0.0
    #: While set, the control is being kicked to ``start_percent`` to get a
    #: stopped fan moving again.
    kick_until: float = 0.0
    stall_ticks: int = 0
    stalled: bool = False
    last_error: str = ""
    #: The output is currently with the firmware because it is cool enough.
    with_firmware: bool = False
    safety: OutputSafety = field(default_factory=OutputSafety)


@dataclass
class EngineStatus:
    """A snapshot of the last tick, handed to the UI over D-Bus."""

    timestamp: float = 0.0
    control_enabled: bool = True
    critical: bool = False
    temperatures: dict[str, float | None] = field(default_factory=dict)
    fans: dict[str, float | None] = field(default_factory=dict)
    curve_values: dict[str, float] = field(default_factory=dict)
    curve_errors: dict[str, str] = field(default_factory=dict)
    controls: dict[str, dict[str, Any]] = field(default_factory=dict)
    messages: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp,
            "control_enabled": self.control_enabled,
            "critical": self.critical,
            "temperatures": self.temperatures,
            "fans": self.fans,
            "curve_values": self.curve_values,
            "curve_errors": self.curve_errors,
            "controls": self.controls,
            "messages": self.messages,
        }


class ControlEngine:
    def __init__(self, registry: HardwareRegistry, config: Config,
                 *, clock: Callable[[], float] | None = None,
                 boot_clock: Callable[[], float] | None = None) -> None:
        problems = validate_safety(config)
        if problems:
            raise ValueError("; ".join(problems))
        self.clock = clock or (lambda: time.monotonic())
        self.boot_clock = boot_clock or clock or (lambda: time.clock_gettime(time.CLOCK_BOOTTIME))
        self._sleep_offset: float | None = None
        self.prepare_safety: Callable[[PwmOutput], None] | None = None
        self.persist_safety_fault: Callable[[str, str], bool] | None = None
        self.finish_safety: Callable[[PwmOutput], None] | None = None
        self._critical_state = CriticalState()
        self._safety_faults: dict[str, str] = {}
        self._safety_handoffs: set[str] = set()
        self.registry = registry
        self.config = config
        self.evaluator = CurveEvaluator(config)
        self.runtime: dict[str, ControlRuntime] = {}
        self.status = EngineStatus()
        self._last_tick: float | None = None
        #: Readings from the current tick, for decisions made per control.
        self._temperatures: dict[str, float | None] = {}
        #: Controls the user is temporarily driving by hand from the UI,
        #: mapped to the percentage they asked for. Cleared on release.
        self.overrides: dict[str, float] = {}
        #: Controls the loop must not touch at all, because something else is
        #: driving them directly - currently only the calibration routine.
        self.paused: set[str] = set()

        self.configure_outputs()

    def configure_outputs(self) -> None:
        # Reconfigured dependencies or rediscovery interrupt the observation chain.
        self._reset_recovery_dwell()
        self.settling_warnings: dict[str, list[str]] = {}
        for output in self.registry.controls.values():
            policy = self.config.settings.settling_policy(output.id)
            output.configure_settling(policy)
            if output.control_health()["state"] == "unsupported":
                continue
            warnings = policy.compatibility_warnings(self.config.settings.update_interval)
            if warnings:
                self.settling_warnings[output.id] = warnings
                for warning in warnings:
                    log.warning("%s: %s", output.id, warning)

    # ------------------------------------------------------------------
    # configuration

    def protection_blocks_config(self, config: Config) -> bool:
        """Keep the bindings and recovery policy that govern an active demand."""
        return config != self.config and (
            bool(self._critical_state.triggers)
            or any(runtime.safety.reasons or runtime.safety.phase != "normal"
                   for runtime in self.runtime.values())
        )

    def set_config(self, config: Config, *,
                   verify_handback: Callable[[], dict[str, str]] | None = None,
                   before_apply: Callable[[], None] | None = None) -> dict[str, str]:
        """Swap the configuration in, releasing controls that are gone."""

        old_outputs = {c.output_id for c in self.config.controls if c.enabled}
        new_outputs = {c.output_id for c in config.controls if c.enabled}
        errors = self.registry.release_all(old_outputs - new_outputs)
        if verify_handback is not None:
            errors.update(verify_handback())
        if errors:
            return errors
        if before_apply is not None:
            before_apply()

        for output in self.registry.controls.values():
            output.invalidate_command_cache()
        old_bindings = {c.id: c.output_id for c in self.config.controls}
        self.config = config
        self.configure_outputs()
        self.evaluator.reconfigure(config)
        alive = {c.id for c in config.controls if old_bindings.get(c.id) == c.output_id}
        self.runtime = {k: v for k, v in self.runtime.items() if k in alive}
        return errors

    # ------------------------------------------------------------------
    # manual override

    def set_override(self, control_id: str, percent: float | None) -> None:
        if percent is None:
            self.overrides.pop(control_id, None)
        else:
            self.overrides[control_id] = clamp(percent, 0.0, 100.0)

    # ------------------------------------------------------------------
    # pausing

    def pause(self, control_id: str) -> None:
        """Stop writing to a control so something else can drive it.

        Without this the loop keeps writing its own value every tick and fights
        whatever set the PWM, which is exactly what calibration does.
        """

        self.paused.add(control_id)

    def resume(self, control_id: str) -> None:
        runtime = self.runtime.get(control_id)
        if runtime is not None:
            # The hardware is wherever the other writer left it, so forget what
            # we thought was applied: otherwise the slew limiter would ramp from
            # a value that was never there.
            runtime.applied_percent = 0.0
            runtime.kick_until = 0.0
        self.paused.discard(control_id)

    # ------------------------------------------------------------------
    # the loop

    def tick(self) -> EngineStatus:
        samples = {}
        for sensor_id, sensor in self.registry.temps.items():
            try:
                samples[sensor_id] = sensor.sample(self.clock)
            except OSError:
                samples[sensor_id] = (None, self.clock())
        fans, fan_samples = {}, {}
        for sensor_id, sensor in self.registry.fans.items():
            started = self.clock()
            try:
                rpm = sensor.read()
            except OSError:
                rpm = None
            valid = type(rpm) in (int, float) and math.isfinite(rpm) and rpm >= 0
            fans[sensor_id] = rpm if valid else None
            fan_samples[sensor_id] = (
                started, "rotating" if valid and rpm > 0 else "zero" if valid
                else "unavailable" if rpm is None else "invalid",
            )
        now = self.clock()
        dt = 0.0 if self._last_tick is None else max(0.0, now - self._last_tick)
        self._last_tick = now

        timeout = self.config.settings.temperature_timeout_seconds
        temperatures = {}
        invalid = {}
        for sensor_id, (value, timestamp) in samples.items():
            if value is None:
                invalid[sensor_id] = "unavailable"
            elif not number(value, -50, 200):
                invalid[sensor_id] = "invalid"
            elif not number(now - timestamp, 0, timeout) or now - timestamp >= timeout:
                invalid[sensor_id] = "stale"
            temperatures[sensor_id] = None if sensor_id in invalid else value
        self._temperatures = temperatures
        dependencies = temperature_dependencies(self.config)
        used = set().union(*dependencies.values())
        gap = min(timeout, max(0.2, self.config.settings.update_interval) * 1.5)
        offset = self.boot_clock() - now
        if self._sleep_offset is not None and offset - self._sleep_offset > 0.5:
            self._reset_recovery_dwell()
        self._sleep_offset = offset
        sample_times = {sensor_id: timestamp for sensor_id, (_, timestamp) in samples.items()}
        critical_reasons = self._critical_state.update(
            self.config.settings, used, temperatures, sample_times, now, gap
        )

        ctx = EvalContext(
            temperatures=temperatures,
            dt=dt,
            control_values={control_id: rt.applied_percent for control_id, rt in self.runtime.items()},
        )
        curve_values, curve_errors = self.evaluator.evaluate_all(ctx)
        status = EngineStatus(
            timestamp=time.time(),
            control_enabled=self.config.settings.control_enabled,
            critical=bool(critical_reasons),
            temperatures=temperatures,
            fans=fans,
            curve_values=curve_values,
            curve_errors=curve_errors,
            messages=[f"{reason}: requesting full speed within safety limits" for reason in critical_reasons],
        )
        for control in self.config.controls:
            sensor_ids = dependencies.get(control.id, ())
            reasons = [f"temperature sensor {sensor_id!r} is {invalid.get(sensor_id, 'missing')}"
                       for sensor_id in sorted(sensor_ids) if temperatures.get(sensor_id) is None]
            expiries = [samples[sensor_id][1] + timeout for sensor_id in sensor_ids
                        if temperatures.get(sensor_id) is not None]
            valid_until = min(expiries, default=None)
            control_now = self.clock()
            if valid_until is not None and control_now >= valid_until:
                reasons.append("temperature feedback became stale during this control iteration")
            sampled_at, rpm_state = fan_samples.get(
                control.fan_sensor_id, (None, "unavailable" if control.fan_sensor_id else "unmonitored"),
            )
            rpm_feedback = {"state": rpm_state, "sampled_at_monotonic": sampled_at,
                            "valid_until_monotonic": None}
            if sampled_at is not None:
                policy = self.config.settings.settling_policy(control.output_id)
                rpm_feedback["valid_until_monotonic"] = sampled_at + policy.feedback_timeout_seconds
            entry = self._apply_control(control, curve_values, curve_errors, fans.get(control.fan_sensor_id),
                                        rpm_feedback, dt,
                                        critical_reasons, reasons, control_now,
                                        valid_until - timeout if valid_until is not None else now, gap)
            entry["temperature_valid_until_monotonic"] = valid_until
            status.controls[control.id] = entry

        self.status = status
        return status

    def _reset_recovery_dwell(self) -> None:
        self._critical_state.dwell.reset()
        for runtime in self.runtime.values():
            runtime.safety.dwell.reset()

    def load_safety_fault(self, output_id: str, reason: str) -> None:
        self._safety_faults[output_id] = reason

    def _latch_safety_failure(self, output_id: str, reason: str) -> None:
        if output_id not in self._safety_faults:
            self._safety_faults[output_id] = reason
            log.error("%s: safety control latched: %s", output_id, reason)

    def _report_safety_failure(self, output, entry: dict) -> None:
        reason = self._safety_faults[output.id]
        entry["safety_fault"] = reason
        entry["error"] = reason
        entry["managed"] = False
        if self.persist_safety_fault is not None and not self.persist_safety_fault(output.id, reason):
            entry["safety"]["fallback"] = "journal unavailable; cooling needs operator verification"
        elif output.kernel_safety_handoff():
            entry["safety"]["fallback"] = "kernel watchdog or ownership recovery"
        elif output.acquired and output.safety_handoff_allowed():
            if output.id not in self._safety_handoffs:
                self._safety_handoffs.add(output.id)
                error = self.registry.release_all((output.id,)).get(output.id)
                if error:
                    self._safety_faults[output.id] = f"{reason}; firmware handback failed: {error}"
                    entry["safety_fault"] = entry["error"] = self._safety_faults[output.id]
            entry["safety"]["fallback"] = ("firmware handback unverified" if output.acquired
                                           else "firmware mode verified")
        else:
            entry["safety"]["fallback"] = ("operator verification required" if output.acquired
                                           else "output left unowned")
        entry["health"] = output.control_health()

    def _target_percent(
        self,
        control: Control,
        curve_values: dict[str, float],
        curve_errors: dict[str, str],
    ) -> tuple[float, str]:
        """The raw percentage asked for, plus an error string if any."""

        if control.id in self.overrides:
            return self.overrides[control.id], ""
        if not control.curve_id:
            return control.manual_percent, ""
        if control.curve_id in curve_values:
            return curve_values[control.curve_id], ""
        reason = curve_errors.get(control.curve_id, "curve could not be evaluated")
        return self.config.settings.failsafe_percent, reason

    def _leave_to_firmware(
        self,
        control: Control,
        rt: ControlRuntime,
        output: Any,
        safety_active: bool,
        entry: dict[str, Any],
    ) -> bool:
        """Use configured cool-temperature delegation outside active safety."""

        if control.firmware_below <= 0:
            rt.with_firmware = False
            return False

        temperature = self._temperatures.get(control.firmware_sensor_id)
        if safety_active or temperature is None:
            hand_over = False
        elif temperature >= control.firmware_below:
            hand_over = False
        elif temperature < control.firmware_below - control.firmware_hysteresis:
            hand_over = True
        else:
            hand_over = rt.with_firmware  # in between: keep what we had

        if not hand_over:
            if rt.with_firmware:
                # Start the slew limiter from wherever the firmware left the fan
                # rather than from a speed we last wrote minutes ago.
                rt.applied_percent = entry.get("hardware_percent") or 0.0
                rt.kick_until = 0.0
            rt.with_firmware = False
            return False

        if output.acquired:
            error = self.registry.release_all((output.id,)).get(output.id)
            if error:
                entry["error"] = error
        rt.with_firmware = not output.acquired
        entry["with_firmware"] = rt.with_firmware
        entry["requested_percent"] = 0.0
        entry["applied_percent"] = entry["hardware_percent"] or 0.0
        return True

    def _apply_control(
        self,
        control: Control,
        curve_values: dict[str, float],
        curve_errors: dict[str, str],
        rpm: float | None,
        rpm_feedback: dict[str, Any],
        dt: float,
        critical_reasons: list[str],
        sensor_reasons: list[str],
        now: float,
        evidence_at: float,
        observation_gap: float,
    ) -> dict[str, Any]:
        rt = self.runtime.setdefault(control.id, ControlRuntime())
        output = self.registry.controls.get(control.output_id)
        settings = self.config.settings
        if control.curve_id and control.curve_id not in curve_values:
            sensor_reasons.append(curve_errors.get(control.curve_id, "curve could not be evaluated"))
        if control.enabled:
            rt.safety.observe(sensor_reasons, evidence_at, now,
                              settings.emergency_recovery_seconds, observation_gap)
        triggers = [*critical_reasons, *rt.safety.reasons] if control.enabled else []
        safety_active = bool(triggers)
        previous_phase = rt.safety.phase
        phase = ("critical" if critical_reasons else "failsafe") if safety_active else "normal"
        failsafe = settings.failsafe_percent or 100.0
        if phase == "failsafe" and not settings.failsafe_percent:
            triggers.append("zero failsafe setting requests full cooling within safety limits")
        recovering = not safety_active and previous_phase != "normal"
        rt.safety.phase = phase

        entry: dict[str, Any] = {
            "id": control.id,
            "name": control.name,
            "output_id": control.output_id,
            "enabled": control.enabled,
            "managed": False,
            "available": output is not None,
            "rpm": rpm,
            "rpm_feedback": rpm_feedback,
            "stalled": False,
            "error": "",
            "kicking": False,
            "paused": False,
            "with_firmware": False,
            "shaped_percent": None,
            "commanded_percent": None,
            "health": {"state": "unmanaged", "ownership": "unowned"},
            "safety": {"state": phase, "triggers": triggers, "accepted": False,
                       "target_percent": None, "restrictions": {}},
        }

        if output is None:
            # A control the user deliberately turned off is not a problem worth
            # shouting about, even when its hardware is missing - that is the
            # normal state of an imported control with nothing to drive here.
            if control.enabled:
                if safety_active and previous_phase != "normal":
                    self._latch_safety_failure(control.output_id, "output disappeared during cooling demand")
                    if self.persist_safety_fault is not None:
                        self.persist_safety_fault(control.output_id, self._safety_faults[control.output_id])
                rt.last_error = f"output {control.output_id!r} was not found"
                entry["error"] = rt.last_error
                entry["health"] = {"state": "unavailable", "ownership": "unowned",
                                   "reason": rt.last_error}
            entry["requested_percent"] = 0.0
            entry["applied_percent"] = 0.0
            entry["hardware_percent"] = None
            return entry

        entry["hardware_percent"] = output.read_percent()

        if control.id in self.paused:
            entry["paused"] = True
            entry["requested_percent"] = 0.0
            entry["applied_percent"] = entry["hardware_percent"] or 0.0
            return entry

        if not control.enabled or not settings.control_enabled:
            enabled_alias = settings.control_enabled and any(
                c is not control and c.enabled and c.output_id == output.id for c in self.config.controls
            )
            if output.acquired and not enabled_alias:
                error = self.registry.release_all((output.id,)).get(output.id)
                if error:
                    entry["error"] = error
            if output.id in self._safety_faults:
                reason = self._safety_faults[output.id]
                entry["safety_fault"] = reason
                if self.persist_safety_fault is not None:
                    self.persist_safety_fault(output.id, reason)
            entry["health"] = output.control_health()
            entry["requested_percent"] = 0.0
            entry["applied_percent"] = entry["hardware_percent"] or 0.0
            return entry

        if output.restore_pending and (safety_active or recovering):
            self._latch_safety_failure(output.id, "ownership could not be verified during cooling demand")

        if output.id in self._safety_faults:
            self._report_safety_failure(output, entry)
            entry["requested_percent"] = 100.0 if phase == "critical" else (
                failsafe if phase == "failsafe" else 0.0)
            entry["applied_percent"] = rt.applied_percent
            return entry

        if output.restore_pending:
            error = self.registry.release_all((output.id,)).get(output.id)
            if error:
                entry["error"] = error
            entry["health"] = output.control_health()
            entry["requested_percent"] = 0.0
            entry["applied_percent"] = entry["hardware_percent"] or 0.0
            return entry

        if not recovering and self._leave_to_firmware(control, rt, output, safety_active, entry):
            entry["health"] = output.control_health()
            if entry["with_firmware"] and self.finish_safety is not None:
                self.finish_safety(output)
            return entry

        requested, error = self._target_percent(control, curve_values, curve_errors)
        if safety_active:
            requested = 100.0 if phase == "critical" else failsafe
            error = "; ".join(rt.safety.reasons)
        rt.requested_percent = requested
        previous_applied = rt.applied_percent
        shaped = None
        starting_bounds = None
        if control.safety_min_percent is not None or control.safety_max_percent is not None:
            starting_bounds = (control.safety_min_percent or 0,
                               control.safety_max_percent if control.safety_max_percent is not None else 100)

        try:
            if safety_active:
                if starting_bounds is not None:
                    output.check_starting_pwm(starting_bounds)
                if self.prepare_safety is not None:
                    self.prepare_safety(output)
                # Never reduce established cooling on entry or a change of
                # trigger unless an explicit safety or driver limit requires it.
                retained = rt.applied_percent if output.acquired else 0.0
                if previous_phase in ("normal", "recovery") or not output.acquired:
                    retained = max(retained, entry["hardware_percent"] or 0.0)
                demand = max(requested, retained)
                shaped, limits = limit_target(output, control, demand)
                entry["safety"].update(target_percent=shaped, restrictions=limits,
                                       retained_duty_floor_percent=retained)
                rt.kick_until = 0.0
            else:
                shaped = self._shape(control, output, rt, requested, dt, now)
                if recovering:
                    step = min(control.step_down or settings.emergency_step_down,
                               settings.emergency_step_down) * min(dt, 1.0)
                    if shaped < rt.applied_percent - step:
                        shaped = rt.applied_percent - step
                        rt.safety.phase = entry["safety"]["state"] = "recovery"
                if starting_bounds is not None:
                    shaped, limits = limit_target(output, control, shaped, emergency=False)
                    entry["safety"]["restrictions"] = limits
            if starting_bounds is not None:
                output.set_bounded_percent(shaped, starting_bounds, safety=safety_active)
            elif safety_active:
                output.set_safety_percent(shaped)
            else:
                output.set_percent(shaped)
            entry["command_accepted"] = True
            rt.applied_percent = shaped
            rt.last_error = error
            rt.safety.failures = 0
        except OSError as exc:
            rt.last_error = str(exc)
            log.warning("cannot drive %s: %s", control.output_id, exc)
            if isinstance(exc, StartingPwmError):
                if safety_active and self.finish_safety is not None:
                    self.finish_safety(output)
            elif safety_active or recovering:
                rt.safety.failures += 1
                if recovering:
                    rt.safety.phase = entry["safety"]["state"] = "recovery"
                if output.restore_pending or rt.safety.failures >= SAFETY_FAILURE_LIMIT:
                    self._latch_safety_failure(output.id, rt.last_error)

        entry["shaped_percent"] = round(shaped, 2) if shaped is not None else None
        entry["safety"]["failed_submissions"] = rt.safety.failures
        health = output.control_health()
        if not entry.get("command_accepted"):
            health["healthy"] = False
            if health["state"] not in ("mismatch", "unavailable", "restoring"):
                health.update(state="command_failed", reason=rt.last_error)
        entry["health"] = health
        entry["commanded_percent"] = health.get(
            "commanded_percent", rt.applied_percent if "command_accepted" in entry else None
        )
        if safety_active and entry.get("command_accepted"):
            commanded = entry["commanded_percent"]
            entry["safety"]["accepted"] = commanded is not None and abs(commanded - shaped) < 0.02
            if not entry["safety"]["accepted"]:
                self._latch_safety_failure(output.id, "backend command did not match the bounded safety target")
            elif health.get("faulted") and health.get("retries", 0) >= health.get("retry_limit", 0):
                self._latch_safety_failure(output.id, health["reason"])
        pwm_settled = entry.get("command_accepted") and health["state"] in ("settled", "unsupported")
        rpm_expiry = rpm_feedback["valid_until_monotonic"]
        if rpm_feedback["state"] in ("rotating", "zero") and self.clock() >= rpm_expiry:
            rpm_feedback["state"] = "stale"
        if (rpm_feedback["state"] == "zero" and not safety_active and pwm_settled
                and entry["commanded_percent"] == 0 and control.allow_stop and output.can_stop):
            rpm_feedback["state"] = "permitted-stop"
        if safety_active and pwm_settled:
            if (previous_phase not in ("critical", "failsafe")
                    or rt.safety.pwm_settled_at is None or shaped != previous_applied):
                rt.safety.pwm_settled_at = now
        else:
            rt.safety.pwm_settled_at = None
        rpm_ready = not safety_active or (
            rt.safety.pwm_settled_at is not None and now - rt.safety.pwm_settled_at >= SAFETY_RPM_GRACE
        )
        if pwm_settled and rpm_ready:
            duty = entry["commanded_percent"]
            fresh_rpm = rpm if rpm_feedback["state"] in ("rotating", "zero") else None
            self._update_stall(control, rt, fresh_rpm, shaped if duty is None else duty)
        else:
            rt.stall_ticks = 0
            rt.stalled = False

        entry.update(
            {
                "managed": True,
                "requested_percent": round(requested, 2),
                "applied_percent": round(rt.applied_percent, 2),
                "stalled": rt.stalled,
                "error": rt.last_error,
                "kicking": now < rt.kick_until,
            }
        )
        if (entry["safety"]["state"] == "normal" and entry.get("command_accepted")
                and health.get("state") in ("settled", "unsupported")
                and self.finish_safety is not None):
            self.finish_safety(output)
        if safety_active and rt.stalled:
            self._latch_safety_failure(output.id, "tachometer reports a stall after PWM settled")
        if output.id in self._safety_faults:
            self._report_safety_failure(output, entry)
        return entry

    def _shape(
        self,
        control: Control,
        output: Any,
        rt: ControlRuntime,
        requested: float,
        dt: float,
        now: float,
    ) -> float:
        """Turn the curve's number into the value actually written."""

        value = requested + control.offset_percent

        # Stopping the fan is opt-in. FanControl keeps the stop point separate
        # from the running minimum, because the speed at which a fan stops and
        # the slowest speed you want it to run at are not the same number.
        stop_threshold = control.stop_percent if control.stop_percent > 0 else control.min_percent
        if control.allow_stop and output.can_stop and value < stop_threshold:
            value = 0.0
        else:
            # Never leave it between zero and the floor, which is exactly where
            # a fan stalls instead of turning slowly.
            value = max(value, control.min_percent)
        value = clamp(value, 0.0, control.max_percent)

        # A fan that was stopped needs more than its running minimum to start
        # turning at all, so hold start_percent briefly before settling down.
        if value > 0.0 and rt.applied_percent <= 0.0 and control.start_percent > value:
            rt.kick_until = now + max(0.0, control.start_duration)
        if now < rt.kick_until and value > 0.0:
            value = max(value, control.start_percent)
        elif value <= 0.0:
            rt.kick_until = 0.0

        # Slew limiting smooths out audible jumps. It is deliberately skipped
        # while kicking and when going to a full stop.
        if dt > 0 and now >= rt.kick_until:
            if value > rt.applied_percent and control.step_up > 0:
                value = min(value, rt.applied_percent + control.step_up * dt)
            elif value < rt.applied_percent and control.step_down > 0 and value > 0.0:
                value = max(value, rt.applied_percent - control.step_down * dt)

        return clamp(value, 0.0, 100.0)

    def _update_stall(
        self,
        control: Control,
        rt: ControlRuntime,
        rpm: float | None,
        applied: float,
    ) -> None:
        if not control.fan_sensor_id:
            rt.stalled = False
            return
        if applied <= 0.0 or rpm is None:
            rt.stall_ticks = 0
            rt.stalled = False
            return
        if rpm <= 0.0:
            rt.stall_ticks += 1
        else:
            rt.stall_ticks = 0
        was_stalled = rt.stalled
        rt.stalled = rt.stall_ticks >= STALL_TICKS
        if rt.stalled and not was_stalled:
            log.warning(
                "%s reads 0 RPM while driven at %.0f%%; raise its minimum or start percentage",
                control.name,
                applied,
            )

    # ------------------------------------------------------------------

    def shutdown(self) -> dict[str, str]:
        """Hand every control back to the firmware."""

        if self.config.settings.restore_on_exit:
            return self.registry.release_all()
        return {}
