"""The daemon's logic, with no D-Bus in sight.

Keeping the service free of any transport makes it testable and lets the CLI
drive it in-process, while :mod:`fancontrol.daemon.dbus_service` exposes the
same methods on the system bus.

Every method returns plain dictionaries so the D-Bus layer only has to encode
them as JSON.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, BinaryIO, Callable

from ..core import config as config_module
from ..core.engine import ControlEngine
from ..core.models import Config, validate
from ..core.safety import SAFETY_PREFIX
from ..hw.base import PwmOutput
from ..hw.registry import HardwareRegistry
from ..importer.fancontrol_json import FanControlImporter
from ..importer.mapping import HardwareMapper
from . import state
from .watchdog import PREFIX, Watchdogs

log = logging.getLogger(__name__)


#: Percentages visited on the way down during calibration. Coarse at the top,
#: where nothing interesting happens, and fine near the bottom, where fans stop.
CALIBRATION_STEPS = (100, 80, 60, 50, 40, 35, 30, 25, 20, 15, 10, 5, 0)


def ok(**extra: Any) -> dict[str, Any]:
    return {"ok": True, **extra}


def fail(error: str, **extra: Any) -> dict[str, Any]:
    return {"ok": False, "error": error, **extra}


class FanControlService:
    """Owns the hardware, the configuration and the control loop."""

    def __init__(
        self,
        config_path: Path | None = None,
        registry: HardwareRegistry | None = None,
        session: bool = False,
        read_only: bool = False,
        allow_calibration: bool = True,
    ) -> None:
        self.config_path = config_path or config_module.default_config_path(session)
        self.registry = registry if registry is not None else HardwareRegistry()
        self.config = Config()
        self.engine: ControlEngine | None = None
        self.calibration: dict[str, Any] = {}
        #: Seconds between tachometer reads while waiting for a fan to settle
        #: during calibration. Must be longer than the driver caches a reading:
        #: it87 keeps one for 1.5 s, and two reads inside that window return the
        #: same number, which looks exactly like a fan that has stopped changing.
        self.calibration_settle = 2.0
        #: Longest a single calibration step may wait for the fan to settle.
        self.calibration_max_wait = 30.0
        self._calibration_thread: threading.Thread | None = None
        self._cancel_calibration = threading.Event()
        self._closed = False
        self._read_only = read_only
        self._allow_calibration = allow_calibration
        self._live_safety_intents: set[str] = set()
        self._journal_lock: BinaryIO | None = None
        self._boot_id: str | None = None

        #: Outputs recorded as held, so the file is only rewritten on a change.
        self._held: dict[str, Any] = {}
        self._recovery_errors: dict[str, str] = {}
        self._watchdogs = Watchdogs(lambda: self._held, self._save_held)
        self._state_path = state.state_path(
            self.config_path.with_name(f"{self.config_path.name}.acquired.json")
            if session or os.geteuid() != 0 else state.DEFAULT_PATH
        )
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._listeners: list[Callable[[dict[str, Any]], None]] = []

    # ------------------------------------------------------------------
    # lifecycle

    def start(self) -> None:
        """Discover hardware and load (or create) the configuration."""

        if self.engine is not None:
            return
        if self._stop.is_set():
            raise OSError("daemon is stopping")
        if not self._read_only:
            self._journal_lock = state.lock(self._state_path)
            try:
                self._boot_id = state.boot_id()
                self._held = state.load(self._state_path)
            except OSError:
                self._journal_lock.close()
                self._journal_lock = None
                raise
        self.registry.discover()
        self._recover_outputs()
        try:
            self.config = config_module.load(self.config_path)
        except ValueError as exc:
            log.error("%s; starting with an empty configuration", exc)
            self.config = Config()

        if not self.config.controls:
            log.info("no controls configured yet, bootstrapping from the hardware")
            self.config = config_module.bootstrap(self.registry)
            try:
                config_module.save(self.config, self.config_path)
            except OSError as exc:
                log.warning("could not write the initial configuration: %s", exc)

        self.engine = ControlEngine(
            self.registry, self.config, clock=lambda: self._watchdogs.clock(),
            boot_clock=lambda: self._watchdogs.boot_clock(),
        )
        self.engine.prepare_safety = self._prepare_safety
        self.engine.persist_safety_fault = self._persist_safety_fault
        self.engine.finish_safety = self._finish_safety
        for key, record in self._held.items():
            if key.startswith(SAFETY_PREFIX):
                reason = record.get("reason") if isinstance(record, dict) else None
                self.engine.load_safety_fault(key[len(SAFETY_PREFIX):],
                                              reason or "unresolved safety record; verify firmware handback")

    def _recover_outputs(self) -> None:
        """Restore journaled outputs against the current inventory."""
        self._watchdogs.bind(self.registry.controls.values())
        for output in self.registry.controls.values():
            output.track_ownership(self._record_acquisition, self._record_restoration)
        for output_id, saved in list(self._held.items()):
            if (output_id.startswith((PREFIX, SAFETY_PREFIX)) or SAFETY_PREFIX + output_id in self._held
                    or self._watchdogs.blocked_output(output_id)
                    or isinstance(saved, dict) and isinstance(saved.get("watchdog"), str)
                    and saved["watchdog"] in self._held):
                continue
            output = self.registry.controls.get(output_id)
            try:
                if output is None:
                    raise OSError("output is missing")
                if not isinstance(saved, dict):
                    raise OSError("invalid recovery record")
                record_boot = saved.get("boot_id")
                if "boot_id" in saved and record_boot != self._boot_id:
                    raise OSError("recovery record is from a different boot")
                output.adopt({key: value for key, value in saved.items() if key != "boot_id"})
                output.release()
            except Exception as exc:
                self._recovery_errors[output_id] = str(exc) or type(exc).__name__
                log.error("could not hand %s back: %s", output_id,
                          self._recovery_errors[output_id], exc_info=not isinstance(exc, OSError))
            else:
                log.warning("%s was still held by a previous run; restored its saved settings",
                            output_id)

    def _save_held(self, held: dict) -> None:
        state.save(held, self._state_path)
        self._held = held

    def _prepare_safety(self, output: PwmOutput) -> None:
        if self._read_only:
            raise OSError("dry run: hardware writes are disabled")
        key = SAFETY_PREFIX + output.id
        existing = self._held.get(key)
        if key in self._held:
            if (output.id not in self._live_safety_intents or not isinstance(existing, dict)
                    or existing.get("identity") != output.safety_identity()):
                raise OSError("unresolved safety record or changed device identity")
            return
        if output.kernel_safety_handoff() or (
            self.config.settings.watchdog_seconds and self._watchdogs.key(output) is not None
        ):
            return  # WP3 persists its device session before manual acquisition.
        record = {"boot_id": self._boot_id, "identity": output.safety_identity(),
                  "reason": "interrupted safety cooling; verify firmware handback",
                  "phase": "intent"}
        self._save_held({**self._held, key: record})
        self._live_safety_intents.add(output.id)

    def _persist_safety_fault(self, output_id: str, reason: str) -> bool:
        key = SAFETY_PREFIX + output_id
        output = self.registry.controls.get(output_id)
        if key not in self._held and output is not None and output.kernel_safety_handoff():
            return True
        previous = self._held.get(key)
        if isinstance(previous, dict) and previous.get("phase") == "fault":
            return True
        self._live_safety_intents.discard(output_id)
        try:
            if not isinstance(previous, dict):
                if output is None or self._read_only:
                    return False
                previous = {"boot_id": self._boot_id, "identity": output.safety_identity()}
            self._save_held({**self._held, key: {**previous, "phase": "fault", "reason": reason}})
            return True
        except OSError:
            log.exception("%s: safety fault could not be persisted", output_id)
            # The prior durable intent still blocks acquisition on restart.
            return key in self._held

    def _finish_safety(self, output: PwmOutput) -> None:
        if output.id not in self._live_safety_intents:
            return
        key = SAFETY_PREFIX + output.id
        try:
            self._save_held({k: v for k, v in self._held.items() if k != key})
        except OSError:
            log.exception("%s: could not clear completed safety intent", output.id)
        else:
            self._live_safety_intents.discard(output.id)

    def _record_acquisition(self, output: PwmOutput) -> None:
        if self._read_only:
            raise OSError("dry run: hardware writes are disabled")
        if output.id in self._held or self._watchdogs.blocked_output(output.id):
            raise OSError(f"{output.id} has an unresolved recovery record")
        key = SAFETY_PREFIX + output.id
        if key in self._held and (output.id not in self._live_safety_intents
                                  or self._held[key].get("identity") != output.safety_identity()):
            raise OSError(f"{output.id} has an unresolved safety record or changed identity")
        self._watchdogs.acquire(output, self.config.settings.watchdog_seconds,
                                self.config.settings.update_interval)
        record = {**output.saved_state(), "boot_id": self._boot_id}
        watchdog_key = self._watchdogs.key(output)
        if watchdog_key in self._held:
            record["watchdog"] = watchdog_key
        held = {**self._held, output.id: record}
        try:
            state.save(held, self._state_path)
        except OSError as exc:
            log.error("%s", exc)
            raise
        self._held = held

    def _record_restoration(self, output: PwmOutput) -> None:
        held = self._held.copy()
        held.pop(output.id, None)
        state.save(held, self._state_path)
        self._held = held
        self._recovery_errors.pop(output.id, None)

    def _calibrating(self) -> bool:
        return self._calibration_thread is not None and self._calibration_thread.is_alive()

    def _status_details(self, status: dict[str, Any]) -> dict[str, Any]:
        status["calibration"] = {k: dict(v) for k, v in self.calibration.items()}
        status["ownership_errors"] = dict(self._recovery_errors)
        status["watchdogs"] = self._watchdogs.status()
        status["safety_records"] = {key: record for key, record in self._held.items()
                                    if key.startswith(SAFETY_PREFIX)}
        status["settling_warnings"] = dict(self.engine.settling_warnings) if self.engine is not None else {}
        # Refresh age and expiry from the tracker without sampling hardware or
        # changing the stored engine snapshot.
        controls = {}
        for key, entry in status["controls"].items():
            output = self.registry.controls.get(entry["output_id"])
            if output is not None and entry.get("managed"):
                health = output.control_health()
                if not entry.get("command_accepted"):
                    health["healthy"] = False
                    if health["state"] not in ("mismatch", "unavailable", "restoring"):
                        health.update(state="command_failed", reason=entry["error"])
                entry = {**entry, "health": health}
            controls[key] = entry
        status["controls"] = controls
        for output in self.registry.controls.values():
            if output.restore_pending:
                status["ownership_errors"].setdefault(output.id, "restoration is incomplete")
        return status

    def run_forever(self, *, before_tick: Callable[[], None] | None = None) -> None:
        """Drive the control loop until :meth:`stop` is called."""

        if self.engine is None:
            self.start()
        log.info("control loop running every %.1fs", self.config.settings.update_interval)
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                if before_tick is not None:
                    before_tick()
                status = self.tick()
            except Exception:
                log.exception("control loop tick failed")
                status = None
            if status is not None:
                self._notify(status)
            interval = max(0.2, self.config.settings.update_interval)
            self._stop.wait(max(0.0, interval - (time.monotonic() - started)))

    def start_background(self) -> None:
        self._thread = threading.Thread(target=self.run_forever, name="fancontrol", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._cancel_calibration.set()

    def shutdown(self) -> dict[str, Any]:
        """Stop writers, restore held outputs and close the hardware backends."""
        self.stop()
        for thread in (self._thread, self._calibration_thread):
            if thread is not None and thread is not threading.current_thread():
                thread.join(timeout=2)
        if not self._lock.acquire(timeout=2):
            log.error("daemon stopped with ownership unresolved: hardware operation still running")
            return fail("hardware operation still running")
        try:
            if self._closed:
                return self._shutdown_result
            retained = []
            output_ids = self.registry.controls.keys()
            if self.engine is not None and not self.config.settings.restore_on_exit:
                retained = sorted(
                    output.id for output in self.registry.controls.values()
                    if output.acquired and not output.restore_pending
                    and not self._watchdogs.protected(output)
                )
                output_ids = output_ids - set(retained)
            self._watchdogs.preflight()
            errors = self.registry.release_all(output_ids, deadline=time.monotonic() + 6)
            errors.update(self._watchdogs.idle())
            result = self._restoration_result(errors, retained=retained)
            if result["ok"]:
                self.registry.close()
                if self._journal_lock is not None:
                    self._journal_lock.close()
                self._closed = True
                self._shutdown_result = result
            if not result["ok"]:
                log.error("daemon stopped with unresolved output ownership: %s", result["outputs"])
            elif retained:
                log.info("daemon stopped with restore_on_exit disabled; retained outputs: %s", retained)
            else:
                log.info("daemon stopped, restored acquired outputs to their saved settings")
            return result
        finally:
            self._lock.release()

    def _unresolved_records(self) -> set[str]:
        clean_live_intents = {
            SAFETY_PREFIX + output_id for output_id in self._live_safety_intents
            if output_id not in self._held and output_id in self.registry.controls
            and not self.registry.controls[output_id].acquired
        }
        return self._held.keys() - clean_live_intents

    def _restoration_result(
        self, errors: dict[str, str] | None = None, *, retained: list[str] | None = None
    ) -> dict[str, Any]:
        retained = retained or []
        unresolved = self._recovery_errors | (errors or {})
        for output_id in self._unresolved_records() - set(retained):
            unresolved.setdefault(output_id, "restoration is incomplete")
        if unresolved:
            return fail("output restoration incomplete", outputs=unresolved, retained=retained)
        return ok(retained=retained)

    def tick(self) -> dict[str, Any]:
        with self._lock:
            if self._stop.is_set():
                return self.get_status()
            if self.engine is None:
                self.start()
            assert self.engine is not None
            started = self._watchdogs.clock()
            self._watchdogs.preflight()
            prior_observations = self._watchdogs.feedback_observations()
            try:
                status = self.engine.tick().to_dict()
            except Exception:
                self._watchdogs.failed_tick()
                raise
            if any(e["paused"] and e["safety"]["state"] in ("critical", "failsafe")
                   for e in status["controls"].values()):
                self._cancel_calibration.set()
            required_tachs = {control.id for control in self.config.controls if control.fan_sensor_id}
            self._watchdogs.finish_tick(
                status["controls"], started, self.config.settings.update_interval, required_tachs,
                prior_observations,
            )
            self._watchdogs.idle()
            return self._status_details(status)

    # ------------------------------------------------------------------
    # notifications

    def add_listener(self, callback: Callable[[dict[str, Any]], None]) -> None:
        self._listeners.append(callback)

    def _notify(self, status: dict[str, Any]) -> None:
        for callback in list(self._listeners):
            try:
                callback(status)
            except Exception:
                log.exception("status listener failed")

    # ------------------------------------------------------------------
    # read-only API

    def get_inventory(self) -> dict[str, Any]:
        with self._lock:
            inventory = self.registry.inventory()
            inventory["watchdogs"] = self._watchdogs.status()
        inventory["config_path"] = str(self.config_path)
        return inventory

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            if self.engine is None:
                return {}
            return self._status_details(self.engine.status.to_dict())

    def get_config(self) -> dict[str, Any]:
        with self._lock:
            return self.config.to_dict()

    # ------------------------------------------------------------------
    # mutating API

    def set_config(self, data: dict[str, Any], save: bool = True) -> dict[str, Any]:
        """Validate and apply a new configuration.

        A configuration that does not validate is rejected outright: applying
        half of it would leave some fans driven and others not.
        """

        try:
            new_config = Config.from_dict(data)
        except (ValueError, TypeError, KeyError) as exc:
            return fail(f"configuration could not be read: {exc}")

        problems = validate(new_config)
        if problems:
            return fail("configuration is not valid", problems=problems)

        with self._lock:
            if self._calibrating():
                return fail("a calibration is running")
            if (self._watchdogs.has_open_session()
                    and new_config.settings.watchdog_seconds != self.config.settings.watchdog_seconds):
                return fail("pause protected outputs before changing watchdog duration")
            self._watchdogs.preflight()
            self.config = new_config
            errors = self.engine.set_config(new_config) if self.engine is not None else {}
            errors.update(self._watchdogs.idle())
            if save:
                try:
                    config_module.save(new_config, self.config_path)
                except OSError as exc:
                    return fail(f"configuration applied but not saved: {exc}", outputs=errors)
        if errors:
            return fail("configuration applied with incomplete output restoration", outputs=errors)
        return ok()

    def save_config(self) -> dict[str, Any]:
        with self._lock:
            try:
                config_module.save(self.config, self.config_path)
            except OSError as exc:
                return fail(str(exc))
        return ok(path=str(self.config_path))

    def reload_config(self) -> dict[str, Any]:
        with self._lock:
            if self._calibrating():
                return fail("a calibration is running")
            try:
                new_config = config_module.load(self.config_path)
            except ValueError as exc:
                return fail(str(exc))
            problems = validate(new_config)
            if problems:
                return fail("configuration on disk is not valid", problems=problems)
            if (self._watchdogs.has_open_session()
                    and new_config.settings.watchdog_seconds != self.config.settings.watchdog_seconds):
                return fail("pause protected outputs before changing watchdog duration")
            self._watchdogs.preflight()
            self.config = new_config
            errors = self.engine.set_config(new_config) if self.engine is not None else {}
            errors.update(self._watchdogs.idle())
        if errors:
            return fail("configuration reloaded with incomplete output restoration", outputs=errors)
        return ok()

    def rescan(self) -> dict[str, Any]:
        """Restore before discarding backend handles, then retry journal recovery."""
        with self._lock:
            if self._stop.is_set():
                return fail("daemon is stopping")
            if self._calibrating():
                return fail("a calibration is running")
            errors = {}
            if self.engine is None:
                self.start()
            else:
                self._watchdogs.preflight()
                errors = self.registry.release_all()
                errors.update(self._watchdogs.idle())
                if self._watchdogs.has_active_lease():
                    return self._restoration_result(errors)
                # Repository backends journal every acquired output. Preserve
                # any third-party output whose owner cannot be reconstructed.
                if errors.keys() - self._held.keys():
                    return self._restoration_result(errors)
                self.registry.discover()
                self._recover_outputs()
                self.engine.configure_outputs()
            if self._unresolved_records() or errors:
                return self._restoration_result(errors | self._recovery_errors)
            return ok(**self.get_inventory())

    def acknowledge_watchdog_offline(self, key: str) -> dict[str, Any]:
        return self._offline_acknowledge(
            lambda: self.acknowledge_watchdog(key), lambda: self._watchdogs.record_ids(key)
        )

    def _offline_acknowledge(self, acknowledge, selected_records) -> dict[str, Any]:
        """Inspect selected records without startup or shutdown recovery."""
        if self.engine is not None or self._read_only:
            return fail("acknowledgement requires an offline, non-dry-run invocation", remaining_records=[])
        try:
            with state.lock(self._state_path):
                self._boot_id = state.boot_id()
                self._held = state.load(self._state_path)
                self.config = config_module.load(self.config_path)
                self.registry.discover()
                self._watchdogs.bind(self.registry.controls.values())
                result = acknowledge()
                return {**result, "remaining_records": sorted(self._held.keys() - selected_records())}
        except (OSError, ValueError) as exc:
            return fail(str(exc), remaining_records=sorted(self._held.keys() - selected_records()))
        finally:
            self.registry.close()

    def acknowledge_safety_offline(self, output_id: str) -> dict[str, Any]:
        key = SAFETY_PREFIX + output_id

        def acknowledge():
            if self.config.settings.control_enabled:
                return fail("disable control in the saved configuration before acknowledging")
            record = self._held.get(key)
            output = self.registry.controls.get(output_id)
            if not isinstance(record, dict) or output is None:
                return fail("no verifiable safety record and output")
            if record.get("boot_id") != self._boot_id or record.get("identity") != output.safety_identity():
                return fail("original safety record boot or device registration does not match")
            watchdog_key = self._watchdogs.key(output)
            if watchdog_key in self._held:
                return fail("resolve the watchdog record before acknowledging the safety fault")
            if watchdog_key is not None:
                self._watchdogs.check(watchdog_key)
            saved = self._held.get(output_id)
            if output_id in self._held and (
                not isinstance(saved, dict) or saved.get("boot_id", self._boot_id) != self._boot_id
                or saved.get("watchdog") is not None
            ):
                return fail("output recovery record could not be verified")
            output.verify_safety_firmware(saved)
            self._save_held({k: v for k, v in self._held.items() if k not in (key, output_id)})
            return ok()

        return self._offline_acknowledge(acknowledge, lambda: {key, output_id})

    def audit_safety_configuration(self) -> dict[str, Any]:
        """Report configured and reported limits without opening the recovery journal."""
        if self.engine is not None or not self.config_path.is_file():
            return fail("audit requires an offline invocation and an existing configuration")
        try:
            config = config_module.load(self.config_path)
            problems = validate(config)
            if problems:
                return fail("configuration must be valid before its limits can be audited",
                            configuration_errors=problems)
            self.registry.discover()
            rows = []
            for control in config.controls:
                output = self.registry.controls.get(control.output_id)
                bounds = None
                unavailable = "hardware output unavailable" if output is None else "physical limits not reported"
                if output is not None:
                    try:
                        bounds = output.reported_safety_bounds()
                    except OSError as exc:
                        unavailable = str(exc)
                low = max(bounds[0] if bounds is not None else 0, control.safety_min_percent or 0)
                high = min(bounds[1] if bounds is not None else 100,
                           control.safety_max_percent if control.safety_max_percent is not None else 100)
                rows.append({
                    "control_id": control.id, "output_id": control.output_id, "enabled": control.enabled,
                    "normal_limits": [control.min_percent, control.max_percent],
                    "explicit_safety_limits": [control.safety_min_percent, control.safety_max_percent],
                    "backend_reported_limits": bounds,
                    "hardware_limit_information": unavailable if bounds is None else "reported by backend",
                    "normal_min_may_be_bypassed": control.enabled and low < control.min_percent,
                    "normal_max_may_be_bypassed": control.enabled and high > control.max_percent,
                })
            return ok(controls=rows, configuration_errors=[])
        except (OSError, ValueError) as exc:
            return fail(str(exc))
        finally:
            self.registry.close()

    def acknowledge_watchdog(self, key: str) -> dict[str, Any]:
        """Clear a fault after an operator confirms exclusive access and handback."""
        with self._lock:
            if self.config.settings.control_enabled or self._calibrating() or self._read_only:
                return fail("disable control and finish calibration before acknowledging a watchdog fault")
            try:
                self._watchdogs.acknowledge(key, self._boot_id)
            except OSError as exc:
                return fail(str(exc))
        return ok()

    def set_override(self, control_id: str, percent: float | None) -> dict[str, Any]:
        """Drive a control by hand, or pass ``None`` to give it back to its curve."""

        with self._lock:
            if self.engine is None:
                return fail("daemon is not running yet")
            if self.config.control_by_id(control_id) is None:
                return fail(f"no control with id {control_id!r}")
            self.engine.set_override(control_id, percent)
        return ok()

    def set_control_enabled(self, enabled: bool) -> dict[str, Any]:
        """The master switch: stop driving anything, or start again."""

        with self._lock:
            self.config.settings.control_enabled = bool(enabled)
            errors = {}
            if not enabled:
                self._cancel_calibration.set()
                # The calibration worker owns its cleanup, including when
                # cancelled. Other outputs can be released immediately.
                paused = self.engine.paused if self.engine is not None else set()
                calibrating = {
                    control.output_id for control in self.config.controls if control.id in paused
                }
                self._watchdogs.preflight()
                errors = self.registry.release_all(self.registry.controls.keys() - calibrating)
                errors.update(self._watchdogs.idle())
            try:
                config_module.save(self.config, self.config_path)
            except OSError as exc:
                log.warning("could not persist the master switch: %s", exc)
        if errors:
            return fail("control disabled with incomplete output restoration",
                        control_enabled=False, outputs=errors)
        return ok(control_enabled=bool(enabled))

    # ------------------------------------------------------------------
    # import

    def import_fancontrol(self, path: str = "", text: str = "") -> dict[str, Any]:
        """Read a Windows FanControl config and propose a mapping.

        Nothing is applied here — the caller gets the converted configuration
        plus the mapping report and decides what to do with the identifiers
        that could not be resolved automatically.
        """

        importer = FanControlImporter()
        try:
            result = importer.load(path) if path else importer.loads(text)
        except (OSError, ValueError) as exc:
            return fail(str(exc))

        with self._lock:
            mapper = HardwareMapper(self.registry)
            report = mapper.auto_map(result)

        return ok(
            config=result.config.to_dict(),
            mapping=report.to_dict(),
            warnings=result.warnings,
            summary={
                "curves": len(result.config.curves),
                "controls": len(result.config.controls),
                "mapped": len(report.applied),
                "needs_attention": len(report.pending) + len(report.unmatched),
            },
        )

    def apply_import(
        self, config_data: dict[str, Any], mapping: dict[str, str], merge: bool = False
    ) -> dict[str, Any]:
        """Apply an imported configuration once the user has confirmed the mapping."""

        try:
            imported = Config.from_dict(config_data)
        except (ValueError, TypeError, KeyError) as exc:
            return fail(f"imported configuration could not be read: {exc}")

        with self._lock:
            HardwareMapper(self.registry).apply(imported, mapping)

            # A control that cannot reach real hardware, or whose curve has no
            # temperature to read, is switched off rather than left pointing at
            # a dead identifier. The two are different problems, so say which.
            skipped: dict[str, str] = {}
            for control in imported.controls:
                if (
                    control.output_id.startswith("win:")
                    or control.output_id not in self.registry.controls
                ):
                    control.enabled = False
                    skipped[control.name] = "no fan output on this machine matches it"

            unresolved_curves = {
                curve.id
                for curve in imported.curves
                if getattr(curve, "sensor_id", "").startswith("win:")
            }
            for control in imported.controls:
                if control.curve_id in unresolved_curves and control.name not in skipped:
                    control.enabled = False
                    curve = next(c for c in imported.curves if c.id == control.curve_id)
                    skipped[control.name] = (
                        f"its curve {curve.name!r} has no temperature source yet"
                    )

            if merge:
                imported = self._merge(self.config, imported)

            problems = validate(imported)
            if problems:
                return fail("imported configuration is not valid", problems=problems)

        result = self.set_config(imported.to_dict(), save=True)
        if not result.get("ok"):
            return result
        return ok(
            skipped=[{"name": name, "reason": reason} for name, reason in sorted(skipped.items())]
        )

    @staticmethod
    def _merge(current: Config, imported: Config) -> Config:
        """Add the imported curves and controls to what is already configured."""

        merged = Config.from_dict(current.to_dict())
        existing_outputs = {c.output_id for c in merged.controls}
        merged.curves.extend(imported.curves)
        for control in imported.controls:
            if control.output_id in existing_outputs:
                # Replace the control that already drives this output.
                merged.controls = [c for c in merged.controls if c.output_id != control.output_id]
            merged.controls.append(control)
        merged.sensor_names.update(imported.sensor_names)
        return merged

    # ------------------------------------------------------------------
    # calibration

    def calibrate(self, control_id: str, wait: bool = False) -> dict[str, Any]:
        """Start measuring how a fan actually behaves, and return at once.

        Stepping a fan up and down takes about a minute. Doing that inside the
        D-Bus call blocked the bus for the whole time, so the call timed out,
        the caller got a raw error and no status update reached the window
        until it finished. It now runs on its own thread and reports progress
        through the status; ``wait`` is for the tests.
        """

        with self._lock:
            if self._stop.is_set():
                return fail("daemon is stopping")
            if self._read_only:
                return fail("dry run: hardware writes are disabled")
            if self._calibrating():
                return fail("a calibration is already running")

            problem = self._calibration_problem(control_id)
            if problem:
                return fail(problem)

            self._cancel_calibration.clear()
            self.calibration[control_id] = {
                "control_id": control_id,
                "state": "running",
                "percent": 100.0,
                "samples": [],
            }
            if self.engine is not None:
                # The control loop has to stop writing to this output for the
                # duration, otherwise it overwrites every step as soon as it is
                # set.
                self.engine.pause(control_id)

            thread = threading.Thread(
                target=self._run_calibration, args=(control_id,),
                name=f"calibrate-{control_id}", daemon=True,
            )
            self._calibration_thread = thread
            thread.start()

        if wait:
            thread.join(timeout=300)
            return self.calibration.get(control_id, fail("calibration produced no result"))
        return ok(started=True, control_id=control_id)

    def _settled_rpm(self, fan: Any) -> float:
        """Read a tachometer until the fan has stopped changing speed.

        Real fans take several seconds to spin up or coast down, and reading
        after a fixed pause measured where the fan had been rather than where
        it was going: a first real calibration peaked at 70% and still read
        530 rpm "at 0%" from momentum alone. So wait for two consecutive
        readings to agree, within a few percent, twice in a row - once is not
        enough, because a coarse or cached tachometer can repeat itself while
        the fan is still accelerating - or for the step's time limit.
        """

        deadline = time.monotonic() + self.calibration_max_wait
        if self._cancel_calibration.wait(self.calibration_settle):
            raise OSError("calibration cancelled")
        previous = fan.read() or 0.0
        agreeing = 0
        while time.monotonic() < deadline:
            if self._cancel_calibration.wait(self.calibration_settle):
                raise OSError("calibration cancelled")
            current = fan.read() or 0.0
            if abs(current - previous) <= max(30.0, 0.02 * previous):
                agreeing += 1
                if agreeing >= 2:
                    return current
            else:
                agreeing = 0
            previous = current
        return previous

    def _calibration_problem(self, control_id: str) -> str:
        """Why this control cannot be calibrated, or an empty string."""

        if not self._allow_calibration or self._read_only:
            return "calibration is disabled for this daemon invocation"
        control = self.config.control_by_id(control_id)
        if control is None:
            return f"no control with id {control_id!r}"
        if SAFETY_PREFIX + control.output_id in self._held:
            return "calibration is unavailable with unresolved safety recovery"
        if self.engine is not None and (
            self.engine.status.critical or self.engine.status.controls.get(control_id, {})
            .get("safety", {}).get("state") in ("critical", "failsafe", "recovery")
        ):
            return "calibration is unavailable during active cooling protection"
        if not control.fan_sensor_id:
            return (
                f"{control.name} has no fan tachometer assigned, so its speed "
                "cannot be measured"
            )
        if control.output_id not in self.registry.controls:
            return "the hardware for this control is not available"
        output = self.registry.controls[control.output_id]
        if self._watchdogs.key(output) is not None and (
            self.config.settings.watchdog_seconds or self._watchdogs.protected(output)
        ):
            return "calibration is unavailable for watchdog-protected outputs"
        if control.fan_sensor_id not in self.registry.fans:
            return "the tachometer for this control is not available"
        return ""

    def _run_calibration(self, control_id: str) -> dict[str, Any]:
        """Find out how a fan actually behaves: where it starts and stops.

        The control is stepped from full speed down to zero and back up while
        the tachometer is watched, which is the only reliable way to learn the
        minimum percentage at which a particular fan keeps turning.
        """

        with self._lock:
            control = self.config.control_by_id(control_id)
            assert control is not None
            output = self.registry.controls[control.output_id]
            fan = self.registry.fans[control.fan_sensor_id]

        samples: list[dict[str, float]] = []
        stop_percent: float | None = None
        start_percent: float | None = None

        def submit(percent: float) -> None:
            with self._lock:
                if self._cancel_calibration.is_set():
                    raise OSError("calibration cancelled")
                output.set_percent(percent)

        error = None
        try:
            # Start from a known state: at full speed and done accelerating.
            submit(100.0)
            self._settled_rpm(fan)
            # Ramp down: the lowest percentage at which the fan still turns.
            for percent in CALIBRATION_STEPS:
                submit(float(percent))
                rpm = self._settled_rpm(fan)
                samples.append({"percent": float(percent), "rpm": rpm})
                self.calibration[control_id].update(percent=float(percent), samples=list(samples))
                if rpm <= 0 and stop_percent is None:
                    stop_percent = float(percent)
                    break
            # Ramp up: the lowest percentage at which it starts from standstill.
            submit(0.0)
            self._settled_rpm(fan)
            for percent in reversed(CALIBRATION_STEPS):
                submit(float(percent))
                rpm = self._settled_rpm(fan)
                self.calibration[control_id].update(percent=float(percent))
                if rpm > 0:
                    start_percent = float(percent)
                    break
        except OSError as exc:
            error = str(exc)
        except Exception as exc:
            log.exception("calibration of %s failed", control_id)
            error = str(exc) or type(exc).__name__
        finally:
            with self._lock:
                try:
                    restore_error = self.registry.release_all((output.id,)).get(output.id)
                    if restore_error:
                        error = f"{error}; restoration failed: {restore_error}" if error else restore_error
                finally:
                    if self.engine is not None:
                        self.engine.resume(control_id)

        if error:
            outcome = fail(f"calibration failed: {error}", control_id=control_id, state="failed")
            self.calibration[control_id] = outcome
            return outcome

        # Keep the measurement on the control, the way an imported FanControl
        # calibration is kept, so the UI can show what this fan actually does.
        with self._lock:
            if self._cancel_calibration.is_set():
                outcome = fail("calibration cancelled", control_id=control_id, state="failed")
                self.calibration[control_id] = outcome
                return outcome
            control = self.config.control_by_id(control_id)
            if control is not None:
                control.calibration = sorted(
                    ([s["percent"], s["rpm"]] for s in samples), key=lambda pair: pair[0]
                )

        result = {
            "ok": True,
            "state": "finished",
            "control_id": control_id,
            "samples": samples,
            "stop_percent": stop_percent,
            "start_percent": start_percent,
            # Leave a little headroom above the measured stop point so the fan
            # does not sit right on the edge of stalling.
            "suggested_min_percent": (stop_percent + 10.0) if stop_percent is not None else None,
            "suggested_stop_percent": stop_percent,
            "suggested_start_percent": (start_percent + 5.0) if start_percent is not None else None,
        }
        self.calibration[control_id] = result
        log.info("calibration of %s finished", control_id)
        return result
