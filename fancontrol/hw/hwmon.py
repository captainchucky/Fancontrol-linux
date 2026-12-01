"""Linux ``hwmon`` backend.

Reads and writes ``/sys/class/hwmon``. This covers motherboard super-I/O chips
(Nuvoton, ITE, ...), ``k10temp``/``coretemp``, ``amdgpu``, NVMe drives and
anything else that exposes the standard sysfs interface.

Identifier scheme: ``hwmon:<device-key>:<channel>``, for example
``hwmon:nct6798-platform-nct6775.656:temp2``. The device key is built from the
chip name and the stable device directory name rather than the ``hwmonN``
number, because that number changes between boots.

Set ``FANCONTROL_HWMON_ROOT`` to point the backend at a directory tree other
than ``/sys/class/hwmon``; the test-suite and the bundled simulator use it.
"""

from __future__ import annotations

import logging
import os
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from ..core.safety import quantized_bounds
from ..core.settling import SettlingPolicy, SettlingTracker
from .base import DeviceInfo, FanSensor, PwmOutput, StartingPwmError, TempSensor, sanitize

log = logging.getLogger(__name__)

DEFAULT_ROOT = "/sys/class/hwmon"

#: ``pwmN_enable`` values. 1 is manual on every driver that implements the
#: interface; 2 and above are the firmware's own automatic modes.
ENABLE_MANUAL = 1

PWM_MAX_RAW = 255
RESTORE_WAIT = 1.0
RESTORE_POLL = 0.05


class HwmonIdentityError(OSError):
    """The current attribute no longer belongs to the expected registration."""


# Keep the path-based I/O entry points for ordinary observation and fault injection.
# A control operation binds the expected identity only for its own attribute access.
_expected_attribute: ContextVar[tuple[Path, list, Callable[[bool], None] | None] | None] = ContextVar(
    "hwmon_expected_attribute", default=None,
)


@contextmanager
def _attribute_io(path: Path):
    binding = _expected_attribute.get()
    if binding is None or binding[0] != path:
        yield path
        return
    expected = binding[1]
    try:
        fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
    except OSError as exc:
        raise HwmonIdentityError(f"cannot open registered hwmon attribute {path}") from exc
    try:
        info = os.fstat(fd)
        if [info.st_dev, info.st_ino] != expected[1:]:
            raise HwmonIdentityError(f"hwmon attribute identity changed: {path}")
        _verify_attribute(path, expected)
        if binding[2] is not None:
            binding[2](True)
        # Reopen the pinned object, even if the discovery pathname changes.
        # A write-mode open must never truncate a replacement before verification.
        yield Path(f"/proc/self/fd/{fd}")
        _verify_attribute(path, expected)
    finally:
        os.close(fd)


def _verify_attribute(path: Path, expected: list) -> None:
    try:
        if _attribute_identity(path) == expected:
            return
    except OSError as exc:
        raise HwmonIdentityError(f"cannot verify registered hwmon attribute {path}") from exc
    raise HwmonIdentityError(f"hwmon attribute identity changed: {path}")


def _registered_io(operation, path: Path, identity: list, *args, before_write=None):
    token = _expected_attribute.set((path, identity, before_write))
    try:
        return operation(path, *args)
    finally:
        _expected_attribute.reset(token)


def hwmon_root() -> Path:
    return Path(os.environ.get("FANCONTROL_HWMON_ROOT", DEFAULT_ROOT))


def _read_text(path: Path) -> str | None:
    try:
        with _attribute_io(path) as pinned:
            return pinned.read_text(errors="replace").strip()
    except HwmonIdentityError:
        raise
    except (OSError, ValueError):
        return None


def _read_int(path: Path) -> int | None:
    raw = _read_text(path)
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _write_int(path: Path, value: int) -> bool:
    with _attribute_io(path) as pinned:
        try:
            pinned.write_text(f"{value}\n")
        except OSError as exc:
            log.warning("cannot write %s = %s: %s", path, value, exc)
            return False
    return True


def _device_key(chip_dir: Path, chip_name: str) -> str:
    """Build an identifier component that survives a reboot.

    ``/sys/class/hwmon/hwmon3`` is a symlink into ``/sys/devices/...``; the
    directory two levels up from the resolved path names the actual device
    (a platform device such as ``nct6775.656`` or a PCI address such as
    ``0000:2f:00.0``).
    """

    parts = [sanitize(chip_name)]
    try:
        resolved = chip_dir.resolve()
        # .../<device>/hwmon/hwmonN  ->  <device>
        candidate = resolved.parent.parent
        if candidate.name and candidate.name != "hwmon":
            parts.append(sanitize(candidate.name))
        subsystem = candidate / "subsystem"
        if subsystem.exists():
            parts.insert(1, sanitize(os.path.basename(os.path.realpath(subsystem))))
    except OSError:
        pass
    return "-".join(parts)


def _label(chip_dir: Path, channel: str, fallback: str) -> str:
    label = _read_text(chip_dir / f"{channel}_label")
    return label or fallback


@dataclass
class HwmonTempSensor(TempSensor):
    path: Path = field(default_factory=Path)

    def read(self) -> float | None:
        raw = _read_int(self.path)
        if raw is None:
            return None
        value = raw / 1000.0
        # Disconnected thermistors report obviously bogus values; treat them as
        # unavailable so a curve falls back to its failsafe instead of idling.
        if value <= -50.0 or value >= 200.0:
            return None
        return value


@dataclass
class HwmonFanSensor(FanSensor):
    path: Path = field(default_factory=Path)

    def read(self) -> float | None:
        raw = _read_int(self.path)
        if raw is None:
            return None
        return float(raw)


def _attribute_identity(path: Path) -> list:
    resolved = path.resolve(strict=True)
    info = resolved.stat()
    return [str(resolved), info.st_dev, info.st_ino]


@dataclass
class HwmonWatchdog:
    """The timeout attribute exposed by the verified out-of-tree nct6687 driver."""

    path: Path
    identity: list

    def read(self) -> int:
        seconds = _registered_io(_read_int, self.path, self.identity)
        if seconds is None or not 0 <= seconds <= 300:
            raise OSError("invalid watchdog timeout readback")
        return seconds

    def write(self, seconds: int, *, expected: int,
              before_write: Callable[[bool], None] | None = None) -> None:
        if self.read() != expected:
            raise OSError("watchdog timeout changed before write")
        if before_write is not None:
            before_write(False)
        if not _registered_io(_write_int, self.path, self.identity, seconds, before_write=before_write):
            raise OSError(f"cannot write watchdog timeout to {self.path}")


@dataclass
class HwmonPwmOutput(PwmOutput):
    safety_pwm_steps = PWM_MAX_RAW

    def safety_identity(self) -> dict:
        return {"backend": "hwmon", "registration": self._identity()}

    def verify_safety_firmware(self, saved: dict | None) -> None:
        mode = self._read_registered(self.enable_path) if self.enable_path is not None else None
        if mode is None or mode < 2:
            raise OSError("automatic hwmon mode could not be verified")
        if saved is not None:
            value = saved.get("value")
            if (type(saved.get("enable")) is not int or saved["enable"] != mode
                    or "value" not in saved or (value is not None and
                        (type(value) is not int or not 0 <= value <= PWM_MAX_RAW))
                    or saved.get("identity") != self._identity()):
                raise OSError("saved hwmon firmware mode or identity does not match")

    def safety_handoff_allowed(self) -> bool:
        return (self.enable_path is not None and self._saved_enable is not None
                and self._saved_enable >= 2)

    def kernel_safety_handoff(self) -> bool:
        return self.watchdog_owns_fallback is not None and self.watchdog_owns_fallback()

    path: Path = field(default_factory=Path)
    enable_path: Path | None = None
    watchdog: HwmonWatchdog | None = None
    watchdog_owns_fallback: Callable[[], bool] | None = field(default=None, init=False, repr=False)
    watchdog_check: Callable[[], None] | None = field(default=None, init=False, repr=False)
    watchdog_fault: Callable[[str], None] | None = field(default=None, init=False, repr=False)
    #: ``pwmN_enable`` value the firmware had before we took over.
    _saved_enable: int | None = None
    _saved_value: int | None = None
    _acquired: bool = False
    _saved_identity: list | None = None
    _registration: list = field(default_factory=list, init=False, repr=False)
    clock: Callable[[], float] = field(default_factory=lambda: lambda: time.monotonic(), repr=False)
    feedback_observations: int = field(default=0, init=False)
    _command_valid: bool = field(default=False, init=False)
    _safety_command: bool = field(default=False, init=False)
    _transition: SettlingTracker = field(
        default_factory=lambda: SettlingTracker(SettlingPolicy()), init=False)
    _restoration: SettlingTracker = field(
        default_factory=lambda: SettlingTracker(SettlingPolicy(), exact=True), init=False)

    @property
    def acquired(self) -> bool:
        return self._acquired

    @property
    def writable(self) -> bool:
        return os.access(self.path, os.W_OK)

    def read_percent(self) -> float | None:
        try:
            raw = self._read_registered(self.path)
        except HwmonIdentityError:
            return None
        if raw is None:
            return None
        return raw / PWM_MAX_RAW * 100.0

    def _identity(self) -> list:
        try:
            if self._current_identity() == self._registration:
                return self._registration
        except OSError as exc:
            raise HwmonIdentityError(f"cannot verify the registration of {self.id}") from exc
        raise HwmonIdentityError(f"{self.id} no longer identifies the registered output")

    def _current_identity(self) -> list:
        # Bind recovery to this registration, including the resolved path.
        # A configuration ID alone can collide or refer to a replacement chip.
        if self.enable_path is None and self.path.with_name(f"{self.path.name}_enable").exists():
            raise OSError(f"{self.id} now has an enable attribute; rescan required")
        identity = []
        paths = (self.path,) if self.enable_path is None else (self.path, self.enable_path)
        for attribute in paths:
            identity.extend(_attribute_identity(attribute))
        return identity

    def _attribute_access(self, operation, path: Path, *args):
        registration = self._saved_identity if self._acquired else self._registration
        index = 0 if path == self.path else 3
        expected = registration[index:index + 3] if registration else []
        if len(expected) != 3:
            raise HwmonIdentityError(f"no registered identity for {path}")
        try:
            return _registered_io(operation, path, expected, *args)
        except HwmonIdentityError:
            if self._acquired:
                self._lose_identity()
            raise

    def _read_registered(self, path: Path) -> int | None:
        return self._attribute_access(_read_int, path)

    def _write_registered(self, path: Path, value: int) -> bool:
        return self._attribute_access(_write_int, path, value)

    def saved_state(self) -> dict:
        return {
            "enable": self._saved_enable,
            "value": self._saved_value,
            "identity": self._saved_identity,
        }

    def adopt(self, state: dict) -> None:
        enable = state.get("enable")
        value = state.get("value")
        identity = state.get("identity")
        if (
            "enable" not in state or "value" not in state
            or (enable is not None and (type(enable) is not int or enable < 0))
            or (enable is None) != (self.enable_path is None)
            or (value is not None and (type(value) is not int or not 0 <= value <= PWM_MAX_RAW))
            or (enable in (None, ENABLE_MANUAL) and value is None)
            or identity != self._identity()
        ):
            raise OSError(f"invalid or unmatched hwmon recovery record for {self.id}")
        self.invalidate_command_cache()
        self._transition = SettlingTracker(self._transition.policy)
        self._restoration = SettlingTracker(self._restoration.policy, exact=True)
        self._saved_enable = enable
        self._saved_value = value
        self._saved_identity = identity
        self._acquired = self._restore_pending = True

    def _verify_starting_pwm(self, raw: int | None, bounds: tuple[float, float]) -> None:
        low, high = quantized_bounds(*bounds, PWM_MAX_RAW)
        if raw is None or not 0 <= raw <= PWM_MAX_RAW:
            raise StartingPwmError(f"cannot verify starting PWM on {self.path}")
        if not low <= raw <= high:
            raise StartingPwmError(f"starting PWM {raw} is outside the approved raw range {low}–{high}")

    def check_starting_pwm(self, bounds: tuple[float, float]) -> None:
        if not self._acquired:
            self._verify_starting_pwm(self._read_registered(self.path), bounds)

    def acquire(self, *, starting_bounds: tuple[float, float] | None = None) -> None:
        if self._restore_pending:
            raise OSError(f"{self.id} has an incomplete restoration")
        if self._acquired:
            return
        self.invalidate_command_cache()
        self._transition = SettlingTracker(self._transition.policy)
        self._restoration = SettlingTracker(self._restoration.policy, exact=True)
        self._saved_identity = self._identity()
        self._saved_value = self._read_registered(self.path)
        if self._saved_value is not None and not 0 <= self._saved_value <= PWM_MAX_RAW:
            self._saved_value = None
        if starting_bounds is not None:
            self._verify_starting_pwm(self._saved_value, starting_bounds)
        self._saved_enable = None
        if self.enable_path is not None:
            self._saved_enable = self._read_registered(self.enable_path)
            if self._saved_enable is None or self._saved_enable < 0:
                raise OSError(f"cannot read original mode from {self.enable_path}")
        if self._saved_enable in (None, ENABLE_MANUAL) and self._saved_value is None:
            raise OSError(f"cannot read original duty from {self.path}")
        if self.watchdog is not None and self.watchdog_check is None:
            raise OSError("watchdog-capable output requires daemon ownership management")
        self._before_acquire()
        # Even a failed write may have changed hardware.
        self._acquired = self._restore_pending = True
        if self.watchdog_check is not None:
            self.watchdog_check()
        self._check_identity()
        if starting_bounds is not None:
            try:
                self._verify_starting_pwm(self._read_registered(self.path), starting_bounds)
            except StartingPwmError:
                # A bookkeeping record exists, but no output write was attempted.
                self._acquired = self._restore_pending = False
                self._after_restore()
                raise
        if self.enable_path is not None and self._saved_enable != ENABLE_MANUAL:
            if (not self._write_registered(self.enable_path, ENABLE_MANUAL)
                    or self._read_registered(self.enable_path) != ENABLE_MANUAL):
                raise OSError(f"cannot verify manual mode on {self.enable_path}")
        self._check_identity()
        self._restore_pending = False
        log.info("took manual control of %s (was enable=%s)", self.id, self._saved_enable)

    def release(self) -> None:
        self.release_before(time.monotonic() + RESTORE_WAIT)

    def release_before(self, deadline: float) -> None:
        self.invalidate_command_cache()
        if not self._acquired:
            return
        self._restore_pending = True
        try:
            self._restore(deadline)
        except OSError:
            raise
        except Exception as exc:
            if self.watchdog_fault is not None:
                self.watchdog_fault(f"unexpected handback failure on {self.id}: {exc}")
            raise

    def _restore(self, deadline: float) -> None:
        if self.watchdog_check is not None:
            self.watchdog_check()
        self._check_identity()
        if self.enable_path is not None:
            self._restore_value(self.enable_path, self._saved_enable)
        if self._saved_enable in (None, ENABLE_MANUAL):
            wait = min(RESTORE_WAIT, max(0.0, deadline - time.monotonic()))
            self._restore_value(self.path, self._saved_value, wait=wait)
        self._check_identity()
        self._restoration = SettlingTracker(self._restoration.policy, exact=True)
        self._after_restore()
        self._transition = SettlingTracker(self._transition.policy)
        self._acquired = False
        log.info("restored %s to its saved settings", self.id)

    def _restore_value(self, path: Path, target: int | None, wait: float = 0.0) -> None:
        sampled_at = self.clock()
        current = self._read_registered(path)
        is_pwm = path == self.path
        tracker = self._restoration
        if is_pwm:
            tracker.observe(current, sampled_at)
        now = self.clock()
        if current is None or target is None:
            raise OSError(f"cannot read or restore {path}")
        if current == target:
            return

        corrective = is_pwm and tracker.target == target
        if not corrective or tracker.can_retry(now):
            if not is_pwm:
                self._restoration = SettlingTracker(tracker.policy, exact=True)
            elif corrective:
                tracker.record_retry()
            if not self._write_registered(path, target):
                raise OSError(f"cannot restore {path} to {target}")
            if is_pwm:
                accepted_at = self.clock()
                tracker.accept(target, accepted_at)
                if corrective:
                    tracker.retry_accepted(accepted_at)

        deadline = time.monotonic() + wait
        while True:
            sampled_at = self.clock()
            current = self._read_registered(path)
            if is_pwm:
                tracker.observe(current, sampled_at)
            if current == target:
                return
            remaining = deadline - time.monotonic()
            if current is None or remaining <= 0:
                detail = f"; {tracker.fault}" if is_pwm and tracker.fault else ""
                raise OSError(f"cannot verify restoration of {path} to {target} (read {current}){detail}")
            time.sleep(min(RESTORE_POLL, remaining))

    def configure_settling(self, policy: SettlingPolicy) -> None:
        self._transition.policy = policy
        self._restoration.policy = policy

    def control_health(self) -> dict:
        tracker = self._restoration if self._restore_pending else self._transition
        result = tracker.status(self.clock())
        result["ownership"] = ("restoration_pending" if self._restore_pending
                               else "unowned" if not self._acquired
                               else "unverified_manual" if self.enable_path is None else "manual")
        if self._restore_pending:
            result["healthy"] = False
            result["state"] = "restoring"
            result["reason"] = tracker.fault or "waiting for verified restoration"
            # The saved firmware target is a restoration goal, not an active
            # control command.
            result["commanded_percent"] = None
            result["commanded_at_monotonic"] = None
        elif not self._acquired:
            result["state"] = "unmanaged"
        return result

    def invalidate_command_cache(self) -> None:
        self._command_valid = False
        self._safety_command = False

    def set_safety_percent(self, percent: float) -> None:
        self._set_percent(percent, safety=True)

    def set_percent(self, percent: float) -> None:
        self._set_percent(percent, safety=False)

    def set_bounded_percent(self, percent: float, bounds: tuple[float, float], *, safety: bool) -> None:
        self._set_percent(percent, safety=safety, starting_bounds=bounds)

    def _set_percent(self, percent: float, *, safety: bool,
                     starting_bounds: tuple[float, float] | None = None) -> None:
        self.acquire(starting_bounds=starting_bounds)
        raw = int(round(max(0.0, min(100.0, percent)) / 100.0 * PWM_MAX_RAW))
        if self.watchdog_check is not None:
            try:
                self.watchdog_check()
            except OSError:
                self.invalidate_command_cache()
                self._restore_pending = True
                raise
        self._check_identity()
        if self.enable_path is not None and self._read_registered(self.enable_path) != ENABLE_MANUAL:
            self.invalidate_command_cache()
            self._restore_pending = True
            raise OSError(f"cannot verify continued manual mode on {self.enable_path}")

        tracker = self._transition
        previous_fault = tracker.fault
        safety_entry = safety and not self._safety_command
        if not safety_entry:
            tracker.safety = safety
        self._sample_transition(tracker)
        self._check_identity()
        now = self.clock()
        same_target = raw == tracker.target
        new_safety_episode = safety_entry and not same_target and tracker.status(now)["healthy"]
        if not safety:
            self._safety_command = False
        if tracker.fault and tracker.fault != previous_fault:
            log.warning("%s: %s (PWM readback %s, accepted command %s)",
                        self.id, tracker.fault, tracker.feedback, tracker.target)
            previous_fault = tracker.fault
        corrective = same_target and not safety_entry and bool(tracker.fault)
        if corrective:
            if not tracker.can_retry(now):
                if not self._command_valid and tracker.retries >= tracker.policy.retry_limit:
                    raise OSError(f"{tracker.fault}; PWM retry limit reached")
                return
            tracker.record_retry()
        elif same_target and not safety_entry and self._command_valid:
            return

        self._command_valid = False
        if not self._write_registered(self.path, raw):
            raise OSError(f"cannot write {self.path}")
        self._command_valid = True
        self._safety_command = safety
        accepted_at = self.clock()
        if new_safety_episode:
            # Give a genuine emergency target its own bounded transition
            # only when the preceding control episode was verifiably healthy.
            tracker = self._transition = SettlingTracker(tracker.policy)
        tracker.accept(raw, accepted_at, safety=safety)
        if corrective:
            tracker.retry_accepted(accepted_at)
        self._sample_transition(tracker)
        self._check_identity()
        if tracker.fault and tracker.fault != previous_fault:
            log.warning("%s: %s", self.id, tracker.fault)

    def _sample_transition(self, tracker: SettlingTracker) -> None:
        # The driver may sample near the beginning of a slow read.
        sampled_at = self.clock()
        tracker.observe(self._read_registered(self.path), sampled_at)
        if tracker.target is not None:
            self.feedback_observations += 1

    def in_firmware_mode(self) -> bool:
        return self.enable_path is not None and self._read_registered(self.enable_path) == 2

    def verify_manual_ownership(self) -> None:
        self._check_identity()
        if self.enable_path is None or self._read_registered(self.enable_path) != ENABLE_MANUAL:
            raise OSError(f"manual ownership of {self.id} was lost or is unreadable")

    def watchdog_registration(self) -> list:
        return self._identity()

    def verify_watchdog_recovery(self, saved: dict) -> None:
        if (not isinstance(saved, dict) or type(saved.get("enable")) is not int or saved["enable"] != 2
                or "value" not in saved or (saved["value"] is not None and
                    (type(saved["value"]) is not int or not 0 <= saved["value"] <= PWM_MAX_RAW))
                or saved.get("identity") != self._identity() or not self.in_firmware_mode()):
            raise OSError(f"original output or saved firmware mode cannot be verified: {self.id}")

    def finish_watchdog_recovery(self) -> None:
        self.invalidate_command_cache()
        self._transition = SettlingTracker(self._transition.policy)
        self._restoration = SettlingTracker(self._restoration.policy, exact=True)
        self._restore_pending = self._acquired = False

    def _lose_identity(self) -> None:
        self.invalidate_command_cache()
        self._transition = SettlingTracker(self._transition.policy)
        self._restoration = SettlingTracker(self._restoration.policy, exact=True)
        self._restore_pending = True

    def _check_identity(self) -> None:
        try:
            if self._identity() == self._saved_identity:
                return
        except HwmonIdentityError:
            self._lose_identity()
            raise
        self._lose_identity()
        raise HwmonIdentityError(f"{self.id} no longer identifies the acquired output")


class HwmonBackend:
    """Discovers every hwmon chip below :func:`hwmon_root`."""

    name = "hwmon"

    def __init__(self, root: Path | None = None) -> None:
        self.root = root or hwmon_root()

    def discover(self) -> tuple[list[TempSensor], list[FanSensor], list[PwmOutput]]:
        temps: list[TempSensor] = []
        fans: list[FanSensor] = []
        pwms: list[PwmOutput] = []

        if not self.root.exists():
            log.warning("%s does not exist; no hwmon devices", self.root)
            return temps, fans, pwms

        for chip_dir in sorted(self.root.iterdir(), key=lambda p: p.name):
            try:
                chip_registration = _attribute_identity(chip_dir)
            except OSError:
                continue
            chip_name = _read_text(chip_dir / "name") or chip_dir.name
            key = _device_key(chip_dir, chip_name)
            device = DeviceInfo(
                key=key,
                chip=chip_name,
                label=chip_name,
                backend=self.name,
                details={"path": str(chip_dir)},
            )
            temps.extend(self._temps(chip_dir, device))
            fans.extend(self._fans(chip_dir, device))
            try:
                outputs = self._pwms(chip_dir, device)
                _verify_attribute(chip_dir, chip_registration)
            except OSError as exc:
                log.warning("cannot register PWM outputs from %s: %s", chip_dir, exc)
            else:
                pwms.extend(outputs)

        return temps, fans, pwms

    def _temps(self, chip_dir: Path, device: DeviceInfo) -> list[TempSensor]:
        result: list[TempSensor] = []
        for path in sorted(chip_dir.glob("temp*_input"), key=_channel_sort_key):
            channel = path.name[: -len("_input")]
            name = _label(chip_dir, channel, f"{device.label} {channel}")
            result.append(
                HwmonTempSensor(
                    id=f"hwmon:{device.key}:{channel}",
                    name=name,
                    device=device,
                    path=path,
                )
            )
        return result

    def _fans(self, chip_dir: Path, device: DeviceInfo) -> list[FanSensor]:
        result: list[FanSensor] = []
        for path in sorted(chip_dir.glob("fan*_input"), key=_channel_sort_key):
            channel = path.name[: -len("_input")]
            name = _label(chip_dir, channel, f"{device.label} {channel}")
            result.append(
                HwmonFanSensor(
                    id=f"hwmon:{device.key}:{channel}",
                    name=name,
                    device=device,
                    path=path,
                )
            )
        return result

    def _pwms(self, chip_dir: Path, device: DeviceInfo) -> list[PwmOutput]:
        result: list[PwmOutput] = []
        watchdog_path = chip_dir / "fan_control_watchdog"
        watchdog = None
        if device.chip in {"nct6683", "nct6686", "nct6687"} and watchdog_path.exists():
            watchdog = HwmonWatchdog(watchdog_path, _attribute_identity(watchdog_path))
        for path in sorted(chip_dir.glob("pwm[0-9]*"), key=_channel_sort_key):
            if not re.fullmatch(r"pwm\d+", path.name):
                continue
            channel = path.name
            enable_path = chip_dir / f"{channel}_enable"
            name = _label(chip_dir, channel, f"{device.label} {channel}")
            output = HwmonPwmOutput(
                id=f"hwmon:{device.key}:{channel}",
                name=name,
                device=device,
                path=path,
                enable_path=enable_path if enable_path.exists() else None,
                watchdog=watchdog,
                can_stop=True,
            )
            try:
                output._registration = output._current_identity()
            except OSError as exc:
                log.warning("cannot register %s: %s", output.id, exc)
                continue
            result.append(output)
        return result

    def close(self) -> None:
        pass


def _channel_sort_key(path: Path) -> tuple[str, int]:
    match = re.match(r"([a-z]+)(\d+)", path.name)
    if not match:
        return (path.name, 0)
    return (match.group(1), int(match.group(2)))
