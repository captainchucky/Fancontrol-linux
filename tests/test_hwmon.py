import pytest

from fancontrol.hw.hwmon import ENABLE_MANUAL, HwmonPwmOutput


def test_discovers_the_simulated_chips(registry):
    chips = {sensor.device.chip for sensor in registry.temps.values()}
    assert {"nct6798", "k10temp", "amdgpu", "nvme"} <= chips


def test_identifiers_carry_the_chip_name_not_the_hwmon_number(registry):
    assert any(sensor_id.startswith("hwmon:nct6798") for sensor_id in registry.temps)
    assert not any(":hwmon0:" in sensor_id for sensor_id in registry.temps)


def test_labels_are_used_as_sensor_names(registry):
    names = {sensor.name for sensor in registry.temps.values()}
    assert "CPU fan zone" in names
    assert "Tctl" in names


def test_chips_without_pwm_expose_no_controls(registry):
    for control_id, control in registry.controls.items():
        assert control.device.chip in {"nct6798", "amdgpu"}


def test_reading_a_temperature(registry):
    sensor = next(s for s in registry.temps.values() if s.name == "CPU fan zone")
    value = sensor.read()
    assert value is not None and 20 < value < 110


def test_acquire_switches_the_chip_into_manual_mode(registry):
    control = next(iter(registry.controls.values()))
    assert isinstance(control, HwmonPwmOutput)
    assert control.enable_path is not None
    assert control.enable_path.read_text().strip() == "2"

    control.acquire()
    assert control.enable_path.read_text().strip() == str(ENABLE_MANUAL)

    control.set_percent(75)
    assert abs(control.read_percent() - 75) < 1

    control.release()
    # The firmware's original mode has to come back, otherwise a crash would
    # leave the machine with the fans stuck wherever we left them.
    assert control.enable_path.read_text().strip() == "2"


def test_release_all_restores_every_control(registry):
    for control in registry.controls.values():
        control.acquire()
    registry.release_all()
    for control in registry.controls.values():
        assert not control.acquired


def test_implausible_temperatures_are_reported_as_unavailable(registry, simulator):
    sensor = next(iter(registry.temps.values()))
    sensor.path.write_text("-273000\n")
    assert sensor.read() is None


@pytest.mark.parametrize("failure", ["eio", "wrong-readback", "missing-readback", "missing-device"])
def test_restore_failure_preserves_original_state_for_retry(registry, monkeypatch, failure):
    from fancontrol.hw import hwmon

    output = next(iter(registry.controls.values()))
    output.set_percent(52)
    saved = output.saved_state()
    real_write = hwmon._write_int
    real_read = hwmon._read_int

    def fail_restore(path, value):
        if path == output.enable_path:
            if failure == "eio":
                return False
            if failure == "wrong-readback":
                return True
        return real_write(path, value)

    with monkeypatch.context() as patch:
        patch.setattr(hwmon, "_write_int", fail_restore)
        if failure == "missing-readback":
            patch.setattr(hwmon, "_read_int", lambda p: None if p == output.enable_path else real_read(p))
        if failure == "missing-device":
            moved = output.path.with_suffix(".removed")
            output.path.rename(moved)
        try:
            with pytest.raises(OSError):
                output.release()
            assert output.acquired
            assert output.saved_state() == saved
            with pytest.raises(OSError, match="incomplete restoration"):
                output.set_percent(60)
        finally:
            if failure == "missing-device":
                moved.rename(output.path)

    output.release()
    assert not output.acquired
    assert output.enable_path.read_text().strip() == "2"


@pytest.mark.parametrize("has_enable", [True, False])
def test_restore_original_duty_waits_for_readback(registry, monkeypatch, has_enable):
    from fancontrol.hw import hwmon

    output = next(iter(registry.controls.values()))
    if has_enable:
        output.enable_path.write_text("1")
    else:
        output.enable_path.unlink()
        output.enable_path = None
    output.path.write_text("73")
    output.set_percent(60)
    real_read = hwmon._read_int
    delayed = iter([153, 149, 120])

    def read(path):
        if path == output.path:
            return next(delayed, real_read(path))
        return real_read(path)

    monkeypatch.setattr(hwmon, "_read_int", read)
    output.release()
    assert output.path.read_text().strip() == "73"
    assert not output.acquired


def test_acquire_requires_manual_mode_readback(registry, monkeypatch):
    from fancontrol.hw import hwmon

    output = next(iter(registry.controls.values()))
    original = output.path.read_text()
    monkeypatch.setattr(hwmon, "_write_int", lambda path, value: True)

    with pytest.raises(OSError, match="verify manual mode"):
        output.set_percent(77)

    assert output.path.read_text() == original
    assert output.acquired
    assert output.saved_state()["enable"] == 2
    output.release()
    assert not output.acquired


def test_acquire_rejects_unreadable_original_mode(registry):
    output = next(iter(registry.controls.values()))
    output.enable_path.write_text("?")
    with pytest.raises(OSError, match="original mode"):
        output.set_percent(50)
    assert output.enable_path.read_text() == "?"
    assert not output.acquired


def test_nvidia_release_failure_keeps_ownership_without_using_live_nvml(registry):
    from unittest.mock import Mock

    from fancontrol.hw.nvidia import NvidiaPwmOutput
    from fancontrol.hw.nvml import NvmlError

    nvml = Mock()
    output = NvidiaPwmOutput(id="nvidia:GPU-example:pwm0", name="GPU fan",
                             device=next(iter(registry.controls.values())).device, nvml=nvml)
    nvml.fan_control_policy.side_effect = NvmlError(3, "fan_control_policy")
    output.set_percent(50)
    nvml.set_fan_default.side_effect = NvmlError(4, "set_fan_default")
    with pytest.raises(OSError, match="cannot restore NVIDIA"):
        output.release()
    assert output.acquired

    nvml.set_fan_default.side_effect = None
    output.release()
    assert not output.acquired



@pytest.mark.parametrize("policy", [0, 1])
def test_nvidia_restore_verifies_policy_and_manual_target(registry, policy):
    from unittest.mock import Mock

    from fancontrol.hw.nvidia import NvidiaPwmOutput

    nvml = Mock()
    output = NvidiaPwmOutput(id="nvidia:GPU-example:pwm0", name="GPU fan",
                             device=next(iter(registry.controls.values())).device, nvml=nvml)
    nvml.fan_control_policy.side_effect = [policy, 1]
    nvml.fan_target_percent.return_value = 70
    output.set_percent(42)
    nvml.fan_control_policy.side_effect = None
    nvml.fan_control_policy.return_value = 1
    nvml.fan_target_percent.return_value = 42
    with pytest.raises(OSError, match="cannot verify"):
        output.release()
    assert output.acquired

    if policy == 1:
        nvml.set_fan_percent.assert_called_with(output.handle, 0, 70)
        nvml.fan_target_percent.return_value = 70
    else:
        nvml.set_fan_default.assert_called_once()
        nvml.fan_control_policy.return_value = 0
    output.release()
    assert not output.acquired


@pytest.mark.parametrize("setter_supported", [True, False])
@pytest.mark.parametrize("readback", [0, 1, None, "error"])
def test_nvidia_verifies_manual_policy_before_continuing(registry, setter_supported, readback):
    from unittest.mock import Mock

    from fancontrol.hw.nvidia import NvidiaPwmOutput
    from fancontrol.hw.nvml import NvmlError

    nvml = Mock()
    output = NvidiaPwmOutput(id="nvidia:GPU-example:pwm0", name="GPU fan",
                             device=next(iter(registry.controls.values())).device, nvml=nvml)
    persist = Mock()
    output.track_ownership(persist, Mock())
    if not setter_supported:
        nvml.set_fan_control_policy.side_effect = NvmlError(3, "set_policy")
    if readback is None:
        readback = NvmlError(3, "get_policy")
    elif readback == "error":
        readback = NvmlError(15, "get_policy")
    nvml.fan_control_policy.side_effect = [0, readback]

    if readback == 1:
        output.set_percent(55)
        assert output.acquired and not output.restore_pending
        nvml.set_fan_percent.assert_called_once()
    else:
        with pytest.raises(OSError, match="cannot verify manual NVIDIA"):
            output.set_percent(55)
        assert output.acquired and output.restore_pending
        with pytest.raises(OSError, match="incomplete restoration"):
            output.set_percent(60)
        assert nvml.set_fan_percent.call_count == (0 if setter_supported else 1)
    persist.assert_called_once_with(output)


def test_nvidia_unsupported_policy_readback_logs_unverified_acceptance(registry, caplog):
    from unittest.mock import Mock

    from fancontrol.hw.nvidia import NvidiaPwmOutput
    from fancontrol.hw.nvml import NvmlError

    nvml = Mock()
    output = NvidiaPwmOutput(id="nvidia:GPU-example:pwm0", name="GPU fan",
                             device=next(iter(registry.controls.values())).device, nvml=nvml)
    nvml.fan_control_policy.side_effect = NvmlError(3, "get_policy")
    with caplog.at_level("INFO"):
        output.set_percent(55)
        output.set_percent(56)
    assert caplog.text.count("accepted the speed command without policy readback") == 1
    assert output.acquired and not output.restore_pending
    assert nvml.set_fan_percent.call_count == 2
