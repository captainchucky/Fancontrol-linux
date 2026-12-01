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
        registry.discover()
        output = registry.controls[output.id]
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


def test_nvidia_release_failure_keeps_ownership_without_using_live_nvml(mock_nvidia_output):
    from fancontrol.hw.nvml import NvmlError

    output, nvml = mock_nvidia_output
    nvml.fan_control_policy.side_effect = NvmlError(3, "fan_control_policy")
    output.set_percent(50)
    nvml.set_fan_default.side_effect = NvmlError(4, "set_fan_default")
    with pytest.raises(OSError, match="cannot restore NVIDIA"):
        output.release()
    assert output.acquired

    nvml.set_fan_default.side_effect = None
    with pytest.raises(OSError, match="cannot verify automatic NVIDIA"):
        output.release()
    assert output.acquired and output.restore_pending
    nvml.fan_control_policy.side_effect = None
    nvml.fan_control_policy.return_value = 0
    output.release()
    assert not output.acquired



@pytest.mark.parametrize("policy", [0, 1])
def test_nvidia_restore_verifies_policy_and_manual_target(mock_nvidia_output, policy):
    output, nvml = mock_nvidia_output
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
def test_nvidia_verifies_manual_policy_before_continuing(mock_nvidia_output, setter_supported, readback):
    from unittest.mock import Mock

    from fancontrol.hw.nvml import NvmlError

    output, nvml = mock_nvidia_output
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


def test_nvidia_unsupported_policy_readback_logs_unverified_acceptance(mock_nvidia_output, caplog):
    from fancontrol.hw.nvml import NvmlError

    output, nvml = mock_nvidia_output
    nvml.fan_control_policy.side_effect = NvmlError(3, "get_policy")
    with caplog.at_level("INFO"):
        output.set_percent(55)
        output.set_percent(56)
    assert caplog.text.count("accepted the speed command without policy readback") == 1
    assert output.acquired and not output.restore_pending
    assert nvml.set_fan_percent.call_count == 2


def test_hwmon_deduplicates_successful_raw_targets_and_retries_failures(registry, monkeypatch):
    from fancontrol.hw import hwmon

    output = next(iter(registry.controls.values()))
    writes = []
    real_write = hwmon._write_int

    def write(path, raw):
        if path == output.path:
            writes.append(raw)
            if writes == [102, 153]:
                return False
        return real_write(path, raw)

    monkeypatch.setattr(hwmon, "_write_int", write)
    output.set_percent(40)
    output.set_percent(40)
    output.set_percent(40.01)
    with pytest.raises(OSError, match="cannot write"):
        output.set_percent(60)
    output.set_percent(60)
    output.set_percent(60)
    assert writes == [102, 153, 153]

    output.release()
    output.set_percent(60)
    assert writes == [102, 153, 153, 153]


def test_hwmon_does_not_deduplicate_after_manual_mode_is_lost(registry):
    output = next(iter(registry.controls.values()))
    output.set_percent(40)
    output.enable_path.write_text("2")
    output.path.write_text("140")

    with pytest.raises(OSError, match="continued manual mode"):
        output.set_percent(40)
    assert output.restore_pending
    assert output.path.read_text() == "140"
    output.release()
    output.set_percent(40)
    assert output.path.read_text().strip() == "102"


def test_hwmon_allows_a_ramp_and_reports_and_retries_persistent_mismatch(registry, monkeypatch, caplog):
    from fancontrol.hw import hwmon

    output = next(iter(registry.controls.values()))
    now = 0.0
    monkeypatch.setattr(hwmon.time, "monotonic", lambda: now)
    writes = []
    real_write = hwmon._write_int

    def write(path, raw):
        if path == output.path:
            writes.append(raw)
            return True
        return real_write(path, raw)

    monkeypatch.setattr(hwmon, "_write_int", write)
    output.set_percent(80)
    for now, raw in [(1, 137), (10, 150), (30, 184), (40, 204)]:
        output.path.write_text(str(raw))
        output.set_percent(80)
    assert writes == [204]
    assert not caplog.text
    assert output.control_health()["state"] == "settled"

    output.path.write_text("170")
    now = 41
    output.set_percent(80)
    now += output._transition.policy.no_progress_seconds - 1
    output.set_percent(80)
    assert writes == [204]
    now += 1
    output.set_percent(80)
    output.set_percent(80)
    assert writes == [204, 204]
    assert "stopped progressing" in caplog.text
    assert output.control_health()["state"] == "mismatch"
    assert output.control_health()["retries"] == 1


def test_nvidia_repeated_commands_still_reach_nvml(mock_nvidia_output):
    from fancontrol.hw.nvml import NvmlError

    output, nvml = mock_nvidia_output
    nvml.fan_control_policy.side_effect = NvmlError(3, "get_policy")
    output.set_percent(55)
    output.set_percent(55)
    assert nvml.set_fan_percent.call_count == 2


def test_safety_target_changes_and_failed_commands_remain_immediately_retryable(registry, monkeypatch):
    from fancontrol.hw import hwmon

    output = next(iter(registry.controls.values()))
    p_writes = []
    real_write = hwmon._write_int

    def write(path, raw):
        if path == output.path:
            p_writes.append(raw)
            if len(p_writes) in (2, 4):
                return False
        return real_write(path, raw)

    monkeypatch.setattr(hwmon, "_write_int", write)
    output.set_percent(40)
    with pytest.raises(OSError, match="cannot write"):
        output.set_safety_percent(40)
    output.set_safety_percent(40)
    output.set_safety_percent(40.01)
    with pytest.raises(OSError, match="cannot write"):
        output.set_safety_percent(60)
    output.set_safety_percent(60)
    output.set_safety_percent(60)
    assert p_writes == [102, 102, 102, 153, 153]


@pytest.mark.parametrize("mode", ["2", "unreadable"])
def test_sustained_safety_detects_ownership_loss(registry, mode):
    output = next(iter(registry.controls.values()))
    output.set_safety_percent(80)
    output.enable_path.write_text(mode)
    output.path.write_text("142")

    with pytest.raises(OSError, match="continued manual mode"):
        output.set_safety_percent(80)
    assert output.restore_pending
    assert output.path.read_text() == "142"


@pytest.mark.parametrize("feedback", [170, None])
def test_safety_reports_unconfirmed_feedback_and_reasserts_on_short_interval(
    registry, monkeypatch, caplog, feedback
):
    from fancontrol.hw import hwmon

    output = next(iter(registry.controls.values()))
    now = 0.0
    monkeypatch.setattr(hwmon.time, "monotonic", lambda: now)
    real_read = hwmon._read_int
    real_write = hwmon._write_int
    writes = []

    def read(path):
        return feedback if path == output.path else real_read(path)

    def write(path, raw):
        if path == output.path:
            writes.append(raw)
            return True
        return real_write(path, raw)

    monkeypatch.setattr(hwmon, "_read_int", read)
    monkeypatch.setattr(hwmon, "_write_int", write)
    output.set_safety_percent(80)
    now = 1
    output.set_safety_percent(80)
    interval = (output._transition.policy.feedback_timeout_seconds if feedback is None
                else output._transition.policy.safety_no_progress_seconds)
    now = interval - 1
    output.set_safety_percent(80)
    assert writes == [204]
    now = interval
    output.set_safety_percent(80)
    output.set_safety_percent(80)
    assert len(writes) == 2
    assert "PWM feedback" in caplog.text
    now += output._transition.policy.retry_interval_seconds
    output.set_safety_percent(80)
    assert len(writes) == 3
    now += output._transition.policy.maximum_seconds
    output.set_safety_percent(80)
    assert len(writes) == 3
    assert not output.control_health()["healthy"]

    # A normal call must not cause another reassertion after exhaustion.
    output.set_percent(80)
    assert len(writes) == 3
    output.set_safety_percent(80)
    assert len(writes) == 4


@pytest.mark.parametrize("reject_corrective", [True, False])
def test_corrective_retry_budget_and_interval_begin_at_acceptance(registry, monkeypatch, reject_corrective):
    from fancontrol.core.settling import SettlingPolicy
    from fancontrol.hw import hwmon

    output = next(iter(registry.controls.values()))
    now = 0.0
    output.clock = lambda: now
    output.configure_settling(SettlingPolicy(no_progress_seconds=4, retry_interval_seconds=5))
    write = hwmon._write_int
    calls = []

    def submit(path, raw):
        nonlocal now
        if path != output.path:
            return write(path, raw)
        calls.append(raw)
        if len(calls) == 1:
            return False
        if len(calls) == 3:
            if reject_corrective:
                return False
            now += 2  # Accepted after two seconds in the write call.
        return True

    monkeypatch.setattr(hwmon, "_write_int", submit)
    with pytest.raises(OSError, match="cannot write"):
        output.set_percent(80)
    assert output.control_health()["retries"] == 0
    output.set_percent(80)
    now = 4
    if reject_corrective:
        with pytest.raises(OSError, match="cannot write"):
            output.set_percent(80)
        assert output.control_health()["retry_at_monotonic"] is None
        now = 5
    else:
        output.set_percent(80)
        assert output.control_health()["retry_at_monotonic"] == 11
        now = 10
        output.set_percent(80)
        assert len(calls) == 3
        now = 11
    output.set_percent(80)
    now += 10
    output.set_percent(80)
    assert len(calls) == 4
    assert output.control_health()["retries"] == 2


def test_reacquisition_does_not_reuse_previous_feedback_or_command_time(registry, monkeypatch):
    from fancontrol.hw import hwmon

    output = next(iter(registry.controls.values()))
    now = 1.0
    output.clock = lambda: now
    output.set_percent(40)
    assert output.control_health()["healthy"]
    output.release()
    assert output.control_health()["state"] == "unmanaged"

    original = hwmon._read_int
    now = 80
    monkeypatch.setattr(hwmon, "_read_int",
                        lambda path: None if path == output.path else original(path))
    output.set_percent(50)
    health = output.control_health()
    assert health["commanded_at_monotonic"] == 80
    assert health["feedback_at_monotonic"] is None
    assert health["reason"] == "waiting for PWM feedback"
    assert not health["healthy"]


def test_acquisition_refuses_attribute_replaced_since_discovery(registry):
    output = next(iter(registry.controls.values()))
    old = output.enable_path.with_suffix(".old")
    output.enable_path.rename(old)
    output.enable_path.write_text("2")

    with pytest.raises(OSError, match="registered output"):
        output.set_percent(70)

    assert not output.acquired
    assert old.read_text().strip() == "2"
    assert output.enable_path.read_text() == "2"


def test_command_write_remains_bound_after_descriptor_is_pinned(registry, monkeypatch):
    from pathlib import Path

    output = next(iter(registry.controls.values()))
    output.set_percent(60)
    old = output.path.with_suffix(".old")
    write = Path.write_text

    def replace_after_pin(path, data, *args, **kwargs):
        if path.parent == Path("/proc/self/fd") and path.resolve() == output.path:
            output.path.rename(old)
            write(output.path, "42")
        return write(path, data, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", replace_after_pin)
    with pytest.raises(OSError, match="identity changed"):
        output.set_percent(70)

    assert output.path.read_text() == "42"
    assert old.read_text().strip() == "178"
    assert output.restore_pending
    assert not output.control_health()["healthy"]


def test_nvidia_acquire_refuses_identity_change_after_journaling(mock_nvidia_output):
    output, nvml = mock_nvidia_output
    records = []

    def record(acquired):
        records.append(acquired.saved_state())
        nvml.device_uuid.return_value = "GPU-replacement"

    nvml.fan_control_policy.return_value = 0
    output.track_ownership(record, lambda _: pytest.fail("cleared unresolved ownership"))
    with pytest.raises(OSError, match="identity|registration"):
        output.set_percent(60)
    assert records == [{"policy": 0, "target": None, "identity": output._saved_identity}]
    assert records[0]["identity"]["uuid"] == "GPU-example"
    nvml.set_fan_control_policy.assert_not_called()
    nvml.set_fan_percent.assert_not_called()
    assert output.acquired and output.restore_pending


@pytest.mark.parametrize("loss", ["uuid", "fan", "device-lost"])
def test_nvidia_command_refuses_after_identity_loss(mock_nvidia_output, loss):
    from fancontrol.hw.nvml import NvmlError

    output, nvml = mock_nvidia_output
    nvml.fan_control_policy.side_effect = [0, 1]
    output.set_percent(60)
    if loss == "uuid":
        nvml.device_uuid.return_value = "GPU-replacement"
    elif loss == "fan":
        nvml.num_fans.return_value = 0
    else:
        nvml.device_uuid.side_effect = NvmlError(15, "mock identity unavailable")
    with pytest.raises(OSError, match="identity|registration"):
        output.set_percent(70)
    nvml.set_fan_percent.assert_called_once_with(output.handle, 0, 60)
    assert output.acquired and output.restore_pending


def test_nvidia_restore_preserves_evidence_if_identity_changes_during_setter(mock_nvidia_output):
    output, nvml = mock_nvidia_output
    nvml.fan_control_policy.side_effect = [0, 1]
    output.set_percent(60)
    nvml.fan_control_policy.side_effect = None
    nvml.fan_control_policy.return_value = 1

    def change_identity(*_args):
        nvml.device_uuid.return_value = "GPU-replacement"
        nvml.fan_control_policy.return_value = 0

    nvml.set_fan_default.side_effect = change_identity
    output.track_ownership(lambda _: None, lambda _: pytest.fail("cleared unverified handback"))
    with pytest.raises(OSError, match="identity|registration"):
        output.release()
    assert output.acquired and output.restore_pending
