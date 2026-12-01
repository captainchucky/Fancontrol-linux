# INT-R06 calibration handback verification

Original integration commit `c8135a71b77a73a00b5465ca8ce65f1a785920d4`. Working baseline is the reviewed INT-R01 through INT-R05 cumulative patch, including the INT-R01 follow-up.

The original probe held a calibration worker in a simulated tachometer read, then disabled master control. The baseline returned success with the selected output still in manual mode 1. The corrected master switch reports that control is disabled and returns an incomplete-restoration result naming the pending output. It can still hand back unrelated outputs. The waiting worker owns its selected output's restoration attempt, including when shutdown times out waiting for it.

## Lifecycle and interface

| Calibration report | Meaning |
| --- | --- |
| `state=running`, `handback=pending` | The worker is measuring, cancelling, or completing its restoration attempt. `cancel_requested` identifies cancellation in progress. |
| `state=finished`, `outcome=completed`, `handback=verified` | Measurements completed and restoration verified. Only then is calibration data applied. |
| `state=failed`, `outcome=cancelled`, `handback=verified` | Cancellation finished with successful restoration. The calibration job itself did not succeed. |
| `state=failed`, `handback=unresolved` | The worker ended without verified handback. The report includes the restoration error and retains the recovery evidence. The outcome independently identifies the measurement result. |
| `handback=not-required` | The worker had no acquired or journaled output that required restoration. |

A later successful verified restoration can update `handback` to `verified` while preserving the historical failed calibration state. Ordinary recovery journal records still survive restart and identify the affected output. The job's in-memory status is not persisted. When the output is unavailable at startup, ownership status reports the incomplete recovery and the record remains. Restoration can be retried when the original registration returns.

D-Bus method signatures and the GUI's existing running/finished/failed contract are unchanged. The calibration fields are additive. Master disable can return an error about handback alongside `control_enabled=false`. The GUI now reflects that actual master state while showing the error.

The existing service lock serializes hardware commands and handback. A blocked tachometer read can delay the worker's restoration and emergency takeover of that output. A blocked operation holding the lock can delay a status response. The daemon does not treat either case as successful handback and this patch does not impose a kernel I/O deadline. Emergency cancellation remains in precedence over further calibration writes. Watchdog eligibility and the daemon-wide calibration disable switch are unchanged. This patch does not change calibration measurement policy.

## Verification

Simulation covered successful measurement and verified handback, cancellation while a worker was blocked, failed handback after a completed measurement, visible pending and unresolved status, and a later verified retry. A disappearing output retained its recovery record across a simulated restart and restored only when the original registration returned. Existing tests covered emergency cancellation and takeover, watchdog restrictions and disabled calibration. The original INT-R01 through INT-R06 probes passed on the corrected source.

## Reproduce

Apply `INT-R06.patch` to the reviewed INT-R05 tree or apply `INT-R01-R06-cumulative.patch` to the pinned commit. Both paths were verified against the complete source manifest.

Run unprivileged with pytest, PySide6, dasbus and PyGObject. The full suite uses private D-Bus local sockets.

```bash
mkdir -p "$evidence/logs"
cp "$bundle/test_fault_probes.py" "$evidence/"
bash "$bundle/run-regressions.sh" "$source" "$evidence" "$python" targeted
bash "$bundle/run-regressions.sh" "$source" "$evidence" "$python" full
python3 "$bundle/manifests/verify-source.py" "$source" "$bundle/manifests/SOURCE.tsv"
```

The baseline failure is reproduced with the original probe selector `test_master_disable_waits` on the reviewed INT-R05 source. Logs and JUnit XML are included. All tests used fake hardware and temporary configurations.

## Retained observations for cumulative review

- INT-R04. A change rejected during an emergency can remain on disk. Restart behavior requires explicit verification.
- INT-R05 and WP3-R03. The nct6687 ABI cannot atomically verify the old lease deadline and renew it. The kernel may accept a submitted write after the last userspace check or after a delay.
