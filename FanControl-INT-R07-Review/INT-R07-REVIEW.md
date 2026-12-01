# INT-R07 watchdog RPM evidence

Original integration commit `c8135a71b77a73a00b5465ca8ce65f1a785920d4`. The working baseline is reviewed INT-R01 through INT-R06, including the INT-R01 follow-up.

The original probe submitted a new duty with incomplete convergence and zero RPM. The previous watchdog logic renewed because an RPM value existed and the mechanical stall grace had yet to expire. The corrected probe withheld renewal while preserving the accepted PWM command and existing settling behavior.

## Evidence and decisions

- An assigned tachometer must provide a fresh, finite positive RPM reading in the current control iteration. Unavailable, negative, nonfinite and stale feedback withhold renewal. A backend that cannot parse a reading can report it as unavailable. No hardware-specific minimum RPM is inferred.
- Fresh zero RPM can support renewal only when the output permits stopping, configuration allows it, the accepted zero PWM command has settled, and emergency cooling is inactive. This is evidence consistent with an intentional stop. A missing reading never qualifies as a stop.
- During acceleration or emergency cooling, zero RPM withholds renewal without immediately declaring a stall. Existing PWM convergence and mechanical stall grace still govern fault latching. A fan that starts rotating within the healthy lease window can renew on fresh positive feedback while PWM is still making acceptable progress.
- RPM age is measured conservatively from userspace read start with the existing per-output feedback timeout. At INT-R05's pre-write gates and post-write verification, RPM freshness is checked again. Stale evidence before submission blocks the write. Stale evidence after possible submission reports renewal uncertainty, retains the old local deadline and keeps recovery records.
- Per-output watchdog status identifies rotating, zero, permitted-stop, unavailable, invalid, stale or unmonitored evidence. For outputs without an assigned tachometer, the existing PWM-based renewal policy remains available and status explicitly identifies the absence of rotation evidence. This does not establish suitability for hardware acceptance.
- Existing output ownership, emergency demand, explicit limits, and watchdog restoration and acknowledgement still apply.

PWM command acceptance indicates that submission succeeded. Verified PWM convergence concerns duty readback and its measured progress. A fresh positive tachometer reading indicates reported rotation at the assigned sensor. It does not establish airflow, cooling effectiveness, or even the age of a value cached inside the driver. Physical acceptance still needs the approved sensor mapping, RPM minimums and independent temperature monitoring.

## Verification and reproduction

Deterministic fixtures exercised healthy rotation, unexpected zero, legitimate fan stop, invalid and missing readings, acceleration, persistent emergency stall, simulated expiry and verified firmware handback. The timing cases aged the tachometer observation during the iteration, during renewal preparation and after possible submission. Full logs and JUnit XML are in `logs/`.

Apply `INT-R07.patch` to the reviewed INT-R06 tree or apply `INT-R01-R07-cumulative.patch` to the original pinned commit. Both reconstruction paths matched all tracked file modes and hashes in the manifest.

Run unprivileged with pytest, PySide6, dasbus and PyGObject. The full suite uses private D-Bus local sockets.

```bash
mkdir -p "$evidence/logs"
cp "$bundle/test_fault_probes.py" "$evidence/"
bash "$bundle/run-regressions.sh" "$source" "$evidence" "$python" targeted
bash "$bundle/run-regressions.sh" "$source" "$evidence" "$python" full
python3 "$bundle/manifests/verify-source.py" "$source" "$bundle/manifests/SOURCE.tsv"
```

To reproduce the baseline failure, run the original `test_renewal_with_unverified_zero` selector on the reviewed INT-R06 tree. All runs used simulated hardware and temporary configuration files. The approved acceptance profile, kernel driver and production services were untouched.

## Retained for cumulative review

- INT-R04. Configuration rejected during an emergency can remain on disk. Verify restart behavior explicitly.
- INT-R05 and WP3-R03. The kernel ABI lacks atomic expiry-aware renewal. A write can reach the kernel late despite the final userspace check.
- INT-R06. A blocked calibration read can delay handback and emergency takeover. A hardware call holding the service lock can delay status replies.
