#!/usr/bin/env python3
"""Collect evidence for the operator's pre-actuation exclusivity decision."""
import argparse
import json
import os
from pathlib import Path

from jupiter_inventory import service_status
from jupiter_monitor import SystemReads, collect, load_profile


def competitors(proc):
    found, unreadable = [], 0
    names = {"fancontrol", "fancontrold", "fanctl", "coolercontrold", "thinkfan", "nbfc_service"}
    modules = {"fancontrol.daemon", "fancontrol.cli"}
    for entry in proc.iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            argv = (entry / "cmdline").read_bytes().split(b"\0")
        except FileNotFoundError:
            continue
        except OSError:
            unreadable += 1
            continue
        words = [os.fsdecode(word) for word in argv if word]
        if any(Path(word).name in names for word in words) or any(
            first == "-m" and second in modules for first, second in zip(words, words[1:])
        ):
            found.append(int(entry.name))
    return sorted(found), unreadable


def check_candidate_namespace(config, production_journal, journal, bounds=(40, 70)):
    if config.parent.resolve() != journal.parent.resolve():
        raise ValueError("candidate configuration and journal require a dedicated shared directory")
    if production_journal.resolve().is_relative_to(config.parent.resolve()):
        raise ValueError("production journal lies within the candidate directory")
    if config.is_symlink() or config.stat().st_nlink != 1:
        raise ValueError("candidate configuration must be a standalone file")
    sidecars = [config.with_name(config.name + suffix)
                for suffix in (".accepted", ".accepted.tmp", ".tmp", ".bak")]
    sidecars.extend(journal.with_name(journal.name + suffix)
                    for suffix in ("", ".lock", ".zero-lease-faults"))
    if config.resolve() in {p.resolve() for p in sidecars}:
        raise ValueError("candidate configuration aliases the recovery namespace")
    occupied = [str(p) for p in sidecars if p.exists() or p.is_symlink()]
    if occupied:
        raise ValueError(f"candidate state is not fresh; preserve and reconcile: {occupied}")
    data = json.loads(config.read_text())
    settings, controls = data["settings"], data["controls"]
    if (settings["control_enabled"] is not False or settings["watchdog_seconds"] != 0
            or settings["restore_on_exit"] is not True or len(controls) != 1
            or controls[0]["id"] != "hat-pwm4"
            or not controls[0]["output_id"].startswith("hwmon:")
            or not controls[0]["output_id"].endswith(":pwm4")
            or controls[0]["enabled"] is not True
            or (controls[0]["safety_min_percent"], controls[0]["safety_max_percent"]) != tuple(bounds)):
        raise ValueError("configuration is not the disabled PWM4-only HAT rendering")
    return {"config": str(config), "fresh": True}


def check(reader, profile, service, proc, journals, candidate_config=None):
    issues = []
    if any(service.get(key) != expected for key, expected in
           {"LoadState": "loaded", "ActiveState": "inactive", "SubState": "dead", "MainPID": "0"}.items()):
        issues.append("production service is not confirmed loaded, inactive and without a main PID")
    try:
        pids, unreadable = competitors(proc)
    except OSError as exc:
        pids, unreadable = [], None
        issues.append(f"process observation failed: {exc}")
    if pids:
        issues.append(f"known competing controller or candidate found: {pids}")
    if unreadable:
        issues.append("some visible process arguments could not be checked")
    states = {}
    if journals[0].resolve() == journals[1].resolve():
        issues.append("production and candidate journals must be distinct")
    for name, path in zip(("production", "candidate"), journals):
        try:
            if path.is_symlink():
                raise ValueError("journal path is a symbolic link")
            value = json.loads(path.read_text())
            if not isinstance(value, dict):
                raise ValueError("journal is not a JSON object")
            states[name] = {"path": str(path), "records": len(value)}
            if value:
                issues.append(f"{name}: unresolved recovery records present")
        except FileNotFoundError:
            states[name] = {"path": str(path), "absent": True}
        except (OSError, ValueError) as exc:
            issues.append(f"{name}: unable to establish recovery state: {exc}")
    namespace = None
    if candidate_config is not None:
        try:
            namespace = check_candidate_namespace(candidate_config, *journals, profile["pwm4_limits_percent"])
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            issues.append(f"candidate namespace: {exc}")
    status = collect(reader, profile, preflight=True, require_starting_range=True)
    issues.extend(status["issues"])
    return {"event": "pre-actuation", "ok": not issues, "actuator_authorized": False,
            "issues": issues, "production_service": service, "known_controller_pids": pids,
            "unreadable_processes": unreadable, "journals": states, "candidate_namespace": namespace,
            "hardware_preflight": status}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sys-root", type=Path, required=True)
    parser.add_argument("--profile", type=Path, required=True)
    parser.add_argument("--production-journal", type=Path, required=True)
    parser.add_argument("--candidate-journal", type=Path, required=True)
    parser.add_argument("--candidate-config", type=Path)
    parser.add_argument("--physical-read-only", action="store_true")
    parser.add_argument("--service-fixture", type=Path)
    parser.add_argument("--fake-proc", type=Path)
    args = parser.parse_args()
    try:
        reader = SystemReads(args.sys_root, args.physical_read_only)
        if reader.physical:
            if args.service_fixture or args.fake_proc:
                raise ValueError("fixture options cannot be used with physical collection")
            if args.candidate_config is None:
                raise ValueError("physical gate requires --candidate-config")
            proc = Path("/proc")
        else:
            if not args.fake_proc or args.fake_proc.resolve().is_relative_to(Path("/proc")):
                raise ValueError("fake collection requires a fake process tree")
            proc = args.fake_proc.resolve()
        result = check(reader, load_profile(args.profile, approved=reader.physical),
                       service_status(reader, args.service_fixture), proc,
                       (args.production_journal, args.candidate_journal), args.candidate_config)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    print(json.dumps(result))
    return 0 if result["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
