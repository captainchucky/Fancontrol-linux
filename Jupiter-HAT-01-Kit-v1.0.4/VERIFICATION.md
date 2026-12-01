# HAT-01 v1.0.4 verification

The candidate stayed at `c8135a71b77a73a00b5465ca8ce65f1a785920d4`.
The candidate payload and both configuration templates match v1.0.3
byte for byte. The approved Jupiter profile was untouched. All verification
used synthetic inputs and temporary fixtures.

## HAT-R06 firmware preflight and candidate starting range

The firmware preflight and candidate checks share a collector. Firmware
preflight emits the observed PWM4 raw reading and the Boolean
`pwm4_within_manual_envelope` alongside the approved raw limits. An
unavailable or invalid PWM4 reading has null membership and still blocks
preflight. The candidate gate and configuration renderer explicitly require
an in-range start. The monitor continues to enforce the envelope whenever
PWM4 is in manual mode. Identity, freshness, thermal, RPM, mode and watchdog
checks continue to apply.

The fake CLI rehearsal used raw limits 102–178, a bottom fan reading of
1215 RPM, a minimum of 800 RPM, all outputs in firmware mode and watchdog
zero. The firmware command exited 0 for all three cases.

| Raw PWM4 | Envelope membership | Candidate pre-actuation exit |
| --- | --- | --- |
| 97 | False | 2 |
| 128 | True | 0 |
| 179 | False | 2 |

The renderer also exited 2 for each out-of-envelope start. Fixture
snapshots confirmed the observation and candidate checks performed no
writes to fake sysfs. Regression tests cover both inclusive endpoints
and enforce manual monitoring bounds at adjacent raw steps.

## Retained HAT-R05 coverage

The old NVIDIA parser expected integer text. The supplied Jupiter
response used fractional Celsius text in the same UUID and PCI record.
The revised parser accepts signed or unsigned whole and decimal numbers,
checks the open validity interval `(-50, 200)` °C, and passes a numeric
Celsius value into the monitor. Nonfinite inputs, missing values, invalid
CSV records and malformed numbers fail closed. UUID and PCI verification,
query deadlines and feedback freshness rules are unchanged.

The monitor compares the numeric value directly with the signed
`max_c` using an inclusive abort threshold. The standalone monitor
emits the value as a JSON number. Supervision validates the frame and
forwards its original JSON text to evidence. The pre-actuation collector
also serializes the numeric value directly. The integer sysfs conversion
applies to kernel millidegree input only. The profile-free inventory
does not consume the NVIDIA query. JSON numbers preserve the magnitude
of fractional readings such as 25.31 and 65.01. They may omit trailing
zeroes, so 65.00 can appear as 65.0.

The focused cases exercise 25, 25.31, 64.99, 65.00 and 65.01 °C.
The last three use a synthetic approved ceiling of 65 °C. Tests also
cover invalid values, identity mismatch, timeout, and stale feedback.
The v1.0.2 readiness and operational deadline tests remain in the suite.

## Regression commands

Run these from the unpacked kit directory. The commands use a local
checkout with the pinned commit and an existing daemon-capable environment.

```bash
kit="$PWD"
repo="$(dirname "$kit")"
payload=/tmp/jupiter-hat-01-v104-payload
stage=/tmp/jupiter-hat-01-v104-stage
candidate_python=/tmp/fancontrol-wp1-venv/bin/python
mkdir -p "$payload" "$stage"
tar -xzf artifacts/fancontrol-c8135a7-source.tar.gz -C "$payload"
git -C "$repo" archive c8135a71b77a73a00b5465ca8ce65f1a785920d4 | tar -x -C "$stage"
env PYTHONPATH="$payload" python3 -B repeat_tests.py --runs 5 > evidence/repeated-tests.log 2>&1
env PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$payload" python3 repeat_tests.py --runs 5 --contend > evidence/contended-tests.log 2>&1
(cd "$stage" && env PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$stage" "$candidate_python" -m pytest -q > "$kit/evidence/candidate-pytest.log" 2>&1)
(cd "$payload" && env PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$payload" dbus-run-session -- "$candidate_python" "$kit/rehearse.py" --evidence "$kit/evidence")
(cd artifacts && sha256sum -c SHA256SUMS)
sha256sum -c KIT-SHA256SUMS
```

## Results

Five ordinary runs and five single-CPU contended runs each passed all 32
kit tests. All 602 pinned candidate tests passed. The candidate regression
and end-to-end rehearsal ran unprivileged with private D-Bus sockets.
The rehearsal passed calibration refusal, PWM4-only simulated control,
supervised abort, verified firmware handback and simulated production
state preservation. Command logs and JSON traces are in `evidence/`.

The candidate payload SHA-256 is
`b3deeea4e93764a4857c12ccc2df9ff73e47d64fa0eab6c4e594424cd6044264`.
