# HAT-01 v1.0.3 verification

The candidate stayed at `c8135a71b77a73a00b5465ca8ce65f1a785920d4`.
No physical inputs or actuators were accessed. The approved Jupiter
profile requires no compatibility changes. The bundled profile and
candidate configuration templates match their v1.0.2 copies byte for byte.

## HAT-R05 compatibility and downstream review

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

## Exact regression commands

```bash
cd /tmp/jupiter-hat-01-v103
env PYTHONPATH=/tmp/jupiter-hat-01-stage python3 repeat_tests.py --runs 5 > evidence/repeated-tests.log 2>&1
env PYTHONPATH=/tmp/jupiter-hat-01-stage python3 repeat_tests.py --runs 5 --contend > evidence/contended-tests.log 2>&1
cmp profile.template.json /tmp/jupiter-hat-01-v102/profile.template.json
cmp candidate-config.template.json /tmp/jupiter-hat-01-v102/candidate-config.template.json
(cd artifacts && sha256sum -c SHA256SUMS)
cd /tmp/jupiter-hat-01-stage
env PYTHONPATH=/tmp/jupiter-hat-01-stage dbus-run-session -- /tmp/fancontrol-wp1-venv/bin/python /tmp/jupiter-hat-01-v103/rehearse.py --evidence /tmp/jupiter-hat-01-v103/evidence
```

The contention runner confines itself, test children and three busy
processes to one logical CPU. The private-bus rehearsal ran unprivileged
outside the command sandbox to permit its private Unix socket.

## Results

Five ordinary runs and five contended runs each passed 30 tests, with
zero failures, errors or skips. The private D-Bus rehearsal passed,
including calibration refusal, supervised abort, operator handback, and
unchanged simulated production state. Logs and traces are in
`evidence/`. The NVIDIA cases use injected sources. The end-to-end
private-bus rehearsal uses fake sysfs temperatures and fake PWM only.

The candidate payload SHA-256 remains
`b3deeea4e93764a4857c12ccc2df9ff73e47d64fa0eab6c4e594424cd6044264`.
The earlier 602-test candidate suite was not rerun for this kit-only revision.
