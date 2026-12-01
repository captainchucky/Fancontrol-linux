# Jupiter hardware acceptance kit 1.0.3

**Authorized execution in this checkpoint is HAT-01 against fake hardware only.**
No physical measurements or live access are represented by this kit or its
evidence. Each physical phase requires explicit separate approval before it
runs. The physical profile deliberately lacks approved thresholds and sensor
paths. Keep the original installed package, daemon, settings, recovery state,
permissions, driver settings, Secure Boot and SELinux intact.

## Candidate and isolated staging

The candidate is a reproducible Python application source payload, built
from local Git commit `c8135a71b77a73a00b5465ca8ce65f1a785920d4`.
See the candidate metadata and SHA-256 file in `artifacts/`, and runtime and
build requirements in `DEPENDENCIES.json`. The source artifact is included,
so the kit can be staged without a Git checkout. It contains no runtime
environment, private diagnostics, production configuration or package files.
The build does not use the checkout's untracked files, network, RPM build
or package manager. Staging means extracting Python source into a new
unprivileged path and selecting it using a supplied interpreter. It leaves
the system RPM and installed modules untouched.

Run these commands from an unpacked kit. Start from a pre-provisioned
interpreter that can import dasbus and the matching PyGObject/GLib bindings.

```bash
KIT="$(pwd)"
PYTHON=/path/to/approved/python3
(cd "$KIT" && sha256sum -c KIT-SHA256SUMS)
(cd "$KIT/artifacts" && sha256sum -c SHA256SUMS)
STAGE="$(mktemp -d)"
tar -xzf "$KIT/artifacts/fancontrol-c8135a7-source.tar.gz" -C "$STAGE"
cd "$STAGE"
PYTHONPATH="$STAGE" "$PYTHON" -c 'import fancontrol; print(fancontrol.__file__)'
PYTHONPATH="$STAGE" dbus-run-session -- "$PYTHON" "$KIT/rehearse.py" \
  --evidence "$KIT/hardware-free-run"
```

The printed Python module path must be under the stage. Do not use
`fanctl --local`; it bypasses the daemon path under test. The rehearsal
creates its own fake tree, uses a new config and journal, disables NVIDIA
and calibration, checks the private bus is free, and drives only fake PWM4.
It has no option for a physical target. Individual monitor/configuration
commands require an explicit real-sysfs read-only flag for future use.
This flag does not authorize execution.

For a repeat build from a local commit object repository, run as a regular
user with a fresh output directory:

```bash
python3 build_candidate.py --repo /path/to/Fancontrol-linux --out /path/to/new-build-directory
```

## Profiles and guardrails

Use a separately signed copy of `profile.template.json` for a physical
phase. Fill every required path and threshold. Explicitly verify the board,
CPU, GPU, header map, true physical PWM4 range and driver configuration
before setting the confirmations. The script checks the board and nct6687
names. It does not infer physical header identity, a GPU sensor, a pump
limit or whether brute force is enabled. Verify the latter from approved
driver/configuration evidence and the kernel's reported active setup.
A driver parameter can be unavailable through sysfs. Do not guess from
that absence or change driver options for a phase.

All paths are relative to the explicit sysfs tree. Temperatures must be
millidegree Celsius inputs. Required temperature thresholds and RPM
minima are supplied by the hardware owner. CPU, GPU, board, CPU fan,
pump, and PWM4 tachometer inputs are mandatory. Add extra board sensors and
required fan minima as appropriate. GPU temperature must come from an operator-verified sysfs input or the
optional identity-bound NVIDIA query described in [Acceptance and rollback](ACCEPTANCE.md).
Both sources fail preflight when required feedback is unavailable or stale.
All eight PWM attributes and modes and the watchdog setting are mandatory.
All exposed board tachometers are logged, including optional or absent
header slots. Optional zero readings for unused channels are valid.
A missing required signal, threshold, or acknowledgement blocks preflight.

The template candidate is intentionally disabled and has an unresolved
ID. `prepare_config.py` generates a runnable **but master-disabled**
configuration only after successful candidate preflight, including a
starting PWM4 value within the approved manual envelope. It derives the actual
candidate ID for the verified PWM4 sysfs path, attaches the verified CPU
temperature and test-fan tachometer, rejects duties outside the signed
range, and writes a new config file outside sysfs. The explicit physical
PWM4 range is configured as hard safety limits. Other outputs are absent
from the candidate config. Even after the file is prepared, keep NVIDIA
excluded with `FANCONTROL_DISABLE=nvidia` and pass
`--disable-calibration` for the whole invocation. HAT-01's
`sample-rendered-FAKE-ONLY.json` is an example of structure and synthetic
values. Never copy it to physical hardware.

The independent monitor emits JSONL UTC timestamps, monotonic elapsed
time, the start time and age of each read, availability, values, and
blocking reasons. Firmware preflight records raw PWM4 in
`readings["pwm4.raw"]` and reports `pwm4_within_manual_envelope` as
informational evidence. The candidate gate and manual-mode monitoring
enforce the envelope. Sample age is a userspace read-age bound, not proof of a
new driver ADC value. A daemon crash does not stop the monitor, although
both paths can share a blocked driver. Run the monitor using
`supervise_monitor.py`. The supervisor emits `*** ABORT JUPITER ACCEPTANCE ***`
on a missed deadline, a failed sample, blocked evidence output or an
unexpected exit. Keep the alarm stream separate and visible. Startup has
a separate five-second readiness deadline. The signed operational gap
applies from readiness, and the first healthy sample is required before
actuation. Both programs
leave the hardware and daemons untouched and require the operator to act. Exit 2 denotes failed
preflight/invalid profile, 3 denotes a monitoring abort, and 0 denotes a
successful preflight or requested finite collection.

Monitor modes are `firmware` for mode 2 and watchdog zero, `pwm4-held`
for expected PWM4 manual mode with watchdog zero, and `watchdog-held`
for manual PWM4 with the separately approved configured lease. Use the
corresponding `*-transition` phase only during an approved acquisition or
handback, when both expected endpoints are valid. All modes require
nonselected headers to remain in firmware. An independent monitor must
continue across any window used to switch between strict phase profiles.
Use its explicit foreground exit/status in addition to other independent
measurements and the authorized operator abort path.

See [Acceptance and rollback](ACCEPTANCE.md) and fill
[the evidence sheet](EVIDENCE-TEMPLATE.md) before each separate gate.

Use `jupiter_inventory.py` for profile-free HAT-02 preparation, then
`pre_actuation.py` for a separate snapshot immediately before an approved
candidate start. An evidence result never authorizes actuation.
See the [finding register](FINDINGS.md) and [rehearsal results](VERIFICATION.md).
