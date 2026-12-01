#!/usr/bin/env python3
"""Collect profile-free, read-only Jupiter inventory."""
import argparse
import json
import re
import subprocess
import time
from pathlib import Path

from jupiter_monitor import SystemReads

ATTR = re.compile(r"(?:name|fan_control_watchdog|temp\d+_(?:input|label)|fan\d+_(?:input|label)|pwm\d+(?:_enable)?)")


def service_status(reader, fixture=None):
    try:
        if not reader.physical:
            if fixture is None:
                return {"error": "no simulated production service observation"}
            data = json.loads(fixture.read_text())
            if not isinstance(data, dict):
                raise ValueError("invalid status fixture")
            return data
        props = ("LoadState", "ActiveState", "SubState", "MainPID")
        result = subprocess.run(
            ["/usr/bin/systemctl", "show", "--no-pager", *(f"--property={p}" for p in props),
             "fancontrold.service"],
            timeout=3, capture_output=True, text=True, check=True,
        )
        return dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        return {"error": str(exc)}


def inventory(reader, service):
    def inspect(path, *, link=False):
        try:
            value = str(reader.path(path)) if link else reader.read(path)
            return {"path": str(path), "available": True, "value": value}
        except (OSError, ValueError) as exc:
            return {"path": str(path), "available": False, "error": str(exc)}

    devices, issues = [], []
    root = Path("class/hwmon")
    try:
        entries = sorted(reader.path(root).iterdir())
    except OSError as exc:
        entries = []
        issues.append(str(exc))
    if not entries:
        issues.append("no hwmon registrations observed")
    for entry in entries:
        path = root / entry.name
        try:
            attributes = sorted(p.name for p in reader.path(path).iterdir() if ATTR.fullmatch(p.name))
        except OSError as exc:
            issues.append(f"{path}: {exc}")
            continue
        devices.append({
            "registration": inspect(path, link=True),
            "device": inspect(path / "device", link=True),
            "driver": inspect(path / "device/driver", link=True),
            "module": inspect(path / "device/driver/module", link=True),
            "uevent": inspect(path / "device/uevent"),
            "attributes": {name: inspect(path / name) for name in attributes},
        })
    return {"event": "inventory", "actuator_authorized": False, "monotonic": time.monotonic(),
            "identity": {name: inspect(f"class/dmi/id/{name}") for name in ("board_vendor", "board_name", "bios_version")},
            "nct6687_module_version": inspect("module/nct6687/version"),
            "msi_fan_brute_force": inspect("module/nct6687/parameters/msi_fan_brute_force"),
            "production_service": service, "devices": devices, "issues": issues,
            "mapping_confirmed": False, "limits_approved": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sys-root", required=True, type=Path)
    parser.add_argument("--physical-read-only", action="store_true")
    parser.add_argument("--service-fixture", type=Path)
    args = parser.parse_args()
    if args.physical_read_only and args.service_fixture:
        parser.error("fixture is for fake hardware only")
    try:
        reader = SystemReads(args.sys_root, args.physical_read_only)
        result = inventory(reader, service_status(reader, args.service_fixture))
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, indent=2))
    return 2 if result["issues"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
