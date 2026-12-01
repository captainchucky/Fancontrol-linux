"""HAT-01 tests. Use temporary fixtures and synthetic subprocesses only."""
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from gpu_temperature import bounded_query
from jupiter_inventory import inventory
from jupiter_monitor import SystemReads, collect, load_profile, pwm4_raw_limits
from pre_actuation import check, check_candidate_namespace
from supervise_monitor import Deadlines, Evidence, supervise

GPU = "GPU-12345678-1234-1234-1234-123456789abc"
INACTIVE = {"LoadState": "loaded", "ActiveState": "inactive", "SubState": "dead", "MainPID": "0"}


class KitTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.root = self.work / "fake-sysfs"
        self.chip = Path("class/hwmon/hwmon0")
        self.put("class/dmi/id/board_name", "MAG X870E TOMAHAWK WIFI")
        self.put(self.chip / "name", "nct6687")
        self.put(self.chip / "fan_control_watchdog", "0")
        self.put(self.chip / "temp1_input", "35000")
        for idx in range(1, 9):
            self.put(self.chip / f"pwm{idx}", "100")
            self.put(self.chip / f"pwm{idx}_enable", "2")
            self.put(self.chip / f"fan{idx}_input", "1000")
        self.profile = {
            "chip": str(self.chip), "pwm4_limits_percent": [25, 50],
            "mapping_verified": True, "bounds_verified": True, "brute_force_verified": True,
            "interval_seconds": 0.2, "max_sample_age_seconds": 1, "max_sample_gap_seconds": 2,
            "temperatures": {label: {"path": str(self.chip / "temp1_input"), "max_c": 70}
                             for label in ("cpu", "gpu", "board")},
            "tachometers": {label: {"path": str(self.chip / "fan1_input"), "min_rpm": 100}
                            for label in ("cpu_fan", "pump", "pwm4_test_fan")},
        }
        self.reader = SystemReads(self.root)
        self.proc = self.work / "proc"
        self.proc.mkdir()
        self.journals = (self.work / "production.json", self.work / "candidate.json")

    def put(self, name, value):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value)

    def load(self):
        path = self.work / "profile.json"
        path.write_text(json.dumps(self.profile))
        return load_profile(path)

    def gpu(self, runner=None, clock=lambda: 0, *, ceiling=70):
        self.profile["temperatures"]["gpu"] = {"source": "nvidia-smi", "uuid": GPU,
                                               "pci_bus_id": "0000:01:00.0",
                                               "timeout_seconds": 0.3, "max_c": ceiling}
        status = collect(self.reader, self.load(), gpu_runner=runner, clock=clock)
        return status, status["readings"]["temp.gpu_c"]

    @staticmethod
    def reply(record="", code=0):
        return lambda *args, **kwargs: SimpleNamespace(returncode=code, stdout=record)

    def test_signed_limits_are_checked_without_physical_access(self):
        self.profile.update(interval_seconds=1, max_sample_age_seconds=2,
                            max_sample_gap_seconds=3, pwm4_limits_percent=[40, 70])
        self.profile["temperatures"] = {
            "cpu": {"path": str(self.chip / "temp1_input"), "max_c": 75},
            "gpu": {"source": "nvidia-smi", "uuid": GPU, "pci_bus_id": "0000:01:00.0",
                    "timeout_seconds": 1, "max_c": 65},
            "vrm": {"path": str(self.chip / "temp2_input"), "max_c": 60},
            "pch": {"path": str(self.chip / "temp3_input"), "max_c": 60},
        }
        for name, minimum in (("pump", 2000), ("cpu_fan", 600), ("pwm4_test_fan", 800)):
            self.profile["tachometers"][name]["min_rpm"] = minimum
        path = self.work / "approved-test.json"
        path.write_text(json.dumps(self.profile))
        self.assertEqual(load_profile(path, approved=True), self.profile)
        self.profile["temperatures"]["pch"]["max_c"] = 61
        path.write_text(json.dumps(self.profile))
        with self.assertRaisesRegex(ValueError, "approved pch"):
            load_profile(path, approved=True)

    def test_namespace_rejects_existing_reconciliation_evidence(self):
        candidate = self.work / "candidate-only"
        candidate.mkdir()
        config, journal = candidate / "config.json", candidate / "journal.json"
        config.write_text(json.dumps({
            "settings": {"control_enabled": False, "watchdog_seconds": 0, "restore_on_exit": True},
            "controls": [{"id": "hat-pwm4", "output_id": "hwmon:mock:pwm4", "enabled": True,
                          "safety_min_percent": 40, "safety_max_percent": 70}],
        }))
        production = self.work / "production.json"
        self.assertTrue(check_candidate_namespace(config, production, journal)["fresh"])
        for path in (config.with_suffix(".json.accepted"), journal.with_suffix(".json.zero-lease-faults"),
                     journal.with_suffix(".json.lock")):
            with self.subTest(path=path):
                path.write_text("{}")
                with self.assertRaisesRegex(ValueError, "preserve and reconcile"):
                    check_candidate_namespace(config, production, journal)
                self.assertEqual(path.read_text(), "{}")
                path.unlink()

    def test_firmware_preflight_reports_pwm4_envelope_without_blocking(self):
        self.profile["pwm4_limits_percent"] = [40, 70]
        profile = self.load()
        for raw, inside in ((97, False), (102, True), (128, True), (178, True), (179, False)):
            with self.subTest(raw=raw):
                self.put(self.chip / "pwm4", str(raw))
                result = collect(self.reader, profile, preflight=True)
                self.assertTrue(result["ok"], result["issues"])
                self.assertEqual(result["readings"]["pwm4.raw"]["value"], raw)
                self.assertEqual(result["pwm4_approved_raw_limits"], [102, 178])
                self.assertIs(result["pwm4_within_manual_envelope"], inside)

    def test_candidate_pre_actuation_enforces_pwm4_starting_range(self):
        self.profile["pwm4_limits_percent"] = [40, 70]
        profile = self.load()
        for raw, allowed in ((97, False), (102, True), (178, True), (179, False)):
            with self.subTest(raw=raw):
                self.put(self.chip / "pwm4", str(raw))
                result = check(self.reader, profile, INACTIVE, self.proc, self.journals)
                self.assertIs(result["ok"], allowed)
                self.assertEqual(result["issues"], [] if allowed else [
                    "PWM4 is outside the approved starting/manual range"
                ])
                self.assertIs(result["hardware_preflight"]["pwm4_within_manual_envelope"],
                              allowed)

    def test_gpu_success_and_bounded_query(self):
        def runner(argv, **kwargs):
            self.assertEqual(kwargs["timeout"], 0.3)
            self.assertEqual(argv[1:], [f"--id={GPU}", "--query-gpu=uuid,pci.bus_id,temperature.gpu",
                                        "--format=csv,noheader,nounits"])
            return self.reply(f"{GPU}, 00000000:01:00.0, 25")()
        status, sample = self.gpu(runner)
        self.assertTrue(status["ok"])
        self.assertTrue(sample["fresh"])
        self.assertEqual(sample["value"], 25)
        self.assertEqual(sample["sample_age_seconds"], 0)

    def test_gpu_fractional_reading_preserved_in_json_evidence(self):
        status, sample = self.gpu(self.reply(f"{GPU}, 00000000:01:00.0, 25.31"))
        self.assertTrue(status["ok"])
        self.assertTrue(sample["fresh"])
        self.assertEqual(sample["value"], 25.31)
        evidence = json.loads(json.dumps(status))
        self.assertEqual(evidence["readings"]["temp.gpu_c"]["value"], 25.31)

    def test_fractional_ceiling_is_inclusive(self):
        for token, expected in (("64.99", True), ("65.00", False), ("65.01", False)):
            with self.subTest(token=token):
                status, sample = self.gpu(self.reply(f"{GPU}, 00000000:01:00.0, {token}"), ceiling=65)
                self.assertEqual(status["ok"], expected)
                self.assertEqual(sample["value"], float(token))
                self.assertEqual("temperature limit reached: gpu" in status["issues"], not expected)
                self.assertEqual(json.loads(json.dumps(sample))["value"], float(token))

    def test_gpu_missing(self):
        for runner in (self.reply(code=6), self.reply(), None):
            with self.subTest(runner=runner):
                status, sample = self.gpu(runner)
                self.assertFalse(status["ok"])
                self.assertFalse(sample["available"])

    def test_gpu_identity_mismatch(self):
        for row in (f"{GPU}, 0000:02:00.0, 40",
                    f"{GPU[:-1]}0, 0000:01:00.0, 40"):
            with self.subTest(row=row):
                status, sample = self.gpu(self.reply(row))
                self.assertFalse(status["ok"])
                self.assertIn("identity mismatch", sample["error"])

    def test_gpu_invalid_value(self):
        for value in ("", "N/A", "NaN", "inf", "-Infinity", "25.3.1", "25.31 C",
                      "25_31", "25,31", '"25.31', "-50", "-50.01", "200", "200.01"):
            with self.subTest(value=value):
                status, sample = self.gpu(self.reply(f"{GPU}, 0000:01:00.0, {value}"))
                self.assertFalse(status["ok"])
                self.assertFalse(sample["available"])

    def test_gpu_timeout(self):
        def blocked(*args, **kwargs):
            raise subprocess.TimeoutExpired(args[0], kwargs["timeout"])
        status, sample = self.gpu(blocked)
        self.assertFalse(status["ok"])
        self.assertIn("timed out", sample["error"])

    def test_gpu_query_subprocess_deadline(self):
        with self.assertRaises(subprocess.TimeoutExpired):
            bounded_query([sys.executable, "-c", "import time; time.sleep(20)"],
                          timeout=0.1)

    def test_gpu_stale_after_sampling_delay(self):
        now = 0

        def slow(*args, **kwargs):
            nonlocal now
            now = 1.1
            return self.reply(f"{GPU}, 0000:01:00.0, 42")()

        status, sample = self.gpu(slow, clock=lambda: now)
        self.assertFalse(status["ok"])
        self.assertTrue(sample["available"])
        self.assertFalse(sample["fresh"])
        self.assertEqual(sample["sample_age_seconds"], 1.1)

    def test_inventory_profile_free_read_only(self):
        before = {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        status = inventory(self.reader, INACTIVE)
        self.assertFalse(status["mapping_confirmed"])
        self.assertFalse(status["limits_approved"])
        self.assertFalse(status["actuator_authorized"])
        self.assertEqual(status["production_service"], INACTIVE)
        self.assertEqual(status["devices"][0]["attributes"]["fan_control_watchdog"]["value"], "0")
        self.assertEqual({p: p.read_bytes() for p in before}, before)

    def test_exclusive_access_is_evidence_only(self):
        result = check(self.reader, self.load(), INACTIVE, self.proc, self.journals)
        self.assertTrue(result["ok"])
        self.assertFalse(result["actuator_authorized"])
        self.assertFalse(any(p.exists() for p in self.journals))

    def test_gate_blocks_active_or_unknown_production(self):
        for service in ({**INACTIVE, "ActiveState": "active", "MainPID": "42"}, {}):
            with self.subTest(service=service):
                self.assertFalse(check(self.reader, self.load(), service, self.proc, self.journals)["ok"])

    def test_gate_detects_candidate_and_preserves_records(self):
        process = self.proc / "123"
        process.mkdir()
        (process / "cmdline").write_bytes(b"python\0-m\0fancontrol.daemon\0--session\0")
        self.journals[0].write_text('{"existing": {}}')
        self.journals[1].write_text("invalid")
        result = check(self.reader, self.load(), INACTIVE, self.proc, self.journals)
        self.assertFalse(result["ok"])
        self.assertEqual(result["known_controller_pids"], [123])
        self.assertEqual(self.journals[0].read_text(), '{"existing": {}}')
        self.assertEqual(self.journals[1].read_text(), "invalid")

    def test_gate_blocks_manual_ownership_or_lease(self):
        for attr, value, restore in (("pwm4_enable", "1", "2"), ("fan_control_watchdog", "30", "0")):
            self.put(self.chip / attr, value)
            self.assertFalse(check(self.reader, self.load(), INACTIVE, self.proc, self.journals)["ok"])
            self.put(self.chip / attr, restore)

    def test_quantization_matches_pinned_candidate_at_both_edges(self):
        from fancontrol.core.safety import limit_target
        output = SimpleNamespace(safety_bounds=lambda: (0, 100), safety_pwm_steps=255)
        low, high = self.profile["pwm4_limits_percent"]
        self.assertEqual(pwm4_raw_limits([low, high]), (64, 127))
        control = SimpleNamespace(safety_min_percent=low, safety_max_percent=high)
        for emergency in (False, True):
            for demand, raw in ((low, 64), (high, 127)):
                target, _ = limit_target(output, control, demand, emergency=emergency)
                self.assertEqual(round(target * 255 / 100), raw)
        for raw, allowed in ((63, False), (64, True), (127, True), (128, False)):
            self.put(self.chip / "pwm4", str(raw))
            self.put(self.chip / "pwm4_enable", "1")
            self.assertEqual(collect(self.reader, self.load(), phase="pwm4-held")["ok"], allowed)

    def test_full_stdout_pipe_leaves_cli_abort_visible(self):
        self.load()
        read_fd, write_fd = os.pipe()
        try:
            os.set_blocking(write_fd, False)
            with self.assertRaises(BlockingIOError):
                while True:
                    os.write(write_fd, b"x" * 4096)
            os.set_blocking(write_fd, True)
            result = subprocess.run(
                [sys.executable, str(Path(__file__).with_name("supervise_monitor.py")),
                 "--sys-root", str(self.root), "--profile", str(self.work / "profile.json"),
                 "--samples", "1"],
                stdout=write_fd, stderr=subprocess.PIPE, text=True, timeout=10,
            )
            self.assertEqual(result.returncode, 3)
            self.assertIn("*** ABORT JUPITER ACCEPTANCE:", result.stderr)
            self.assertIn("evidence output blocked", result.stderr)
        finally:
            os.close(read_fd)
            os.close(write_fd)

    def test_nonrepresentable_range(self):
        self.profile["pwm4_limits_percent"] = [30, 30.1]
        with self.assertRaisesRegex(ValueError, "no representable"):
            self.load()


class DeadlineTests(unittest.TestCase):
    def test_startup_may_exceed_operational_gap(self):
        timer = Deadlines(10, 5, 0.4)
        timer.observe("ready", 14, 14.01)
        timer.observe("sample", 14.2, 14.21)

    def test_late_startup_is_rejected(self):
        timer = Deadlines(10, 5, 0.4)
        with self.assertRaisesRegex(ValueError, "startup deadline"):
            timer.observe("ready", 14.99, 15)

    def test_first_sample_has_strict_operational_deadline(self):
        timer = Deadlines(10, 5, 0.4)
        timer.observe("ready", 14, 14)
        with self.assertRaisesRegex(ValueError, "sample gap"):
            timer.check(14.4)

    def test_scheduling_delay_cannot_rescue_buffered_sample(self):
        timer = Deadlines(10, 5, 0.4)
        timer.observe("ready", 11, 11)
        timer.observe("sample", 11.1, 11.1)
        with self.assertRaisesRegex(ValueError, "sample gap"):
            timer.observe("sample", 11.2, 11.51)

    def test_stale_readiness_cannot_start_a_new_window(self):
        timer = Deadlines(10, 5, 0.4)
        with self.assertRaisesRegex(ValueError, "stale monitor frame"):
            timer.observe("ready", 11, 11.5)

    def test_heartbeat_cannot_be_extended_by_processing_delay(self):
        timer = Deadlines(10, 5, 0.4)
        timer.observe("ready", 11, 11.2)
        self.assertEqual(timer.deadline, 11.4)


class SupervisorTests(unittest.TestCase):
    PROLOGUE = (
        "import json,os,signal,time\n"
        "def send(event, offset=0):\n"
        "    stamp = time.clock_gettime(time.CLOCK_BOOTTIME) + offset\n"
        "    print(json.dumps(dict(event=event,ok=True,boottime=stamp)),flush=True)\n"
    )
    READY = "send('ready')\n"
    SAMPLE = "send('sample')\n"

    def run_monitor(self, code, expected=None, *, gap=2, startup=5, evidence=None):
        alarms = []
        result = supervise([sys.executable, "-u", "-c", self.PROLOGUE + code], gap, expected,
                           startup=startup, evidence=evidence, alarm=alarms.append)
        return result, " ".join(alarms)

    def test_blocked_monitor_with_partial_output(self):
        rc, alarm = self.run_monitor(self.READY + self.SAMPLE + "print('{',end='',flush=True)\n"
                                     "os.kill(os.getpid(), signal.SIGSTOP)\n")
        self.assertEqual(rc, 3)
        self.assertIn("blocked read", alarm)

    def test_terminated_monitor(self):
        rc, alarm = self.run_monitor(self.READY + self.SAMPLE + "os.kill(os.getpid(), signal.SIGTERM)\n")
        self.assertEqual(rc, 3)
        self.assertIn("exited unexpectedly", alarm)

    def test_stale_delivery(self):
        rc, alarm = self.run_monitor(self.READY + "send('sample', -10)\n")
        self.assertEqual(rc, 3)
        self.assertIn("stale", alarm)

    def test_finite_healthy_monitor(self):
        self.assertEqual(self.run_monitor(self.READY + self.SAMPLE, expected=1), (0, ""))

    def test_slow_startup_then_healthy(self):
        self.assertEqual(self.run_monitor("time.sleep(1.05)\n" + self.READY + self.SAMPLE,
                                          expected=1, gap=1), (0, ""))

    def test_blocked_startup(self):
        rc, alarm = self.run_monitor("os.kill(os.getpid(), signal.SIGSTOP)\n", startup=0.2)
        self.assertEqual(rc, 3)
        self.assertIn("startup deadline", alarm)

    def test_blocked_evidence_cannot_prevent_abort(self):
        entered, unblock = threading.Event(), threading.Event()

        class BlockedStream(io.StringIO):
            def write(self, frame):
                entered.set()
                unblock.wait(20)

        evidence = Evidence(BlockedStream())
        try:
            rc, alarm = self.run_monitor(self.READY + self.SAMPLE, expected=1, evidence=evidence)
            self.assertTrue(entered.is_set())
            self.assertEqual(rc, 3)
            self.assertIn("evidence output blocked", alarm)
        finally:
            unblock.set()
            evidence.close()


if __name__ == "__main__":
    unittest.main()
