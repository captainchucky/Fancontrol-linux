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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .base import DeviceInfo, FanSensor, PwmOutput, TempSensor, sanitize

log = logging.getLogger(__name__)

DEFAULT_ROOT = "/sys/class/hwmon"

#: ``pwmN_enable`` values. 1 is manual on every driver that implements the
#: interface; 2 and above are the firmware's own automatic modes.
ENABLE_MANUAL = 1

PWM_MAX_RAW = 255
RESTORE_WAIT = 1.0
RESTORE_POLL = 0.05
# Allow asynchronous hardware transitions before warning and reasserting.
PWM_MISMATCH_GRACE = 45.0
# Safety commands report missing or mismatched feedback promptly. A shorter
# retry interval limits time at an unconfirmed duty without writing every tick.
SAFETY_PWM_MISMATCH_GRACE = 5.0


def hwmon_root() -> Path:
    return Path(os.environ.get("FANCONTROL_HWMON_ROOT", DEFAULT_ROOT))


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(errors="replace").strip()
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
    try:
        path.write_text(f"{value}\n")
        return True
    except OSError as exc:
        log.warning("cannot write %s = %s: %s", path, value, exc)
        return False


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
        if _attribute_identity(self.path) != self.identity:
            raise OSError("watchdog device identity changed")
        seconds = _read_int(self.path)
        if seconds is None or not 0 <= seconds <= 300:
            raise OSError("invalid watchdog timeout readback")
        return seconds

    def write(self, seconds: int, *, expected: int) -> None:
        if self.read() != expected:
            raise OSError("watchdog timeout changed before write")
        if not _write_int(self.path, seconds):
            raise OSError(f"cannot write watchdog timeout to {self.path}")


@dataclass
class HwmonPwmOutput(PwmOutput):
    path: Path = field(default_factory=Path)
    enable_path: Path | None = None
    watchdog: HwmonWatchdog | None = None
    watchdog_check: Callable[[], None] | None = field(default=None, init=False, repr=False)
    watchdog_fault: Callable[[str], None] | None = field(default=None, init=False, repr=False)
    #: ``pwmN_enable`` value the firmware had before we took over.
    _saved_enable: int | None = None
    _saved_value: int | None = None
    _acquired: bool = False
    _saved_identity: list | None = None
    _commanded_raw: int | None = field(default=None, init=False)
    _safety_command: bool = field(default=False, init=False)
    _mismatch_since: float | None = field(default=None, init=False)
    _restore_retry_at: float | None = field(default=None, init=False)

    @property
    def acquired(self) -> bool:
        return self._acquired

    @property
    def writable(self) -> bool:
        return os.access(self.path, os.W_OK)

    def read_percent(self) -> float | None:
        raw = _read_int(self.path)
        if raw is None:
            return None
        return raw / PWM_MAX_RAW * 100.0

    def _identity(self) -> list:
        # Bind recovery to this registration, including the resolved path.
        # A configuration ID alone can collide or refer to a replacement chip.
        if self.enable_path is None and self.path.with_name(f"{self.path.name}_enable").exists():
            raise OSError(f"{self.id} now has an enable attribute; rescan required")
        identity = []
        paths = (self.path,) if self.enable_path is None else (self.path, self.enable_path)
        for attribute in paths:
            identity.extend(_attribute_identity(attribute))
        return identity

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
        self._restore_retry_at = None
        self._saved_enable = enable
        self._saved_value = value
        self._saved_identity = identity
        self._acquired = self._restore_pending = True

    def acquire(self) -> None:
        if self._restore_pending:
            raise OSError(f"{self.id} has an incomplete restoration")
        if self._acquired:
            return
        self.invalidate_command_cache()
        self._restore_retry_at = None
        self._saved_identity = self._identity()
        self._saved_value = _read_int(self.path)
        if self._saved_value is not None and not 0 <= self._saved_value <= PWM_MAX_RAW:
            self._saved_value = None
        self._saved_enable = None
        if self.enable_path is not None:
            self._saved_enable = _read_int(self.enable_path)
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
        if self.enable_path is not None and self._saved_enable != ENABLE_MANUAL:
            if (not _write_int(self.enable_path, ENABLE_MANUAL)
                    or _read_int(self.enable_path) != ENABLE_MANUAL):
                raise OSError(f"cannot verify manual mode on {self.enable_path}")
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
        self._restore_retry_at = None
        self._after_restore()
        self._acquired = False
        log.info("restored %s to its saved settings", self.id)

    def _restore_value(self, path: Path, target: int | None, wait: float = 0.0) -> None:
        current = _read_int(path)
        if current is None or target is None:
            raise OSError(f"cannot read or restore {path}")
        if current == target:
            return

        is_pwm = path == self.path
        if self._restore_retry_at is None or not is_pwm or time.monotonic() >= self._restore_retry_at:
            # A mode change can invalidate a previous PWM restoration command.
            self._restore_retry_at = None
            if not _write_int(path, target):
                raise OSError(f"cannot restore {path} to {target}")
            if is_pwm:
                self._restore_retry_at = time.monotonic() + PWM_MISMATCH_GRACE

        deadline = time.monotonic() + wait
        while True:
            current = _read_int(path)
            if current == target:
                return
            remaining = deadline - time.monotonic()
            if current is None or remaining <= 0:
                raise OSError(f"cannot verify restoration of {path} to {target} (read {current})")
            time.sleep(min(RESTORE_POLL, remaining))

    def invalidate_command_cache(self) -> None:
        self._commanded_raw = None
        self._safety_command = False
        self._mismatch_since = None

    def set_safety_percent(self, percent: float) -> None:
        self._set_percent(percent, safety=True)

    def set_percent(self, percent: float) -> None:
        self._set_percent(percent, safety=False)

    def _set_percent(self, percent: float, *, safety: bool) -> None:
        self.acquire()
        raw = int(round(max(0.0, min(100.0, percent)) / 100.0 * PWM_MAX_RAW))
        if self.watchdog_check is not None:
            self.watchdog_check()
        self._check_identity()
        if self.enable_path is not None and _read_int(self.enable_path) != ENABLE_MANUAL:
            self.invalidate_command_cache()
            self._restore_pending = True
            raise OSError(f"cannot verify continued manual mode on {self.enable_path}")

        if not safety and self._safety_command:
            # Keep the accepted duty on exit, but start a new normal feedback
            # interval. A subsequent safety entry must submit again.
            self._safety_command = False
            self._mismatch_since = None

        mismatch_since = None
        if raw == self._commanded_raw and safety == self._safety_command:
            current = _read_int(self.path)
            if current == raw:
                self._mismatch_since = None
                return
            now = time.monotonic()
            if self._mismatch_since is None:
                self._mismatch_since = now
                if safety:
                    log.warning("%s: safety PWM command %d has unconfirmed readback %s",
                                self.id, raw, current)
            grace = SAFETY_PWM_MISMATCH_GRACE if safety else PWM_MISMATCH_GRACE
            if now - self._mismatch_since < grace:
                return
            log.warning("%s: PWM readback %s still differs from command %d; resubmitting",
                        self.id, current, raw)
            mismatch_since = now

        self.invalidate_command_cache()
        if not _write_int(self.path, raw):
            raise OSError(f"cannot write {self.path}")
        self._commanded_raw = raw
        self._safety_command = safety
        self._mismatch_since = mismatch_since

    def in_firmware_mode(self) -> bool:
        return self.enable_path is not None and _read_int(self.enable_path) == 2

    def verify_manual_ownership(self) -> None:
        self._check_identity()
        if self.enable_path is None or _read_int(self.enable_path) != ENABLE_MANUAL:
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
        self._restore_retry_at = None
        self._restore_pending = self._acquired = False

    def _check_identity(self) -> None:
        try:
            if self._identity() == self._saved_identity:
                return
        except OSError:
            self.invalidate_command_cache()
            self._restore_retry_at = None
            self._restore_pending = True
            raise
        self.invalidate_command_cache()
        self._restore_retry_at = None
        self._restore_pending = True
        raise OSError(f"{self.id} no longer identifies the acquired output")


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
            pwms.extend(self._pwms(chip_dir, device))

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
            result.append(
                HwmonPwmOutput(
                    id=f"hwmon:{device.key}:{channel}",
                    name=name,
                    device=device,
                    path=path,
                    enable_path=enable_path if enable_path.exists() else None,
                    watchdog=watchdog,
                    can_stop=True,
                )
            )
        return result

    def close(self) -> None:
        pass


def _channel_sort_key(path: Path) -> tuple[str, int]:
    match = re.match(r"([a-z]+)(\d+)", path.name)
    if not match:
        return (path.name, 0)
    return (match.group(1), int(match.group(2)))
