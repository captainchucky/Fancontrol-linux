# INT-R04 emergency cooling continuity during configuration reload

Original integration commit `c8135a71b77a73a00b5465ca8ce65f1a785920d4`. The working baseline is the reviewed INT-R01 through INT-R03 cumulative patch, including the INT-R01 follow-up.

The original probe reproduced a successful reload that set the critical threshold to zero while a participating sensor remained at 95 °C. Critical protection became normal immediately. The observed duty on that tick remained 100%, so the probe demonstrated loss of the protection state and recovery dwell. With INT-R04, that reload is rejected and the original critical state remains active.

## Reload policy and state association

The daemon rejects any changed configuration while a critical sensor is latched, an output still carries sensor-loss reasons, or emergency step-down has yet to finish. This applies to disk reload, API configuration updates and the import path that uses the API. It is deliberately conservative. Even a stricter limit or a cosmetic edit must wait during active protection. The operator may retry the edit after recovery under the existing configuration. In particular, raising, lowering or disabling a critical threshold, rewriting a curve, changing a sensor, or changing a control's explicit PWM bounds cannot reinterpret an active episode.

Critical reasons are keyed by the original participating sensor IDs. Each output's sensor-loss and ramp-down state belongs to its current control ID and output binding and uses the active curve dependency set. Removal, replacement or renaming of a protected binding is rejected during an episode. An unchanged reload preserves these associations and the operating policy. It resets the observation dwell so only subsequent healthy samples contribute. An invalid or rejected reload leaves the observation state intact. The original temperature threshold, hysteresis, sample freshness and continuity rules still determine recovery.

Once protection is idle, a valid configuration can edit sensors, thresholds, curves, hardware bounds and output bindings. Removed outputs must first complete handback. If any handback or watchdog cleanup fails, the new configuration is not adopted. Successfully completed handbacks remain completed even if another output fails. The old configuration can resume control on them on a subsequent tick. Acknowledgement is still explicit and separate from configuration changes. Journaled ownership, incomplete restoration and terminal safety faults remain attached to their output identity or watchdog device regardless of control name or sensor changes.

The explicit master-disable API still allows the operator to initiate verified handback during an emergency and reports failures. This is distinct from altering the configuration through reload. A failed handback and persisted emergency fault remain visible even after a later successful firmware transition. A restart and eventual cooling effectiveness remain governed by their existing mechanisms.

## Evidence

The targeted cases injected critical temperature or unavailable feedback and tried changing thresholds, PWM restrictions, curve points, sensor assignment, controls and outputs. Invalid and changed configurations were rejected without changing the original config or journal or issuing a write. Identical reloads were accepted during both critical and sensor-loss recovery, but required a new full run of continuous healthy observations. After recovery, a lower threshold was accepted and triggered on the next qualifying reading.

Separate regressions exercised a faulted emergency with incomplete handback and preserved its records through reload and explicit master disable. The existing ordinary reload tests passed, including retry and status reporting after a rejected handback. Original INT-R01 through INT-R04 probes passed in the corrected tree. All tests used fake hwmon and temporary configurations.

## Reproduce

Apply `INT-R04.patch` to the reviewed INT-R03 state, or apply `INT-R01-R04-cumulative.patch` to the pinned integration commit. Both application paths were tested on isolated Git archives and matched every tracked file mode and hash in `manifests/SOURCE.tsv`.

Run unprivileged with pytest, PySide6, dasbus and PyGObject. The full suite requires permission for private D-Bus to bind local Unix sockets.

```bash
mkdir -p "$evidence/logs"
cp "$bundle/test_fault_probes.py" "$evidence/"
bash "$bundle/run-regressions.sh" "$source" "$evidence" "$python" targeted
bash "$bundle/run-regressions.sh" "$source" "$evidence" "$python" full
python3 "$bundle/manifests/verify-source.py" "$source" "$bundle/manifests/SOURCE.tsv"
```

The negative baseline reproduction selects `test_reload_cannot_clear_critical` from the included original probe file on the reviewed INT-R03 source. All commands, outputs and JUnit results are in `logs/` and the run script. The approved Jupiter profile and production services were untouched. Independent review remains pending.
