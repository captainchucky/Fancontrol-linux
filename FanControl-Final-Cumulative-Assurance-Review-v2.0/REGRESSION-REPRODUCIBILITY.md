# Regression reproduction

Run from a reconstructed candidate with an already provisioned unprivileged Python environment. Full and headless daemon lifecycle selections use a private D-Bus socket and Gi/GLib. The full suite also requires PySide6, including QtNetwork. Exact observed versions are in `manifests/observed-test-environment.txt`. The runner excludes real NVIDIA hardware, uses temporary fake hwmon/config/state paths, disables plugin autoload, and runs Qt offscreen. Do not use old evidence paths when rerunning.

```bash
mkdir -p "$evidence/logs" "$evidence/probes"
cp "$bundle/"{test_fault_probes.py,no_qt.py,shuffle_order.py} "$evidence/"
cp "$bundle/probes/test_residual_assurance.py" "$evidence/probes/"
for selection in targeted full headless dbus; do
    bash "$bundle/run-regressions.sh" "$source" "$evidence" "$python" "$selection"
done
# Expected to exit nonzero. Four assertions reproduce outstanding issues.
bash "$bundle/run-regressions.sh" "$source" "$evidence" "$python" residual
```

Targeted runs all original INT-R01 through INT-R07 fault probes separately from the lifecycle tests. INT-R08's shared journal test and the three consecutive complete runs plus seed 80417 are reused from the source-equivalent reviewed INT-R08 evidence. To rerun, use the `shared-empty`, `shared`, `repeat`, and `shuffled` runner selections. The old negative reproduction uses `shared-before` on reviewed INT-R07 and remains an expected failure.

The intermediate residual run used a byte-equality assertion for the restart journal. That assertion failed when intent correctly changed to fault. The final probe explicitly checks identity and recovery record preservation and then fails on the disabled critical threshold being loaded. The interim logs are retained alongside the final assertions.

## Existing kit scripts against the corrected tree

The kit stayed untouched. The script itself enforces an unprivileged private bus and uses fake inputs. Its evidence output was redirected to the review bundle. This invocation bypasses the bundled original payload and therefore is only a source-compatibility rehearsal.

```bash
cd "$source"
env -u NOTIFY_SOCKET -u DBUS_SESSION_BUS_ADDRESS -u DBUS_SYSTEM_BUS_ADDRESS \
    PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$source" dbus-run-session -- \
    "$python" "$existing_kit/rehearse.py" --evidence "$evidence/logs/hat-fake" \
    > "$evidence/logs/hat-rehearsal.log" 2>&1
```
