#!/usr/bin/env python3
"""Render a disabled PWM4-only configuration after independent preflight."""

import argparse
import json
import os
from pathlib import Path

from jupiter_monitor import SystemReads, collect, load_profile, pwm4_raw_limits

from fancontrol.core.models import Config, Control, CurvePoint, GraphCurve, validate
from fancontrol.core.safety import limit_target
from fancontrol.hw.hwmon import HwmonBackend


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sys-root", type=Path, required=True)
    parser.add_argument("--profile", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--idle-duty", type=float, required=True)
    parser.add_argument("--physical-read-only", action="store_true")
    args = parser.parse_args()
    try:
        reader = SystemReads(args.sys_root, args.physical_read_only)
        profile = load_profile(args.profile, approved=reader.physical)
        evidence = collect(reader, profile, preflight=True, require_starting_range=True)
        if not evidence["ok"]:
            parser.error("; ".join(evidence["issues"]))
        if args.output.resolve().is_relative_to(reader.root) or args.output.resolve().is_relative_to(Path("/sys")):
            parser.error("configuration must be stored outside sysfs")
        lo, hi = profile["pwm4_limits_percent"]
        if not lo <= args.idle_duty <= hi:
            parser.error("initial duty outside approved PWM4 bounds")
        hwmon_root = reader.path("class/hwmon")
        for entry in hwmon_root.iterdir():
            registered = reader.path(entry.relative_to(reader.root))
            for attribute in registered.iterdir():
                if attribute.is_symlink():
                    reader.path(attribute.relative_to(reader.root))
        temps, tachometers, outputs = HwmonBackend(root=hwmon_root).discover()
        path = reader.path(Path(profile["chip"]) / "pwm4")
        temp = reader.path(profile["temperatures"]["cpu"]["path"])
        tach = reader.path(profile["tachometers"]["pwm4_test_fan"]["path"])
        selected, = [out for out in outputs if out.path.resolve() == path]
        cpu, = [sensor for sensor in temps if sensor.path.resolve() == temp]
        fan, = [sensor for sensor in tachometers if sensor.path.resolve() == tach]
        cfg = Config()
        cfg.settings.control_enabled = False
        cfg.settings.watchdog_seconds = 0
        cfg.settings.restore_on_exit = True
        cfg.settings.critical_temperature = profile["temperatures"]["cpu"]["max_c"]
        cfg.curves = [GraphCurve(id="hat-idle", name="HAT idle", sensor_id=cpu.id,
                                 points=[CurvePoint(0, args.idle_duty), CurvePoint(100, args.idle_duty)])]
        cfg.controls = [Control(
            id="hat-pwm4", name="PWM4 only", output_id=selected.id, curve_id="hat-idle",
            enabled=True, safety_min_percent=lo, safety_max_percent=hi, fan_sensor_id=fan.id,
        )]
        raw_low, raw_high = pwm4_raw_limits([lo, hi])
        for emergency in (False, True):
            for demand, expected in ((lo, raw_low), (hi, raw_high)):
                target, _ = limit_target(selected, cfg.controls[0], demand, emergency=emergency)
                if selected.safety_pwm_steps != 255 or round(target * 255 / 100) != expected:
                    parser.error("candidate PWM4 quantization disagrees with the approved raw range")
        problems = validate(cfg)
        if problems:
            parser.error("; ".join(problems))
        with args.output.open("x") as stream:
            json.dump(cfg.to_dict(), stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        directory = os.open(args.output.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        print(f"Created disabled configuration for {selected.id}")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
