"""Kernel lease behavior simulated without real sysfs or system sleep."""

import json

import pytest

from fancontrol.core.models import GraphCurve, CurvePoint
from fancontrol.daemon.service import FanControlService
from fancontrol.hw import hwmon
from fancontrol.hw.registry import HardwareRegistry
from fancontrol.hw.simulator import Chip, Simulator, Zone


class FakeWatchdogs:
    def __init__(self, monkeypatch):
        self.now = self.asleep = 0.0
        self.deadlines = {}
        self.saved = {}
        self.calls = []
        self.failed_paths = set()
        self.invalid_timeout = False
        self.restore_failures = set()
        self.real_write = hwmon._write_int
        monkeypatch.setattr(hwmon, "_write_int", self.write)

    def write(self, path, value):
        self.calls.append((path, value))
        if path in self.failed_paths:
            return False
        if path.name == "fan_control_watchdog":
            self.deadlines[path] = self.now + value if value else None
            if self.invalid_timeout and value:
                path.write_text("invalid")
                return True
        elif path.name.endswith("_enable") and value == 1:
            self.saved.setdefault(path, (path.read_text(), path.with_name(
                path.name.removesuffix("_enable")).read_text()))
        elif path.name.endswith("_enable") and value == 2:
            self.saved.pop(path, None)
        return self.real_write(path, value)

    def advance(self, seconds, *, suspended=False):
        if suspended:
            self.asleep += seconds
            return
        self.now += seconds
        for path, deadline in list(self.deadlines.items()):
            if deadline is None or self.now < deadline or not path.exists():
                continue
            failed = False
            for mode, (before_mode, before_pwm) in list(self.saved.items()):
                if mode.parent != path.parent:
                    continue
                if mode in self.restore_failures:
                    failed = True
                    continue
                mode.with_name(mode.name.removesuffix("_enable")).write_text(before_pwm)
                mode.write_text(before_mode)
                del self.saved[mode]
            if not failed:
                path.write_text("0")
                self.deadlines[path] = None

    def writes(self, path):
        return [value for attr, value in self.calls if attr == path]


@pytest.fixture
def machine(tmp_path, monkeypatch):
    simulator = Simulator(tmp_path / "hwmon")
    simulator.chips = [
        Chip(dirname=f"hwmon{i}", name=name, zones=[Zone("first"), Zone("second")])
        for i, name in enumerate(("nct6687", "nct6686", "unsupported"))
    ]
    simulator.build()
    for chip in simulator.chips:
        root = simulator.root / chip.dirname
        (root / "fan_control_watchdog").write_text("0")
        for tach in root.glob("fan*_input"):
            tach.write_text("1000")
    fake = FakeWatchdogs(monkeypatch)
    journal = tmp_path / "acquired.json"
    config = tmp_path / "config.json"
    monkeypatch.setenv("FANCONTROL_STATE", str(journal))

    def start():
        registry = HardwareRegistry(backends=[hwmon.HwmonBackend(root=simulator.root)])
        service = FanControlService(config_path=config, registry=registry)
        service._watchdogs.clock = lambda: fake.now
        service._watchdogs.boot_clock = lambda: fake.now + fake.asleep
        service.start()
        service.config.settings.watchdog_seconds = 12
        return service

    return fake, start, journal


def enable(service, chips=("hwmon0",)):
    selected = []
    for control in service.config.controls:
        output = service.registry.controls[control.output_id]
        control.enabled = output.path.parent.name in chips
        if control.enabled:
            control.curve_id = ""
            control.manual_percent = 40
            control.step_up = control.step_down = 0
            selected.append(output)
    return selected


def test_shared_and_independent_watchdogs_renew_despite_deduplication(machine):
    fake, start, journal = machine
    service = start()
    outputs = enable(service, ("hwmon0", "hwmon1", "hwmon2"))
    service.tick()
    for output in outputs[:4]:
        path = output.watchdog.path
        assert fake.calls.index((path, 12)) < fake.calls.index((output.enable_path, 1))
        assert fake.writes(path) == [12]
    assert outputs[-1].watchdog is None
    assert fake.writes(outputs[-1].path.parent / "fan_control_watchdog") == []
    assert len([key for key in json.loads(journal.read_text()) if key.startswith("watchdog:")]) == 2
    fake.advance(6)
    assert len(service.tick()["watchdogs"]) == 2
    for output in outputs:
        assert fake.writes(output.path) == [102]
        if output.watchdog:
            assert fake.writes(output.watchdog.path) == [12, 12]

    assert service.shutdown()["ok"]
    assert not journal.exists()
    assert all(fake.writes(o.watchdog.path) == [12, 12, 0] for o in outputs[:4])


@pytest.mark.parametrize("failure", ["eio", "readback", "external", "interval"])
def test_failed_or_foreign_arm_prevents_manual_mutation(machine, failure):
    fake, start, journal = machine
    service = start()
    outputs = enable(service)
    path = outputs[0].watchdog.path
    if failure == "external":
        path.write_text("20")
    elif failure == "readback":
        fake.invalid_timeout = True
    elif failure == "interval":
        service.config.settings.update_interval = 4
    else:
        fake.failed_paths.add(path)
    status = service.tick()
    assert all(not fake.writes(output.enable_path) for output in outputs)
    assert all(not fake.writes(output.path) for output in outputs)
    assert bool(fake.writes(path)) == (failure in ("eio", "readback"))
    assert journal.exists() == (failure in ("eio", "readback"))
    assert bool(next(iter(status["watchdogs"].values()))["fault"]) == journal.exists()
    if failure == "external":
        assert path.read_text() == "20"


@pytest.mark.parametrize("failure", ["renewal", "stopped", "exception", "unhealthy", "resume"])
def test_watchdog_expiry_latches_and_requires_explicit_recovery(machine, monkeypatch, failure):
    fake, start, journal = machine
    service = start()
    outputs = enable(service)
    path = outputs[0].watchdog.path
    key = service._watchdogs.key(outputs[0])
    service.tick()
    if failure == "renewal":
        fake.failed_paths.add(path)
        fake.advance(6)
        assert service.tick()["watchdogs"][key]["fault"]
        fake.failed_paths.clear()
    elif failure == "exception":
        with monkeypatch.context() as patch:
            def interrupted():
                raise RuntimeError("failed sensor iteration")
            patch.setattr(service.engine, "tick", interrupted)
            fake.advance(6)
            with pytest.raises(RuntimeError, match="failed sensor"):
                service.tick()
        assert fake.writes(path) == [12]
    elif failure == "unhealthy":
        fake.failed_paths.add(outputs[0].path)
        next(c for c in service.config.controls if c.output_id == outputs[0].id).manual_percent = 70
        fake.advance(6)
        assert service.tick()["watchdogs"][key]["degraded"]
        assert fake.writes(path) == [12]
    elif failure == "resume":
        fake.advance(60, suspended=True)
        assert path.read_text().strip() == "12"
        assert "suspend/resume" in service.tick()["watchdogs"][key]["fault"]
        assert fake.writes(path) == [12]
    fake.advance(12)
    assert all(output.enable_path.read_text().strip() == "2" for output in outputs)
    assert path.read_text() == "0"
    previous_calls = list(fake.calls)
    assert service.tick()["watchdogs"][key]["fault"]
    service.tick()
    assert fake.calls == previous_calls
    assert key in json.loads(journal.read_text())
    assert not service.acknowledge_watchdog(key)["ok"]

    service.set_control_enabled(False)
    assert service.acknowledge_watchdog(key)["ok"]
    assert not journal.exists()
    service.set_control_enabled(True)
    service.tick()
    assert all(output.acquired for output in outputs)


def test_restart_latches_before_kernel_finishes_and_never_adopts_armed_lease(machine):
    fake, start, journal = machine
    previous = start()
    outputs = enable(previous)
    previous.tick()
    assert previous.save_config()["ok"]
    key = previous._watchdogs.key(outputs[0])
    old_calls = list(fake.calls)
    previous._journal_lock.close()  # Simulate a dead process, with no shutdown.
    service = start()
    assert service.tick()["watchdogs"][key]["fault"]
    assert fake.calls == old_calls

    service.set_control_enabled(False)
    fake.restore_failures.add(outputs[0].enable_path)
    fake.advance(12)
    assert not service.acknowledge_watchdog(key)["ok"]
    assert key in json.loads(journal.read_text())
    fake.restore_failures.clear()
    fake.advance(1)
    assert service.acknowledge_watchdog(key)["ok"]
    assert not journal.exists()


@pytest.mark.parametrize("action", ["pause", "shutdown", "reload", "rescan"])
def test_lifecycle_does_not_disarm_until_all_outputs_are_restored(machine, action):
    fake, start, journal = machine
    service = start()
    first, second = enable(service)
    path = first.watchdog.path
    key = service._watchdogs.key(first)
    service.tick()
    assert not service.calibrate(service.config.controls[0].id)["ok"]
    fake.failed_paths.add(first.enable_path)
    if action == "reload":
        data = service.get_config()
        for control in data["controls"]:
            control["enabled"] = False
        service.config_path.write_text(json.dumps(data))
        result = service.reload_config()
    else:
        result = {"pause": lambda: service.set_control_enabled(False),
                  "shutdown": service.shutdown, "rescan": service.rescan}[action]()
    assert not result["ok"]
    assert fake.writes(path) == [12]
    assert fake.writes(second.enable_path) == [1, 2]
    assert first.id in json.loads(journal.read_text())
    assert key in json.loads(journal.read_text())


@pytest.mark.parametrize("replace", [True, False])
def test_watchdog_disappearance_and_replacement_preserve_recovery(machine, replace):
    fake, start, journal = machine
    service = start()
    first, _ = enable(service)
    path = first.watchdog.path
    key = service._watchdogs.key(first)
    service.tick()
    path.rename(path.with_suffix(".old"))
    if replace:
        path.write_text("0")
    assert service.tick()["watchdogs"][key]["fault"]
    assert not service.rescan()["ok"]
    assert fake.writes(path) == [12]
    assert key in json.loads(journal.read_text())
    service.set_control_enabled(False)
    assert not service.acknowledge_watchdog(key)["ok"]


def test_accepted_sensor_fallback_can_renew_but_stall_cannot(machine):
    fake, start, _ = machine
    service = start()
    first, second = enable(service)
    sensor_id = next(iter(service.registry.temps))
    curve = GraphCurve(id="guarded", name="Guarded", sensor_id=sensor_id,
                       points=[CurvePoint(20, 50), CurvePoint(80, 100)])
    service.config.curves.append(curve)
    service.config.controls[0].curve_id = curve.id
    service.registry.temps[sensor_id].path.write_text("-273000")
    service.tick()
    fake.advance(6)
    assert service.tick()["controls"][service.config.controls[0].id]["command_accepted"]
    assert fake.writes(first.watchdog.path) == [12, 12]
    control = next(c for c in service.config.controls if c.output_id != service.config.controls[0].output_id
                   and c.output_id in {first.id, second.id})
    service.registry.fans[control.fan_sensor_id].path.write_text("0")
    for _ in range(6):
        service.tick()
    fake.advance(6)
    assert service.tick()["watchdogs"][service._watchdogs.key(second)]["degraded"]
    assert fake.writes(first.watchdog.path) == [12, 12]


def test_unexpected_firmware_mode_latches_even_when_timeout_readback_matches(machine):
    fake, start, journal = machine
    service = start()
    first, second = enable(service)
    path = first.watchdog.path
    key = service._watchdogs.key(first)
    service.tick()
    first.enable_path.write_text("2")
    assert path.read_text().strip() == "12"
    assert "manual ownership" in service.tick()["watchdogs"][key]["fault"]
    assert fake.writes(path) == [12]
    assert fake.writes(first.enable_path) == fake.writes(second.enable_path) == [1]
    assert first.id in json.loads(journal.read_text())


def test_iteration_taking_more_than_latency_budget_does_not_renew(machine, monkeypatch):
    fake, start, _ = machine
    service = start()
    first, _ = enable(service)
    service.tick()
    original_tick = service.engine.tick

    def slow_tick():
        status = original_tick()
        fake.advance(3.5)
        return status

    monkeypatch.setattr(service.engine, "tick", slow_tick)
    fake.advance(3)
    assert service.tick()["watchdogs"][service._watchdogs.key(first)]["degraded"]
    assert fake.writes(first.watchdog.path) == [12]


def test_opt_out_keeps_existing_unprotected_behavior_and_never_overwrites_foreign_lease(machine):
    fake, start, _ = machine
    service = start()
    outputs = enable(service)
    path = outputs[0].watchdog.path
    service.config.settings.watchdog_seconds = 0
    service.tick()
    assert outputs[0].acquired
    assert not fake.writes(path)
    assert service.set_control_enabled(False)["ok"]
    path.write_text("60")
    service.set_control_enabled(True)
    service.tick()
    assert not outputs[0].acquired
    assert fake.writes(outputs[0].enable_path) == [1, 2]
    assert not fake.writes(path)


def test_unowned_manual_channel_on_shared_device_latches_lease(machine):
    fake, start, _ = machine
    service = start()
    first, second = enable(service)
    next(c for c in service.config.controls if c.output_id == second.id).enabled = False
    service.tick()
    second.enable_path.write_text("1")
    fake.advance(6)
    assert "unowned channel" in service.tick()["watchdogs"][service._watchdogs.key(first)]["fault"]
    assert fake.writes(first.watchdog.path) == [12]
    assert not fake.writes(second.enable_path)


def test_clean_pause_can_change_duration_and_arm_again(machine):
    fake, start, journal = machine
    service = start()
    first, _ = enable(service)
    service.tick()
    data = service.get_config()
    data["settings"]["watchdog_seconds"] = 20
    assert not service.set_config(data)["ok"]
    assert service.set_control_enabled(False)["ok"]
    assert not journal.exists()
    data["settings"]["control_enabled"] = False
    assert service.set_config(data)["ok"]
    assert service.set_control_enabled(True)["ok"]
    service.tick()
    assert fake.writes(first.watchdog.path) == [12, 0, 20]


def test_externally_armed_watchdog_during_opt_out_latches_without_touching_lease(machine):
    fake, start, journal = machine
    service = start()
    first, _ = enable(service)
    key = service._watchdogs.key(first)
    service.config.settings.watchdog_seconds = 0
    service.tick()
    path = first.watchdog.path
    path.write_text("60")
    assert "already armed" in service.tick()["watchdogs"][key]["fault"]
    assert key in json.loads(journal.read_text())
    assert not fake.writes(path)
    assert fake.writes(first.enable_path) == [1]


@pytest.mark.parametrize("explicit", [False, True])
def test_only_explicit_critical_limits_apply_and_renew(machine, explicit):
    fake, start, _ = machine
    service = start()
    first, _ = enable(service)
    sensor = next(iter(service.registry.temps.values()))
    service.config.curves.append(GraphCurve(
        id="critical", name="Critical", sensor_id=sensor.id,
        points=[CurvePoint(20, 50), CurvePoint(80, 100)],
    ))
    control = next(c for c in service.config.controls if c.output_id == first.id)
    control.curve_id = "critical"
    control.max_percent = 60
    if explicit:
        control.safety_max_percent = 60
    sensor.path.write_text("120000")
    service.tick()
    fake.advance(6)
    status = service.tick()
    assert status["critical"]
    assert status["controls"][control.id]["command_accepted"]
    entry = status["controls"][control.id]
    assert entry["safety"]["accepted"]
    assert entry["commanded_percent"] == (60 if explicit else 100)
    assert not status["watchdogs"][service._watchdogs.key(first)]["degraded"]
    assert fake.writes(first.watchdog.path) == [12, 12]


@pytest.mark.parametrize("corruption", [None, "foreign-link", "different-boot", "replacement", "dangling"])
def test_offline_cli_acknowledgement_is_read_only_and_preserves_unrelated_records(
    machine, monkeypatch, caplog, corruption
):
    from fancontrol.daemon.__main__ import main

    fake, start, journal = machine
    previous = start()
    outputs = enable(previous, ("hwmon0", "hwmon2"))
    selected = next(o for o in outputs if o.watchdog is not None)
    unrelated = next(o for o in outputs if o.watchdog is None)
    key = previous._watchdogs.key(selected)
    previous.tick()
    previous.config.settings.control_enabled = False
    assert previous.save_config()["ok"]
    previous._journal_lock.close()
    fake.advance(12)
    data = json.loads(journal.read_text())
    if corruption == "foreign-link":
        data[selected.id]["watchdog"] = "watchdog:other"
    elif corruption == "different-boot":
        data[selected.id]["boot_id"] = "old-boot"
    elif corruption == "dangling":
        data["unmatched-output"] = {"watchdog": key}
    elif corruption == "replacement":
        selected.path.rename(selected.path.with_suffix(".old"))
        selected.path.write_text("42")
    journal.write_text(json.dumps(data))
    before_calls = list(fake.calls)
    before_config = previous.config_path.read_bytes()
    unrelated_state = (unrelated.path.read_bytes(), unrelated.enable_path.read_bytes())
    monkeypatch.setenv("FANCONTROL_HWMON_ROOT", str(selected.path.parent.parent))
    monkeypatch.setenv("FANCONTROL_DISABLE", "nvidia")
    result = main(["--session", "--config", str(previous.config_path), "--acknowledge-watchdog", key])
    assert result == (0 if corruption is None else 1)
    assert fake.calls == before_calls
    assert previous.config_path.read_bytes() == before_config
    assert (unrelated.path.read_bytes(), unrelated.enable_path.read_bytes()) == unrelated_state
    assert unrelated_state[1].strip() == b"1"
    assert unrelated.id in caplog.text
    saved = json.loads(journal.read_text())
    if corruption is None:
        assert saved == {o.id: data[o.id] for o in outputs if o.watchdog is None}
    else:
        assert saved == data


@pytest.mark.parametrize("failure", ["arm", "renew", "disarm", "handback"])
def test_unexpected_driver_errors_keep_fault_latched_on_restart(machine, monkeypatch, failure):
    fake, start, journal = machine
    previous = start()
    first, _ = enable(previous)
    key = previous._watchdogs.key(first)
    path = first.watchdog.path
    if failure != "arm":
        previous.tick()
    prior_calls = len(fake.calls)

    def raise_on_operation(attr, value):
        if (attr, value) == {
            "arm": (path, 12), "renew": (path, 12),
            "disarm": (path, 0), "handback": (first.enable_path, 2),
        }[failure]:
            raise RuntimeError("unexpected driver failure")
        return fake.write(attr, value)

    with monkeypatch.context() as patch:
        patch.setattr(hwmon, "_write_int", raise_on_operation)
        if failure == "renew":
            fake.advance(6)
            previous.tick()
        elif failure == "arm":
            previous.tick()
            assert len(fake.calls) == prior_calls
        else:
            assert not previous.shutdown()["ok"]
    assert "unexpected driver failure" in previous.get_status()["watchdogs"][key]["fault"]
    assert key in json.loads(journal.read_text())
    assert previous.save_config()["ok"]
    previous._journal_lock.close()
    fake.advance(12)
    service = start()
    calls = list(fake.calls)
    assert service.tick()["watchdogs"][key]["fault"]
    assert fake.calls == calls


@pytest.mark.parametrize("fail_at", ["session", "output", "clear"])
def test_journal_failure_never_leaves_unrecorded_manual_control(machine, monkeypatch, fail_at):
    from fancontrol.daemon import state

    fake, start, journal = machine
    previous = start()
    first, _ = enable(previous)
    key = previous._watchdogs.key(first)
    original = state.save

    def fail_save(records, path):
        if (
            fail_at == "session" and key in records
            or fail_at == "output" and any(i.startswith("hwmon:") for i in records)
            or fail_at == "clear" and not records
        ):
            raise OSError("journal unavailable")
        original(records, path)

    with monkeypatch.context() as patch:
        patch.setattr(state, "save", fail_save)
        previous.tick()
        watchdog = first.watchdog.path
        if fail_at == "session":
            assert not fake.writes(watchdog)
            assert not fake.writes(first.enable_path)
            assert not journal.exists()
        elif fail_at == "output":
            assert fake.writes(watchdog) == [12, 0]
            assert not fake.writes(first.enable_path)
            assert not journal.exists()
        else:
            assert not previous.shutdown()["ok"]
            assert fake.writes(watchdog) == [12, 0]
            assert key in json.loads(journal.read_text())

    if fail_at == "clear":
        assert previous.save_config()["ok"]
        previous._journal_lock.close()
        service = start()
        calls = list(fake.calls)
        assert service.tick()["watchdogs"][key]["fault"]
        assert fake.calls == calls


def test_foreign_watchdog_found_during_opt_out_remains_latched_after_restart(machine):
    fake, start, journal = machine
    previous = start()
    first, _ = enable(previous)
    key = previous._watchdogs.key(first)
    previous.config.settings.watchdog_seconds = 0
    previous.tick()
    assert key in json.loads(journal.read_text())
    first.watchdog.path.write_text("60")
    assert previous.tick()["watchdogs"][key]["fault"]
    assert previous.save_config()["ok"]
    previous._journal_lock.close()

    # The external controller gives the device back before the daemon restarts.
    first.watchdog.path.write_text("0")
    for output in previous._watchdogs.devices[key].outputs:
        output.enable_path.write_text("2")
    service = start()
    calls = list(fake.calls)
    assert service.tick()["watchdogs"][key]["fault"]
    assert fake.calls == calls


def test_watchdog_renews_during_measured_progress_but_stuck_pwm_loses_protection(machine, monkeypatch):
    fake, start, journal = machine
    service = start()
    first, second = enable(service)
    for control in service.config.controls:
        if control.enabled:
            control.manual_percent = 80
            control.fan_sensor_id = ""
    first.clock = second.clock = lambda: fake.now
    path = first.watchdog.path
    device = service._watchdogs.key(first)

    def delayed_write(attr, duty):
        if attr == first.path:
            fake.calls.append((attr, duty))
            return True
        return fake.write(attr, duty)

    monkeypatch.setattr(hwmon, "_write_int", delayed_write)
    first_status = service.tick()["controls"]
    entry = next(e for e in first_status.values() if e["output_id"] == first.id)
    assert entry["commanded_percent"] == 80
    assert entry["hardware_percent"] != 80
    assert entry["health"]["state"] == "pending"
    for tick in range(1, 26):
        fake.advance(1)
        if tick <= 8:
            first.path.write_text(str(128 + tick * 5))
        status = service.tick()
        if tick == 6:
            assert fake.writes(path) == [12, 12]
            assert not status["watchdogs"][device]["degraded"]
        elif tick == 20:
            assert "stopped progressing" in status["watchdogs"][device]["degraded"]
        elif tick == 24:
            assert fake.writes(path) == [12] * 4
    fake.advance(6)
    assert path.read_text().strip() == "0"
    assert first.enable_path.read_text().strip() == "2"
    calls = list(fake.calls)
    assert service.tick()["watchdogs"][device]["fault"]
    assert fake.calls == calls
    assert device in json.loads(journal.read_text())


@pytest.mark.parametrize("scenario", ["slow-read", "skipped-output", "skipped-at-same-time"])
def test_watchdog_checks_fresh_sampling_at_renewal_boundary(machine, monkeypatch, scenario):
    from fancontrol.core.settling import SettlingPolicy

    fake, start, _ = machine
    service = start()
    first, second = enable(service)
    dev = service._watchdogs.key(first)
    path = first.watchdog.path
    service.tick()
    fake.advance(6)
    if scenario.startswith("skipped"):
        if scenario == "skipped-at-same-time":
            second.set_percent(40)
        # Fabricate a full engine result while failing to execute one output
        # update. Its old sample is still within the configured freshness limit.
        second.configure_settling(SettlingPolicy(feedback_timeout_seconds=10))
        monkeypatch.setattr(second, "set_percent", lambda _: None)
    else:
        # A read that started before the age limit can complete after it.
        first.configure_settling(SettlingPolicy(feedback_timeout_seconds=0.5))
        read = hwmon._read_int

        def delayed(attr):
            value = read(attr)
            if attr == first.path:
                fake.advance(0.75)
            return value

        monkeypatch.setattr(hwmon, "_read_int", delayed)
    watch = service.tick()["watchdogs"][dev]
    assert fake.writes(path) == [12]
    assert ("no PWM observation" if scenario.startswith("skipped") else "stale") in watch["degraded"]


def test_stale_status_refreshes_health_without_sampling_or_changing_snapshot(machine, monkeypatch):
    fake, start, _ = machine
    service = start()
    first, _ = enable(service)
    status = service.tick()
    control_id = next(key for key, val in status["controls"].items() if val["output_id"] == first.id)
    assert status["controls"][control_id]["health"]["healthy"]
    observation_count = first.feedback_observations
    fake.advance(4)
    later = service.get_status()["controls"][control_id]["health"]
    assert not later["healthy"]
    assert later["feedback_age_seconds"] == 4
    assert later["feedback_percent"] is None
    assert status["controls"][control_id]["health"]["healthy"]
    assert first.feedback_observations == observation_count


@pytest.mark.parametrize("response", ["ramp", "stall", "diverge", "reject"])
def test_emergency_feedback_controls_watchdog_renewal(machine, monkeypatch, response):
    fake, start, journal = machine
    service = start()
    first, _ = enable(service)
    sensor = next(iter(service.registry.temps.values()))
    service.config.curves.append(GraphCurve(
        id="thermal", name="Thermal", sensor_id=sensor.id,
        points=[CurvePoint(20, 30), CurvePoint(80, 40)],
    ))
    control = next(c for c in service.config.controls if c.output_id == first.id)
    control.curve_id = "thermal"
    control.max_percent, control.offset_percent, control.step_up = 45, -20, 0.1
    service.engine.set_config(service.config)
    sensor.path.write_text("45000")
    service.tick()
    raw_start = int(first.path.read_text())
    path = first.watchdog.path
    key = service._watchdogs.key(first)

    def act(attr, raw):
        if attr == first.path and raw == 255:
            fake.calls.append((attr, raw))
            return response != "reject"
        return fake.write(attr, raw)

    monkeypatch.setattr(hwmon, "_write_int", act)
    sensor.path.write_text("95000")
    for tick in range(1, 14):
        fake.advance(1)
        if tick > 1 and first.enable_path.read_text().strip() == "1":
            if response == "ramp":
                first.path.write_text(str(min(255, raw_start + 5 * (tick - 1))))
            elif response == "diverge":
                first.path.write_text(str(max(0, raw_start - 4 * (tick - 1))))
        status = service.tick()
        entry = status["controls"][control.id]
        if tick == 1 and response != "reject":
            assert entry["safety"]["accepted"]
            assert entry["shaped_percent"] == 100
            assert entry["health"]["state"] == "pending"

    if response == "ramp":
        assert fake.writes(path) == [12, 12, 12]
        assert fake.writes(first.path).count(255) == 1
        assert not status["watchdogs"][key]["fault"]
        assert entry["health"]["state"] == "progressing"
    else:
        assert fake.writes(path) == [12]
        assert status["watchdogs"][key]["fault"]
        assert first.enable_path.read_text().strip() == "2"
        assert key in json.loads(journal.read_text())
        if response == "reject":
            assert fake.writes(first.path).count(255) == 3


@pytest.mark.parametrize("action", ["reload", "rescan", "shutdown", "ownership"])
def test_safety_lifecycle_preserves_watchdog_handback_rules(machine, action):
    fake, start, journal = machine
    service = start()
    first, _ = enable(service)
    sensor = next(iter(service.registry.temps.values()))
    control = next(c for c in service.config.controls if c.output_id == first.id)
    control.firmware_sensor_id, control.firmware_below = sensor.id, 30
    sensor.path.write_text("95000")
    service.tick()
    path = first.watchdog.path
    assert service.engine.status.controls[control.id]["safety"]["state"] == "critical"

    if action == "ownership":
        first.enable_path.write_text("2")
        status = service.tick()
        key = service._watchdogs.key(first)
        assert status["watchdogs"][key]["fault"]
        assert fake.writes(path) == [12]
        assert key in json.loads(journal.read_text())
    elif action == "reload":
        assert service.save_config()["ok"]
        assert service.reload_config()["ok"]
        service.tick()
        assert fake.writes(path) == [12]
        assert first.enable_path.read_text().strip() == "1"
    else:
        assert {"rescan": service.rescan, "shutdown": service.shutdown}[action]()["ok"]
        assert fake.writes(path) == [12, 0]
        assert fake.calls.index((first.enable_path, 2)) < fake.calls.index((path, 0))
        assert not journal.exists()


def test_emergency_rpm_grace_prevents_immediate_mechanical_stall(machine):
    fake, start, _ = machine
    service = start()
    first, _ = enable(service)
    sensor = next(iter(service.registry.temps.values()))
    control = next(c for c in service.config.controls if c.output_id == first.id)
    control.firmware_sensor_id, control.firmware_below = sensor.id, 30
    service.registry.fans[control.fan_sensor_id].path.write_text("0")
    sensor.path.write_text("95000")
    for _ in range(8):
        status = service.tick()
        assert not status["controls"][control.id]["stalled"]
        assert not status["watchdogs"][service._watchdogs.key(first)]["fault"]
