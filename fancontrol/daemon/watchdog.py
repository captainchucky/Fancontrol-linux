"""Device-level leases driven by the daemon's serialized control loop."""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass, field
from typing import Callable

from ..hw.hwmon import HwmonPwmOutput, HwmonWatchdog

log = logging.getLogger(__name__)
PREFIX = "watchdog:"
MIN_LEASE = 10
MAX_LEASE = 300


def _valid_interval(seconds: int, interval: float) -> bool:
    return (isinstance(interval, (float, int)) and math.isfinite(interval)
            and interval > 0 and 4 * max(0.2, interval) < seconds)


@dataclass
class Lease:
    interface: HwmonWatchdog
    outputs: list[HwmonPwmOutput] = field(default_factory=list)
    duration: int = 0
    deadline: float = 0
    sleep_offset: float = 0
    fault: str = ""
    degraded: str = ""
    decision: str = "idle"


class Watchdogs:
    def __init__(self, journal, save, *, clock=time.monotonic,
                 boot_clock: Callable[[], float] | None = None):
        self.journal = journal
        self.save = save
        self.clock = clock
        self.boot_clock = boot_clock or (lambda: time.clock_gettime(time.CLOCK_BOOTTIME))
        self.devices: dict[str, Lease] = {}

    def bind(self, outputs) -> None:
        self.devices.clear()
        for output in outputs:
            interface = getattr(output, "watchdog", None)
            if interface is None:
                continue
            key = PREFIX + output.device.key
            lease = self.devices.setdefault(key, Lease(interface))
            if interface is not lease.interface:
                self.fault(key, "ambiguous device identity")
            lease.outputs.append(output)
            output.clock = self.clock
            output.watchdog_check = lambda key=key: self.check(key)
            output.watchdog_fault = lambda reason, key=key: self.fault(key, reason)
            output.watchdog_owns_fallback = lambda lease=lease: bool(lease.duration or lease.fault)
        for lease in self.devices.values():
            lease.outputs.sort(key=lambda output: output.id)
        for key in self.devices.keys() & self.journal().keys():
            self.fault(key, "unresolved watchdog session from an earlier daemon or scan")

    def fault(self, key: str, reason: str) -> None:
        lease = self.devices[key]
        if not lease.fault:
            lease.fault = reason
            lease.decision = "fault latched"
            for output in lease.outputs:
                output.invalidate_command_cache()
            log.error("%s: %s; protected outputs require explicit recovery", key, reason)

    @staticmethod
    def key(output) -> str | None:
        return PREFIX + output.device.key if getattr(output, "watchdog", None) else None

    def protected(self, output) -> bool:
        key = self.key(output)
        return key in self.devices and (bool(self.devices[key].duration) or key in self.journal())

    def has_active_lease(self) -> bool:
        return any(lease.duration and not lease.fault for lease in self.devices.values())

    def has_open_session(self) -> bool:
        return any(key in self.journal() and not lease.fault for key, lease in self.devices.items())

    def preflight(self) -> None:
        for key, lease in self.devices.items():
            if not lease.duration or lease.fault:
                continue
            try:
                self.check(key)
                for output in lease.outputs:
                    if output.acquired:
                        output.verify_manual_ownership()
                    elif not output.in_firmware_mode():
                        raise OSError(f"unowned channel {output.id} is not verifiably automatic")
            except Exception as exc:
                self.fault(key, str(exc) or type(exc).__name__)

    def blocked_output(self, output_id: str) -> bool:
        for key, record in self.journal().items():
            lease = self.devices.get(key)
            if (key.startswith(PREFIX) and isinstance(record, dict)
                    and (lease is None or lease.fault)
                    and isinstance(record.get("outputs"), list)
                    and output_id in record["outputs"]):
                return True
        return False

    def _persist_session(self, key: str, lease: Lease, seconds: int) -> None:
        marker = {"identity": lease.interface.identity, "seconds": seconds,
                  "outputs": [channel.id for channel in lease.outputs],
                  "registration": {o.id: o.watchdog_registration() for o in lease.outputs}}
        self.save({**self.journal(), key: marker})

    def check(self, key: str) -> None:
        lease = self.devices[key]
        if lease.fault:
            raise OSError(f"{key}: {lease.fault}")
        try:
            configured = lease.interface.read()
            if lease.duration == 0:
                if configured != 0:
                    raise OSError("watchdog already armed; exclusive ownership is unknown")
                return
            if self.boot_clock() - self.clock() - lease.sleep_offset > 1:
                raise OSError("suspend/resume observed during watchdog lease")
            if self.clock() >= lease.deadline - lease.duration / 4:
                raise OSError("watchdog deadline reached or too close to renew safely")
            if configured != lease.duration:
                raise OSError(f"watchdog readback changed to {configured}; ownership uncertain")
        except Exception as exc:
            if lease.duration or key in self.journal() or any(o.acquired for o in lease.outputs):
                self.fault(key, str(exc))
                if key not in self.journal():
                    try:
                        self._persist_session(key, lease, 0)
                    except OSError:
                        log.exception("%s: could not persist ownership fault", key)
            if isinstance(exc, OSError):
                raise
            raise OSError(f"{key}: watchdog state could not be verified: {exc}") from exc

    def acquire(self, output, seconds: int, interval: float) -> None:
        key = self.key(output)
        if key is None:
            return
        self.check(key)
        lease = self.devices[key]
        if seconds == 0 and not lease.duration:
            # Persist the device relationship even without an owned lease.
            # A later foreign timeout may coincide with an unavailable journal.
            if key not in self.journal():
                self._persist_session(key, lease, 0)
            return
        if (type(seconds) is not int or not MIN_LEASE <= seconds <= MAX_LEASE
                or not _valid_interval(seconds, interval)):
            raise OSError("watchdog lease must be 10–300 seconds and exceed four control intervals")
        if output.saved_state()["enable"] != 2:
            raise OSError("protected acquisition requires original automatic mode (2)")
        if lease.duration:
            if lease.duration != seconds:
                raise OSError("pause protected outputs before changing watchdog duration")
            return
        if any(not channel.in_firmware_mode() for channel in lease.outputs):
            raise OSError("all device channels must be verifiably automatic before arming")
        if any(channel.id in self.journal() for channel in lease.outputs):
            raise OSError("unresolved output recovery prevents arming")
        self._persist_session(key, lease, seconds)
        try:
            if lease.interface.read() != 0:
                raise OSError("watchdog became armed by another controller")
            start = self.clock()
            lease.sleep_offset = self.boot_clock() - start
            lease.interface.write(seconds, expected=0)
            lease.duration = seconds
            lease.deadline = start + seconds
            self.check(key)
            lease.decision = "armed"
        except Exception as exc:
            self.fault(key, f"arming failed: {exc}")
            if isinstance(exc, OSError):
                raise
            raise OSError(lease.fault) from exc

    def failed_tick(self) -> None:
        for lease in self.devices.values():
            if lease.duration and not lease.fault:
                lease.degraded = "control iteration failed; renewal withheld"
                lease.decision = "withheld"

    def feedback_observations(self) -> dict[str, int]:
        return {output.id: output.feedback_observations for lease in self.devices.values()
                for output in lease.outputs}

    def finish_tick(
        self, controls, started: float, interval: float, required_tachs: set[str],
        prior_observations: dict[str, int],
    ) -> None:
        self.preflight()
        for key, lease in self.devices.items():
            if not lease.duration or lease.fault:
                continue
            held = [o for o in lease.outputs if o.acquired]
            if not held:
                continue
            try:
                self.check(key)
                if any(o.restore_pending for o in held):
                    raise OSError("output restoration or ownership is unresolved")
                held_ids = {output.id for output in held}
                device_ids = {output.id for output in lease.outputs}
                entries = [e for e in controls.values() if e["output_id"] in device_ids]
                active = [e for e in entries if e["output_id"] in held_ids]
                latched = next((e["safety_fault"] for e in active if e.get("safety_fault")), "")
                if latched:
                    raise OSError(f"emergency control failed: {latched}")
                feedback_errors = []
                for output in held:
                    health = output.control_health()
                    sampled_at = health.get("sampled_at_monotonic")
                    if (sampled_at is None or sampled_at < started
                            or output.feedback_observations == prior_observations.get(output.id)):
                        feedback_errors.append(f"{output.id}: no PWM observation in this control iteration")
                    elif not health["healthy"]:
                        feedback_errors.append(f"{output.id}: {health['reason'] or 'PWM feedback not verified'}")
                if (len(active) != len(held)
                        or any(e["error"] and not e.get("command_accepted") for e in entries)
                        or feedback_errors
                        or not _valid_interval(lease.duration, interval)
                        or self.clock() - started > lease.duration / 4
                        or any(not e.get("command_accepted") or e["stalled"]
                               or not e["health"].get("healthy", False)
                               or (e["id"] in required_tachs and e["rpm"] is None)
                               or (e["safety"]["state"] in ("critical", "failsafe")
                                   and not e["safety"]["accepted"])
                               or (e["safety"]["state"] not in ("critical", "failsafe")
                                   and e["temperature_valid_until_monotonic"] is not None
                                   and self.clock() >= e["temperature_valid_until_monotonic"])
                               for e in active)):
                    lease.degraded = (feedback_errors[0] if feedback_errors else
                                      "waiting for a healthy control iteration; renewal withheld")
                    lease.decision = "withheld"
                    continue
                lease.degraded = ""
                lease.decision = "not due"
                if self.clock() >= lease.deadline - lease.duration / 2:
                    start = self.clock()
                    lease.interface.write(lease.duration, expected=lease.duration)
                    if self.clock() >= lease.deadline:
                        raise OSError("renewal returned after the previous deadline")
                    lease.deadline = start + lease.duration
                    self.check(key)
                    lease.decision = "renewed"
            except Exception as exc:
                self.fault(key, f"lease health or renewal failure: {exc}")

    def idle(self) -> dict[str, str]:
        errors = {}
        for key, lease in self.devices.items():
            if lease.fault:
                errors[key] = lease.fault
            elif key in self.journal() and not any(o.acquired for o in lease.outputs):
                try:
                    self.check(key)
                    if any(o.id in self.journal() for o in lease.outputs):
                        raise OSError("device handback is unverified")
                    if lease.duration:
                        if any(not o.in_firmware_mode() for o in lease.outputs):
                            raise OSError("device handback is unverified")
                        lease.interface.write(0, expected=lease.duration)
                        if lease.interface.read() != 0:
                            raise OSError("watchdog disarm did not verify")
                    remaining = {k: v for k, v in self.journal().items() if k != key}
                    self.save(remaining)
                    lease.duration = 0
                    lease.decision = "idle"
                except Exception as exc:
                    self.fault(key, str(exc) or type(exc).__name__)
                    errors[key] = lease.fault
        return errors

    def record_ids(self, key: str) -> set[str]:
        lease = self.devices.get(key)
        return {key, *(output.id for output in lease.outputs)} if lease is not None else {key}

    def acknowledge(self, key: str, boot_id: str | None) -> None:
        lease = self.devices.get(key)
        marker = self.journal().get(key)
        if lease is None or not lease.fault or not isinstance(marker, dict):
            raise OSError("no matching watchdog fault to acknowledge")
        if (marker.get("identity") != lease.interface.identity
                or marker.get("outputs") != [o.id for o in lease.outputs]
                or lease.interface.read() != 0
                or any(not o.in_firmware_mode() for o in lease.outputs)):
            raise OSError("original device, zero lease and verified firmware modes are required")
        if "registration" in marker and marker["registration"] != {
            o.id: o.watchdog_registration() for o in lease.outputs
        }:
            raise OSError("original channel registration cannot be verified")
        ids = {key, *(o.id for o in lease.outputs)}
        for output_id, record in self.journal().items():
            if (output_id not in ids and isinstance(record, dict)
                    and record.get("watchdog") == key):
                raise OSError(f"recovery record references an unmatched channel: {output_id}")
        for output in lease.outputs:
            if output.id in self.journal():
                saved = self.journal()[output.id]
                if (not isinstance(saved, dict) or saved.get("watchdog", key) != key
                        or saved.get("boot_id", boot_id) != boot_id):
                    raise OSError(f"recovery record does not belong to this session: {output.id}")
                output.verify_watchdog_recovery(saved)
        self.save({k: v for k, v in self.journal().items() if k not in ids})
        for output in lease.outputs:
            output.finish_watchdog_recovery()
        lease.fault = lease.degraded = ""
        lease.decision = "idle"
        lease.duration = 0

    def status(self) -> dict:
        status = {}
        for key, lease in self.devices.items():
            try:
                configured = lease.interface.read()
            except OSError:
                configured = None
            owned = bool(lease.duration and not lease.fault and configured == lease.duration)
            status[key] = {"configured_seconds": configured, "owned": owned,
                           "fault": lease.fault, "degraded": lease.degraded,
                           "decision": lease.decision,
                           "external_or_unknown": bool(configured and not owned),
                           "outputs": [o.id for o in lease.outputs]}
        for key in self.journal():
            if key.startswith(PREFIX) and key not in status:
                status[key] = {"configured_seconds": None, "owned": False, "fault": "device unavailable"}
        return status
