#!/usr/bin/env python3
"""Fake-only HAT-01 rehearsal. Run under a freshly created private D-Bus session."""

import argparse
import hashlib
import json
import os
from contextlib import contextmanager
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

from dasbus.connection import SessionMessageBus
import fancontrol
from fancontrol.client import DaemonClient
from fancontrol.dbus_names import BUS_NAME

KIT = Path(__file__).resolve().parent


def put(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{value}\n")


def snapshot(root):
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob("*") if p.is_file()}


def wait_for(condition, failure):
    deadline = time.monotonic() + 5
    while not condition():
        if time.monotonic() >= deadline:
            raise RuntimeError(failure)
        time.sleep(0.05)


@contextmanager
def simulated_daemon(command, env, log_path):
    with log_path.open("w") as log:
        process = subprocess.Popen([*command, "--disable-calibration"], env=env,
                                   stdout=log, stderr=subprocess.STDOUT)
        try:
            wait_for(lambda: "published org.fancontrol.Daemon" in log_path.read_text(),
                     "fake daemon did not publish")
            yield process, DaemonClient(session=True)
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
                raise


def run(evidence):
    if os.geteuid() == 0 or not os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        raise SystemExit("run unprivileged under a new dbus-run-session")
    if not Path(fancontrol.__file__).resolve().is_relative_to(Path.cwd().resolve()):
        raise SystemExit("run from the staged candidate directory with its PYTHONPATH")
    bus = SessionMessageBus()
    broker = bus.get_proxy("org.freedesktop.DBus", "/org/freedesktop/DBus")
    if broker.NameHasOwner(BUS_NAME):
        raise SystemExit("refusing to use a bus that already has a FanControl daemon")

    evidence.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="jupiter-hat-fake-") as tmp:
        work = Path(tmp)
        sysroot = work / "sys"
        chip = sysroot / "class/hwmon/hwmon0"
        put(chip / "name", "nct6687")
        put(chip / "fan_control_watchdog", 0)
        put(chip / "temp1_input", 36000)
        for index in range(1, 9):
            put(chip / f"pwm{index}", 128)
            put(chip / f"pwm{index}_enable", 2)
            put(chip / f"fan{index}_input", 0 if index in (6, 7) else 1200)
        put(chip / "fan4_input", 1215)
        put(sysroot / "class/dmi/id/board_name", "MAG X870E TOMAHAWK WIFI fake")
        put(sysroot / "class/hwmon/hwmon1/name", "k10temp")
        cpu = sysroot / "class/hwmon/hwmon1/temp1_input"
        put(cpu, 42000)
        put(sysroot / "class/hwmon/hwmon2/name", "fake_gpu_thermal")
        gpu = sysroot / "class/hwmon/hwmon2/temp1_input"
        put(gpu, 41000)

        # Values are synthetic. Never use this profile for physical acceptance.
        fake_profile = {
            "mapping_verified": True, "bounds_verified": True, "brute_force_verified": True,
            "chip": str(chip.relative_to(sysroot)), "pwm4_limits_percent": [40, 70],
            "interval_seconds": 0.1, "max_sample_age_seconds": 1, "max_sample_gap_seconds": 2,
            "temperatures": {
                "cpu": {"path": str(cpu.relative_to(sysroot)), "max_c": 80},
                "gpu": {"path": str(gpu.relative_to(sysroot)), "max_c": 80},
                "board": {"path": str((chip / "temp1_input").relative_to(sysroot)), "max_c": 75},
            },
            "tachometers": {key: {"path": str((chip / f"fan{idx}_input").relative_to(sysroot)),
                                  "min_rpm": 800 if idx == 4 else 100}
                            for key, idx in (("pump", 2), ("cpu_fan", 1), ("pwm4_test_fan", 4))},
        }
        profile = work / "fake-profile.json"
        profile.write_text(json.dumps(fake_profile))
        candidate_dir = work / "candidate-only"
        candidate_dir.mkdir(mode=0o700)
        config = candidate_dir / "candidate.json"
        journal = candidate_dir / "candidate-journal.json"
        acceptance = config.with_name(config.name + ".accepted")
        original = work / "original-fake-production"
        put(original / "config.json", '{"fictional": true}')
        put(original / "journal.json", '{"untouched": true}')
        put(original / "package-id", "fake-original-rpm")
        before_production = snapshot(original)

        def call(script, *args, expected=0, label, env=None):
            result = subprocess.run([sys.executable, str(KIT / script), *map(str, args)],
                                    capture_output=True, text=True, env=env, timeout=10)
            (evidence / (label + ".log")).write_text(result.stdout + result.stderr)
            assert result.returncode == expected, f"{label}: {result.returncode}: {result.stderr}"
            return result.stdout

        preflight = ["--sys-root", sysroot, "--profile", profile]
        candidate = [*preflight, "--output", config, "--idle-duty", "60"]
        service = work / "service.json"
        put(service, '{"LoadState":"loaded","ActiveState":"inactive","SubState":"dead","MainPID":"0"}')
        fake_proc = work / "proc"
        fake_proc.mkdir()
        call("jupiter_inventory.py", "--sys-root", sysroot, "--service-fixture", service,
             label="profile-free-inventory")
        gate = [*preflight, "--service-fixture", service, "--fake-proc", fake_proc,
                "--candidate-journal", journal]
        call("pre_actuation.py", *gate, "--production-journal", original / "journal.json",
             expected=2, label="unresolved-production-blocks")
        # A distinct clean scenario for the fake actuator rehearsal.
        clean_gate = [*gate, "--production-journal", work / "clean-production.json"]
        for raw, label, inside in ((97, "below", False), (128, "within", True),
                                   (179, "above", False)):
            put(chip / "pwm4", raw)
            before_checks = snapshot(sysroot)
            observed = json.loads(call("jupiter_monitor.py", "preflight", *preflight,
                                       label=f"firmware-envelope-{label}"))
            assert observed["ok"] and observed["readings"]["pwm4.raw"]["value"] == raw
            assert observed["pwm4_approved_raw_limits"] == [102, 178]
            assert observed["pwm4_within_manual_envelope"] is inside
            result = json.loads(call("pre_actuation.py", *clean_gate,
                                     expected=0 if inside else 2,
                                     label=f"candidate-envelope-{label}"))
            assert result["ok"] is inside
            if not inside:
                assert result["issues"] == ["PWM4 is outside the approved starting/manual range"]
                call("prepare_config.py", *candidate, expected=2,
                     label=f"prevent-config-envelope-{label}")
            assert snapshot(sysroot) == before_checks
            assert not config.exists() and not journal.exists()
        put(chip / "pwm4", 128)
        missing_threshold = json.loads(profile.read_text())
        missing_threshold["temperatures"]["cpu"]["max_c"] = None
        bad = work / "missing-threshold.json"
        bad.write_text(json.dumps(missing_threshold))
        blocked = [*preflight[:2], "--profile", bad]
        call("jupiter_monitor.py", "preflight", *blocked, expected=2, label="blocked-threshold")
        call("prepare_config.py", *blocked, "--output", config, "--idle-duty", 60,
             expected=2, label="prevent-config-threshold")
        assert not config.exists()
        gpu.unlink()
        call("jupiter_monitor.py", "preflight", *preflight, expected=2, label="blocked-missing-gpu")
        call("prepare_config.py", *candidate, expected=2, label="prevent-config-missing-gpu")
        assert not config.exists() and not journal.exists()
        put(gpu, 41000)

        # Symlinks out of the fake tree must be rejected without opening their targets.
        gpu.unlink()
        outside = work / "outside-fake-tree"
        put(outside, 41000)
        gpu.symlink_to(outside)
        call("jupiter_monitor.py", "preflight", *preflight, expected=2, label="blocked-escaping-symlink")
        gpu.unlink()
        put(gpu, 41000)

        baseline = snapshot(sysroot)
        call("jupiter_monitor.py", "preflight", *preflight, label="preflight-pass")
        call("prepare_config.py", *candidate, label="prepare-disabled")
        assert snapshot(sysroot) == baseline
        call("descriptor_check.py", *preflight, label="descriptor-read-only")
        call("pre_actuation.py", *clean_gate, "--candidate-config", config, label="isolated-namespace")
        put(acceptance, "{}")
        call("pre_actuation.py", *clean_gate, "--candidate-config", config,
             expected=2, label="namespace-blocked-existing-interlock")
        acceptance.unlink()  # Fake rejected marker only.
        cfg = json.loads(config.read_text())
        control, = cfg["controls"]
        assert control["output_id"].endswith(":pwm4")
        assert cfg["settings"]["control_enabled"] is False and cfg["settings"]["watchdog_seconds"] == 0
        (evidence / "sample-rendered-FAKE-ONLY.json").write_text(json.dumps(cfg, indent=2) + "\n")
        env = dict(os.environ, FANCONTROL_HWMON_ROOT=str(sysroot / "class/hwmon"),
                   FANCONTROL_STATE=str(journal), FANCONTROL_DISABLE="nvidia")
        for name in ("NOTIFY_SOCKET", "DBUS_SYSTEM_BUS_ADDRESS"):
            env.pop(name, None)
        daemon = [sys.executable, "-m", "fancontrol.daemon", "--session", "--config", str(config)]
        audit = subprocess.run([*daemon, "--audit-safety"], env=env, capture_output=True, text=True, timeout=10)
        assert audit.returncode == 0, audit.stderr
        assert snapshot(sysroot) == baseline and not journal.exists()
        (evidence / "audit.json").write_text(audit.stdout)

        with (evidence / "daemon.log").open("w") as log:
            process = subprocess.Popen([*daemon, "--disable-calibration"], env=env,
                                       stdout=log, stderr=subprocess.STDOUT)
            try:
                deadline = time.monotonic() + 5
                while "published org.fancontrol.Daemon" not in Path(log.name).read_text():
                    if process.poll() is not None or time.monotonic() >= deadline:
                        raise RuntimeError("fake daemon failed to publish its private bus")
                    time.sleep(0.05)
                api = DaemonClient(session=True)
                enrollment = json.loads(acceptance.read_text())
                assert enrollment["session_open"] and not enrollment["config"]["settings"]["control_enabled"]
                refused = api.calibrate("hat-pwm4")
                assert not refused["ok"] and "disabled" in refused["error"]
                assert snapshot(sysroot) == baseline
                assert api.set_control_enabled(True)["ok"]
                deadline = time.monotonic() + 5
                while (chip / "pwm4_enable").read_text().strip() != "1":
                    assert time.monotonic() < deadline, "PWM4 not acquired"
                    time.sleep(0.05)
                while (chip / "pwm4").read_text().strip() != "153":
                    assert time.monotonic() < deadline, "PWM4 command did not converge"
                    time.sleep(0.05)
                assert not set(k for k, v in snapshot(sysroot).items() if baseline[k] != v) - {
                    "class/hwmon/hwmon0/pwm4", "class/hwmon/hwmon0/pwm4_enable"}
                before_monitor = snapshot(sysroot)
                call("supervise_monitor.py", *preflight, "--phase", "pwm4-held", "--samples", 2,
                     label="independent-monitor")
                assert snapshot(sysroot) == before_monitor
                put(chip / "pwm1_enable", 1)
                before_mode_abort = snapshot(sysroot)
                call("supervise_monitor.py", *preflight, "--phase", "pwm4-held", "--samples", 1,
                     expected=3, label="unselected-mode-abort")
                assert snapshot(sysroot) == before_mode_abort
                put(chip / "pwm1_enable", 2)
                put(gpu, 81000)  # Fake stimulus only. Monitor must report, never write.
                immediately_before_abort = snapshot(sysroot)
                call("supervise_monitor.py", *preflight, "--phase", "pwm4-held", "--samples", 1,
                     expected=3, label="independent-abort")
                assert snapshot(sysroot) == immediately_before_abort
                assert "temperature limit reached: gpu" in (evidence / "independent-abort.log").read_text()
                # Model the operator action separately from the read-only monitor.
                handback = api.set_control_enabled(False)
                assert handback["ok"] and handback["persisted"], handback
                put(gpu, 41000)
                before_handback = snapshot(sysroot)
                call("supervise_monitor.py", *preflight, "--phase", "firmware", "--samples", 2,
                     label="verified-firmware-handback")
                assert snapshot(sysroot) == before_handback
                assert all((chip / f"pwm{i}_enable").read_text().strip() == "2" for i in range(1, 9))
                assert not journal.exists()
            finally:
                if process.poll() is None:
                    process.terminate()
                process.wait(timeout=10)
            assert process.returncode == 0
        assert not json.loads(acceptance.read_text())["session_open"]
        assert not journal.exists()

        (chip / "pwm4").write_text("128\n")  # Fake autonomous firmware value.
        mode = lambda: (chip / "pwm4_enable").read_text().strip()
        with simulated_daemon(daemon, env, evidence / "interrupted-daemon.log") as (process, api):
            assert api.set_control_enabled(True)["persisted"]
            wait_for(lambda: mode() == "1", "fake PWM4 was not acquired")
            process.kill()
            assert process.wait(timeout=5) < 0
            assert mode() == "1" and journal.exists()
        with simulated_daemon(daemon, env, evidence / "reconciled-daemon.log") as (process, api):
            status = api.status()
            assert mode() == "2" and not journal.exists()
            assert status["configuration"]["reconciliation_required"]
            assert not api.config()["settings"]["control_enabled"]
            assert not api.set_control_enabled(True)["ok"]
            (evidence / "restart-reconciliation.json").write_text(json.dumps(status, indent=2) + "\n")
            assert api.set_config(api.config())["persisted"]  # Explicitly persist disabled state.
            assert api.set_control_enabled(True)["persisted"]
            wait_for(lambda: mode() == "1", "fake PWM4 was not reauthorized")

            obstruction = config.with_suffix(config.suffix + ".tmp")
            obstruction.mkdir()
            failed_disable = api.set_control_enabled(False)
            assert not failed_disable["ok"] and not failed_disable["persisted"]
            assert not failed_disable["control_enabled"] and mode() == "2"
            assert not journal.exists()
            (evidence / "failed-disable.json").write_text(json.dumps(failed_disable, indent=2) + "\n")
            obstruction.rmdir()
        assert process.returncode == 0
        with simulated_daemon(daemon, env, evidence / "failed-disable-restart.log") as (process, api):
            assert mode() == "2" and not api.config()["settings"]["control_enabled"]
            assert api.status()["configuration"]["reconciliation_required"]
            assert not api.set_control_enabled(True)["ok"]
            assert api.set_config(api.config())["persisted"]
        assert process.returncode == 0
        assert mode() == "2" and not json.loads(acceptance.read_text())["session_open"]
        assert snapshot(original) == before_production
        report = {
            "fake_only": True, "descriptor_reads_verified": True,
            "fresh_namespace_checked": True, "crash_handback_and_reconciliation_verified": True,
            "failed_disable_restart_interlock_verified": True, "preflight_refused_missing_limit_sensor_and_escaping_symlink": True,
            "firmware_preflight_recorded_below_within_and_above_envelope": True,
            "candidate_gate_and_renderer_refused_outside_starting_range": True,
            "configuration_gate_refused_invalid_preflight": True,
            "exclusive_access_gate_refused_unresolved_production_record": True,
            "calibration_refused": True, "selected_output": control["output_id"],
            "only_pwm4_changed": True, "independent_monitor_and_abort_did_not_write": True,
            "abort_exit": 3, "operator_disabled_control_and_verified_firmware_modes": True,
            "candidate_journal_resolved": True, "candidate_exit": process.returncode,
            "simulated_original_package_config_and_journal_unchanged": True,
        }
        (evidence / "rehearsal.json").write_text(json.dumps(report, indent=2) + "\n")
        print(json.dumps(report, indent=2))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--evidence", type=Path, required=True)
    run(p.parse_args().evidence)
