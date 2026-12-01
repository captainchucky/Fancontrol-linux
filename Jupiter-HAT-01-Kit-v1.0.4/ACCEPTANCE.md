# Supervised Jupiter acceptance

**Plan only. HAT-02 through HAT-09 each require explicit authorization.**
Run no physical command during HAT-01. No row automatically authorizes the
next. Initial physical actuator scope is PWM4 (previously observed as
bottom intake). Verify that assignment and readback path before proceeding.
PWM1 CPU fan and PWM2 pump remain in firmware, along with PWM3 SYS1, PWM5
front intake, PWM6/7 unused, and PWM8 rear exhaust. NVIDIA remains outside
candidate control throughout the initial phases.

## Backup and read-only preflight

Before physical activity, preserve the exact production Fedora RPM set,
including any NVIDIA supplement, original RPM files with hash/signature,
installed unit/drop-ins and state, saved config and backup, journal and boot
ID. Keep originals in place, with separate protected evidence copies. Record
driver revision/configuration and the verified operating constraints of
each output. A copied journal is evidence, not something to replay on a
changed registration or later boot. Read-only inspection should establish
that no unknown recovery record or another controller is present. Do not
delete a record to satisfy preflight. Check the production controller's
status before any approved actuator phase. Candidate staging does not change
service enablement or replace an RPM.

The following commands are for a future explicitly authorized operator. Use
the staged, verified interpreter and set `KIT`, `STAGE`, `PROFILE` and
`TEST_CONFIG` to separate approved paths. A test config must never be the
production path. Capture successful preflight evidence before proceeding. Once HAT-02 has
separate approval, inventory can run before the profile exists and while the
production service is running. The inventory reports raw observations,
including missing driver attributes, and leaves mappings and limits unverified.

```bash
"$PYTHON" "$KIT/jupiter_inventory.py" --sys-root /sys --physical-read-only
```

The inventory enumerates hwmon temperatures exposed through sysfs. It can
therefore have no NVIDIA temperature until a verified GPU profile is ready.
No output from inventory authorizes actuation.

```bash
"$PYTHON" "$KIT/jupiter_monitor.py" preflight \
  --sys-root /sys --physical-read-only --profile "$PROFILE"
PYTHONPATH="$STAGE" "$PYTHON" "$KIT/prepare_config.py" \
  --sys-root /sys --physical-read-only --profile "$PROFILE" \
  --output "$TEST_CONFIG" --idle-duty "$APPROVED_IDLE_DUTY"
PYTHONPATH="$STAGE" FANCONTROL_DISABLE=nvidia "$PYTHON" -m fancontrol.daemon \
  --audit-safety --config "$TEST_CONFIG"
```

Firmware preflight checks board and nct6687 identity, required signals and
freshness, thermal and RPM limits, firmware modes and a disarmed watchdog.
It records the observed raw PWM4 and whether it falls in the approved manual
envelope. Candidate configuration preparation also requires PWM4 to start
within that envelope. Confirm CPU 9950X3D, RTX 5070 Ti and approved board
identity independently of script output. Use authoritative physical limits,
confirm the observed headers, and document every missing or conflicting
item. The audit only reports candidate limits. It does not infer limits
from RPM, name or calibration, migrate an acoustic cap, or start recovery.
Review the generated config, approved physical profile, audit and hash with
the second operator. Do not proceed with a blank or implausible threshold.
Instrumentation must include a reliable independently verified GPU
temperature input. If unavailable, approval is blocked.

### GPU temperature and raw PWM limits

For NVIDIA driver monitoring, replace the profile's GPU temperature entry
with the keys `source` set to `nvidia-smi`, `uuid`, `pci_bus_id`,
`timeout_seconds`, and the signed `max_c`. Under separate HAT-02 approval,
independently record UUID and PCI location for the intended RTX 5070 Ti,
using its hardware inventory and the device's reported identity. Both must
match each query. A timeout must be positive, at most five seconds and
shorter than the approved sample age and sample gap. The collector runs
only a temperature and identity query using `/usr/bin/nvidia-smi`. It accepts
whole and fractional Celsius readings, preserves fractional values in
the evidence, and aborts at or above the signed ceiling. Missing,
malformed, nonfinite and out-of-range readings are unavailable. A
valid but old result reports `available: true`, `fresh: false`, and
aborts. Sample age starts before the query. Cached data inside the driver
may be older. If the driver or executable is unavailable, use an approved
sysfs source or block the phase. Keep candidate NVIDIA control disabled
with `FANCONTROL_DISABLE=nvidia`. [NVIDIA System Management Interface](https://docs.nvidia.com/deploy/nvidia-smi/index.html)

Approved PWM4 bounds are rounded inward to inclusive raw steps on the
0–255 scale, using the pinned candidate's normal and emergency safety
quantization. For example, a synthetic 25–50% window admits raw 64–127.
The renderer cross-checks both endpoints against the selected backend and
the candidate checks and manual-mode monitor enforce the same integer
range. Firmware preflight reports envelope membership as evidence and
rejects an empty raw interval. Record both approved
percentage limits and derived raw limits in the evidence.

### Exclusive-access evidence before candidate startup

Immediately before an independently approved actuator phase, while no
candidate is running, read the effective production service status,
look for known controller processes, check the exact production and
candidate journal paths, and confirm firmware ownership of all eight
channels with an unarmed watchdog. The gate also requires the current
PWM4 reading to fall within the approved manual envelope.

```bash
"$PYTHON" "$KIT/pre_actuation.py" --sys-root /sys --physical-read-only \
  --profile "$PROFILE" --production-journal "$PRODUCTION_JOURNAL" \
  --candidate-journal "$CANDIDATE_JOURNAL"
```

Confirm the effective production journal path from the installed service
and its configuration. The candidate path must equal the new separate
`FANCONTROL_STATE`. An absent file at a confirmed path or an empty JSON
object passes the journal check. Any entries, invalid contents, or an
unreadable state block. Preserve records for engineering review. An
active or unknown service, a recognized candidate/controller process,
unreadable visible process arguments, or manual mode/armed watchdog also
blocks. The check deliberately refuses a previously started candidate.
Review the chosen configuration and invoke the candidate only after the
gate passes and the operator has authorized that phase.

These observations are snapshots. They cannot detect every private,
renamed, short-lived or out-of-namespace writer, prove that no writer
starts later, or reserve sysfs. The operator must separately confirm
control of other access paths and repeat checks after any interruption
or change. The gate performs no service or permission changes.

For any later authorized actuator run, isolate the private D-Bus session,
the staged interpreter, configuration and a new empty candidate
`FANCONTROL_STATE` path. Confirm production control is stopped and the
candidate is the sole writer, under the operator's approved access
mechanism. Do not change permissions, services, kernel options or package
state as an improvised workaround. The daemon invocation always includes
`--session --config "$TEST_CONFIG" --disable-calibration`, with
`FANCONTROL_DISABLE=nvidia`. Master switch stays false until a separately
approved supervised actuation. Initial watchdog duration stays zero.

Start the read-only monitor before the candidate can write. Use the signed
profile and an approved phase. Do not leave gaps in independent monitoring
when switching status checks or planned transition modes.

```bash
"$PYTHON" "$KIT/supervise_monitor.py" --sys-root /sys \
  --physical-read-only --profile "$PROFILE" --phase firmware
```

Run supervision in the foreground with stderr attached to a visible
terminal or separately drained alarm pipe. Keep stdout drained as an
evidence stream. Do not combine the two streams or redirect stderr to
a file. Confirm the alarm is observable before relying on supervision.
Treat a nonzero supervisor exit as an abort even if the text is missing.

The monitor has five seconds to report readiness. This startup allowance
covers process initialization before sampling and does not authorize
actuation. Wait for the first healthy sample before proceeding. The
signed sample gap applies from readiness to the first sample and between
subsequent samples. The original signed sensor age limits still apply.
The supervisor uses Linux elapsed boot time, which includes suspend, and
rejects late delivery even when a healthy frame arrived in the pipe while
the supervisor was descheduled. After a gap, re-establish supervision and
obtain operator approval before resuming. Log the cause and preserve
partial evidence.

The supervisor prints an unmistakable abort with exit 3 on a failed
sample, missed deadline, unexpected exit or blocked evidence output.
Evidence forwarding runs outside the deadline loop. A blocked evidence
stream can trigger an abort and its final frame may be missing. Stderr
notification is best effort and nonblocking. If the alarm pipe is
also full or unavailable, exit 3 is the remaining signal. An operator or
separate observer must watch the supervisor process and the evidence
stream. A descheduled or kernel-blocked supervisor cannot notify until
it runs again. The supervisor may terminate its own read-only monitor
after an alarm, though a kernel-blocked read can remain pending.

Keep a second independent shutdown operator and an abort path independent
of D-Bus, FanControl and the watchdog. On alarm, the operator invokes the
approved handback and rollback procedure. The supervisor makes no actuator
or phase decision.

## Explicit aborts

Stop on a signed temperature ceiling, fast rise that threatens it, pump or
required-fan RPM below its approved minimum, missing required sensor or
threshold, excessive sample age or monitor gap, loss of independent
monitor, out-of-range PWM4 readback, unexpected mode/watchdog value, or a
write on an unselected output. An unresolved record, ownership or journal
error, command rejection, failed verification, or divergence past the
signed response window also aborts. An expected transition or fault must
be specifically authorized in the test row to be treated as expected.
Remove optional load. Request control disable and verify handback if safe.
If response, ownership, pump operation or cooling is uncertain, use the
approved independent safe shutdown procedure. Do not wait for a lease to
expire while cooling is uncertain. Evidence collection must not delay
safe action.

## Approve and perform one phase at a time

| Phase | Preparation or execution | Pass evidence |
| --- | --- | --- |
| HAT-01 | Unprivileged pinned build, fake hwmon and private D-Bus rehearsal. | Build hash, negative preflight, calibration refusal, fake PWM4-only change, abort, verified handback and isolated rollback. |
| HAT-02 | Authorized physical read-only preflight and firmware idle soak. | Verified mapping and limits, trusted independent monitor, acceptable temperatures/RPM, firmware modes, watchdog zero. No candidate control. |
| HAT-03 | Authorize a single bounded PWM4 command at idle and a second approved change. | Command, measured convergence and RPM agree within signed limits. Unselected outputs remain in firmware. |
| HAT-04 | At safe idle use a temporary reviewed critical threshold below a stable participating reading to trigger emergency. Raise the test threshold above that reading plus hysteresis to recover. | No deliberate heating. Safety command bounded by approved PWM4 limits, then fresh recovery dwell and gradual reduction. Independent abort thresholds remain untouched. |
| HAT-05 | Return PWM4 to verified original firmware mode and observe adequate cooling through the approved soak. | Successful mode handback and independent temperature/RPM adequacy. Mode alone is insufficient. |
| HAT-06 | Separately authorize native watchdog arming and healthy renewal on this single output after successful HAT-05. | Zero verified before arming. Healthy renewal independent of PWM write deduplication. Disarm follows verified restoration. |
| HAT-07 | Separately authorize expiry/restart demonstration at safe idle, with independent abort path. | Verified kernel restoration and adequate cooling, persistent latch, no blind takeover and explicit recovery. |
| HAT-08 | Separately approve expanded scope and verified per-output bounds. | Shared lease covers selected outputs and preserves all other ownership. |
| HAT-09 | Separately approve supervised ordinary load only after preceding gates and effectiveness of handback. | Signed limits hold under independent monitoring. No deliberate overheating. |

Do not simulate temperature in a physical control loop. Fake sensor
failures and emergency stimuli are confined to fully fake hwmon. A lowered
test threshold with real, validated readings can activate emergency without
raising component temperature. This requires explicit review of the affected
scope and bounds. Temporary thresholds do not change monitoring ceilings.

## Verified handback and rollback

Before stopping a test run while readings are safe, issue master disable
on its private bus and check the result. Independently verify all eight
enable modes against the documented baseline, required fan/pump RPM,
temperatures and unchanged unselected settings. Original automatic mode
does not require matching former manual raw PWM. If using a watchdog,
confirm configured timeout zero after verified handback. In an authorized
expiry test a nonzero value may mean kernel retries remain, and is never
proof of time left. Mark the handback unsuccessful if any value is
uncertain. On an unsafe result follow the independent safe shutdown path.

Stop the staged daemon and retain its logs and separate journal. Recheck
firmware cooling through the approved soak. If clean, only the staged
source/config was used and no RPM rollback transaction is needed. Restore
only the previously documented production operating state if separately
authorized. Verify installed RPM identity, production config, journal,
unit/drop-ins and prior service state against the backup. If another
approved trial replaced packages, use the stored signed original RPM set
and reviewed rollback transaction, accounting for scriptlet restarts.
Do not feed an unresolved candidate journal into an older daemon. Preserve
unexplained records and obtain verified recovery with the original
registration. Never clear a fault merely to continue.

After the case, capture read-only post-checks, independent samples,
daemon/watchdog decisions, mode changes, adverse events, config hashes,
package identity and handback/rollback result. The acceptance evidence
sheet is in this kit. Retain identifying logs and production data locally.
