# HAT-01 v1.0.1 verification

The staged source is from the unchanged candidate commit
`c8135a71b77a73a00b5465ca8ce65f1a785920d4`. The stage holds just the
bundled source payload. The focused tests used synthetic inputs only.
The unprivileged daemon rehearsal used its own private D-Bus session
outside the command sandbox to permit binding the session's Unix socket.

## Exact commands

```bash
cd /tmp/jupiter-hat-01-v101
env PYTHONPATH=/tmp/jupiter-hat-01-stage python3 -m unittest -v test_kit > evidence/kit-tests.log 2>&1
(cd artifacts && sha256sum -c SHA256SUMS)
cd /tmp/jupiter-hat-01-stage
env PYTHONPATH=/tmp/jupiter-hat-01-stage dbus-run-session -- /tmp/fancontrol-wp1-venv/bin/python /tmp/jupiter-hat-01-v101/rehearse.py --evidence /tmp/jupiter-hat-01-v101/evidence
```

## Results

The focused suite passed 18 tests with zero failures, errors or skips.
The private-session rehearsal exited 0. Its checks include profile-free
inventory, refusal to progress with an unresolved production journal
or missing preflight evidence, disabled calibration, PWM4-only writes,
read-only monitoring, supervised aborts on unselected manual mode and
GPU temperature, explicit operator handback, resolved candidate recovery
and unchanged simulated production state. See `evidence/kit-tests.log`,
`evidence/rehearsal.json` and the per-case captures.

The source payload SHA-256 remains
`b3deeea4e93764a4857c12ccc2df9ff73e47d64fa0eab6c4e594424cd6044264`.
The previous 602-test integration result applies to the unchanged
candidate. The kit verification did not rerun the candidate suite.
No physical phase was executed.
