"""Fault probes against the unchanged candidate. All attributes are fixtures."""
import json
import threading

import pytest

from fancontrol.core import config as config_module
from fancontrol.daemon import state
from fancontrol.hw import hwmon
from tests.test_safety_checkpoint import rig
from tests.test_watchdog import enable, machine

pytest_plugins = ["tests.conftest"]


def test_reload_cannot_clear_critical_demand_without_cooldown(rig):
    registry, path, journal, output_id, sensor_id, start = rig
    service = start()
    registry.temps[sensor_id].path.write_text("95000")
    assert service.tick()["controls"]["control"]["safety"]["state"] == "critical"
    assert "safety:" + output_id in json.loads(journal.read_text())
    edited = config_module.load(path)
    edited.settings.critical_temperature = 0
    config_module.save(edited, path)
    reloaded = service.reload_config()
    result = service.tick()["controls"]["control"]
    assert not reloaded["ok"] or result["safety"]["state"] == "critical", result


@pytest.mark.parametrize("operation", ["acquire", "restore"])
def test_replacement_between_identity_check_and_mode_write(rig, monkeypatch, operation):
    registry, _, journal, output_id, _, start = rig
    service = start()
    output = registry.controls[output_id]
    if operation == "restore":
        service.tick()
        assert output.enable_path.read_text().strip() == "1"
    original_write = hwmon._write_int
    mutation = 1 if operation == "acquire" else 2
    replacement = False

    def replace_then_write(path, value):
        nonlocal replacement
        if not replacement and path == output.enable_path and value == mutation:
            replacement = True
            path.rename(path.with_suffix(".former"))
            path.write_text("0")
        return original_write(path, value)

    monkeypatch.setattr(hwmon, "_write_int", replace_then_write)
    if operation == "acquire":
        service.tick()
    else:
        service.set_control_enabled(False)
    assert replacement
    assert output.enable_path.read_text().strip() == "0", (
        f"replacement mode was mutated during {operation}: {output.enable_path.read_text()!r}; "
        f"journal exists={journal.exists()}"
    )


def test_late_renewal_does_not_submit_after_old_deadline(machine, monkeypatch):
    fake, start, journal = machine
    service = start()
    output, _ = enable(service)
    service.tick()
    path = output.watchdog.path
    before = fake.writes(path)
    fake.advance(6)

    # A sysfs call can return its earlier observation after the process is
    # descheduled. Expire the fake kernel lease before it returns.
    real_read = output.watchdog.read

    def slow_expected_value_read():
        value = real_read()
        fake.advance(7)
        return value

    real_write = output.watchdog.write

    def slow_write(*args, **kwargs):
        with monkeypatch.context() as patch:
            patch.setattr(output.watchdog, "read", slow_expected_value_read)
            return real_write(*args, **kwargs)

    monkeypatch.setattr(output.watchdog, "write", slow_write)
    result = service.tick()
    assert result["watchdogs"][service._watchdogs.key(output)]["fault"]
    assert journal.exists()
    assert fake.writes(path) == before


def test_renewal_with_unverified_zero_rpm_before_settling(machine, monkeypatch):
    fake, start, _ = machine
    service = start()
    output, other = enable(service)
    service.tick()
    fake.advance(6)
    control = next(c for c in service.config.controls if c.output_id == output.id)
    fan = service.registry.fans[control.fan_sensor_id]
    monkeypatch.setattr(fan, "read", lambda: 0)
    control.manual_percent = 70
    original = hwmon._write_int

    def no_pwm_convergence(path, value):
        return True if path == output.path else original(path, value)

    monkeypatch.setattr(hwmon, "_write_int", no_pwm_convergence)
    result = service.tick()["controls"][control.id]
    assert result["rpm"] == 0 and result["health"]["state"] != "settled", result
    assert fake.writes(output.watchdog.path) == [12]


def test_master_disable_waits_for_calibration_handback(rig, monkeypatch):
    registry, path, _, output_id, _, start = rig
    config = config_module.load(path)
    config.controls[0].fan_sensor_id = next(iter(registry.fans))
    config_module.save(config, path)
    service = start()
    output = registry.controls[output_id]
    reading, unblock = threading.Event(), threading.Event()

    def buffered_read(_fan):
        reading.set()
        assert unblock.wait(3)
        return 1000

    monkeypatch.setattr(service, "_settled_rpm", buffered_read)
    assert service.calibrate("control")["ok"]
    try:
        assert reading.wait(2)
        disabled = service.set_control_enabled(False)
        assert not disabled["ok"] or output.enable_path.read_text().strip() == "2", disabled
    finally:
        unblock.set()
        service._calibration_thread.join(2)
        assert not service._calibration_thread.is_alive()


def test_zero_lease_restart_restores_jupiter_like_output(machine):
    fake, start, journal = machine
    service = start()
    service.config.settings.watchdog_seconds = 0
    first, _ = enable(service)
    service.tick()
    key = service._watchdogs.key(first)
    records = json.loads(journal.read_text())
    assert records[key]["seconds"] == 0
    assert first.enable_path.read_text().strip() == "1"
    # Model process death: release only the userspace lock, leave fake hwmon
    # and the journal untouched. The private-bus lifecycle separately uses SIGKILL.
    service._journal_lock.close()
    restarted = start()
    restarted.config.settings.watchdog_seconds = 0
    assert first.enable_path.read_text().strip() == "2", restarted.get_status()


def test_master_enable_rechecks_firmware_start_range_on_first_manual_mutation(rig, monkeypatch):
    registry, _, _, output_id, _, start = rig
    service = start()
    output = registry.controls[output_id]
    control = service.config.controls[0]
    control.safety_min_percent, control.safety_max_percent = 40, 70
    output.path.write_text("128")  # In-range firmware value at the earlier gate.
    output.path.write_text("97")  # Autonomous change after the gate.
    original = hwmon._write_int
    manual_raw = []

    def record_mode_write(path, value):
        if path == output.enable_path and value == 1:
            manual_raw.append(int(output.path.read_text()))
        return original(path, value)

    monkeypatch.setattr(hwmon, "_write_int", record_mode_write)
    service.tick()
    assert not manual_raw or 102 <= manual_raw[0] <= 178, manual_raw


def test_ordinary_nvidia_restore_validates_current_uuid(gigabyte_registry, monkeypatch):
    registry = gigabyte_registry
    output = next(o for o in registry.controls.values() if o.id.startswith("nvidia:"))
    output.set_percent(60)
    writes = []
    monkeypatch.setattr(output.nvml, "device_uuid", lambda handle: "GPU-replacement")
    original = output.nvml.set_fan_default

    def write_default(handle, fan):
        writes.append(fan)
        return original(handle, fan)

    monkeypatch.setattr(output.nvml, "set_fan_default", write_default)
    errors = registry.release_all((output.id,))
    assert not writes and output.id in errors, (writes, errors)
