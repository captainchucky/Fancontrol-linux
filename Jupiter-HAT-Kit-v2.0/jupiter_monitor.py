#!/usr/bin/env python3
"""Read-only Jupiter preflight and independent JSONL sampling."""

import argparse
import datetime
import json
import math
from pathlib import Path
import re
import time

from gpu_temperature import UUID, pci_identity, query


HEADERS = {1: "CPU fan", 2: "Pump", 3: "SYS1", 4: "Bottom intake",
           5: "Front intake", 6: "Unused", 7: "Unused", 8: "Rear exhaust"}


def finite(value):
    return type(value) in (float, int) and math.isfinite(value)


def relative(value):
    path = Path(value) if isinstance(value, str) and value else None
    if path is None or path.is_absolute() or ".." in path.parts or path == Path("."):
        raise ValueError("an explicit relative sysfs path is required")
    return path


def pwm4_raw_limits(limits):
    low, high = limits
    raw_low = math.ceil(low * 255 / 100 - 1e-9)
    raw_high = math.floor(high * 255 / 100 + 1e-9)
    if raw_low > raw_high:
        raise ValueError("approved PWM4 range contains no representable raw value")
    return raw_low, raw_high


def load_profile(path, *, approved=False):
    profile = json.loads(path.read_text())
    if not isinstance(profile, dict):
        raise ValueError("expected a JSON object")
    for flag in ("mapping_verified", "bounds_verified", "brute_force_verified"):
        if profile.get(flag) is not True:
            raise ValueError(f"required operator confirmation missing: {flag}")
    relative(profile.get("chip"))
    limits = profile.get("pwm4_limits_percent")
    if (not isinstance(limits, list) or len(limits) != 2 or not all(finite(n) for n in limits)
            or not 0 < limits[0] <= limits[1] <= 100):
        raise ValueError("missing or invalid approved PWM4 limits")
    pwm4_raw_limits(limits)
    for name in ("interval_seconds", "max_sample_age_seconds", "max_sample_gap_seconds"):
        if not finite(profile.get(name)) or profile[name] <= 0:
            raise ValueError(f"missing or invalid {name}")
    if profile["interval_seconds"] >= profile["max_sample_gap_seconds"]:
        raise ValueError("sampling interval must be shorter than the abort gap")
    temperatures, tachometers = profile.get("temperatures"), profile.get("tachometers")
    if (not isinstance(temperatures, dict) or not {"cpu", "gpu"} <= temperatures.keys()
            or not ("board" in temperatures or {"vrm", "pch"} <= temperatures.keys())):
        raise ValueError("CPU, GPU and board temperature readings are required")
    if not isinstance(tachometers, dict) or not {"pump", "cpu_fan", "pwm4_test_fan"} <= tachometers.keys():
        raise ValueError("pump, CPU fan and PWM4 tachometer paths and thresholds are required")
    for group, threshold in ((temperatures, "max_c"), (tachometers, "min_rpm")):
        for name, spec in group.items():
            if not isinstance(spec, dict) or not finite(spec.get(threshold)):
                raise ValueError(f"required approved threshold is missing: {name}.{threshold}")
            if threshold == "max_c" and not -50 < spec[threshold] < 200:
                raise ValueError(f"invalid temperature threshold: {name}")
            if threshold == "min_rpm" and (spec[threshold] < 0 or name == "pump" and spec[threshold] <= 0):
                raise ValueError(f"invalid RPM minimum: {name}")
            source = spec.get("source", "sysfs")
            if group is temperatures and name == "gpu" and source == "nvidia-smi":
                if not isinstance(spec.get("uuid"), str) or not UUID.fullmatch(spec["uuid"]):
                    raise ValueError("verified GPU UUID required")
                pci_identity(spec.get("pci_bus_id") or "")
                timeout = spec.get("timeout_seconds")
                if not finite(timeout) or not 0 < timeout <= 5 or timeout >= min(
                    profile["max_sample_age_seconds"], profile["max_sample_gap_seconds"]
                ):
                    raise ValueError("GPU timeout must be positive, at most 5s and shorter than age and gap limits")
            elif source == "sysfs":
                relative(spec.get("path"))
            else:
                raise ValueError(f"unsupported sensor source: {name}")
    if approved:
        verify_approved_limits(profile)
    return profile


def verify_approved_limits(profile):
    temperatures = profile["temperatures"]
    tachometers = profile["tachometers"]
    for name, limit in {"cpu": 75, "gpu": 65, "vrm": 60, "pch": 60}.items():
        if temperatures.get(name, {}).get("max_c") != limit:
            raise ValueError(f"approved {name} ceiling must be {limit} C")
    if temperatures["vrm"]["path"] == temperatures["pch"]["path"]:
        raise ValueError("VRM and PCH require distinct approved sensor paths")
    for name, minimum in {"pump": 2000, "cpu_fan": 600, "pwm4_test_fan": 800}.items():
        if tachometers[name]["min_rpm"] != minimum:
            raise ValueError(f"approved {name} minimum must be {minimum} RPM")
    if profile["pwm4_limits_percent"] != [40, 70]:
        raise ValueError("approved PWM4 envelope must be 40-70 percent")
    for field, approved in (("interval_seconds", 1), ("max_sample_age_seconds", 2),
                            ("max_sample_gap_seconds", 3)):
        if profile[field] != approved:
            raise ValueError(f"approved {field} must be {approved}")
    if temperatures["gpu"].get("source") != "nvidia-smi" or temperatures["gpu"].get("timeout_seconds") != 1:
        raise ValueError("approved GPU query must use nvidia-smi with a one-second timeout")
    if profile.get("approved_watchdog_seconds") not in (None, 0):
        raise ValueError("HAT-03 requires watchdog zero")


class SystemReads:
    def __init__(self, root, physical=False):
        self.root = root.resolve(strict=True)
        real = self.root.is_relative_to(Path("/sys"))
        if real and not physical:
            raise ValueError("reading real sysfs requires --physical-read-only and separate approval")
        if physical and self.root != Path("/sys"):
            raise ValueError("--physical-read-only is only for /sys")
        self.physical = physical

    def path(self, name):
        path = (self.root / relative(str(name))).resolve(strict=True)
        if not path.is_relative_to(self.root) or (not self.physical and path.is_relative_to(Path("/sys"))):
            raise OSError(f"path escapes the monitored tree: {name}")
        return path

    def read(self, name):
        return self.path(name).read_text().strip()


def collect(reader, profile, *, preflight=False, phase="firmware",
            require_starting_range=False, clock=time.monotonic, gpu_runner=None):
    baseline = clock()
    readings, issues = {}, []
    chip = relative(profile["chip"])

    def read(key, path, convert=str, *, required=True, valid=lambda _: True, source=None):
        started = clock()
        try:
            value = source() if source else convert(reader.read(path))
            if not valid(value):
                raise ValueError("invalid measurement")
            error = None
        except (OSError, ValueError) as exc:
            value, error = None, str(exc)
            if required:
                issues.append(f"{key}: unavailable or invalid")
        readings[key] = {"path": str(path), "value": value, "available": value is not None,
                         "read_started_monotonic": started, "error": error, "required": required}
        return value

    name = read("chip_name", chip / "name")
    if name is not None and name != "nct6687":
        issues.append("unmatched nct6687 registration")
    if preflight:
        board = read("motherboard", "class/dmi/id/board_name")
        if board is not None and "MAG X870E TOMAHAWK WIFI" not in board:
            issues.append("motherboard does not match the Jupiter profile")
    for label, spec in profile["temperatures"].items():
        if spec.get("source") == "nvidia-smi":
            value = read(f"temp.{label}_c", f"nvidia-smi:{spec['uuid']}@{spec['pci_bus_id']}",
                         valid=lambda v: -50 < v < 200,
                         source=lambda: query(spec, physical=reader.physical, runner=gpu_runner))
        else:
            value = read(f"temp.{label}_c", spec["path"], lambda v: int(v) / 1000,
                         valid=lambda v: -50 < v < 200)
        if value is not None and value >= spec["max_c"]:
            issues.append(f"temperature limit reached: {label}")
    for label, spec in profile["tachometers"].items():
        value = read(f"required_rpm.{label}", spec["path"], int, valid=lambda v: v >= 0)
        if value is not None and value < spec["min_rpm"]:
            issues.append(f"RPM below required minimum: {label}")
    try:
        tach_names = sorted(p.name for p in reader.path(chip).iterdir()
                            if re.fullmatch(r"fan\d+_input", p.name))
    except OSError:
        tach_names = []
    for tach_name in sorted(set(tach_names) | {f"fan{i}_input" for i in HEADERS}):
        read(f"rpm.{tach_name}", chip / tach_name, int, required=False, valid=lambda v: v >= 0)
    allowed_watchdog = {0}
    allowed_pwm4_modes = {2} if preflight or phase == "firmware" else (
        {1, 2} if phase.endswith("-transition") else {1}
    )
    if phase.startswith("watchdog-") and not preflight:
        lease = profile.get("approved_watchdog_seconds")
        if type(lease) is not int or not 10 <= lease <= 300:
            issues.append("approved watchdog duration required for watchdog monitor")
        else:
            allowed_watchdog = {0, lease} if phase.endswith("-transition") else {lease}
    low, high = pwm4_raw_limits(profile["pwm4_limits_percent"])
    pwm4_within_manual_envelope = None
    for channel in HEADERS:
        raw = read(f"pwm{channel}.raw", chip / f"pwm{channel}", int,
                   valid=lambda v: 0 <= v <= 255)
        mode = read(f"pwm{channel}.mode", chip / f"pwm{channel}_enable", int)
        if mode is not None and mode not in (allowed_pwm4_modes if channel == 4 else {2}):
            issues.append(f"unexpected PWM{channel} mode {mode}")
        if channel == 4 and raw is not None:
            pwm4_within_manual_envelope = low <= raw <= high
            if (mode == 1 or require_starting_range) and not pwm4_within_manual_envelope:
                issues.append("PWM4 is outside the approved starting/manual range")
    timeout = read("watchdog_configured_seconds", chip / "fan_control_watchdog", int,
                   valid=lambda v: 0 <= v <= 300)
    if timeout is not None and timeout not in allowed_watchdog:
        issues.append("watchdog configured value is outside the phase allowance")
    finished = clock()
    for key, reading in readings.items():
        reading["sample_age_seconds"] = finished - reading["read_started_monotonic"]
        reading["fresh"] = reading["available"] and reading["sample_age_seconds"] < profile["max_sample_age_seconds"]
        if reading["required"] and reading["sample_age_seconds"] >= profile["max_sample_age_seconds"]:
            issues.append(f"{key}: read age reaches configured limit")
    return {"event": "preflight" if preflight else "sample", "monotonic": finished,
            "sample_duration_seconds": finished - baseline,
            "timestamp_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "phase": phase, "observed_header_map": HEADERS,
            "pwm4_approved_raw_limits": [low, high],
            "pwm4_within_manual_envelope": pwm4_within_manual_envelope,
            "readings": readings, "issues": issues, "ok": not issues,
            "age_basis": "userspace read start; device sample age may be unknown"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("preflight", "monitor"))
    parser.add_argument("--sys-root", type=Path, required=True)
    parser.add_argument("--profile", type=Path, required=True)
    parser.add_argument("--physical-read-only", action="store_true")
    parser.add_argument("--phase", choices=("firmware", "pwm4-held", "pwm4-transition", "watchdog-held", "watchdog-transition"), default="firmware")
    parser.add_argument("--samples", type=int)
    args = parser.parse_args()
    try:
        reader = SystemReads(args.sys_root, args.physical_read_only)
        profile = load_profile(args.profile, approved=reader.physical)
    except (ValueError, OSError) as exc:
        print(json.dumps({"event": "blocked", "ok": False, "issues": [str(exc)]}), flush=True)
        return 2
    if args.samples is not None and args.samples < 1:
        parser.error("--samples must be positive")
    if args.action == "monitor":
        print(json.dumps({"event": "ready", "boottime": time.clock_gettime(time.CLOCK_BOOTTIME)}), flush=True)
    previous, boot_offset = None, None
    origin = time.monotonic()
    count = 0
    try:
        while True:
            status = collect(reader, profile, preflight=args.action == "preflight", phase=args.phase)
            now = status["monotonic"]
            offset = time.clock_gettime(time.CLOCK_BOOTTIME) - time.monotonic()
            if previous is not None and now - previous >= profile["max_sample_gap_seconds"]:
                status["issues"].append("independent monitoring gap reached configured limit")
            if boot_offset is not None and offset - boot_offset > 0.5:
                status["issues"].append("suspend or resume detected during monitoring")
            status["ok"] = not status["issues"]
            status["elapsed_seconds"] = now - origin
            status["boottime"] = time.clock_gettime(time.CLOCK_BOOTTIME)
            count += 1
            print(json.dumps(status), flush=True)
            if not status["ok"]:
                return 2 if args.action == "preflight" else 3
            if args.action == "preflight" or count == args.samples:
                return 0
            previous, boot_offset = now, offset
            time.sleep(profile["interval_seconds"])
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
