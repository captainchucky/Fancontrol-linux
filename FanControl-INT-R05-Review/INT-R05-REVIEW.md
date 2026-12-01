# INT-R05 watchdog renewal timing

Original integration commit `c8135a71b77a73a00b5465ca8ce65f1a785920d4`. Working baseline is the reviewed INT-R01 through INT-R04 cumulative patch, including the INT-R01 follow-up. This correction changes renewal timing and status. The driver, output restoration, profile and production configuration are unchanged.

The original probe reproduced a delay after the expected-timeout read. The simulated previous lease expired while the read was delayed, but the old application attempted another write. Its ledger was `[12, 12]`. The corrected code withheld that write and retained recovery records.

## Application guarantees

- Renewal is due at the midpoint of the conservative local lease interval. The existing quarter-lease reserve and control iteration timing budget remain in force. The application rechecks them after the expected-timeout read and again after verifying the pinned sysfs attribute, just before opening it for the write. Both gates consider suspend detection and current PWM and temperature evidence.
- After crossing the submission gate, the application requires the write and readback to complete within the old conservative deadline and the control iteration budget, with fresh feedback and without a detected suspend. It advances the local deadline only after those checks, using the last pre-write timestamp as its origin.
- If submission may have occurred but the result cannot be verified in time, the daemon preserves the old local deadline, faults the lease, marks `renewal_uncertain`, and withholds future renewal. Status does not report ownership on that fault, even when the configured timeout reads the expected value. If the submission gate rejects before the write, status reports the fault without labeling it an uncertain submission. Passive status also withholds ownership when the local timing window is no longer verifiable.
- Existing identity, manual ownership, output convergence, emergency acceptance and prior feedback gates remain in place. The configured timeout field describes a readback. PWM health describes a separate observation and does not establish watchdog ownership. Positive-duration session and output records remain after a timing fault, including across process restart. The in-memory uncertainty flag describes this daemon's attempt. After restart the existing unresolved-session fault covers the persisted records. Explicit acknowledgement still requires verified firmware modes, matching identity, and watchdog zero.

## Kernel timing guarantees and WP3-R03

The existing nct6687 `fan_control_watchdog` ABI is unchanged. The reviewed driver source snapshot, identified by the hash in `manifests/DRIVER-REFERENCE.sha256`, implements the sysfs read as a configured-duration read. In that snapshot, the write handler sets the duration and future deadline under the driver lock. It has no lease token or compare-and-renew operation with a caller-supplied expiration condition. The expiry work can run late, and the source retries failed restoration. This source inspection does not verify the actual installed Jupiter driver or its behavior.

Userspace cannot prevent descheduling, suspend, a blocked syscall or kernel lock contention after the last gate. A started write may reach the kernel too late or complete after the daemon reports uncertainty. A matching timeout read cannot establish the old lease was still valid at acceptance or when the driver applied the write. The local deadline is an application bound derived from successful submission timing. It is not a hard kernel deadline or a guaranteed firmware handback time.

WP3-R03 therefore remains a kernel-interface limitation. Watchdog-enabled hardware acceptance must account for that uncertainty and separately verify the actual expiry, cross-channel handback and independent abort path. Simulation results do not authorize any hardware stage.

## Validation

The deterministic tests cover on-time renewal, delayed loop execution, insufficient margin after a slow expected-value read, suspend before submission, slow writes and readback after submission, and suspend during submission. They verify that a possibly completed but unverified renewal never extends the local deadline, and exercise simulated expiry, firmware handback, persistent records and explicit acknowledgement. The emergency cooling and previously reviewed integration tests ran in the same suite.

For the initial corrected probe attempt, the final check was inside the bound write helper. The fixture ledger recorded entry into its write wrapper before that check and still reported a second submission. The final implementation also gates before entering that wrapper and retains the gate after identity verification. The intermediate log and XML are preserved.

## Reproduce

Apply `INT-R05.patch` to the reviewed INT-R04 tree or apply `INT-R01-R05-cumulative.patch` to the pinned commit. Both reconstructions matched the same source manifest. Run unprivileged with pytest, PySide6, dasbus and PyGObject. The full suite uses private D-Bus local sockets.

```bash
mkdir -p "$evidence/logs"
cp "$bundle/test_fault_probes.py" "$evidence/"
bash "$bundle/run-regressions.sh" "$source" "$evidence" "$python" targeted
bash "$bundle/run-regressions.sh" "$source" "$evidence" "$python" full
python3 "$bundle/manifests/verify-source.py" "$source" "$bundle/manifests/SOURCE.tsv"
```

To reproduce the baseline failure, select `test_late_renewal` from the included original probe file on the reviewed INT-R04 tree. All testing used simulated hardware and temporary configuration files.

## Retained INT-R04 observation

A configuration change rejected during an emergency may remain on disk. Subsequent restart behavior requires explicit verification in the final cumulative review. INT-R05 leaves this observation open.
