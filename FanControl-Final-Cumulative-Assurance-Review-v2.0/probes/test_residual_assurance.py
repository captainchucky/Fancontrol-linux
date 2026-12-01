"""Review-only probes using the real application adapters and fake I/O."""
import json
from unittest.mock import Mock

import pytest

from fancontrol.core import config as config_module
from fancontrol.daemon import state
from fancontrol.hw import hwmon
from fancontrol.hw.base import DeviceInfo
from fancontrol.hw.nvidia import NvidiaPwmOutput
from fancontrol.hw.nvml import NvmlError
from tests.test_safety_checkpoint import rig
from tests.test_watchdog import enable, machine

pytest_plugins = ["tests.conftest"]


def test_dual_zero_lease_fault_save_failure_must_not_permit_replay(machine, monkeypatch):
    fake, start, journal = machine
    previous = start()
    first, second = enable(previous)
    key = previous._watchdogs.key(first)
    previous.config.settings.watchdog_seconds = 0
    previous.tick()
    saves = []

    def unavailable(records, path):
        saves.append(path.name)
        raise OSError("injected loss of both fault persistence paths")

    with monkeypatch.context() as patch:
        patch.setattr(state, "save", unavailable)
        first.watchdog.path.write_text("60")
        assert previous.tick()["watchdogs"][key]["fault"]
    assert set(saves) == {journal.name, journal.name + ".zero-lease-faults"}
    assert "fault" not in json.loads(journal.read_text())[key]
    previous._journal_lock.close()
    first.watchdog.path.write_text("0")

    before = len(fake.calls)
    restarted = start()
    observed = (restarted.get_status()["watchdogs"][key]["fault"],
                len(fake.calls) - before, first.enable_path.read_text().strip(), journal.exists())
    assert observed[0] and observed[1:] == (0, "1", True), observed


def test_rejected_critical_disable_survives_on_disk_and_loads_after_restart(rig):
    registry, path, journal, output_id, sensor_id, start = rig
    previous = start()
    output = registry.controls[output_id]
    registry.temps[sensor_id].path.write_text("95000")
    assert previous.tick()["critical"]
    rejected = config_module.load(path)
    rejected.settings.critical_temperature = 0
    config_module.save(rejected, path)
    assert not previous.reload_config()["ok"]
    assert previous.config.settings.critical_temperature > 0
    before = json.loads(journal.read_text())
    previous._journal_lock.close()

    restarted = start()
    status = restarted.tick()
    after = json.loads(journal.read_text())
    assert after[output_id] == before[output_id]
    assert after["safety:" + output_id]["identity"] == before["safety:" + output_id]["identity"]
    assert after["safety:" + output_id]["phase"] == "fault"
    assert status["controls"]["control"]["safety_fault"]
    assert output.enable_path.read_text().strip() == "1"
    assert status["critical"] and restarted.config.settings.critical_temperature > 0, (
        status["critical"], restarted.config.settings.critical_temperature,
        status["controls"]["control"]["safety_fault"],
    )


def test_master_disable_save_failure_is_reported_and_does_not_reenable_after_restart(rig, monkeypatch):
    registry, path, journal, output_id, _, start = rig
    previous = start()
    output = registry.controls[output_id]
    previous.tick()
    assert output.acquired
    with monkeypatch.context() as patch:
        def fail_save(*_):
            raise OSError("injected config persistence failure")
        patch.setattr(config_module, "save", fail_save)
        result = previous.set_control_enabled(False)
    assert not journal.exists() and output.enable_path.read_text().strip() == "2"
    assert config_module.load(path).settings.control_enabled
    previous._journal_lock.close()
    restarted = start()
    restarted.tick()
    assert not result["ok"] and not registry.controls[output_id].acquired, (
        result, restarted.config.settings.control_enabled, registry.controls[output_id].acquired,
    )


@pytest.fixture
def nvidia_output():
    uuid = "GPU-original"
    device = DeviceInfo(key=uuid, chip="nvidia", label="Mock GPU", backend="nvidia", details={"uuid": uuid})
    nvml = Mock()
    nvml.device_uuid.return_value = uuid
    nvml.num_fans.return_value = 1
    nvml.fan_control_policy.return_value = 0

    def set_policy(_handle, _fan, value):
        nvml.fan_control_policy.return_value = value

    nvml.set_fan_control_policy.side_effect = set_policy
    nvml.set_fan_default.side_effect = lambda handle, fan: set_policy(handle, fan, 0)
    output = NvidiaPwmOutput(id=f"nvidia:{uuid}:pwm0", name="Mock GPU fan", device=device, nvml=nvml)
    return output, nvml


def test_nvidia_ordinary_restore_refuses_changed_uuid(nvidia_output):
    output, nvml = nvidia_output
    output.set_percent(60)
    nvml.device_uuid.return_value = "GPU-replacement"
    refusal = ""
    try:
        output.release()
    except OSError as exc:
        refusal = str(exc)
    observed = (refusal, nvml.set_fan_default.call_count, output.acquired)
    assert refusal and observed[1:] == (0, True), observed


def test_nvidia_restore_retains_ownership_when_driver_reports_device_lost(nvidia_output):
    output, nvml = nvidia_output
    output.set_percent(60)
    nvml.fan_control_policy.side_effect = NvmlError(15, "mock device lost")
    with pytest.raises(OSError, match="cannot restore"):
        output.release()
    nvml.set_fan_default.assert_not_called()
    assert output.acquired and output.restore_pending


def test_unmonitored_watchdog_renewal_does_not_claim_rotation(machine):
    fake, start, _ = machine
    service = start()
    first, _ = enable(service)
    next(c for c in service.config.controls if c.output_id == first.id).fan_sensor_id = ""
    service.tick()
    fake.advance(6)
    watchdog = service.tick()["watchdogs"][service._watchdogs.key(first)]
    assert watchdog["rpm_feedback"][first.id]["state"] == "unmonitored"
    assert watchdog["decision"] == "renewed"


def test_unsupported_pwm_feedback_zero_is_classified_as_permitted_stop(machine, monkeypatch):
    fake, start, _ = machine
    service = start()
    first, _ = enable(service)
    config = next(c for c in service.config.controls if c.output_id == first.id)
    config.allow_stop, config.manual_percent = True, 0
    service.registry.fans[config.fan_sensor_id].path.write_text("0")
    service.tick()
    fake.advance(6)
    monkeypatch.setattr(first, "control_health", lambda: {
        "state": "unsupported", "commanded_percent": 0, "healthy": False,
    })
    result = service.tick()
    assert result["controls"][config.id]["rpm_feedback"]["state"] == "permitted-stop"
    assert result["watchdogs"][service._watchdogs.key(first)]["decision"] == "withheld"
    assert fake.writes(first.watchdog.path) == [12]
