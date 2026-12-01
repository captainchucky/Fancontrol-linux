# INT-R01 zero-lease restart recovery

Baseline commit `c8135a71b77a73a00b5465ca8ce65f1a785920d4`. The change is supplied as a standalone patch for independent review.

The original probe reproduced PWM mode 1 after restart while the watchdog read zero. The earlier daemon persisted a zero-second device record before entering manual mode. Startup classified that record as an unresolved watchdog session and skipped the accompanying saved output.

Startup and rescan now allow ordinary restoration for a zero-second marker once the watchdog attribute identity, full channel registration, and live zero timeout verify. Per-output replay still validates saved state and boot identity. Checkpoints for active watchdog sessions and emergency recovery retain their existing gates. A confirmed zero-lease ownership fault is recorded separately in the marker so an observed foreign lease still blocks recovery after the live timeout returns to zero. Offline acknowledgement still uses its explicit verification path.

The daemon restores each eligible output through the existing backend, then removes its saved record only after verification. A failed handback is visible in ownership status and retains the device marker and failed output record. Other eligible outputs can still be restored. The marker clears once its linked output records are resolved and the watchdog still reads zero. The patch does not arm, renew or disarm a watchdog during zero-lease recovery.

## Evidence

- The unchanged assurance probe failed on the baseline and passed with this patch.
- The private D-Bus lifecycle suite exercised both ordinary and watchdog-capable fake hwmon. The zero-lease case acquired manual mode, handled SIGTERM with verified handback, remained in mode 1 after SIGKILL, and restored mode 2 on restart with controls disabled. It verified journal cleanup and watchdog zero.
- Fault injection blocked one of two restorations, verified handback on the other channel, and confirmed incomplete shutdown and retained evidence. A subsequent retry verified both handback and journal removal. Separate cases refused recovery when a foreign lease existed or a channel or watchdog registration changed.

## Scope and residual limits

Restoration requires a daemon restart. A killed daemon with zero watchdog can leave hardware in manual mode until a verified recovery occurs. Historical zero-second records have no explicit fault field, so if an earlier daemon observed a foreign lease that subsequently disappeared, the historical journal cannot establish that fact. Current nonzero readback, registration mismatch and persisted fault metadata block automatic replay. This correction does not address the separate identity-to-write race or journal directory durability.

All testing used temporary files, simulated hardware and private D-Bus. The approved Jupiter profile, production configuration and services were untouched. Review is pending.

## Reproduction

On the pinned source, apply `INT-R01.patch`. Run the following as an unprivileged user with an existing Python environment that includes pytest, PySide6, dasbus and PyGObject. Use a new evidence directory to preserve the original logs. The full suite's private D-Bus subprocesses need permission to bind local Unix sockets.

```bash
mkdir -p "$evidence/logs"
cp "$bundle/test_fault_probes.py" "$evidence/"
bash "$bundle/run-regressions.sh" "$source" "$evidence" "$python" targeted
bash "$bundle/run-regressions.sh" "$source" "$evidence" "$python" full
```

The full baseline probe source is included for provenance. The run script selects only the INT-R01 case. To reproduce the baseline failure, run that same test selection on the pinned source before applying the patch.

`manifests/SOURCE.tsv` gives modes and SHA-256 hashes for each tracked source file after the patch. Content equivalence was verified by applying the patch to a fresh pinned Git archive. No executable modes changed.
