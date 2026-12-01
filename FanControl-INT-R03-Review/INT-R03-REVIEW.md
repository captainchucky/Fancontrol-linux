# INT-R03 device identity continuity

Integration baseline `c8135a71b77a73a00b5465ca8ce65f1a785920d4`. The working baseline is the reviewed INT-R01, INT-R01 follow-up and INT-R02 cumulative patch. This review changes only motherboard hwmon continuity and its simulated tests.

The original probes reproduced redirected mode writes during acquisition and restoration. In the restoration case the old code cleared the recovery record after reading the new file. The corrected probes preserved the replacement mode. A separate restart test verified that a replacement appearing after replay validation leaves the old journal intact and exposes incomplete restoration through service status and shutdown.

## Implementation

- Discovery captures the PWM and mode attribute registrations and checks that the chip directory still identifies the discovered registration. Acquisition refuses a changed registration before taking control. Replay still verifies the saved registration and boot through the existing journal path.
- Each control read or write opens an `O_PATH` descriptor without truncating the file, compares its filesystem device and inode with the expected attribute, and checks that the discovery pathname still resolves to that registration. It reopens that pinned object through `/proc/self/fd` using ordinary sysfs read or write semantics, then checks the live pathname again. A path swap cannot redirect that operation to the newly installed attribute.
- Acquisition and restoration recheck the complete output registration after the relevant reads and writes. Restoration clears the journal only after the normal feedback and identity checks pass. Failed or unverifiable handback retains the recovery evidence. Command submission invalidates command state and marks restoration pending when continuity is lost. The watchdog timeout uses the same verified attribute access.
- Commit and journal formats are unchanged by INT-R03. The INT-R01 zero-lease replay and fault backup remain present. The INT-R02 initial and final starting-range reads use the bound registration. Existing emergency target, settling, and calibration mechanisms remain in place.

## Evidence and interface limits

Four new simulated tests cover a replacement between discovery and acquisition, a replacement after pinning during PWM submission, a replacement during restart handback, and replacement of the watchdog attribute after timeout readback. In the after-pin case the single submitted write reached the original renamed file. The replacement stayed untouched. The post-operation check rejected the handback or command state when identity could no longer be established.

Linux hwmon provides separate attributes and operations. These checks cannot atomically compare PWM, mode and watchdog state with a write or journal update, exclude another writer, or guarantee that a blocking driver operation completes before a deadline. A write already directed at a pinned original attribute may finish after the discovery path changes. The path, filesystem device, and inode are registration evidence and do not provide a hardware serial number or kernel generation token across restart. Identity reuse or changes after the last check cannot be ruled out by this interface. Firmware mode readback establishes verified handback at the observation point. It does not establish cooling effectiveness.

The code continues to use the existing nct6687 attribute names, values, and newline-terminated writes. The simulated nct6687 watchdog and lifecycle tests passed. Native driver behavior has not been exercised. Bound access requires Linux `O_PATH` and an accessible `/proc/self/fd`; access failure cannot fall back to an unverified pathname for a control write.

## Apply and reproduce

Use `git apply INT-R03.patch` on the reviewed INT-R02 state or apply `INT-R01-R03-cumulative.patch` to the pinned commit. Both paths were applied to isolated Git archives and verified against the same complete tracked-source manifest. The standalone patch baseline was checked against the prior review manifest before application.

Run unprivileged with a Python environment that includes pytest, PySide6, dasbus and PyGObject, and can bind private D-Bus sockets.

```bash
mkdir -p "$evidence/logs"
cp "$bundle/test_fault_probes.py" "$evidence/"
bash "$bundle/run-regressions.sh" "$source" "$evidence" "$python" targeted
bash "$bundle/run-regressions.sh" "$source" "$evidence" "$python" full
python3 "$bundle/manifests/verify-source.py" "$source" "$bundle/manifests/SOURCE.tsv"
```

The baseline reproduction selected `test_replacement_between_identity_check_and_mode_write` in `test_fault_probes.py` before applying INT-R03. Full tracebacks, post-fix logs and JUnit XML are included. Two legacy tests that deliberately removed a mode attribute to simulate a backend without one now rediscover the changed fixture before acquisition. Their restoration and replacement assertions were retained.

All verification used simulated hardware and temporary configuration. The accepted Jupiter profile and production services were left untouched. Independent review is pending.
