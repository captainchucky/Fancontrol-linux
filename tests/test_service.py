import json
import threading
import time

import pytest

from fancontrol.core import config as config_module
from fancontrol.importer.fancontrol_json import WIN_PREFIX

from .test_importer import SAMPLE


@pytest.fixture
def service(registry, tmp_path, service_factory):
    svc = service_factory(config_path=tmp_path / "config.json", registry=registry)
    svc.calibration_settle = 0.01
    svc.start()
    return svc


def test_start_bootstraps_and_writes_a_config(service, tmp_path):
    assert (tmp_path / "config.json").exists()
    config = service.get_config()
    assert len(config["controls"]) == len(service.registry.controls)
    # Nothing is driven until the user enables it.
    assert all(not c["enabled"] for c in config["controls"])


def test_inventory_lists_the_hardware(service):
    inventory = service.get_inventory()
    assert inventory["temperatures"] and inventory["controls"]
    assert all("id" in entry and "device" in entry for entry in inventory["temperatures"])


def test_set_config_validates_before_applying(service):
    config = service.get_config()
    config["controls"][0]["curve_id"] = "does-not-exist"
    result = service.set_config(config)
    assert result["ok"] is False
    assert any("unknown curve" in p for p in result["problems"])
    # The daemon is still running the configuration it had before.
    assert service.get_config()["controls"][0]["curve_id"] != "does-not-exist"


def test_set_config_persists_to_disk(service, tmp_path):
    config = service.get_config()
    config["controls"][0]["enabled"] = True
    config["controls"][0]["name"] = "Renamed"
    assert service.set_config(config)["ok"] is True

    on_disk = json.loads((tmp_path / "config.json").read_text())
    assert on_disk["controls"][0]["name"] == "Renamed"


def test_saving_keeps_a_backup_of_the_previous_file(service, tmp_path):
    service.save_config()
    service.save_config()
    assert (tmp_path / "config.json.bak").exists()


def test_reload_picks_up_an_edited_file(service, tmp_path):
    config = service.get_config()
    config["settings"]["update_interval"] = 5.0
    config_module.save(config_module.Config.from_dict(config), tmp_path / "config.json")

    assert service.reload_config()["ok"] is True
    assert service.config.settings.update_interval == 5.0


def test_reload_refuses_a_broken_file(service, tmp_path):
    (tmp_path / "config.json").write_text('{"curves": [{"type": "graph", "id": "a", '
                                          '"name": "a", "points": []}], "controls": []}')
    result = service.reload_config()
    assert result["ok"] is False
    assert any("no points" in p for p in result["problems"])


def test_override_and_release(service):
    control_id = service.config.controls[0].id
    service.config.controls[0].enabled = True
    service.engine.set_config(service.config)

    assert service.set_override(control_id, 77)["ok"] is True
    status = service.tick()
    assert status["controls"][control_id]["applied_percent"] == pytest.approx(77, abs=1)

    assert service.set_override(control_id, None)["ok"] is True
    status = service.tick()
    # The curve takes over immediately ...
    assert status["controls"][control_id]["requested_percent"] < 50
    # ... but the fan is only allowed to slow down at step_down percent per
    # second, so it is still near 77% until some time has passed.
    assert status["controls"][control_id]["applied_percent"] == pytest.approx(77, abs=1)

    service.engine._last_tick -= 30.0
    status = service.tick()
    assert status["controls"][control_id]["applied_percent"] < 50


def test_override_on_an_unknown_control_is_rejected(service):
    assert service.set_override("nope", 50)["ok"] is False


def test_master_switch_stops_driving_the_fans(service):
    control = service.config.controls[0]
    control.enabled = True
    service.engine.set_config(service.config)
    service.tick()
    assert service.registry.controls[control.output_id].acquired

    service.set_control_enabled(False)
    service.tick()
    assert not service.registry.controls[control.output_id].acquired


def test_import_reports_what_it_mapped(service):
    result = service.import_fancontrol(text=json.dumps(SAMPLE))
    assert result["ok"] is True
    assert result["summary"]["controls"] == 3
    assert result["summary"]["curves"] == 4
    assert result["summary"]["mapped"] >= 3
    # The NVIDIA control cannot be resolved on this simulated machine.
    assert result["summary"]["needs_attention"] >= 1


def test_import_of_a_bad_file_fails_cleanly(service):
    assert service.import_fancontrol(text="{oops")["ok"] is False
    assert service.import_fancontrol(text='{"unrelated": 1}')["ok"] is False


def test_apply_import_replaces_the_configuration(service):
    imported = service.import_fancontrol(text=json.dumps(SAMPLE))
    result = service.apply_import(imported["config"], imported["mapping"]["applied"])
    assert result["ok"] is True

    config = service.get_config()
    assert {c["name"] for c in config["controls"]} == {"CPU cooler", "Case Fans", "GPU Fan"}

    cpu = next(c for c in config["controls"] if c["name"] == "CPU cooler")
    assert cpu["output_id"].startswith("hwmon:nct6798")
    assert cpu["enabled"] is True


def test_apply_import_disables_controls_it_could_not_map(service):
    imported = service.import_fancontrol(text=json.dumps(SAMPLE))
    result = service.apply_import(imported["config"], imported["mapping"]["applied"])

    skipped = {entry["name"]: entry["reason"] for entry in result["skipped"]}
    assert "GPU Fan" in skipped
    assert "no fan output" in skipped["GPU Fan"]
    gpu = next(c for c in service.get_config()["controls"] if c["name"] == "GPU Fan")
    assert gpu["enabled"] is False
    assert gpu["output_id"].startswith(WIN_PREFIX)


def test_apply_import_can_merge_into_the_existing_config(service):
    before = len(service.get_config()["controls"])
    imported = service.import_fancontrol(text=json.dumps(SAMPLE))
    service.apply_import(imported["config"], imported["mapping"]["applied"], merge=True)

    config = service.get_config()
    names = {c["name"] for c in config["controls"]}
    assert "CPU cooler" in names
    # The two imported hwmon controls replaced the bootstrapped ones that drive
    # the same outputs; the GPU one was added.
    assert len(config["controls"]) == before + 1
    outputs = [c["output_id"] for c in config["controls"]]
    assert len(outputs) == len(set(outputs)), "a PWM output must not be driven twice"


def _drive_simulation_on_read(service, simulator, control, also_tick=False):
    """Advance the simulation whenever calibration reads the tachometer.

    Stepping the simulator from a background thread made these tests depend on
    the scheduler: under load the thread would not run between two PWM writes
    and the fan would read a stale zero. Driving it from the read itself is
    deterministic.
    """

    fan = service.registry.fans[control.fan_sensor_id]
    original = type(fan).read
    stepping = False

    def stepping_read(self=fan):
        # service.tick() reads every fan, including this one, so guard against
        # stepping the simulation from inside a step.
        nonlocal stepping
        if stepping:
            return original(self)
        stepping = True
        try:
            for _ in range(20):
                simulator.step(0.5)
                if also_tick:
                    service.tick()
        finally:
            stepping = False
        return original(self)

    fan.read = stepping_read
    service.calibration_settle = 0.0


def test_calibration_measures_where_the_fan_stops_and_starts(service, simulator):
    control = service.config.controls[0]
    control.enabled = True
    service.engine.set_config(service.config)
    _drive_simulation_on_read(service, simulator, control)

    result = service.calibrate(control.id, wait=True)

    assert result["ok"] is True
    assert result["outcome"] == "completed"
    assert result["handback"] == "verified"
    # The simulated fan needs 12% to keep turning, so calibration has to find
    # the stop point just below that and suggest a minimum above it.
    assert result["stop_percent"] is not None
    assert 0 < result["stop_percent"] <= 15
    assert result["suggested_min_percent"] > result["stop_percent"]
    assert result["start_percent"] is not None


def test_calibration_is_recorded_on_the_control(service, simulator):
    control = service.config.controls[0]
    control.enabled = True
    service.engine.set_config(service.config)
    _drive_simulation_on_read(service, simulator, control)

    service.calibrate(control.id, wait=True)

    assert control.calibration
    assert all(len(sample) == 2 for sample in control.calibration)
    percents = [sample[0] for sample in control.calibration]
    assert percents == sorted(percents)


def test_calibration_needs_a_tachometer(service):
    control = service.config.controls[0]
    control.fan_sensor_id = ""
    result = service.calibrate(control.id, wait=True)
    assert result["ok"] is False
    assert "tachometer" in result["error"]


def test_rescan_reenumerates(service):
    assert service.rescan()["ok"] is True
    assert service.get_inventory()["controls"]


def test_status_listeners_are_called_each_tick(service):
    received = []
    service.add_listener(received.append)
    service._notify(service.tick())
    assert received and "controls" in received[0]


def test_calibration_is_not_fought_by_the_control_loop(service, simulator):
    """The loop must stand down while calibration drives the fan itself.

    Without that, every step calibration writes is overwritten on the next tick
    and the fan never stops, so no stop point is ever found.
    """

    control = service.config.controls[0]
    control.enabled = True
    control.min_percent = 40.0  # the loop would hold the fan well above stopping
    service.engine.set_config(service.config)
    _drive_simulation_on_read(service, simulator, control, also_tick=True)

    result = service.calibrate(control.id, wait=True)

    assert result["ok"] is True
    assert result["stop_percent"] is not None
    assert 0 < result["stop_percent"] <= 15


def test_the_loop_takes_the_fan_back_after_calibration(service, simulator):
    control = service.config.controls[0]
    control.enabled = True
    service.engine.set_config(service.config)
    service.calibration_settle = 0.01

    service.calibrate(control.id, wait=True)
    assert control.id not in service.engine.paused

    status = service.tick()
    assert status["controls"][control.id]["paused"] is False
    assert status["controls"][control.id]["managed"] is True


def test_doctor_runs_without_a_daemon(registry, simulator, capsys, monkeypatch):
    """It has to work before anything is installed, which is when it is needed."""

    from fancontrol import cli

    monkeypatch.setenv("FANCONTROL_HWMON_ROOT", str(simulator.root))
    code = cli.main(["doctor"])
    output = capsys.readouterr().out

    assert code in (0, 1)
    assert "hwmon chips" in output
    assert "nct6798" in output
    assert "pwm" in output


def test_doctor_explains_a_machine_with_no_pwm(tmp_path, capsys, monkeypatch):
    empty = tmp_path / "hwmon"
    empty.mkdir()
    monkeypatch.setenv("FANCONTROL_HWMON_ROOT", str(empty))

    from fancontrol import cli

    assert cli.main(["doctor"]) == 1
    output = capsys.readouterr().out
    assert "no PWM outputs found" in output
    # The advice has to name the actual fix, not just report the symptom.
    assert "sensors-detect" in output


def test_calibration_returns_at_once_and_reports_progress(service, simulator):
    """Blocking the bus for a minute timed the caller out and froze the window."""

    control = service.config.controls[0]
    control.enabled = True
    service.engine.set_config(service.config)
    service.calibration_settle = 0.02
    _drive_simulation_on_read(service, simulator, control)
    service.calibration_settle = 0.02

    started = time.monotonic()
    result = service.calibrate(control.id)
    assert result["ok"] is True and result["started"] is True
    assert time.monotonic() - started < 1.0, "calibrate() blocked its caller"

    # The control is paused for the duration and the status says what is going on.
    assert control.id in service.engine.paused
    assert service.tick()["calibration"][control.id]["state"] == "running"

    for _ in range(600):
        if service.calibration[control.id].get("state") != "running":
            break
        time.sleep(0.05)
    report = service.calibration[control.id]
    assert report["state"] == "finished"
    assert report["ok"] is True
    assert control.id not in service.engine.paused


def test_two_calibrations_at_once_are_refused(service, simulator):
    control = service.config.controls[0]
    control.enabled = True
    service.engine.set_config(service.config)
    _drive_simulation_on_read(service, simulator, control)

    assert service.calibrate(control.id)["ok"] is True
    second = service.calibrate(control.id)
    assert second["ok"] is False
    assert "already running" in second["error"]


def test_a_control_with_no_tachometer_is_refused_before_starting(service):
    control = service.config.controls[0]
    control.fan_sensor_id = ""
    result = service.calibrate(control.id)
    assert result["ok"] is False
    assert "tachometer" in result["error"]
    assert control.id not in service.engine.paused


def test_calibration_waits_for_a_slow_fan_to_settle(service):
    """Real fans coast. Reading after a fixed pause measured momentum instead.

    On the first real run a fan peaked at "70%" and still read 530 rpm "at 0%",
    because each reading was taken while it was still slowing down from the
    step before.
    """

    class CoastingFan:
        def __init__(self, readings):
            self.readings = list(readings)

        def read(self):
            return self.readings.pop(0) if len(self.readings) > 1 else self.readings[0]

    service.calibration_settle = 0.0
    fan = CoastingFan([2376, 2000, 1700, 1500, 1400, 1380, 1375])
    assert service._settled_rpm(fan) == pytest.approx(1380, abs=10)

    stopping = CoastingFan([530, 300, 120, 0, 0])
    assert service._settled_rpm(stopping) == 0


def _enable_outputs(service, count=1):
    controls = service.config.controls[:count]
    for control in controls:
        control.enabled = True
    return [service.registry.controls[control.output_id] for control in controls]


def test_journal_exists_before_first_hardware_write(service, monkeypatch):
    from fancontrol.hw import hwmon

    (output,) = _enable_outputs(service)
    original = hwmon._write_int
    writes = []

    def check_journal(path, value):
        journal = json.loads(service._state_path.read_text())
        assert journal[output.id]["enable"] == 2
        assert journal[output.id]["identity"]
        writes.append(path)
        return original(path, value)

    monkeypatch.setattr(hwmon, "_write_int", check_journal)
    service.tick()
    assert writes == [output.enable_path, output.path]


def test_failed_journal_save_prevents_hardware_writes(service, monkeypatch):
    from fancontrol.daemon import state

    (output,) = _enable_outputs(service)
    original_mode = output.enable_path.read_text()
    original_pwm = output.path.read_text()

    def cannot_save(*args):
        raise OSError("journal unavailable")

    monkeypatch.setattr(state, "save", cannot_save)
    status = service.tick()
    assert "journal unavailable" in next(iter(status["controls"].values()))["error"]
    assert output.enable_path.read_text() == original_mode
    assert output.path.read_text() == original_pwm
    assert not output.acquired


def test_partial_shutdown_keeps_only_failed_record_and_can_retry(service, monkeypatch):
    from fancontrol.hw import hwmon

    first, second = _enable_outputs(service, count=2)
    service.tick()
    original = hwmon._write_int
    with monkeypatch.context() as patch:
        patch.setattr(hwmon, "_write_int", lambda p, v: p != first.enable_path and original(p, v))
        result = service.shutdown()
        assert not result["ok"]
        assert list(result["outputs"]) == [first.id]
        assert first.acquired and not second.acquired
        assert set(json.loads(service._state_path.read_text())) == {first.id}

    assert service.shutdown()["ok"]
    assert service.shutdown()["ok"]
    assert not service._state_path.exists()


def test_intentional_retention_keeps_original_recovery_record(service):
    (output,) = _enable_outputs(service)
    service.tick()
    service.config.settings.restore_on_exit = False

    assert service.shutdown() == {"ok": True, "retained": [output.id]}
    assert output.enable_path.read_text().strip() == "1"
    assert json.loads(service._state_path.read_text())[output.id]["enable"] == 2


def test_failed_atomic_replacement_keeps_previous_record(service, monkeypatch):
    from fancontrol.daemon import state

    first, second = _enable_outputs(service, count=2)
    first.set_percent(50)
    before = service._state_path.read_bytes()

    def cannot_replace(*args):
        raise OSError("replacement failed")

    monkeypatch.setattr(state.os, "replace", cannot_replace)
    with pytest.raises(OSError, match="replacement failed"):
        second.set_percent(50)
    assert second.enable_path.read_text().strip() == "2"
    assert service._state_path.read_bytes() == before


def test_rescan_preserves_unresolved_record_and_rejects_replacement(service):
    (output,) = _enable_outputs(service)
    service.tick()
    original = output.path
    removed = original.with_suffix(".old")
    original.rename(removed)

    missing = service.rescan()
    assert not missing["ok"]
    assert "missing" in missing["outputs"][output.id]

    original.write_text("95")
    result = service.rescan()
    assert not result["ok"]
    assert "unmatched" in result["outputs"][output.id]
    assert output.enable_path.read_text().strip() == "1"
    service.tick()
    assert original.read_text() == "95"

    removed.replace(original)
    assert service.rescan()["ok"]
    assert output.enable_path.read_text().strip() == "2"
    assert not service._state_path.exists()


def test_reload_failure_remains_visible_and_retryable(service, monkeypatch):
    from fancontrol.hw import hwmon

    (output,) = _enable_outputs(service)
    service.tick()
    original_config = service.get_config()
    new_config = service.get_config()
    new_config["controls"][0]["enabled"] = False
    service.config_path.write_text(json.dumps(new_config))

    with monkeypatch.context() as patch:
        patch.setattr(hwmon, "_write_int", lambda path, value: False)
        result = service.reload_config()
        assert not result["ok"]
        assert output.id in result["outputs"]
        assert service.get_config() == original_config
        assert output.id in service.tick()["ownership_errors"]

    assert service.rescan()["ok"]
    assert not service._state_path.exists()


def test_calibration_cleanup_failure_is_reported_and_retained(service, monkeypatch):
    from fancontrol.hw import hwmon

    (output,) = _enable_outputs(service)
    control = service.config.controls[0]
    original = hwmon._write_int
    service.calibration_settle = 0

    def fail_restore(path, value):
        return False if path == output.enable_path and value == 2 else original(path, value)

    with monkeypatch.context() as patch:
        patch.setattr(hwmon, "_write_int", fail_restore)
        result = service.calibrate(control.id, wait=True)
        assert not result["ok"]
        assert result["outcome"] == "completed"
        assert result["handback"] == "unresolved"
        assert control.id not in service.engine.paused
        assert output.id in service.get_status()["ownership_errors"]
        assert not control.calibration
        assert output.acquired

    service.tick()
    assert not output.acquired
    assert not service._state_path.exists()
    assert service.get_status()["calibration"][control.id]["handback"] == "verified"


def test_pause_cancels_calibration_and_restores_output(service, monkeypatch):
    (output,) = _enable_outputs(service)
    control = service.config.controls[0]
    writing = threading.Event()

    def settle(fan):
        writing.set()
        assert service._cancel_calibration.wait(2)
        raise OSError("calibration cancelled")

    monkeypatch.setattr(service, "_settled_rpm", settle)
    assert service.calibrate(control.id)["ok"]
    assert writing.wait(2)
    assert not service.reload_config()["ok"]
    assert not service.rescan()["ok"]
    result = service.set_control_enabled(False)
    assert not result["ok"]
    assert result["control_enabled"] is False
    assert output.id in result["outputs"]
    service._calibration_thread.join(timeout=2)
    assert service.calibration[control.id]["state"] == "failed"
    assert service.calibration[control.id]["outcome"] == "cancelled"
    assert service.calibration[control.id]["handback"] == "verified"
    assert not output.acquired
    assert not service._state_path.exists()


def test_journal_lock_prevents_concurrent_recovery(service_factory, service, registry):
    other = service_factory(config_path=service.config_path, registry=registry)
    with pytest.raises(OSError, match="cannot lock ownership journal"):
        other.start()


def test_dry_run_leaves_pending_records_and_hardware_untouched(service_factory, service, registry):
    (output,) = _enable_outputs(service)
    service.tick()
    service.config.settings.restore_on_exit = False
    assert service.shutdown()["ok"]
    before = service._state_path.read_bytes()

    dry_run = service_factory(config_path=service.config_path, registry=registry, read_only=True)
    dry_run.start()
    _enable_outputs(dry_run)
    dry_run.tick()
    dry_run.shutdown()

    assert service._state_path.read_bytes() == before
    assert output.enable_path.read_text().strip() == "1"


def test_preexisting_legacy_or_stale_records_are_kept_without_writes(service_factory, service, registry):
    (output,) = _enable_outputs(service)
    service.tick()
    service.config.settings.restore_on_exit = False
    assert service.shutdown()["ok"]
    record = json.loads(service._state_path.read_text())[output.id]
    held = {output.id: {**record, "boot_id": "previous-boot"},
            "hwmon:old:pwm1": {"enable": 2, "value": 30},
            "bad-entry": 1}
    service._state_path.write_text(json.dumps(held))
    restarted = service_factory(config_path=service.config_path, registry=registry)
    restarted.start()
    _enable_outputs(restarted)

    status = restarted.tick()
    assert "different boot" in status["ownership_errors"][output.id]
    assert "missing" in status["ownership_errors"]["hwmon:old:pwm1"]
    assert output.enable_path.read_text().strip() == "1"
    assert json.loads(service._state_path.read_text()) == held
    assert not restarted.shutdown()["ok"]


def test_failed_journal_update_after_restoration_preserves_recovery_record(service, monkeypatch):
    from fancontrol.daemon import state

    (output,) = _enable_outputs(service)
    service.tick()
    before = service._state_path.read_bytes()

    def cannot_save(*args):
        raise OSError("journal unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(state, "save", cannot_save)
        assert not service.shutdown()["ok"]
        assert output.enable_path.read_text().strip() == "2"
        assert output.acquired
        assert service._state_path.read_bytes() == before

    assert service.shutdown()["ok"]
    assert not service._state_path.exists()


def test_master_pause_reports_failed_release(service, monkeypatch):
    from fancontrol.hw import hwmon

    (output,) = _enable_outputs(service)
    service.tick()
    with monkeypatch.context() as patch:
        patch.setattr(hwmon, "_write_int", lambda *args: False)
        result = service.set_control_enabled(False)
        assert not result["ok"]
        assert result["control_enabled"] is False
        assert output.id in result["outputs"]
    service.tick()
    assert not output.acquired


@pytest.mark.parametrize("operation", ["shutdown", "startup"])
def test_restore_isolates_unexpected_exception(service_factory, service, monkeypatch, operation):
    from fancontrol.hw import hwmon

    first, second = _enable_outputs(service, count=2)
    service.tick()
    if operation == "startup":
        service.config.settings.restore_on_exit = False
        assert service.shutdown()["ok"]

    original = hwmon._write_int

    def fail_first(path, value):
        if path == first.enable_path:
            raise RuntimeError("driver adapter failed unexpectedly")
        return original(path, value)

    monkeypatch.setattr(hwmon, "_write_int", fail_first)
    if operation == "startup":
        service = service_factory(config_path=service.config_path, registry=service.registry)
        service.start()
        assert service.get_status()["ownership_errors"] == {
            first.id: "driver adapter failed unexpectedly"
        }
    result = service.shutdown()
    assert not result["ok"]
    assert result["outputs"] == {first.id: "driver adapter failed unexpectedly"}
    assert set(json.loads(service._state_path.read_text())) == {first.id}
    assert second.enable_path.read_text().strip() == "2"


def test_restore_does_not_catch_keyboard_interrupt(service, monkeypatch):
    from fancontrol.hw import hwmon

    (output,) = _enable_outputs(service)
    service.tick()

    def interrupted(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(hwmon, "_write_int", interrupted)
    with pytest.raises(KeyboardInterrupt):
        service.shutdown()
    assert output.id in json.loads(service._state_path.read_text())


@pytest.mark.parametrize("original_mode", [None, 1, 2])
def test_journaled_acquire_detects_replacement_before_any_write(service, monkeypatch, original_mode):
    from fancontrol.daemon import state

    (output,) = _enable_outputs(service)
    if original_mode is None:
        output.enable_path.unlink()
        assert service.rescan()["ok"]
        (output,) = _enable_outputs(service)
    else:
        output.enable_path.write_text(str(original_mode))
    original_save = state.save

    def replace_device_after_record(held, path):
        original_save(held, path)
        output.path.rename(output.path.with_suffix(".old"))
        output.path.write_text("42")

    monkeypatch.setattr(state, "save", replace_device_after_record)
    with pytest.raises(OSError, match="no longer identifies"):
        output.set_percent(77)
    if original_mode is not None:
        assert output.enable_path.read_text() == str(original_mode)
    assert output.path.read_text() == "42"
    assert output.restore_pending
    assert output.id in json.loads(service._state_path.read_text())
    with pytest.raises(OSError, match="incomplete restoration"):
        output.set_percent(78)


def test_no_dbus_sighup_reloads_between_ticks(service, monkeypatch):
    import signal

    from fancontrol.daemon import __main__ as daemon_main, state

    (output,) = _enable_outputs(service)
    original_save = state.save
    original_reload = service.reload_config
    original_tick = service.tick
    events = []
    ticks = 0

    def save_and_signal(held, path):
        original_save(held, path)
        if held:
            events.append("intent persisted")
            signal.raise_signal(signal.SIGHUP)
            assert events == ["intent persisted"]
            assert output.enable_path.read_text().strip() == "2"

    def reload():
        events.append("reload")
        assert output.acquired
        assert output.enable_path.read_text().strip() == "1"
        return original_reload()

    def tick():
        nonlocal ticks
        ticks += 1
        if ticks > 2:
            service.stop()
        return original_tick()

    def notify(status):
        events.append("tick finished")
        if "reload" in events:
            service.stop()

    # Keep the real registered handlers scoped to the test.
    restore_handlers = {sig: signal.getsignal(sig)
                        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
    monkeypatch.setattr(daemon_main, "FanControlService", lambda **kwargs: service)
    monkeypatch.setattr(daemon_main, "_notify_systemd", lambda *args: None)
    monkeypatch.setattr(state, "save", save_and_signal)
    monkeypatch.setattr(service, "reload_config", reload)
    monkeypatch.setattr(service, "tick", tick)
    service.config.settings.update_interval = 0.2
    service.add_listener(notify)
    try:
        assert daemon_main.main(["--no-dbus", "--session"]) == 0
    finally:
        service.stop()
        for sig, original in restore_handlers.items():
            signal.signal(sig, original)

    assert events == ["intent persisted", "tick finished", "reload", "tick finished"]
    assert output.enable_path.read_text().strip() == "2"


def test_rescan_reports_failed_release_even_when_replay_recovers_it(service, monkeypatch):
    from fancontrol.hw import hwmon

    (output,) = _enable_outputs(service)
    service.tick()
    original = hwmon._write_int
    failed = False

    def fail_once(path, value):
        nonlocal failed
        if not failed and path == output.enable_path:
            failed = True
            raise RuntimeError("intermittent restore exception")
        return original(path, value)

    monkeypatch.setattr(hwmon, "_write_int", fail_once)
    result = service.rescan()
    assert not result["ok"]
    assert result["outputs"] == {output.id: "intermittent restore exception"}
    assert output.enable_path.read_text().strip() == "2"
    assert not service._state_path.exists()
    assert service.rescan()["ok"]


@pytest.mark.parametrize("critical", [False, True])
def test_reload_and_rescan_resubmit_same_target_and_preserve_original_journal(service, monkeypatch, critical):
    from fancontrol.hw import hwmon

    (output,) = _enable_outputs(service)
    if critical:
        from fancontrol.core.safety import temperature_dependencies

        control = next(c for c in service.config.controls if c.output_id == output.id)
        used = temperature_dependencies(service.config)[control.id]
        sensor = service.registry.temps[next(iter(used))]
        sensor.path.write_text("120000")
    settings = service.get_config()
    service.config_path.write_text(json.dumps(settings))
    writes = []
    real_write = hwmon._write_int

    def write(path, raw):
        if path == output.path:
            writes.append(raw)
        return real_write(path, raw)

    monkeypatch.setattr(hwmon, "_write_int", write)
    assert service.tick()["critical"] is critical
    journal = service._state_path.read_bytes()
    service.tick()
    assert len(writes) == 1
    assert service.reload_config()["ok"]
    service.tick()
    assert writes == [writes[0]] * 2
    assert service._state_path.read_bytes() == journal

    assert service.rescan()["ok"]
    replacement = service.registry.controls[output.id]
    assert replacement is not output
    service.tick()
    assert writes == [writes[0]] * 3
    assert service.shutdown()["ok"]
    if critical:
        assert set(json.loads(service._state_path.read_text())) == {"safety:" + output.id}
    else:
        assert not service._state_path.exists()


def test_replacement_cannot_use_cached_command_and_rescan_retains_record(service):
    (output,) = _enable_outputs(service)
    output.set_percent(40)
    output.path.rename(output.path.with_suffix(".old"))
    output.path.write_text("154")

    with pytest.raises(OSError, match="no longer identifies"):
        output.set_percent(40)
    assert output.restore_pending
    assert not service.rescan()["ok"]
    assert output.path.read_text() == "154"
    assert output.id in json.loads(service._state_path.read_text())


@pytest.mark.parametrize("first_write_fails", [True, False])
def test_manual_restoration_waits_without_losing_journal(service, monkeypatch, first_write_fails):
    from fancontrol.hw import hwmon

    (output,) = _enable_outputs(service)
    output.enable_path.write_text("1")
    output.path.write_text("90")
    output.set_percent(60)
    now = 0.0
    monkeypatch.setattr(hwmon.time, "monotonic", lambda: now)
    writes = []

    def delayed_write(path, raw):
        assert path == output.path
        writes.append(raw)
        return not first_write_fails or len(writes) > 1

    monkeypatch.setattr(hwmon, "_write_int", delayed_write)
    record = service._state_path.read_bytes()
    with pytest.raises(OSError):
        output.release_before(now)
    with pytest.raises(OSError, match="cannot verify"):
        output.release_before(now)
    assert writes == [90] * (2 if first_write_fails else 1)
    assert service._state_path.read_bytes() == record
    assert output.restore_pending

    now += output._restoration.policy.no_progress_seconds
    with pytest.raises(OSError, match="cannot verify"):
        output.release_before(now)
    assert len(writes) == (3 if first_write_fails else 2)

    output.path.write_text("90")
    output.release_before(now)
    assert not output.acquired
    assert not service._state_path.exists()


def test_manual_restore_requires_exact_raw_even_with_active_command_tolerance(service, monkeypatch):
    from fancontrol.hw import hwmon

    (output,) = _enable_outputs(service)
    output.enable_path.write_text("1")
    output.path.write_text("90")
    output.set_percent(60)
    write = hwmon._write_int

    def echo_with_offset(path, raw):
        return write(path, raw + 1 if path == output.path else raw)

    monkeypatch.setattr(hwmon, "_write_int", echo_with_offset)
    with pytest.raises(OSError, match="cannot verify"):
        output.release_before(hwmon.time.monotonic())
    assert output.path.read_text().strip() == "91"
    assert output.id in json.loads(service._state_path.read_text())
    assert output.control_health()["state"] == "restoring"
    output.path.write_text("90")
    output.release_before(hwmon.time.monotonic())
    assert not service._state_path.exists()


def test_settling_warnings_are_visible_without_rewriting_policy(service, caplog):
    data = service.get_config()
    data["settings"]["settling"] = {"fall_percent_per_second": 0.2, "tolerance_raw": 2}
    assert service.set_config(data, save=False)["ok"]
    output_id = next(iter(service.registry.controls))
    warnings = service.get_status()["settling_warnings"][output_id]
    assert any("PWM fall" in warning for warning in warnings)
    assert "PWM fall" in caplog.text
    assert service.get_config()["settings"]["settling"] == data["settings"]["settling"]


def test_rejected_manual_restore_reassertion_retries_before_cooldown(service, monkeypatch):
    from fancontrol.hw import hwmon

    (output,) = _enable_outputs(service)
    output.enable_path.write_text("1")
    output.path.write_text("90")
    now = 0.0
    output.clock = lambda: now
    output.set_percent(60)
    writes = []

    def delayed(path, raw):
        assert path == output.path
        writes.append(raw)
        return len(writes) != 2

    monkeypatch.setattr(hwmon, "_write_int", delayed)
    with pytest.raises(OSError, match="cannot verify"):
        output.release_before(hwmon.time.monotonic())
    now = 12.0
    with pytest.raises(OSError, match="cannot restore"):
        output.release_before(hwmon.time.monotonic())
    assert output.control_health()["retry_at_monotonic"] is None
    now = 13.0
    with pytest.raises(OSError, match="cannot verify"):
        output.release_before(hwmon.time.monotonic())
    assert writes == [90, 90, 90]
    assert output.control_health()["retry_at_monotonic"] == 18
    assert output.id in json.loads(service._state_path.read_text())
    now = 30.0
    with pytest.raises(OSError, match="cannot verify"):
        output.release_before(hwmon.time.monotonic())
    assert len(writes) == 3
    output.path.write_text("90")
    output.release_before(hwmon.time.monotonic())
    assert not service._state_path.exists()


def test_restart_does_not_restore_replacement_inserted_after_validation(service_factory, service, monkeypatch):
    from fancontrol.hw import hwmon

    (output,) = _enable_outputs(service)
    output.set_percent(60)
    journal = service._state_path
    original = json.loads(journal.read_text())
    service._journal_lock.close()
    original_write = hwmon._write_int
    previous_mode = output.enable_path.with_suffix(".old")

    def replace_before_restore(path, value):
        if path == output.enable_path and value == 2 and not previous_mode.exists():
            path.rename(previous_mode)
            path.write_text("0")
        return original_write(path, value)

    monkeypatch.setattr(hwmon, "_write_int", replace_before_restore)
    restarted = service_factory(config_path=service.config_path, registry=service.registry)
    restarted.start()

    assert output.enable_path.read_text() == "0"
    assert previous_mode.read_text().strip() == "1"
    assert json.loads(journal.read_text()) == original
    assert "identity changed" in restarted.get_status()["ownership_errors"][output.id]
    assert not restarted.shutdown()["ok"]
    restarted._journal_lock.close()


def test_calibration_handback_pending_until_blocked_worker_can_restore(service, monkeypatch):
    (output,) = _enable_outputs(service)
    control = service.config.controls[0]
    reading, unblock = threading.Event(), threading.Event()

    def settle(_fan):
        reading.set()
        assert unblock.wait(2)
        return 1000

    monkeypatch.setattr(service, "_settled_rpm", settle)
    assert service.calibrate(control.id)["ok"]
    try:
        assert reading.wait(2)
        assert service.get_status()["calibration"][control.id]["handback"] == "pending"
        result = service.set_control_enabled(False)
        assert result["ok"] is False
        assert result["control_enabled"] is False
        assert "pending" in result["outputs"][output.id]
        status = service.get_status()
        assert status["calibration"][control.id]["state"] == "running"
        assert status["calibration"][control.id]["cancel_requested"]
        assert status["calibration"][control.id]["handback"] == "pending"
        assert output.id in status["ownership_errors"]
        assert output.enable_path.read_text().strip() == "1"
        assert output.id in json.loads(service._state_path.read_text())
    finally:
        unblock.set()
        service._calibration_thread.join(2)
    assert not service._calibration_thread.is_alive()
    report = service.get_status()["calibration"][control.id]
    assert (report["outcome"], report["handback"]) == ("cancelled", "verified")
    assert not service.get_status()["ownership_errors"]
    assert output.enable_path.read_text().strip() == "2"
    assert service.set_control_enabled(False)["ok"]


def test_calibration_disappearance_preserves_recovery_across_restart(service_factory, service, monkeypatch):
    (output,) = _enable_outputs(service)
    control = service.config.controls[0]
    unavailable = output.path.with_suffix(".unavailable")

    def disappear(_fan):
        output.path.rename(unavailable)
        return 1000

    monkeypatch.setattr(service, "_settled_rpm", disappear)
    report = service.calibrate(control.id, wait=True)
    assert not report["ok"]
    assert (report["outcome"], report["handback"]) == ("failed", "unresolved")
    assert report["handback_error"]
    journal = service._state_path
    before = journal.read_bytes()
    assert output.id in json.loads(before)
    service._journal_lock.close()

    restarted = service_factory(config_path=service.config_path, registry=service.registry)
    restarted.start()
    assert restarted.get_status()["ownership_errors"][output.id] == "output is missing"
    assert journal.read_bytes() == before
    assert output.enable_path.read_text().strip() == "1"

    unavailable.rename(output.path)
    assert restarted.rescan()["ok"]
    assert not journal.exists()
    assert output.enable_path.read_text().strip() == "2"
    assert restarted.shutdown()["ok"]


def test_saved_updates_are_accepted_and_survive_clean_restart(service, service_factory):
    config = service.get_config()
    config["controls"][0]["enabled"] = True
    assert service.set_config(config)["persisted"]
    assert service.get_status()["configuration"]["active_matches_accepted"]
    service.tick()
    assert service.shutdown()["ok"]

    restarted = service_factory(config_path=service.config_path, registry=service.registry)
    restarted.start()
    assert restarted.get_config() == config
    assert not restarted.get_status()["configuration"]["reconciliation_required"]
    assert restarted.tick()["controls"][config["controls"][0]["id"]]["command_accepted"]


def test_restart_interlock_remains_when_disable_cannot_write_either_file(
    service, service_factory, monkeypatch,
):
    config = service.get_config()
    selected = config["controls"][0]
    selected["enabled"] = True
    assert service.set_config(config)["ok"]
    service.tick()

    def deny_write(*_args, **_kwargs):
        raise OSError("storage is read-only")

    with monkeypatch.context() as patch:
        patch.setattr(config_module, "_write_json", deny_write)
        result = service.set_control_enabled(False)
        assert not result["ok"] and not result["persisted"] and not result["control_enabled"]
        assert service.registry.controls[selected["output_id"]].enable_path.read_text().strip() == "2"
        assert service.shutdown()["ok"]
    assert config_module.load(service.config_path).settings.control_enabled

    restarted = service_factory(config_path=service.config_path, registry=service.registry)
    restarted.start()
    status = restarted.tick()
    assert status["configuration"]["reconciliation_required"]
    assert not restarted.get_config()["settings"]["control_enabled"]
    assert not restarted.set_control_enabled(True)["ok"]
    assert not restarted.set_config(config, save=False)["ok"]
    assert not restarted.reload_config()["ok"]
    assert restarted.save_config()["persisted"]
    assert not config_module.load(service.config_path).settings.control_enabled
    assert restarted.set_control_enabled(True)["persisted"]
    assert restarted.tick()["controls"][selected["id"]]["command_accepted"]


def test_reload_acceptance_write_failure_preserves_active_configuration(service, monkeypatch):
    original = service.get_config()
    edited = config_module.Config.from_dict(original)
    edited.settings.update_interval = 5
    config_module.save(edited, service.config_path)

    def deny_acceptance(*_args, **_kwargs):
        raise OSError("acceptance file cannot be saved")

    with monkeypatch.context() as patch:
        patch.setattr(config_module, "save_acceptance", deny_acceptance)
        result = service.reload_config()
    assert not result["ok"] and not result["persisted"]
    assert service.get_config() == original
    status = service.get_status()["configuration"]
    assert status["active_matches_accepted"]
    assert not status["active_matches_persisted"]
    assert "acceptance file" in status["persistence_error"]
    assert service.reload_config()["persisted"]
    assert service.get_config() == edited.to_dict()


def test_unsaved_update_is_distinguished_from_accepted_disk_state(service):
    config = service.get_config()
    config["settings"]["update_interval"] = 4
    assert service.set_config(config, save=False) == {"ok": True, "persisted": False}
    assert service.get_config() == config
    status = service.get_status()["configuration"]
    assert not status["active_matches_accepted"] and not status["active_matches_persisted"]
    assert service.save_config()["persisted"]
    assert service.get_status()["configuration"]["active_matches_accepted"]


def test_corrupt_acceptance_record_requires_disabled_reconciliation(service, service_factory):
    saved = service.get_config()
    assert service.shutdown()["ok"]
    service._acceptance_path.write_text("invalid")
    restarted = service_factory(config_path=service.config_path, registry=service.registry)
    restarted.start()
    assert restarted.get_status()["configuration"]["reconciliation_required"]
    assert not restarted.set_config(saved)["ok"]
    saved["settings"]["control_enabled"] = False
    assert restarted.set_config(saved)["persisted"]
    assert not restarted.get_status()["configuration"]["reconciliation_required"]
    assert not config_module.load(restarted.config_path).settings.control_enabled


def test_master_enable_is_rolled_back_when_acceptance_save_fails(service, monkeypatch):
    assert service.set_control_enabled(False)["persisted"]

    def deny_acceptance(*_args, **_kwargs):
        raise OSError("acceptance write failed")

    with monkeypatch.context() as patch:
        patch.setattr(config_module, "save_acceptance", deny_acceptance)
        result = service.set_control_enabled(True)
    assert not result["ok"] and not result["persisted"] and not result["control_enabled"]
    assert config_module.load(service.config_path).settings.control_enabled
    assert not service.reload_config()["ok"]
    assert not service.get_config()["settings"]["control_enabled"]
    assert service.save_config()["persisted"]
    assert not config_module.load(service.config_path).settings.control_enabled


def test_journal_syncs_parent_after_publication_and_removal(tmp_path, monkeypatch):
    import stat

    from fancontrol.daemon import state

    path = tmp_path / "new" / "nested" / "journal.json"
    calls = []
    fsync = state.os.fsync
    replace = state.os.replace
    unlink = type(path).unlink

    def record_sync(fd):
        calls.append("directory-sync" if stat.S_ISDIR(state.os.fstat(fd).st_mode) else "file-sync")
        fsync(fd)

    def record_replace(source, destination):
        calls.append("publish")
        replace(source, destination)

    def record_unlink(target, *args, **kwargs):
        if target == path:
            calls.append("remove")
        return unlink(target, *args, **kwargs)

    monkeypatch.setattr(state.os, "fsync", record_sync)
    monkeypatch.setattr(state.os, "replace", record_replace)
    monkeypatch.setattr(type(path), "unlink", record_unlink)
    state.save({"first": {}}, path)
    assert calls[-3:] == ["file-sync", "publish", "directory-sync"]
    assert calls.count("directory-sync") >= 3
    calls.clear()
    state.save({"second": {}}, path)
    assert calls[-3:] == ["file-sync", "publish", "directory-sync"]
    calls.clear()
    state.save({}, path)
    assert calls == ["remove", "directory-sync"]
    assert not path.exists()


def test_journal_directory_sync_failure_blocks_acquisition(service, monkeypatch):
    from fancontrol.daemon import state

    (output,) = _enable_outputs(service)
    original_sync = state._sync_directory
    journal = service._state_path

    def fail_publication(path):
        if path == journal.parent and journal.exists():
            raise OSError("injected directory sync failure")
        original_sync(path)

    with monkeypatch.context() as patch:
        patch.setattr(state, "_sync_directory", fail_publication)
        status = service.tick()
        assert "injected directory sync failure" in next(iter(status["controls"].values()))["error"]
        assert journal.exists()  # Publication was visible, but not acknowledged as durable.
        assert not output.acquired
        assert output.enable_path.read_text().strip() == "2"
    service.tick()
    assert output.acquired
    assert service.shutdown()["ok"]


def test_journal_removal_sync_failure_reports_incomplete_restoration(service, monkeypatch):
    from fancontrol.daemon import state

    (output,) = _enable_outputs(service)
    service.tick()
    journal = service._state_path
    original_sync = state._sync_directory

    def fail_removal(path):
        if path == journal.parent and not journal.exists():
            raise OSError("injected removal directory sync failure")
        original_sync(path)

    with monkeypatch.context() as patch:
        patch.setattr(state, "_sync_directory", fail_removal)
        result = service.shutdown()
        assert not result["ok"]
        assert "removal directory sync failure" in result["outputs"][output.id]
        assert output.enable_path.read_text().strip() == "2"
        assert output.restore_pending and output.id in service._held
    assert service.shutdown()["ok"]
    assert not journal.exists()


@pytest.mark.parametrize("case", ["normal", "legacy", "missing", "changed", "record-mismatch"])
def test_nvidia_restart_recovery_verifies_original_registration(
    service_factory, mock_nvidia_output, tmp_path, monkeypatch, case,
):
    from dataclasses import replace

    from fancontrol.hw.registry import HardwareRegistry

    template, nvml = mock_nvidia_output
    available = True
    registry = HardwareRegistry(backends=[])

    def discover():
        registry.controls = {template.id: replace(template)} if available else {}

    def set_policy(_handle, _fan, value):
        nvml.fan_control_policy.return_value = value

    nvml.fan_control_policy.return_value = 0
    nvml.set_fan_control_policy.side_effect = set_policy
    nvml.set_fan_default.side_effect = lambda handle, fan: set_policy(handle, fan, 0)
    monkeypatch.setattr(registry, "discover", discover)

    previous = service_factory(config_path=tmp_path / "config.json", registry=registry)
    previous.start()
    registry.controls[template.id].set_percent(65)
    journal = previous._state_path
    records = json.loads(journal.read_text())
    assert records[template.id]["identity"]["uuid"] == "GPU-example"
    previous._journal_lock.close()

    if case == "legacy":
        records[template.id].pop("identity")
        journal.write_text(json.dumps(records))
    elif case == "missing":
        available = False
    elif case == "changed":
        nvml.device_uuid.return_value = "GPU-replacement"
    elif case == "record-mismatch":
        records[template.id]["identity"]["uuid"] = "GPU-unrelated"
        journal.write_text(json.dumps(records))
    before = journal.read_bytes()

    restarted = service_factory(config_path=previous.config_path, registry=registry)
    restarted.start()
    if case in ("normal", "legacy"):
        nvml.set_fan_default.assert_called_once()
        assert not journal.exists()
        assert not restarted.get_status()["ownership_errors"]
    else:
        nvml.set_fan_default.assert_not_called()
        assert journal.read_bytes() == before
        assert template.id in restarted.get_status()["ownership_errors"]
