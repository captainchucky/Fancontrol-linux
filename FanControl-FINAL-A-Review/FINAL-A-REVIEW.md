# FINAL-A configuration lifecycle reliability

Original integration commit `c8135a71b77a73a00b5465ca8ce65f1a785920d4`. The reviewed baseline is tree `67e9de4592fb46a1024759edb962949938328dbb`. FINAL-A produces tree `b1ea3f393a8c49ad8a9a3105af627b5068778c0d`. No separate commit was created. The standalone patch changes configuration storage, the serialized configuration transition, disabled-state fault visibility, and regression coverage.

The original assurance probes were reproduced before the correction. In FINAL-R01, the simulated daemon reported success after the master-disable save failed, and restart reacquired from the old enabled file. In FINAL-R02, reload refused a critical threshold of zero, but startup loaded it while the sensor still read 95 °C. The emergency and ownership records survived. Both unchanged probes pass after the correction.

## Configuration lifecycle guarantees

- `config.json` is the editable configuration. A sibling named `config.json.accepted` contains the last accepted configuration and a session-open interlock. The normal JSON schema is unchanged. The acceptance file uses the existing fsync, atomic replace and parent-directory fsync sequence used for configuration.
- Before a writable startup can activate an accepted configuration, it durably opens the interlock. A verified clean shutdown closes it when the active config matches the last verified disk and accepted snapshots and there is no unresolved configuration uncertainty or deliberately retained output. A crash leaves it open. An old enabled config cannot reactivate on restart after a failed master disable even if the failure prevents new writes, provided the already-durable interlock survives.
- A startup with an open session, changed or invalid disk config, or unreadable acceptance record requires reconciliation. Startup selects the previously accepted policy in disabled mode when available and otherwise uses a disabled empty config. Existing ownership replay and verification still run, and interrupted emergency evidence remains visible and can latch while control is disabled. Startup does not treat edited disk settings as recovery evidence or overwrite those edits automatically.
- An unchanged legacy installation can enroll its valid config at first writable startup where no acceptance record or prior recovery obligations are present. With recovery records and no acceptance record, startup requires reconciliation. First enrollment must succeed before actuation is available.
- Saved API updates complete required handbacks and write both config and acceptance state before the new configuration becomes active. A reload validates the disk candidate and applies it only after handback and acceptance recording; a rejection leaves the previous runtime policy active. If storage fails between the two writes, the disk can contain a proposed config while the old policy remains active. A deliberately volatile update is reported as `persisted=false` and is not enrolled as restart policy.
- Master disable changes the live flag and attempts verified handback even if persistence fails. Its response reports `persisted=false`, actual `control_enabled`, and any handback errors. A failed master enable restores the prior live flag and also requires reconciliation. A successful persistence response does not waive pending calibration or recovery failures.
- Existing D-Bus methods and config response shape remain compatible. Status adds last-observed persisted and accepted comparisons, persistence error, last reload rejection and reconciliation reason. The persisted comparison reflects the last daemon read or successful write. It is not continuous file monitoring.

## Explicit reconciliation

Review the reported fault, saved config, accepted snapshot and recovery evidence. Then either save the intentionally selected disabled active config with the existing `SaveConfig` call, or submit a reviewed disabled config using the saved `SetConfig` path. A repeated explicit disable can also persist the currently selected disabled policy. These operations require successful persistence. A plain reload or enable request cannot reconcile a blocked startup. Calibration is also refused during reconciliation. After configuration reconciliation, use a distinct explicit enable action if authorized. Resolve remaining output or watchdog faults using their existing verified recovery procedure. Configuration reconciliation does not acknowledge those records.

## Persistent-storage limits and prerequisites

A restart interlock can help only if its previously durable file and supported filesystem behavior survive. Loss, deletion, rollback or external modification of the acceptance file can erase that protection. With no acceptance file and no recovery evidence, legacy first enrollment is indistinguishable from state loss. Preserve the file with the candidate configuration, and keep one authorized writer per config/journal namespace. The two files are not a single atomic transaction. The open interlock and mismatched snapshots make interrupted publication fail closed while intact. If no safe persistent record can be established, initial control remains disabled. The application cannot guarantee firmware handback during a blocked hardware call or immediately after process death. FINAL-A does not change ownership journal durability or the distinct INT-R01 zero-lease fault-write limitations.

The Jupiter kit was untouched. A later authorized kit update must isolate and preserve the acceptance file alongside the candidate config. No deployment or physical acceptance was performed.

## Reproduce

Apply `FINAL-A.patch` to the reviewed tree, or apply `FINAL-CUMULATIVE-WITH-A.patch` to the original integration commit. The standalone and cumulative routes matched all tracked hashes and modes. Use a fresh evidence directory and the already provisioned pytest, Qt, dasbus and PyGObject environment. D-Bus lifecycle tests require private local sockets.

```bash
mkdir -p "$evidence/logs" "$evidence/probes"
cp "$bundle/test_fault_probes.py" "$evidence/"
cp "$bundle/probes/test_residual_assurance.py" "$evidence/probes/"
bash "$bundle/run-regressions.sh" "$source" "$evidence" "$python" final-a
bash "$bundle/run-regressions.sh" "$source" "$evidence" "$python" targeted
bash "$bundle/run-regressions.sh" "$source" "$evidence" "$python" full
python3 "$bundle/manifests/verify-source.py" "$source" "$bundle/manifests/SOURCE.tsv"
```

The same `final-a` selection produces both baseline failures on the reviewed tree. The post-correction suite also covered accepted updates and clean restart, explicit disable and reconciliation when all new writes fail, rejected reload on failed acceptance save, volatile updates, a corrupt acceptance file, and rollback of an enable whose acceptance write fails. All runs used fake hardware and temporary files.
