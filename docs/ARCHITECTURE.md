# Architecture

## The shape of it

```
fancontrol-gui  ──D-Bus──►  fancontrold  ──►  /sys/class/hwmon/*/pwm*
   (your user)      │         (root)      └►  NVML (libnvidia-ml.so.1)
                    │
   fanctl ──────────┘
```

Writing a PWM value needs root, and fan control has to keep working when no
one is logged in, so the loop lives in a daemon and the window is a client.
That is also how FanControl on Windows is put together: a service plus a
window.

## Modules

| Module | What it owns |
|---|---|
| `core/models.py` | The configuration: curves, controls, settings, and validation |
| `core/curves.py` | Turning sensor readings into a percentage, with per-curve state |
| `core/engine.py` | One tick of the control loop, and everything that makes it safe |
| `core/config.py` | Reading and writing the configuration file, and bootstrapping one |
| `hw/base.py` | The `TempSensor` / `FanSensor` / `PwmOutput` interfaces |
| `hw/hwmon.py` | The sysfs backend |
| `hw/nvidia.py`, `hw/nvml.py` | NVIDIA, through a ctypes binding to NVML |

NVIDIA fan control goes through NVML rather than the NV-CONTROL X extension
that `nvidia-settings` uses. NV-CONTROL needs a running X server and the
`Coolbits` X driver option, neither of which exists on a Wayland desktop or on
a machine with no display at all; NVML talks to `/dev/nvidiactl` directly and
needs neither. The practical consequence is that `Coolbits` has no bearing on
whether this program can drive a GPU fan - what matters is the driver version,
and CAP_SYS_ADMIN, which the driver checks on the ioctls that set a speed.
| `hw/registry.py` | Aggregates the backends into one lookup table |
| `hw/simulator.py` | A fake hwmon tree that responds to PWM writes |
| `importer/fancontrol_json.py` | Reading FanControl's `userConfig.json`, whichever of its schemas it uses |
| `importer/mapping.py` | Pointing Windows identifiers at Linux hardware |
| `daemon/service.py` | The daemon's logic, with no transport attached |
| `daemon/dbus_service.py` | The same methods, published on D-Bus |
| `gui/` | The window |

`daemon/service.py` deliberately knows nothing about D-Bus. That is what lets
the test-suite drive it directly, and what lets `fanctl --local` and
`fancontrol-gui --local` run the whole stack in one process.

## Identifiers

A saved configuration refers to hardware by string id, so those strings have to
survive a reboot.

```
hwmon:<device-key>:<channel>     hwmon:nct6798-platform-nct6775.656:temp2
nvidia:<uuid>:<channel>          nvidia:GPU-1a2b3c4d-...:pwm0
```

The `hwmonN` number is **not** part of the id: the kernel hands those out in
probe order and they move between boots. The device key is built from the chip
name plus the directory that names the underlying device (a platform device
such as `nct6775.656`, or a PCI address). NVIDIA GPUs use the UUID NVML
reports, so a card keeps its id even if the PCI enumeration order changes.

Channels keep the kernel's own names — `temp2`, `fan1`, `pwm3` — because that
is what a user comparing against `sensors` output will see.

## The control loop

One `ControlEngine.tick()`:

1. Read every temperature and every tachometer.
2. Evaluate the curves in dependency order, so a mix curve always sees its
   inputs. Sync curves read the *previous* tick's applied values, which is what
   breaks the otherwise circular dependency between a control and a curve that
   follows it.
3. A control with a firmware threshold (`firmware_below`) whose sensor reads
   below it is handed back to the firmware for this tick and skipped - for a
   GPU that restores the driver's own curve, which stops the fans at idle.
   It is taken back at the threshold and handed over again only a few degrees
   below it, and always taken back if the sensor cannot be read or anything is
   critical.
4. Apply emergency cooling policy when required. On ordinary ticks shape the curve's number into the value
   actually written:
   * add the offset, apply the floor (stop the fan only if that was asked for),
     clamp to the maximum;
   * if the fan was stopped, hold `start_percent` briefly so it actually starts
     turning;
   * limit how fast the value may change, unless we are mid spin-up.
5. Write it, then check whether the tachometer agrees that the fan is moving.

### PWM submission and convergence

The engine keeps the requested value, the shaped value, the last accepted
backend command and independent hardware readback. JSON keeps the existing
`applied_percent` and `hardware_percent` fields. The former is the accepted
shaped value and the latter is the pre-command hardware sample. Additive
`shaped_percent`, `commanded_percent` and `health` fields expose the actual
normalized command, latest sample, monotonic times, mismatch, retry count
and reason. The CLI shows command and hardware columns and the GUI adds
settling notes and a PWM tooltip.

Hwmon normalizes commands to raw 0–255. It preserves deduplication, checks
identity and manual mode before reuse, and submits on entry to safety even
if its target matches a previous normal command. NVIDIA keeps its existing
submission and recovery behavior and reports convergence as unsupported.
A successful write is evidence of acceptance. Measured PWM is separate.

`settings.settling` supplies global defaults and `settings.settling_overrides`
maps output IDs to policy overrides. Both may be omitted. Tunables and defaults:

| Key | Default |
| --- | ---: |
| `rise_percent_per_second` / `fall_percent_per_second` | 1 / 1 |
| `tolerance_raw` | 1 |
| `minimum_seconds` / `maximum_seconds` | 4 / 60 |
| `no_progress_seconds` / `safety_no_progress_seconds` | 12 / 5 |
| `feedback_timeout_seconds` | 3 |
| `retry_limit` / `retry_interval_seconds` | 2 / 5 |

The deadline derives from the measured PWM gap and selected directional rate
plus a base interval. An unresolved episode has a fixed ceiling from the first mismatch, or
from command acceptance when the initial observation is delayed. Retargeting
can extend the adaptive deadline only within that ceiling. It does not reset
the no-progress timer. A continuously varying target can remain healthy past
the ceiling while recent, meaningful hardware movement aligns with changes
in the command and readback remains within the tracking band
(`max(4, 3 * tolerance_raw + 1)` raw counts). This evidence expires at the
applicable no-progress interval and never extends the original deadline.
A stationary or out-of-band sample cannot sustain tracking. Meaningful movement must exceed the configured noise band. Moving
away, stalling, hitting the deadline, or prolonged missing feedback
marks the episode unhealthy. A short read failure can use recent feedback,
but surfaces as unavailable. The freshness limit also applies when there
has been no new observation. A first accepted command starts its own feedback
allowance, and observations before that command are ignored. It must receive
valid feedback before it can be healthy. Samples are timestamped at the
start of a read, so a blocked read does not make old data look recent.
Status queries recalculate freshness without sampling or writing hardware.

The engine reports configuration warnings in logs and `settling_warnings`
when the polling interval or the estimated travel of a meaningful raw step
can outlast the configured feedback or no-progress window. Warnings use both
directional rates and account for quantization and tolerance. Values remain
as configured.

An unchanged failed transition has a bounded reassertion budget. Each
corrective attempt consumes one slot. A rejected reassertion can retry on
the next eligible tick within that budget. The cooldown starts only after a
successful corrective write returns. Rejected initial submissions are
immediately retryable outside the corrective budget. New targets
and safety entry are still submitted. Neither submission nor reassertion
clears the episode. Recovery needs measured movement into tolerance or
a stable matching result. After retargeting, unchanged readback must
remain matched to the same raw target for the no-progress interval so a
target sweeping past a stuck sample cannot clear the fault.

RPM is supplementary. PWM convergence does not depend on RPM. For hwmon,
the existing tachometer stall debounce runs only when PWM is settled.
An intentional zero duty or missing tachometer reading does not produce
a mechanical stall alert. Driver-cached values can obscure physical
behavior. The model does not prove cooling or replace calibration.

### What happens when things go wrong

| Situation | What the daemon does |
|---|---|
| A curve's sensor cannot be read | That control goes to `failsafe_percent` (100% by default) and the reason is reported |
| A sensor reads something implausible (below −50 °C or above 200 °C) | Treated as unreadable, as above |
| A temperature dependency of an enabled control reaches `critical_temperature` | Enabled, available controls request emergency cooling within explicit and backend limits |
| A control's output has disappeared | Reported; nothing is written |
| A fan reads 0 rpm while being driven | Flagged as stalled after five ticks |
| The daemon is stopped | Held outputs are restored to their saved settings when `restore_on_exit` is enabled |
| The daemon is killed with SIGKILL | The next start tries to restore outputs recorded in `/run/fancontrold/acquired.json` before running the control loop |

### Output ownership and recovery

The service saves the original state by atomic replacement before acquiring an
output. It serializes access to the journal with an advisory lock. Session-mode
and unprivileged local runs default to a journal next to their configuration.
`FANCONTROL_STATE` overrides the location. Keep the journal on the same boot as
the hardware state it records.

For hwmon, acquisition verifies manual mode and restoration verifies the saved
mode. When the original mode was manual or no enable attribute exists,
restoration also waits briefly for the original raw PWM. Slow hardware can
exceed the one-second wait per output. Shutdown limits the total software
polling budget to six seconds. Accepted manual restoration targets use a
separate convergence episode and reassertion budget. Restoration still requires
an exact raw match and retains its journal record until verification and
successful record removal. Failed initial writes remain immediately retryable.
Restoring a firmware mode verifies the mode without requiring PWM convergence.
Driver calls can block independently. NVIDIA
uses policy and manual target readback when the driver exposes it. Older drivers
without policy readback retain NVML's default-fan restoration behavior.

Hwmon checks attribute identity again after writing the journal and before
changing the mode or duty. A driver rebind or sysfs topology change can still
race the identity check and the subsequent write. NVIDIA verifies manual
policy during acquisition when supported. If the mode setter fails, the first
accepted speed command can establish manual mode and is followed by verification.
On a driver without policy readback, accepted commands are logged as unverified.
A failed verification leaves restoration pending and blocks further commands.

Non-D-Bus SIGHUP only requests a reload. The control loop applies the request
between iterations. Ordinary restoration exceptions are recorded per output
while the remaining outputs are attempted.

The journal file is synced before replacement. Its parent directory is not
synced, so the same-boot process-crash recovery design does not guarantee
durability across power loss.

A failed restore remains in the journal and appears in `ownership_errors` in
status JSON. Missing devices, old hwmon records without attribute identity, and
records whose identity cannot be matched require review. Rescan retries pending
recovery against the new inventory. A failed takeover or restore blocks new
commands to that output while restoration is pending. With
`restore_on_exit=false`, healthy outputs are intentionally retained and their
records remain available for recovery at the next startup.

The failsafe is deliberately *high*. A fan running faster than it needs to is
noisy; a fan that stopped because a sensor went away is a dead chip.

## Emergency cooling

Critical cooling applies to enabled controls. Its temperature scope is the
dependencies of enabled controls, including referenced curves and temperature
sensors used for firmware delegation. Disabled and unconfigured outputs are
untouched. Failure of a dependency, curve evaluation or firmware gate sensor
triggers failsafe only on the affected control. A manual override cannot hide
a temperature failure. The daemon rejects duplicate enabled controls aimed
at one output and leaves a disabled alias unable to release the active owner.

The existing critical threshold and failsafe setting still supply the desired
targets. On emergency entry FanControl bypasses normal max/min, offset,
stop, kick, and slew shaping. A zero failsafe value requests full cooling
within safety limits. The accepted duty and entry readback are a floor when
they are higher than the failsafe request, subject to the genuine range.
If a cap was used to protect a pump or another restricted output, encode it
with explicit `safety_min_percent` and `safety_max_percent` on that control.
These are hard limits in both normal and safety operation. Values are
quantized inward to the backend range. NVML min/max queries narrow safety
commands where the driver supports them. Hwmon has no generic physical
pump rating, and a channel name or calibration is insufficient to infer it.

Temperature evidence is rejected when missing, invalid or more than
`temperature_timeout_seconds` old (default 3). Drivers without an age
interface are timestamped when the read starts. Repeated numerically
identical values cannot prove a cached driver reading is stale.
Critical triggers must stay below the threshold less `emergency_hysteresis`
(default 3 °C) for `emergency_recovery_seconds` (default 5 s). Losing a
triggering sensor holds critical demand. Failsafe also needs uninterrupted
valid input through the dwell. Dwell advances with fresh sample timestamps.
Missing or invalid input, a sampling gap above the smaller of the sensor
timeout and 1.5 control intervals, or detected suspend interrupts the dwell.
Reload and rescan reset the recovery evidence without clearing the trigger. After clearance, ordinary shaping comes
back with a downward limit of `emergency_step_down` (default 10 percentage
points each second), or a slower configured normal step down. Each tick
credits at most one second. Normal handoff waits until recovery completes.

The first safety submission is immediate. Sustained commands retain WP2
deduplication while feedback remains acceptable. A genuinely different
emergency target gets a bounded settling episode on entry when preceding
feedback was healthy. An existing failed episode is retained. Watchdogs
check whether the constrained safety command was accepted and whether its
hardware response remains healthy. An explicitly limited target can renew
while progressing. A rejected target or unhealthy feedback withholds
renewal. Three consecutive failed submissions, exhausted corrective
retries, unresolved ownership, or sustained zero RPM after PWM convergence
latch a fault. Emergency RPM checks allow three seconds after convergence
plus the existing consecutive-sample debounce.

A protected device latches and leaves restoration to its kernel watchdog.
For an unprotected output the service persists a same-boot safety intent,
including device identity, before the first emergency write. It promotes the
intent to a fault with its reason before fallback. If that update fails, the
previous intent still prevents reacquisition. If the initial intent cannot
be saved, emergency mutation is blocked. A clean return to settled ordinary
control retires a live intent. Restart with any unresolved intent or fault
blocks acquisition and preserves linked recovery records. Startup performs
no automatic hardware writes for those records.

A running unprotected controller can attempt one verified handback if the
original mode was known automatic. Verified firmware mode alone does not
establish adequate cooling. If the original mode or handback is uncertain,
keep the record and use supervised hardware recovery. After ensuring cooling
is safe, use the stopped daemon's `--acknowledge-safety OUTPUT` with the same
journal and a saved configuration with control disabled. It verifies the
same boot and device registration, current automatic mode/policy, linked WP1
records and absence of an unresolved or foreign watchdog lease. The command
only updates the selected journal entries. A disappeared/replaced device,
unknown original policy or unavailable verification requires operator review.
Resolve any separate WP3 marker first. Data loss, reboot on a volatile
journal, and failures before the first intent reaches disk have no durable
fault guarantee.

Use `fancontrold --audit-safety --config CONFIG` to report the ordinary limits
that may be bypassed, the explicit safety limits and known backend limits.
It discovers hardware for read-only limit queries and leaves configuration
and recovery state untouched. Unavailable physical limits require
independent verification before deployment. No limits are inferred from
names, RPM, or calibration, and the audit makes no migration.

Protected calibration remains disabled. An emergency cancels an unprotected
calibration worker. The control stays paused until the worker finishes
handback under the service lock, so the engine cannot acquire while that
worker can still submit. A blocked driver or tachometer call can delay
cancellation. Use `--disable-calibration` during all initial acceptance
runs to refuse calibration for that invocation.

## Optional kernel watchdog

Set `settings.watchdog_seconds` to opt in. The default `0` leaves kernel
watchdog protection disabled. FanControl recognizes `fan_control_watchdog`
only on hwmon names covered by the verified out-of-tree nct6687 driver
(`nct6683`, `nct6686`, `nct6687`). Each recognized hwmon device gets one
shared lease. Other backends, including NVIDIA, retain their usual behavior.

The exact driver revision, [nct6687d 3e48610](https://github.com/Fred78290/nct6687d/blob/3e48610/nct6687.c#L1108),
returns the configured duration, including while expiry restoration is being
retried. A positive write starts a new deadline. Writing zero cancels work
without restoring the fans. Driver expiry restores saved targets and modes
for the whole device, retrying failed channels every second. Suspend
cancels the worker and resume schedules it against the previous jiffies
deadline, which excludes system sleep.

Opt in only when FanControl is the sole controller of the device. It
requires zero watchdog readback, automatic mode (2) on all exposed outputs
before arming, and a matching device identity. It records a device session
before arming and an output's original settings before manual acquisition.
Recognized devices also record a session before opt-out manual control.
That lets an observed foreign lease remain latched across restart even if
the journal becomes unwritable after acquisition.
The sysfs interface has no ownership token or compare-and-swap. Checks and
FanControl's journal lock cannot rule out an external writer racing the
daemon or refreshing the same duration.

FanControl accepts 10–300 seconds, with duration greater than four control
intervals. It considers renewal after half the lease, reserves the last
quarter against late sysfs operations, and withholds renewal if an
iteration takes longer than a quarter of the lease. For example, at a
one-second update interval a 30-second lease targets renewal from 15 seconds
and leaves a 7.5-second reserve. A healthy iteration completes under this
budget, verifies device and manual ownership, and returns accepted or
deduplicated commands whose feedback is healthy under the bounded settling
policy. Renewal checks the current backend health again and requires a
new PWM observation from this iteration, even for an unchanged command. It
also requires readable tachometers where assigned and no detected stall. A progressing transition can renew. Persistent divergence or missing
feedback blocks renewals and can lead to the existing watchdog latch. Critical temperature or a temperature
evaluation error permits renewal only if the positive bounded safety
target was accepted and the settling checks remain healthy. Software
restriction by ordinary shaping is bypassed. Explicit limits and backend
constraints remain in force. The absence of
feedback or successful writes does not start an independent heartbeat.

Expiry, lost or ambiguous ownership, renewal failure, or detected
suspend/resume latches a device fault. The daemon stops manipulating its
channels and lets the driver restore them. An unchanged boot-time offset
is required while leased, with a one-second tolerance for clock sampling;
shorter sleeps may pass ordinary mode and lease checks. Restart with an
unresolved device session also latches the fault. Status reports configured
duration, daemon ownership, degraded health and latch reason under
`watchdogs`. A nonzero duration alone cannot prove the lease is live or
ours. Device removal/replacement leaves recovery records in place.

Shutdown, disabling control, and configuration or inventory changes
restore outputs under the existing lease before disarm. Outputs with a watchdog session, including opt-out sessions on recognized
devices, are restored at shutdown even with `restore_on_exit=false`. Failed or
unverified handback keeps the watchdog armed for kernel recovery. Pause
before changing a live lease duration. Calibration of protected outputs is
blocked until calibration can meet the lease-health requirements.

After a fault, an operator must confirm exclusive access, independently
verify firmware handback, and disable control in the configuration. With
the daemon stopped, run `fancontrold --acknowledge-watchdog DEVICE` using
the same configuration and journal. Use the `watchdog:...` key from status.
The command takes the journal lock and discovers hardware without starting
normal daemon recovery or shutting down active outputs. It requires the same
device and channel registration, configured duration zero, verified saved
firmware modes, and matching recovery records. It performs no hardware
writes and reports any unrelated records it preserves. Newly written
sessions include identities for all registered channel attributes. Older
sessions verify the watchdog attribute identity and channel list plus any
available per-output identity records. Control must be explicitly enabled
later. Unmatched hardware or an opt-out session that began in manual mode
requires separate operator review.

## D-Bus interface

Bus name `org.fancontrol.Daemon`, path `/org/fancontrol/Daemon`, interface
`org.fancontrol.Daemon1`.

| Member | Signature | What it does |
|---|---|---|
| `GetVersion` | `() → s` | |
| `GetInventory` | `() → s` | Every sensor and control found, as JSON |
| `GetStatus` | `() → s` | The most recent tick, as JSON |
| `GetConfig` | `() → s` | The active configuration, as JSON |
| `SetConfig` | `(s) → s` | Validate, apply and save |
| `SaveConfig` | `() → s` | |
| `ReloadConfig` | `() → s` | Re-read the file from disk |
| `Rescan` | `() → s` | Enumerate the hardware again |
| `SetOverride` | `(sd) → s` | Drive a control by hand; a negative percentage clears it |
| `SetControlEnabled` | `(b) → s` | The master switch |
| `Calibrate` | `(s) → s` | Measure a fan's start and stop points |
| `ImportFanControl` | `(ss) → s` | Convert a Windows config and propose a mapping |
| `ApplyImport` | `(ssb) → s` | Apply it once the mapping is confirmed |
| `StatusChanged` | signal `(s)` | Emitted once per tick |

Anything nested crosses the bus as a JSON string. Fan configurations are deeply
nested and gain fields as curve types grow; a JSON payload keeps the signature
stable instead of forcing a new D-Bus type every time.

Access is decided by the bus policy in
`data/dbus/org.fancontrol.Daemon.conf`: the four `Get*` methods are open to
every local user, and everything else is restricted to the administrators'
group - `wheel`, `sudo` or `admin`. The file grants all three; `install.sh`
removes the blocks for groups the machine does not have.

## Running as a service

The unit sandboxes the daemon tightly (`ProtectSystem=strict`, a system call
filter, no capabilities at all), because writing a PWM file needs none of
that. Two things had to be learned the hard way on real hardware:

* **SELinux decides the daemon's domain by the file systemd executes.** The
  venv's console script is labelled `lib_t`, which has no transition, so a
  unit that ran it left the daemon in `init_t` - and from there the policy
  keeps it away from `/dev/nvidia*`. NVML reported "no permission" however much
  of the sandbox was relaxed. The unit therefore runs the venv's interpreter,
  which resolves to `/usr/bin/python3` (`bin_t`) and lands in
  `unconfined_service_t`. `fanctl doctor` reports the domain.
* **The NVIDIA driver checks capabilities before setting a fan speed.** With
  none, `nvmlDeviceSetFanSpeed_v2` refuses even root. Machines with an NVIDIA
  card get a one-line drop-in restoring the capability set; measured with
  `tools/nvidia-diagnose.sh`, it is the only one of the unit's settings that
  gets in the way.

## Importing a Windows configuration

FanControl's file format has changed across releases, so the importer does not
parse against a schema. It walks the whole document and recognises objects by
what they carry: something with `Points` and a temperature source is a graph
curve wherever it sits.

Telling a control from a sensor reference is the part that needs care. A
`PairedFanSensor` reference, an entry in `FanSensors` and a real control all
carry an identifier, and treating every identifier as a fan produced three
phantom controls per real one. A control is therefore recognised by `/control/`
in its identifier, or by a field only a control has (`SelectedStart`,
`ManualControl`, `Calibration`, and the rest of `CONTROL_MARKERS`).

Mapping the identifiers onto Linux hardware is scored rather than decided.
Something is applied automatically only when it is both confident and clearly
ahead of the runner-up, and two identifiers are never pointed at the same Linux
sensor: they were separate things on Windows, so at most one of them can be
right. Everything else goes to the user with a ranked list.

## Testing

```bash
python3 -m venv --system-site-packages .venv
.venv/bin/pip install -e '.[dev,gui,daemon]'
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest
```

GitHub Actions runs the suite on Ubuntu and Fedora for every push, and
`tools/test-install-in-containers.sh` runs `install.sh --program-only` in clean
Fedora, Ubuntu, Debian, Arch and openSUSE containers.

No real hardware is involved:

* `hw/simulator.py` writes a directory that looks exactly like
  `/sys/class/hwmon` and then models a plausible thermal system — each PWM
  drives a fan, each fan cools a zone, each zone heats up under load. The hwmon
  backend is pointed at it with `FANCONTROL_HWMON_ROOT`.
* The engine tests include an end-to-end one that starts the simulated machine
  at 85 °C, runs 200 ticks of the real control loop, and asserts the
  temperature came down.
* The GUI tests run under Qt's offscreen platform.
* `test_dbus_interface.py` asserts the introspection XML dasbus generates,
  which catches signature mistakes that would otherwise only surface when the
  daemon tries to register on the bus.
* `test_daemon_lifecycle.py` runs the daemon as a real process on a private
  session bus: it must publish itself, take a fan over, exit promptly on
  SIGTERM, hand the fan back - and, after a SIGKILL, have the next start hand
  it back instead.

What the simulator cannot show is timing on real fans. Real fans take seconds
to change speed and it87 caches readings for 1.5 s, which is why calibration
waits for a fan to settle rather than pausing for a fixed time.
