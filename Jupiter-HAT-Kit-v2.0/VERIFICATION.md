# Candidate and simulated verification

The local candidate commit is `b0279901e7bbe1639a1d187288dfc160ed237578`, tagged `jupiter-hat-v2.0`. Its tree is `d09d941d4574383d874309bc7102b55641aafd2b` and its sole parent is the original integration commit `c8135a71b77a73a00b5465ca8ce65f1a785920d4`. The FINAL-C cumulative patch applied cleanly in an isolated clone and reconstructed the expected tree. Its source matched the reviewed full manifest, including modes. The original working application source still matches that manifest. The local Git tag changed only repository metadata and no remote was contacted. The source builder independently reproduced the tarball byte-for-byte and its extracted application subset matched the payload manifest.

The archived FINAL-C 705-test evidence is tied to the exact tree through the verified manifest and included identity. A new full 705-test run on the pinned commit passed with private D-Bus. Eight original INT-R01–R07 cases, the INT-R08 inherited-state selection, both FINAL-A probes, original FINAL-B dual-write case, and the original NVIDIA and device-lost probes passed. The separate FINAL-B complete-loss expected-safety assertion reproduced its documented failure. Its traceback is included.

The final kit passed 34 tests. The staged tarball passed private D-Bus rehearsal, including independent observation and candidate preflight, descriptor-bound read-only checks, PWM4-only change, disabled calibration, initial namespace rejection for old interlock evidence, thermal and unselected-mode aborts, verified disable, crash recovery with restart blocked, explicit disabled reconciliation, and a failed master-disable persistence event that did not automatically reactivate. Simulated production state was byte-for-byte unchanged. Both kit iterations are preserved.

## Reproduce in temporary paths

To reconstruct, verify `artifacts/final-c-reviewed-identity.json` against the FINAL-C cumulative patch digest, apply it to the pinned integration commit, and compare the Git tree and full tracked manifest. Alternatively, import `artifacts/candidate.bundle` into a local clone containing the original integration commit. No package installation is needed.

```bash
python3 "$KIT/artifacts/verify-source.py" "$SOURCE" "$KIT/artifacts/SOURCE.tsv"
python3 "$KIT/artifacts/verify-source.py" "$STAGE" "$KIT/artifacts/PAYLOAD-SOURCE.tsv"
mkdir -p "$evidence/evidence/regression" "$evidence/probes"
cp "$KIT/"{test_fault_probes.py,no_qt.py,shuffle_order.py} "$evidence/"
cp "$KIT/probes/"*.py "$evidence/probes/"
for selection in full targeted final-a final-b final-c shared; do
    bash "$KIT/run-regressions.sh" "$SOURCE" "$evidence" "$PYTHON" "$selection"
done
# Known FINAL-B residual and expected nonzero exit.
bash "$KIT/run-regressions.sh" "$SOURCE" "$evidence" "$PYTHON" storage-boundary
```

Run the kit tests against the staged payload and rehearse from the staged directory as an unprivileged user. D-Bus requires a local private socket.

```bash
(cd "$KIT" && env PYTHONPATH="$STAGE" PYTHONDONTWRITEBYTECODE=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 \
  "$PYTHON" -m pytest -vv --junitxml="$evidence/kit-tests.xml" test_kit.py)
(cd "$STAGE" && env -u NOTIFY_SOCKET -u DBUS_SESSION_BUS_ADDRESS -u DBUS_SYSTEM_BUS_ADDRESS \
  PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$STAGE" dbus-run-session -- \
  "$PYTHON" "$KIT/rehearse.py" --evidence "$evidence/rehearsal")
```

All supplied test and rehearsal evidence is synthetic. Physical HAT-03 remains unauthorized.
