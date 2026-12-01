# INT-R02 starting PWM range enforcement

Baseline integration commit `c8135a71b77a73a00b5465ca8ce65f1a785920d4`. The reviewed INT-R01 patch is the starting point. The INT-R01 follow-up and INT-R02 patches are separately identifiable, and the cumulative patch reproduces the same source.

## Acquisition

Existing configuration validation checks explicit `safety_min_percent` and `safety_max_percent`. Normal and emergency command targets already use these restrictions. INT-R02 uses the explicit bounds for an additional starting check whenever ordinary or emergency control acquires an hwmon output. The bound conversion is shared with command quantization. The approved 40–70% interval admits raw 102 through 178 inclusive.

The backend rejects unavailable, invalid or out-of-range starting readings before creating an ownership record. The emergency path checks before writing an emergency intent. It verifies raw PWM again after journaling and device checks, immediately before attempting manual-mode acquisition. If that check rejects the start, it removes the unused output record and retires the unused emergency intent. With watchdog disabled, the test confirmed the unused zero-lease marker also clears. If cleanup persistence itself fails, the error and outstanding evidence remain visible.

Existing outputs without explicit bounds keep their acquisition behavior. Existing explicit command limits still apply after acquisition. The change is in the hwmon candidate path. The approved profile, firmware-only monitoring, NVIDIA backend and calibration behavior were left as supplied. A late refusal on a watchdog-enabled device can follow existing lease setup. The normal watchdog idle path handles lease teardown. HAT-03 specifies watchdog zero.

The check and manual-mode write are separate operations. A driver or competing writer can change hardware in the remaining interval. This patch does not claim an atomic read-and-mode transition and does not address INT-R03 identity-to-write binding. No hardware validation was performed.

## Evidence

The original INT-R02 probe recorded raw 97 at the first manual-mode write on the working baseline. With the correction the probe passed. Simulation exercised 97, 179, the endpoints 102 and 178, 128 in range, malformed feedback, 256 and unavailable feedback in both normal and emergency operation. Fault injection changed PWM after the output record was saved. Both paths refused the write and left firmware mode 2, no ownership claims and no journal. Accepted tests verified clamping to raw 102 for a low ordinary request and 178 for an emergency request.

Two existing scenarios used fake raw 128 with a 50% ceiling, which admits only up to 127. Their starting fixture now uses 127 and retains the original target and emergency re-entry assertions. The first targeted run also expected a successful emergency shutdown to remove its completed live safety intent. The test was corrected to verify the existing retained intent after that handback. Rejected acquisitions are still required to leave no journal. The initial logs and JUnit XML are retained alongside the final passing runs.

## Apply and reproduce

Apply the patches in this order to a fresh checkout of the pinned commit, or apply the cumulative patch once.

```bash
git apply "$bundle/INT-R01.patch"
git apply "$bundle/INT-R01-follow-up.patch"
git apply "$bundle/INT-R02.patch"
```

Run unprivileged with an existing Python environment containing pytest, PySide6, dasbus and PyGObject. Private D-Bus must be allowed to bind local sockets.

```bash
mkdir -p "$evidence/logs"
cp "$bundle/test_fault_probes.py" "$evidence/"
bash "$bundle/run-regressions.sh" "$source" "$evidence" "$python" targeted
bash "$bundle/run-regressions.sh" "$source" "$evidence" "$python" full
```

For the negative original INT-R02 probe, run that selection after INT-R01 and before INT-R02. For the negative INT-R01 follow-up reproduction, add just the regression test from the follow-up patch to the reviewed INT-R01 source, then select `test_zero_lease_fault_save_failure_keeps_restart_latched` in `tests/test_watchdog.py`. The final targeted suite already includes it.

The tracked-source manifest includes Git executable modes and SHA-256 for every tracked file. Independently applying the sequential patches and cumulative patch to the pinned Git archive produced identical hashes.
