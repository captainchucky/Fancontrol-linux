"""NVIDIA GPU backend built on NVML.

Identifier scheme: ``nvidia:<uuid>:<channel>`` where the UUID is the one NVML
reports (``GPU-xxxxxxxx-...``), so identifiers survive a reboot even if the PCI
enumeration order changes. Channels are ``temp``, ``fan<N>`` and ``pwm<N>``.

Writing a fan speed needs a driver that exposes the fan control API and a
process running as root. When either is missing the GPU still shows up, but its
controls are reported as read-only instead of disappearing, so the UI can tell
the user why.
"""

from __future__ import annotations

import logging
from ctypes import c_void_p
from dataclasses import dataclass, field

from .base import DeviceInfo, FanSensor, PwmOutput, TempSensor, sanitize
from .nvml import (
    NVML_ERROR_NOT_SUPPORTED,
    NVML_FAN_POLICY_MANUAL,
    NVML_FAN_POLICY_TEMPERATURE_CONTINUOUS_SW,
    PERMANENT_SET_FAILURES,
    Nvml,
    NvmlError,
)

log = logging.getLogger(__name__)


@dataclass
class NvidiaTempSensor(TempSensor):
    nvml: Nvml = field(default_factory=Nvml)
    handle: c_void_p = field(default_factory=c_void_p)

    def read(self) -> float | None:
        try:
            return self.nvml.temperature(self.handle)
        except NvmlError:
            return None


@dataclass
class NvidiaFanSensor(FanSensor):
    nvml: Nvml = field(default_factory=Nvml)
    handle: c_void_p = field(default_factory=c_void_p)
    fan_index: int = 0

    def read(self) -> float | None:
        try:
            return self.nvml.fan_rpm(self.handle, self.fan_index)
        except NvmlError:
            return None


@dataclass
class NvidiaPwmOutput(PwmOutput):
    nvml: Nvml = field(default_factory=Nvml)
    handle: c_void_p = field(default_factory=c_void_p)
    fan_index: int = 0
    #: Cleared the first time the driver refuses a speed for a reason that will
    #: not change, so the loop stops asking every second.
    writable: bool = True
    refusal: str = ""
    _acquired: bool = False
    _saved_policy: int | None = None
    _saved_target: int | None = None
    _saved_identity: dict | None = field(default=None, init=False)
    _submitted_percent: int | None = field(default=None, init=False)
    _verify_on_submit: bool = field(default=False, init=False)

    @property
    def acquired(self) -> bool:
        return self._acquired

    def read_percent(self) -> float | None:
        try:
            return self.nvml.fan_percent(self.handle, self.fan_index)
        except NvmlError:
            return None

    def saved_state(self) -> dict:
        return {"policy": self._saved_policy, "target": self._saved_target,
                "identity": self._saved_identity}

    def adopt(self, state: dict) -> None:
        policy = state.get("policy")
        target = state.get("target")
        if (
            set(state) not in ({"policy", "target"}, {"policy", "target", "identity"})
            or (policy is not None and (
                type(policy) is not int
                or policy not in (NVML_FAN_POLICY_TEMPERATURE_CONTINUOUS_SW, NVML_FAN_POLICY_MANUAL)
            ))
            or (policy == NVML_FAN_POLICY_MANUAL
                and (type(target) is not int or not 0 <= target <= 100))
            or (policy != NVML_FAN_POLICY_MANUAL and target is not None)
        ):
            raise OSError(f"invalid NVIDIA recovery record for {self.id}")
        identity = self.safety_identity()
        if "identity" in state:
            matches = state["identity"] == identity
        else:
            # Older records carry the UUID and fan index in the journal key.
            matches = self.id == f"nvidia:{sanitize(identity['uuid'])}:pwm{identity['fan']}"
        if not matches:
            raise OSError(f"NVIDIA recovery identity does not match {self.id}")
        self._saved_identity = identity
        self._saved_policy, self._saved_target = policy, target
        self._acquired = self._restore_pending = True

    def _read_policy(self) -> int | None:
        try:
            return self.nvml.fan_control_policy(self.handle, self.fan_index)
        except NvmlError as exc:
            if exc.code == NVML_ERROR_NOT_SUPPORTED:
                return None
            raise

    def acquire(self) -> None:
        if self._restore_pending:
            raise OSError(f"{self.id} has an incomplete restoration")
        if self._acquired:
            return
        identity = self.safety_identity()
        try:
            policy = self._read_policy()
            target = None
            if policy == NVML_FAN_POLICY_MANUAL:
                target = self.nvml.fan_target_percent(self.handle, self.fan_index)
                if not 0 <= target <= 100:
                    raise OSError(f"invalid NVIDIA manual target for {self.id}: {target}")
            elif policy not in (None, NVML_FAN_POLICY_TEMPERATURE_CONTINUOUS_SW):
                raise OSError(f"unrecognized NVIDIA fan policy for {self.id}: {policy}")
        except NvmlError as exc:
            raise OSError(f"cannot read original fan settings on {self.id}: {exc}") from exc
        if self.safety_identity() != identity:
            raise OSError(f"NVIDIA GPU or fan identity changed while reading settings for {self.id}")
        self._saved_policy, self._saved_target = policy, target
        self._saved_identity = identity
        self._before_acquire()
        self._acquired = True
        self._verify_on_submit = True
        # A speed command can enter manual mode on drivers without the policy
        # setter. Verify that transition after the first accepted speed.
        self._verify_saved_identity()
        try:
            self.nvml.set_fan_control_policy(
                self.handle, self.fan_index, NVML_FAN_POLICY_MANUAL
            )
        except NvmlError as exc:
            log.debug("%s: fan control policy not set: %s", self.id, exc)
        else:
            self._verify_saved_identity()
            if policy is not None:
                self._verify_manual_policy()

    def _verify_manual_policy(self) -> None:
        self._restore_pending = True
        try:
            policy = self._read_policy()
        except NvmlError as exc:
            raise OSError(f"cannot verify manual NVIDIA fan policy for {self.id}: {exc}") from exc
        self._verify_saved_identity()
        if policy == NVML_FAN_POLICY_MANUAL:
            log.debug("%s: verified manual NVIDIA fan policy", self.id)
        elif policy is None and self._saved_policy is None:
            log.info("%s: NVML accepted the speed command without policy readback", self.id)
        else:
            raise OSError(f"cannot verify manual NVIDIA fan policy for {self.id} (read {policy})")
        self._verify_on_submit = False
        self._restore_pending = False

    def release(self) -> None:
        if not self._acquired:
            return
        self._restore_pending = True
        try:
            self._verify_saved_identity()
            current = self._read_policy()
            if self._saved_target is not None:
                if (current != NVML_FAN_POLICY_MANUAL
                        or self.nvml.fan_target_percent(self.handle, self.fan_index) != self._saved_target):
                    self._verify_saved_identity()
                    self.nvml.set_fan_percent(self.handle, self.fan_index, self._saved_target)
                if (self._read_policy() != NVML_FAN_POLICY_MANUAL
                        or self.nvml.fan_target_percent(self.handle, self.fan_index) != self._saved_target):
                    raise OSError(f"cannot verify original NVIDIA fan target for {self.id}")
            elif current != NVML_FAN_POLICY_TEMPERATURE_CONTINUOUS_SW:
                self._verify_saved_identity()
                self.nvml.set_fan_default(self.handle, self.fan_index)
                after = self._read_policy()
                if after != NVML_FAN_POLICY_TEMPERATURE_CONTINUOUS_SW:
                    raise OSError(f"cannot verify automatic NVIDIA fan policy for {self.id}")
            self._verify_saved_identity()
        except NvmlError as exc:
            raise OSError(f"cannot restore NVIDIA fan settings on {self.id}: {exc}") from exc
        self._after_restore()
        self._submitted_percent = None
        self._acquired = False

    def set_percent(self, percent: float) -> None:
        if not self.writable:
            raise OSError(self.refusal)
        self.acquire()

        value = int(round(max(0.0, min(100.0, percent))))
        self._verify_saved_identity()
        try:
            self.nvml.set_fan_percent(self.handle, self.fan_index, value)
        except NvmlError as exc:
            if exc.code in PERMANENT_SET_FAILURES:
                # Asking again every second would only repeat the same refusal,
                # so stop, and say it once in terms that suggest what it means.
                self.writable = False
                self.refusal = (
                    f"the driver will not let this program set the speed of "
                    f"{self.name}: {exc}"
                )
                log.warning("%s: %s", self.id, self.refusal)
                raise OSError(self.refusal) from exc
            raise OSError(str(exc)) from exc
        self._verify_saved_identity()
        self._submitted_percent = value
        if self._verify_on_submit:
            self._verify_manual_policy()

    def _verify_saved_identity(self) -> None:
        try:
            if self.safety_identity() != self._saved_identity:
                raise OSError(f"NVIDIA GPU or fan identity changed for {self.id}")
        except OSError:
            self._restore_pending = True
            raise

    def safety_identity(self) -> dict:
        try:
            uuid = self.nvml.device_uuid(self.handle)
            if (not isinstance(uuid, str) or not uuid or uuid != self.device.details.get("uuid")
                    or not 0 <= self.fan_index < self.nvml.num_fans(self.handle)):
                raise OSError("NVIDIA GPU UUID or fan registration changed")
        except NvmlError as exc:
            raise OSError(f"cannot verify NVIDIA GPU and fan identity: {exc}") from exc
        return {"backend": "nvidia", "uuid": uuid, "fan": self.fan_index}

    def verify_safety_firmware(self, saved: dict | None) -> None:
        identity = self.safety_identity()
        try:
            if self._read_policy() != NVML_FAN_POLICY_TEMPERATURE_CONTINUOUS_SW:
                raise OSError("automatic NVIDIA fan policy could not be verified")
        except NvmlError as exc:
            raise OSError(str(exc)) from exc
        if self.safety_identity() != identity:
            raise OSError("NVIDIA GPU or fan identity changed while verifying automatic policy")
        if saved is not None and ("identity" in saved and saved["identity"] != identity
                                  or type(saved.get("policy")) is not int
                                  or saved["policy"] != NVML_FAN_POLICY_TEMPERATURE_CONTINUOUS_SW
                                  or "target" not in saved or saved["target"] is not None):
            raise OSError("saved NVIDIA fan policy was not verifiably automatic")

    def reported_safety_bounds(self) -> tuple[float, float] | None:
        try:
            return self.nvml.fan_speed_bounds(self.handle)
        except NvmlError as exc:
            if exc.code == NVML_ERROR_NOT_SUPPORTED:
                return None
            raise OSError(f"cannot read NVIDIA fan limits: {exc}") from exc

    def safety_bounds(self) -> tuple[float, float]:
        bounds = self.reported_safety_bounds()
        return (bounds[0], min(100, bounds[1])) if bounds is not None else super().safety_bounds()

    def safety_handoff_allowed(self) -> bool:
        return self._saved_policy == NVML_FAN_POLICY_TEMPERATURE_CONTINUOUS_SW

    def control_health(self) -> dict:
        return {"state": "unsupported", "commanded_percent": self._submitted_percent,
                "ownership": ("restoration_pending" if self.restore_pending
                              else "manual" if self.acquired else "unowned")}

    def to_dict(self) -> dict:
        data = super().to_dict()
        data["writable"] = self.writable
        if self.refusal:
            data["refusal"] = self.refusal
        return data


class NvidiaBackend:
    """Enumerates NVIDIA GPUs and their fans through NVML."""

    name = "nvidia"

    def __init__(self) -> None:
        self.nvml = Nvml()

    def discover(self) -> tuple[list[TempSensor], list[FanSensor], list[PwmOutput]]:
        temps: list[TempSensor] = []
        fans: list[FanSensor] = []
        pwms: list[PwmOutput] = []

        if not self.nvml.init():
            return temps, fans, pwms

        try:
            count = self.nvml.device_count()
        except NvmlError as exc:
            log.warning("cannot enumerate NVIDIA GPUs: %s", exc)
            return temps, fans, pwms

        for index in range(count):
            try:
                handle = self.nvml.device_handle(index)
                name = self.nvml.device_name(handle)
                uuid = self.nvml.device_uuid(handle)
            except NvmlError as exc:
                log.warning("skipping NVIDIA GPU %d: %s", index, exc)
                continue

            device = DeviceInfo(
                key=sanitize(uuid),
                chip="nvidia",
                label=name,
                backend=self.name,
                details={"uuid": uuid, "index": str(index)},
            )

            temps.append(
                NvidiaTempSensor(
                    id=f"nvidia:{device.key}:temp",
                    name=f"{name} GPU",
                    device=device,
                    nvml=self.nvml,
                    handle=handle,
                )
            )

            try:
                fan_count = self.nvml.num_fans(handle)
            except NvmlError:
                fan_count = 0

            for fan_index in range(fan_count):
                suffix = "" if fan_count == 1 else f" #{fan_index + 1}"
                if self.nvml.fan_rpm(handle, fan_index) is not None:
                    fans.append(
                        NvidiaFanSensor(
                            id=f"nvidia:{device.key}:fan{fan_index}",
                            name=f"{name} fan{suffix}",
                            device=device,
                            nvml=self.nvml,
                            handle=handle,
                            fan_index=fan_index,
                        )
                    )
                pwms.append(
                    NvidiaPwmOutput(
                        id=f"nvidia:{device.key}:pwm{fan_index}",
                        name=f"{name} fan{suffix}",
                        device=device,
                        # Most NVIDIA cards refuse anything below roughly 30%
                        # and stop the fan themselves in idle.
                        can_stop=False,
                        nvml=self.nvml,
                        handle=handle,
                        fan_index=fan_index,
                    )
                )

        return temps, fans, pwms

    def close(self) -> None:
        self.nvml.shutdown()
