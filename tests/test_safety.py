"""Exercise emergency cooling against fake outputs and controllable clocks."""

from unittest.mock import Mock

import pytest

from fancontrol.core.engine import ControlEngine
from fancontrol.core.models import Control, CurvePoint, GraphCurve, validate
from fancontrol.hw import hwmon
from fancontrol.hw.nvidia import NvidiaPwmOutput
from fancontrol.hw.nvml import NvmlError

from .test_engine import build


def test_emergency_bypasses_cap_offset_zero_rpm_slew_and_manual_override(registry):
    config, output_id, sensor_id = build(
        registry, max_percent=45, min_percent=20, stop_percent=25, offset_percent=-30,
        allow_stop=True, step_up=0.1,
    )
    now = 0.0
    engine = ControlEngine(registry, config, clock=lambda: now)
    engine.set_override("control", 0)
    sensor = registry.temps[sensor_id]
    sensor.path.write_text("40000")
    assert engine.tick().controls["control"]["commanded_percent"] == 0
    sensor.path.write_text("95000")
    now = 1
    entry = engine.tick().controls["control"]
    assert entry["safety"]["state"] == "critical"
    assert entry["shaped_percent"] == entry["requested_percent"] == entry["commanded_percent"] == 100
    assert entry["hardware_percent"] == 0
    assert entry["health"]["feedback_percent"] == 100
    assert registry.controls[output_id].acquired


def test_explicit_pump_operating_range_is_quantized_inward(registry):
    config, _, sensor_id = build(registry, safety_min_percent=25, safety_max_percent=50,
                                manual_percent=0, offset_percent=-100)
    engine = ControlEngine(registry, config)
    sensor = registry.temps[sensor_id]
    sensor.path.write_text("40000")
    assert engine.tick().controls["control"]["commanded_percent"] == pytest.approx(64 / 255 * 100)
    sensor.path.write_text("95000")
    entry = engine.tick().controls["control"]
    assert entry["requested_percent"] == 100
    assert entry["safety"]["restrictions"]["configured_max_percent"] == 50
    assert entry["commanded_percent"] == pytest.approx(127 / 255 * 100)
    assert entry["safety"]["accepted"]


@pytest.mark.parametrize("getter_supported", [False, True])
def test_nvidia_emergency_respects_reported_range_or_existing_fallback(registry, getter_supported):
    config, output_id, sensor_id = build(registry, max_percent=40)
    nvml = Mock()
    if getter_supported:
        nvml.fan_speed_bounds.return_value = (25, 67)
    else:
        nvml.fan_speed_bounds.side_effect = NvmlError(3, "min_max")
    nvml.fan_control_policy.side_effect = NvmlError(3, "policy")
    output = NvidiaPwmOutput(id=output_id, name="GPU", device=registry.controls[output_id].device, nvml=nvml)
    registry.controls[output_id] = output
    nvml.fan_percent.return_value = 25
    registry.temps[sensor_id].path.write_text("95000")
    entry = ControlEngine(registry, config).tick().controls["control"]
    assert entry["safety"]["accepted"]
    assert entry["commanded_percent"] == (67 if getter_supported else 100)
    nvml.set_fan_percent.assert_called_once_with(output.handle, 0, entry["commanded_percent"])


def test_orphan_and_disabled_sensor_do_not_trigger_and_unmanaged_outputs_are_untouched(registry):
    config, output_id, sensor_id = build(registry)
    other = next(output for output in registry.controls.values() if output.id != output_id)
    other_sensor = next(sensor for sensor in registry.temps.values() if sensor.id != sensor_id)
    config.curves.append(GraphCurve(id="orphan", name="orphan", sensor_id=other_sensor.id,
                                   points=[CurvePoint(20, 20), CurvePoint(80, 40)]))
    config.controls.append(Control(id="disabled", name="Disabled", output_id=other.id,
                                   curve_id="orphan", enabled=False))
    other_sensor.path.write_text("120000")
    registry.temps[sensor_id].path.write_text("60000")
    engine = ControlEngine(registry, config)
    assert not engine.tick().critical
    registry.temps[sensor_id].path.write_text("94000")
    assert engine.tick().critical
    assert not other.acquired
    assert all(not output.acquired for output in registry.controls.values() if output.id != output_id)


@pytest.mark.parametrize("kind", ["missing", "invalid", "stale"])
def test_sensor_failsafe_overrides_manual_and_reports_problem(registry, monkeypatch, kind):
    config, _, sensor_id = build(registry, max_percent=45)
    sensor = registry.temps[sensor_id]
    if kind == "missing":
        del registry.temps[sensor_id]
    elif kind == "invalid":
        monkeypatch.setattr(sensor, "read", lambda: float("nan"))
    else:
        monkeypatch.setattr(sensor, "sample", lambda clock: (50, clock() - 4))
    engine = ControlEngine(registry, config, clock=lambda: 5.0)
    engine.set_override("control", 10)
    entry = engine.tick().controls["control"]
    assert entry["safety"]["state"] == "failsafe"
    assert kind in entry["error"]
    assert entry["commanded_percent"] == 100


def test_simultaneous_critical_and_sensor_failure_hold_until_confirmed_recovery(registry):
    config, output_id, sensor_id = build(registry, max_percent=30, step_down=0)
    config.settings.emergency_recovery_seconds = 3
    config.settings.emergency_step_down = 10
    config.settings.failsafe_percent = 60
    sensor = registry.temps[sensor_id]
    gate = next(s for s in registry.temps.values() if s.id != sensor_id)
    control = config.controls[0]
    control.firmware_sensor_id, control.firmware_below = gate.id, 35
    now = 0.0
    engine = ControlEngine(registry, config, clock=lambda: now)

    def tick(temp, gate_temp, instant):
        nonlocal now
        now = instant
        sensor.path.write_text(temp)
        gate.path.write_text(gate_temp)
        return engine.tick().controls["control"]

    simultaneous = tick("95000", "-273000", 0)
    assert simultaneous["safety"]["state"] == "critical"
    assert len(simultaneous["safety"]["triggers"]) >= 2
    assert tick("-273000", "40000", 1)["commanded_percent"] == 100
    assert tick("86000", "40000", 2)["safety"]["state"] == "critical"
    assert tick("89000", "40000", 3)["safety"]["state"] == "critical"
    assert tick("85000", "40000", 4)["safety"]["state"] == "critical"
    assert tick("85000", "40000", 5)["commanded_percent"] == 100
    assert tick("85000", "40000", 6)["commanded_percent"] == 100
    recovering = tick("85000", "40000", 7)
    assert recovering["safety"]["state"] == "recovery"
    assert recovering["shaped_percent"] == 90
    assert tick("95000", "40000", 8)["commanded_percent"] == 100
    assert registry.controls[output_id].acquired


def test_failed_initial_emergency_writes_are_bounded_and_firmware_handback_is_verified(registry, monkeypatch):
    config, output_id, sensor_id = build(registry)
    output = registry.controls[output_id]
    write = hwmon._write_int
    calls = []

    def fault(path, raw):
        if path == output.path and raw == 255:
            calls.append(raw)
            return False
        return write(path, raw)

    monkeypatch.setattr(hwmon, "_write_int", fault)
    registry.temps[sensor_id].path.write_text("95000")
    engine = ControlEngine(registry, config)
    for tick in range(7):
        entry = engine.tick().controls["control"]
        if tick < 2:
            assert "safety_fault" not in entry
        else:
            assert "safety_fault" in entry
    assert calls == [255, 255, 255]
    assert output.enable_path.read_text().strip() == "2"
    assert not output.acquired


def test_unprotected_ownership_loss_prevents_blind_acquisition_during_emergency(registry):
    config, output_id, sensor_id = build(registry)
    output = registry.controls[output_id]
    registry.temps[sensor_id].path.write_text("95000")
    engine = ControlEngine(registry, config)
    engine.tick()
    output.enable_path.write_text("2")
    status = engine.tick()
    assert "safety_fault" in status.controls["control"]
    assert not output.acquired
    assert engine.tick().controls["control"]["safety_fault"]
    assert output.enable_path.read_text().strip() == "2"


def test_invalid_explicit_range_is_rejected(registry):
    config, _, _ = build(registry, safety_min_percent=80, safety_max_percent=30)
    assert any("invalid explicit safety PWM limits" in error for error in validate(config))


def test_failsafe_recovery_dwell_restarts_on_intermittent_failure(registry):
    config, _, sensor_id = build(registry, max_percent=40)
    config.settings.emergency_recovery_seconds = 2
    now = 0
    sensor = registry.temps[sensor_id]
    engine = ControlEngine(registry, config, clock=lambda: now)
    for now, temperature in enumerate(("40000", "-273000", "40000", "-273000", "40000", "40000")):
        sensor.path.write_text(temperature)
        entry = engine.tick().controls["control"]
        if now:
            assert entry["safety"]["state"] == "failsafe"
            assert entry["commanded_percent"] == 100
    now = 6
    entry = engine.tick().controls["control"]
    assert entry["safety"]["state"] == "recovery"
    assert entry["shaped_percent"] == 90
    for now in range(7, 13):
        entry = engine.tick().controls["control"]
    assert entry["safety"]["state"] == "normal"
    assert entry["shaped_percent"] == 36


def test_disabled_alias_cannot_release_active_safety_output(registry):
    config, output_id, sensor_id = build(registry)
    alias = Control(id="alias", name="Disabled alias", output_id=output_id, enabled=False)
    config.controls.append(alias)
    registry.temps[sensor_id].path.write_text("95000")
    engine = ControlEngine(registry, config)
    assert engine.tick().controls["control"]["commanded_percent"] == 100
    assert registry.controls[output_id].enable_path.read_text().strip() == "1"
    alias.enabled = True
    assert any("more than one enabled control" in problem for problem in validate(config))


def test_new_emergency_target_gets_bounded_progress_window_after_healthy_normal_motion(registry, monkeypatch):
    output = next(iter(registry.controls.values()))
    now = 0.0
    output.clock = lambda: now
    original = hwmon._write_int
    monkeypatch.setattr(hwmon, "_write_int",
                        lambda path, raw: True if path == output.path else original(path, raw))
    output.path.write_text("128")
    output.set_percent(75)
    now = 6.0
    output.path.write_text("145")
    output.set_percent(75)
    assert output.control_health()["healthy"]
    now = 7.0
    output.set_safety_percent(100)
    assert output.control_health()["healthy"]
    assert output.control_health()["transition_seconds"] == 0
    now = 8.0
    output.path.write_text("150")
    output.set_safety_percent(100)
    assert output.control_health()["state"] == "progressing"


def test_emergency_does_not_clear_an_existing_failed_feedback_episode(registry, monkeypatch):
    output = next(iter(registry.controls.values()))
    now = 0.0
    output.clock = lambda: now
    original = hwmon._write_int
    monkeypatch.setattr(hwmon, "_write_int",
                        lambda path, raw: True if path == output.path else original(path, raw))
    output.set_percent(90)
    now = 12.0
    output.set_percent(90)
    assert not output.control_health()["healthy"]
    output.set_safety_percent(100)
    assert not output.control_health()["healthy"]
    assert output.control_health()["transition_seconds"] == 12


@pytest.mark.parametrize("phase", ["critical", "failsafe"])
@pytest.mark.parametrize("interruption", ["delayed", "suspend", "stale", "invalid"])
def test_recovery_requires_continuous_fresh_observations(
    registry, monkeypatch, phase, interruption
):
    config, _, sensor_id = build(registry, max_percent=40)
    config.settings.emergency_recovery_seconds = 3
    now = asleep = 0.0
    registry.temps[sensor_id].path.write_text("95000" if phase == "critical" else "-273000")
    engine = ControlEngine(registry, config, clock=lambda: now, boot_clock=lambda: now + asleep)
    assert engine.tick().controls["control"]["safety"]["state"] == phase
    sensor = registry.temps[sensor_id]
    sensor.path.write_text("50000")
    now = 1
    assert engine.tick().controls["control"]["safety"]["state"] == phase
    now = 2
    assert engine.tick().controls["control"]["safety"]["state"] == phase
    if interruption == "delayed":
        now = 12
    elif interruption == "suspend":
        now = 3
        asleep = 60
    elif interruption == "stale":
        now = 3
        with monkeypatch.context() as patch:
            patch.setattr(sensor, "sample", lambda clock: (50, 1.0))
            assert engine.tick().controls["control"]["safety"]["state"] == phase
        now = 4
    else:
        now = 3
        sensor.path.write_text("-273000")
        assert engine.tick().controls["control"]["safety"]["state"] == phase
        sensor.path.write_text("50000")
        now = 4

    assert engine.tick().controls["control"]["safety"]["state"] == phase
    for _ in range(2):
        now += 1
        assert engine.tick().controls["control"]["safety"]["state"] == phase
    now += 1
    assert engine.tick().controls["control"]["safety"]["state"] == "recovery"
