"""Persistent emergency recovery and offline acceptance controls."""

import json
import threading

import pytest

from fancontrol.core import config as config_module
from fancontrol.core.models import Config
from fancontrol.daemon import state
from fancontrol.hw import hwmon

from .test_engine import build


@pytest.fixture
def rig(service_factory, registry, tmp_path, monkeypatch):
    config, output_id, sensor_id = build(registry)
    path = tmp_path / "config.json"
    journal = tmp_path / "state.json"
    monkeypatch.setenv("FANCONTROL_STATE", str(journal))
    config_module.save(config, path)

    def start(**kwargs):
        service = service_factory(config_path=path, registry=registry, **kwargs)
        service.start()
        return service

    return registry, path, journal, output_id, sensor_id, start


@pytest.mark.parametrize("damage", [None, "missing", "replacement", "fault-save"])
def test_terminal_safety_fault_blocks_restart_and_requires_verified_offline_ack(service_factory, rig, monkeypatch, damage):
    registry, path, journal, output_id, sensor_id, start = rig
    service = start()
    output = registry.controls[output_id]
    registry.temps[sensor_id].path.write_text("95000")
    writes = []
    original = hwmon._write_int

    def reject(attr, raw):
        writes.append((attr, raw))
        return False if attr == output.path else original(attr, raw)

    save = state.save

    def persistence_failure(records, destination):
        if records.get("safety:" + output_id, {}).get("phase") == "fault":
            raise OSError("write rejected")
        return save(records, destination)

    monkeypatch.setattr(hwmon, "_write_int", reject)
    with monkeypatch.context() as m:
        if damage == "fault-save":
            m.setattr(state, "save", persistence_failure)
        for _ in range(3):
            status = service.tick()
    record = json.loads(journal.read_text())["safety:" + output_id]
    assert record["phase"] == ("intent" if damage == "fault-save" else "fault")
    assert record["identity"] == output.safety_identity()
    assert status["controls"]["control"]["safety_fault"]
    service._journal_lock.close()
    if damage in ("missing", "replacement"):
        output.path.rename(output.path.with_suffix(".old"))
        if damage == "replacement":
            output.path.write_text("55")

    writes.clear()
    restarted = start()
    restarted.tick()
    assert not writes
    assert "safety:" + output_id in json.loads(journal.read_text())
    restarted._journal_lock.close()
    config = config_module.load(path)
    config.settings.control_enabled = False
    config_module.save(config, path)
    offline = service_factory(config_path=path, registry=registry)
    assert offline.acknowledge_safety_offline(output_id)["ok"] == (damage not in ("missing", "replacement"))
    assert not writes


def test_failed_intent_persistence_prevents_emergency_hardware_writes(rig, monkeypatch):
    registry, _, journal, output_id, sensor_id, start = rig
    service = start()
    registry.temps[sensor_id].path.write_text("95000")
    writes = []

    def cannot_save(*args):
        raise OSError("journal unavailable")

    monkeypatch.setattr(state, "save", cannot_save)
    monkeypatch.setattr(hwmon, "_write_int", lambda *args: writes.append(args) or True)
    for _ in range(4):
        entry = service.tick()["controls"]["control"]
    assert not writes
    assert not journal.exists()
    assert entry["safety_fault"]
    assert not registry.controls[output_id].acquired


def test_crash_during_emergency_retains_recovery_until_automatic_mode_verified(service_factory, rig, monkeypatch):
    registry, path, journal, output_id, sensor_id, start = rig
    service = start()
    registry.temps[sensor_id].path.write_text("95000")
    service.tick()
    old = registry.controls[output_id]
    assert old.enable_path.read_text().strip() == "1"
    service._journal_lock.close()
    writes = []
    monkeypatch.setattr(hwmon, "_write_int", lambda *args: writes.append(args) or True)
    restarted = start()
    restarted.tick()
    assert not writes
    assert set(json.loads(journal.read_text())) == {output_id, "safety:" + output_id}
    restarted._journal_lock.close()
    config = config_module.load(path)
    config.settings.control_enabled = False
    config_module.save(config, path)
    offline = service_factory(config_path=path, registry=registry)
    assert not offline.acknowledge_safety_offline(output_id)["ok"]
    old.enable_path.write_text("2")  # Simulated independent firmware handback.
    assert offline.acknowledge_safety_offline(output_id)["ok"]
    assert not journal.exists()
    assert not writes


def test_read_only_audit_reports_possible_bypass_and_preserves_journal(service_factory, rig, monkeypatch):
    registry, path, journal, output_id, _, _ = rig
    config = config_module.load(path)
    config.controls[0].max_percent = 45
    config.controls[0].min_percent = 20
    config.controls[0].safety_min_percent = 28
    config_module.save(config, path)
    journal.write_text("not readable by recovery")
    writes = []
    monkeypatch.setattr(hwmon, "_write_int", lambda *args: writes.append(args) or True)
    service = service_factory(config_path=path, registry=registry)
    result = service.audit_safety_configuration()
    assert result["ok"]
    row, = result["controls"]
    assert row["output_id"] == output_id
    assert row["normal_max_may_be_bypassed"]
    assert not row["normal_min_may_be_bypassed"]
    assert row["explicit_safety_limits"] == [28, None]
    assert row["backend_reported_limits"] is None
    assert journal.read_text() == "not readable by recovery"
    assert not writes


def test_global_calibration_switch_rejects_all_jobs(rig):
    _, _, _, _, _, start = rig
    service = start(allow_calibration=False)
    assert "calibration is disabled" in service.calibrate("control")["error"]


def test_cancelled_calibration_worker_never_writes_after_emergency_takes_ownership(rig, monkeypatch):
    registry, path, _, output_id, sensor_id, start = rig
    config = config_module.load(path)
    config.controls[0].fan_sensor_id = next(iter(registry.fans))
    config_module.save(config, path)
    service = start()
    output = registry.controls[output_id]
    started = threading.Event()
    release = threading.Event()
    original = hwmon._write_int
    writes = []

    def blocked_read(fan):
        started.set()
        assert release.wait(2)
        return 1000

    def capture(attr, raw):
        writes.append((attr, raw))
        return original(attr, raw)

    monkeypatch.setattr(service, "_settled_rpm", blocked_read)
    monkeypatch.setattr(hwmon, "_write_int", capture)
    assert service.calibrate("control")["ok"]
    try:
        assert started.wait(2)
        registry.temps[sensor_id].path.write_text("95000")
        first = service.tick()["controls"]["control"]
        assert first["paused"] and first["safety"]["state"] == "critical"
        before = list(writes)
        assert service._cancel_calibration.is_set()
    finally:
        release.set()
        service._calibration_thread.join(2)
    assert not service._calibration_thread.is_alive()
    assert service.calibration["control"]["state"] == "failed"
    assert service.calibration["control"]["outcome"] == "cancelled"
    assert service.calibration["control"]["handback"] == "verified"
    assert [value for attr, value in writes if attr == output.path] == [255]
    assert writes[len(before):] == [(output.enable_path, 2)]
    assert service.tick()["controls"]["control"]["commanded_percent"] == 100
    assert writes[-2:] == [(output.enable_path, 1), (output.path, 255)]


def test_nvidia_safety_fault_uses_uuid_registration_and_read_only_ack(service_factory, rig, monkeypatch):
    from unittest.mock import Mock

    from fancontrol.hw.base import DeviceInfo
    from fancontrol.hw.nvidia import NvidiaPwmOutput
    from fancontrol.hw.nvml import NvmlError

    registry, path, journal, _, sensor_id, start = rig
    uuid = "GPU-fake-safety-checkpoint"
    output_id = f"nvidia:{uuid}:pwm0"
    device = DeviceInfo(key=uuid, chip="nvidia", label="Fake GPU", backend="nvidia", details={"uuid": uuid})
    nvml = Mock()
    policy = 0

    def set_policy(handle, fan, value):
        nonlocal policy
        policy = value

    nvml.device_uuid.return_value = uuid
    nvml.num_fans.return_value = 1
    nvml.fan_control_policy.side_effect = lambda *_: policy
    nvml.set_fan_control_policy.side_effect = set_policy
    nvml.set_fan_default.side_effect = lambda handle, fan: set_policy(handle, fan, 0)
    nvml.fan_speed_bounds.return_value = (25, 80)
    nvml.fan_percent.return_value = 30
    nvml.set_fan_percent.side_effect = NvmlError(999, "mocked PWM write")

    def discover():
        registry.controls = {output_id: NvidiaPwmOutput(id=output_id, name="GPU", device=device, nvml=nvml)}

    monkeypatch.setattr(registry, "discover", discover)
    config = config_module.load(path)
    config.controls[0].output_id = output_id
    config_module.save(config, path)
    registry.temps[sensor_id].path.write_text("95000")
    service = start()
    for _ in range(3):
        service.tick()
    assert policy == 0
    assert json.loads(journal.read_text())["safety:" + output_id]["identity"] == {
        "backend": "nvidia", "uuid": uuid, "fan": 0}
    service._journal_lock.close()
    calls = nvml.set_fan_percent.call_count
    restarted = start()
    restarted.tick()
    assert nvml.set_fan_percent.call_count == calls == 3
    restarted._journal_lock.close()
    config.settings.control_enabled = False
    config_module.save(config, path)
    offline = service_factory(config_path=path, registry=registry)
    assert offline.audit_safety_configuration()["controls"][0]["backend_reported_limits"] == (25, 80)
    assert offline.acknowledge_safety_offline(output_id)["ok"]
    assert not journal.exists()
    assert nvml.set_fan_percent.call_count == calls
    assert nvml.set_fan_default.call_count == 1


def test_offline_cli_reads_audit_and_reports_disabled_or_unmatched_outputs(rig, monkeypatch, capsys):
    from fancontrol.daemon.__main__ import main

    registry, path, journal, output_id, _, _ = rig
    output = registry.controls[output_id]
    monkeypatch.setenv("FANCONTROL_HWMON_ROOT", str(output.path.parent.parent))
    monkeypatch.setenv("FANCONTROL_DISABLE", "nvidia")
    writes = []
    monkeypatch.setattr(hwmon, "_write_int", lambda *args: writes.append(args) or True)
    config = config_module.load(path)
    config.controls[0].output_id = "unmatched"
    config.controls[0].enabled = False
    config.controls[0].max_percent = 40
    config_module.save(config, path)
    assert main(["--session", "--config", str(path), "--audit-safety"]) == 0
    row, = json.loads(capsys.readouterr().out)["controls"]
    assert row["hardware_limit_information"] == "hardware output unavailable"
    assert not row["normal_max_may_be_bypassed"]
    assert not writes and not journal.exists()
    assert not journal.with_name(journal.name + ".lock").exists()


def test_completed_safety_transition_retires_only_live_intent(rig):
    registry, _, journal, output_id, sensor_id, start = rig
    service = start()
    now = 0.0
    service._watchdogs.clock = lambda: now
    service._watchdogs.boot_clock = lambda: now
    service.config.settings.emergency_recovery_seconds = 2
    service.config.settings.emergency_step_down = 20
    sensor = registry.temps[sensor_id]
    sensor.path.write_text("95000")
    service.tick()
    assert json.loads(journal.read_text())["safety:" + output_id]["phase"] == "intent"
    sensor.path.write_text("50000")
    for now in range(1, 9):
        entry = service.tick()["controls"]["control"]
    assert entry["safety"]["state"] == "normal"
    records = json.loads(journal.read_text())
    assert set(records) == {output_id}
    assert service.shutdown()["ok"]
    assert not journal.exists()


@pytest.mark.parametrize("trigger", ["critical", "failsafe"])
@pytest.mark.parametrize("edit", [
    "threshold", "limits", "curve", "replace-sensor", "remove-sensor",
    "remove-control", "replace-control", "replace-output", "invalid",
])
def test_reload_preserves_active_emergency_bindings(rig, monkeypatch, trigger, edit):
    registry, path, journal, output_id, sensor_id, start = rig
    service = start()
    sensor = registry.temps[sensor_id]
    sensor.path.write_text("95000" if trigger == "critical" else "-273000")
    assert service.tick()["controls"]["control"]["safety"]["state"] == trigger
    before_config = service.get_config()
    before_journal = journal.read_bytes()
    output = registry.controls[output_id]

    pending = config_module.load(path)
    control = pending.controls[0]
    other_sensor = next(key for key in registry.temps if key != sensor_id)
    if edit == "threshold":
        pending.settings.critical_temperature = 0
    elif edit == "limits":
        control.safety_max_percent = 70
    elif edit == "curve":
        pending.curves[0].points[1].percent = 30
    elif edit == "replace-sensor":
        pending.curves[0].sensor_id = other_sensor
    elif edit == "remove-sensor":
        control.curve_id = ""
        pending.curves.clear()
    elif edit == "remove-control":
        pending.controls.clear()
    elif edit == "replace-control":
        control.id = "replacement"
    elif edit == "replace-output":
        control.output_id = next(key for key in registry.controls if key != output_id)
    else:
        pending.settings.emergency_hysteresis = -1
    config_module.save(pending, path)

    writes = []
    write = hwmon._write_int

    def capture(attr, raw):
        writes.append((attr, raw))
        return write(attr, raw)

    monkeypatch.setattr(hwmon, "_write_int", capture)
    result = service.reload_config()
    assert not result["ok"]
    expected_error = "not valid" if edit == "invalid" else "emergency cooling"
    assert expected_error in result["error"]
    assert service.get_config() == before_config
    assert journal.read_bytes() == before_journal
    assert not writes
    entry = service.tick()["controls"]["control"]
    assert entry["safety"]["state"] == trigger
    assert output.enable_path.read_text().strip() == "1"


def test_set_config_cannot_bypass_emergency_reload_guard(rig):
    registry, _, journal, _, sensor_id, start = rig
    service = start()
    registry.temps[sensor_id].path.write_text("95000")
    service.tick()
    original = service.get_config()
    recovery = journal.read_bytes()
    changed = service.get_config()
    changed["settings"]["critical_temperature"] = 110
    assert not service.set_config(changed, save=False)["ok"]
    assert service.get_config() == original
    assert journal.read_bytes() == recovery
    assert service.tick()["controls"]["control"]["safety"]["state"] == "critical"


@pytest.mark.parametrize("trigger", ["critical", "failsafe"])
def test_same_config_reload_restarts_emergency_recovery_dwell(rig, trigger):
    registry, path, _, _, sensor_id, start = rig
    config = config_module.load(path)
    config.settings.emergency_recovery_seconds = 3
    config.settings.update_interval = 1
    config_module.save(config, path)
    service = start()
    now = 0.0
    service._watchdogs.clock = lambda: now
    service._watchdogs.boot_clock = lambda: now
    sensor = registry.temps[sensor_id]

    def safety():
        return service.tick()["controls"]["control"]["safety"]["state"]

    sensor.path.write_text("95000" if trigger == "critical" else "-273000")
    assert safety() == trigger
    sensor.path.write_text("40000")
    for now in (1, 2, 3):
        assert safety() == trigger

    assert service.reload_config()["ok"]
    for now in (4, 5, 6):
        assert safety() == trigger
    now = 7
    assert safety() in ("normal", "recovery")
    for now in range(8, 30):
        if safety() == "normal":
            break
    else:
        pytest.fail("emergency step-down did not complete")
    edited = config_module.load(path)
    edited.settings.critical_temperature = 85
    config_module.save(edited, path)
    assert service.reload_config()["ok"]
    sensor.path.write_text("87000")
    now += 1
    assert safety() == "critical"


def test_reload_does_not_clear_fault_after_incomplete_emergency_handback(rig, monkeypatch):
    registry, _, journal, output_id, sensor_id, start = rig
    service = start()
    output = registry.controls[output_id]
    sensor = registry.temps[sensor_id]
    sensor.path.write_text("95000")
    assert service.tick()["controls"]["control"]["safety"]["state"] == "critical"
    write = hwmon._write_int
    monkeypatch.setattr(hwmon, "_write_int", lambda path, value: (
        False if path in (output.path, output.enable_path) else write(path, value)
    ))
    for _ in range(3):
        # Invalidate deduplication to inject successive failed safety submissions.
        output.invalidate_command_cache()
        service.tick()
    before_journal = journal.read_bytes()
    assert service.get_status()["ownership_errors"][output_id]
    assert json.loads(before_journal)["safety:" + output_id]["phase"] == "fault"
    assert service.reload_config()["ok"]
    assert journal.read_bytes() == before_journal
    assert service.get_status()["ownership_errors"][output_id]
    assert service.tick()["controls"]["control"]["safety_fault"]
    assert not service.set_control_enabled(False)["ok"]
    assert output.enable_path.read_text().strip() == "1"
    monkeypatch.setattr(hwmon, "_write_int", write)
    assert service.set_control_enabled(False)["ok"]
    assert output.enable_path.read_text().strip() == "2"
    assert "safety:" + output_id in json.loads(journal.read_text())
