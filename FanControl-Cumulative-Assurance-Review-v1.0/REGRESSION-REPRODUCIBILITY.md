# Regression reproducibility to date

The preserved [run script](tests/run-regressions.sh) contains exact selectors and environment setup for headless, full Qt offscreen, private D-Bus, repeats, seed-72103 shuffle and deliberately shared-journal cases. Run with Bash, a fresh reconstructed source checkout, the unpacked evidence directory and an already provisioned unprivileged Python. The complete run used Python 3.15.2, pytest 9.2.0, PySide6, dasbus and PyGObject/Gio. Private D-Bus needs permission for a local Unix socket. No system bus is needed. The no-Qt hook reproduced dependency absence without uninstalling anything. The shuffle hook uses pytest's public collection API and doesn't require a third-party order plugin.

```bash
bash "$bundle/tests/run-regressions.sh" "$source" "$bundle" "$python"
```

The independent probe command used the reconstructed directory as cwd. In a fresh run choose an empty fake hwmon directory and a separate output location to preserve existing logs.

```bash
cd "$source"
unset FANCONTROL_STATE FANCONTROL_CONFIG DBUS_SESSION_BUS_ADDRESS DBUS_SYSTEM_BUS_ADDRESS
env PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 PYTHONDONTWRITEBYTECODE=1 FANCONTROL_DISABLE=nvidia \
  FANCONTROL_HWMON_ROOT="$fake_empty" PYTHONPATH="$source" \
  "$python" -m pytest -vv --tb=long --junitxml="$new_evidence/fault-probes.xml" \
  "$bundle/tests/test_fault_probes.py" > "$new_evidence/fault-probes.log" 2>&1
```

Fixtures use per-test temp trees and the daemon lifecycle helper explicitly overrides config, journal, fake hwmon and NVIDIA. The lifecycle helper starts its own private bus. Watchdog and safety fixtures explicitly override the journal. The ordinary service fixture leaves `FANCONTROL_STATE` inherited and only joins a calibration thread on teardown. Unique directories hid the path collision in the clean non-root runs. By inspection, a root service outside session mode can default to `/run/fancontrold/acquired.json`. Do not run the preserved script as root.

A left-behind lock filename does not itself hold a flock. A live descriptor keeps the lock, including when an unresolved service remains alive. Never unlink a live lock file to resolve contention because a new inode would permit a second locker. Failed journal loading explicitly closes the descriptor. Broader failed-start teardown and parallel execution were not independently exercised. There is no evidence of an execution-order dependency in the clean seed tested. Test isolation cannot establish exclusion of two services pointing at different journals but at the same hardware.
