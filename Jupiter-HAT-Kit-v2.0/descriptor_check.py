#!/usr/bin/env python3
"""Exercise the candidate's descriptor-based reads without writing hardware."""
import argparse
import json
import os
from pathlib import Path

from fancontrol.hw.hwmon import _attribute_identity, _read_int, _registered_io
from jupiter_monitor import SystemReads, load_profile


def check_descriptors(reader, profile):
    chip = Path(profile["chip"])
    receipts = {}
    for name, valid in (
        ("pwm4", lambda raw: 0 <= raw <= 255),
        ("pwm4_enable", lambda mode: mode == 2),
        ("fan_control_watchdog", lambda seconds: seconds == 0),
    ):
        path = reader.path(chip / name)
        identity = _attribute_identity(path)
        value = _registered_io(_read_int, path, identity)
        if value is None or not valid(value):
            raise ValueError(f"unexpected or unavailable {name} readback")
        receipts[name] = {"registration": identity, "value": value}
    return {"ok": True, "effective_uid": os.geteuid(), "read_only": True, "attributes": receipts}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sys-root", type=Path, required=True)
    parser.add_argument("--profile", type=Path, required=True)
    parser.add_argument("--physical-read-only", action="store_true")
    args = parser.parse_args()
    try:
        reader = SystemReads(args.sys_root, args.physical_read_only)
        result = check_descriptors(reader, load_profile(args.profile, approved=reader.physical))
    except (OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 2
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
