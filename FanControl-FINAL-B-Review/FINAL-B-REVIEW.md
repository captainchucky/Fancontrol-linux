# FINAL-B recovery persistence and durability

Original integration commit `c8135a71b77a73a00b5465ca8ce65f1a785920d4`. Reviewed FINAL-A tree `b1ea3f393a8c49ad8a9a3105af627b5068778c0d`. FINAL-B produces tree `8d7d569e29e2201444ab6440886ff1a4f41ad533`. No separate commit was created.

The original FINAL-R03 probe reproduced a restart that issued two handback writes and removed ordinary-looking journal records after both fault-record writes failed and the foreign timeout cleared. The original WP1-R06 behavior was reproduced with a syscall-order regression on the reviewed FINAL-A source. It found a file sync and rename without a parent-directory sync. Both baseline failures are retained in the bundle.

## Recovery policy

- The primary ownership journal and existing zero-lease backup remain the first fault-record destinations. If both fail, the daemon records the fault in FINAL-A's existing accepted-configuration interlock. It adds no new persistent file. The record is matched to the journal path and exact session marker. It does not change the accepted config or clear the restart interlock.
- A recovered fault in that interlock blocks automatic replay under the existing watchdog fault policy. A missing, corrupt, or unreadable configuration interlock blocks otherwise eligible zero-lease replay. Ordinary journal cases still follow the existing identity, boot, emergency and watchdog restrictions.
- Before a valid zero-lease replay issues an output write, the daemon republishes the journal durably. If that fails it faults the device, retains the available evidence and withholds automatic replay. An ordinary valid zero-lease interruption with available durable storage still supports verified handback and clears only resolved records. Active lease sessions are still ineligible for ordinary replay.
- Operator recovery still requires matching registration, zero timeout, and verified automatic modes before acknowledgement can remove the records. A failed durable removal reports an error. Successful acknowledgement clears the related in-memory recovery errors. The configuration interlock may retain a historical fault entry for that device. Matching the exact session means that the old entry cannot apply to a new session marker. FINAL-A's separate configuration reconciliation still governs reactivation.
- Live status identifies whether a zero-lease fault reached the primary journal, backup, configuration interlock, or no durable destination. A live in-memory fault remains latched on rescan even when all durable writes fail.

## Durability guarantees

For nonempty ownership and backup records, the daemon syncs file contents, atomically replaces the target, and syncs the target directory before reporting success. It syncs parent directory entries for newly created journal directories. Removal syncs the target directory after unlink, including a retry where the target is already absent. Failure of synchronization is surfaced as a persistence error. Publication or removal may already be visible in the namespace when that error is returned. Visible state is not proof of durability.

Before acquisition, an unsuccessful durable record write blocks fan mutation. If cleanup sync fails after verified hardware handback, the service retains unresolved in-memory ownership and reports incomplete completion until a retry succeeds. It does not claim the on-disk name necessarily survived a failed directory sync. Existing safety intent remains the evidence for incomplete emergency restoration. Existing active-watchdog and emergency guard logic is unchanged.

These guarantees depend on usable directory fsync and the storage stack honoring synchronization. They do not prove behavior on a filesystem that rejects or fails to honor it, after device loss, or under actual power loss. Default journals under `/run` survive daemon termination within a boot and do not provide cross-reboot durable storage. Native firmware and boot state require separate evidence.

## Complete-loss boundary

The original dual-write failure is handled when the accepted-configuration interlock remains writable and durable. If all fault destinations fail and storage is still unavailable when the daemon restarts, the pre-replay durability check blocks the write. If **all** fault writes fail, the foreign condition disappears, and storage becomes available before restart, the old durable evidence can be identical to an ordinary interrupted zero-lease session. The supplemental expected-safety probe reproduced ordinary replay in that case. FINAL-A still interlocks control reactivation, but the distinction between explicit configuration enablement and firmware restoration matters. No extra file can reconstruct an observation that never reached durable storage.

FINAL-B retains INT-R01 ordinary verified replay for valid and indistinguishable zero-lease interruptions. This tradeoff remains open for independent review and explicit owner disposition. If the project requires all ambiguous interruptions to wait for operator acknowledgement, ordinary unattended zero-lease replay would need a more restrictive policy. No acceptance of that risk is implied.

## Verification and reproduction

Apply `FINAL-B.patch` to reviewed FINAL-A or `FINAL-CUMULATIVE-WITH-AB.patch` to the original integration commit. Both routes matched all tracked hashes and modes. Run unprivileged with pytest, Qt, dasbus and PyGObject. Private D-Bus requires local Unix sockets.

```bash
mkdir -p "$evidence/logs" "$evidence/probes"
cp "$bundle/test_fault_probes.py" "$evidence/"
cp "$bundle/probes/"*.py "$evidence/probes/"
for selection in final-b final-a targeted full shared; do
    bash "$bundle/run-regressions.sh" "$source" "$evidence" "$python" "$selection"
done
# Expected to exit nonzero. Preserves an unresolved assurance boundary.
bash "$bundle/run-regressions.sh" "$source" "$evidence" "$python" storage-boundary
python3 "$bundle/manifests/verify-source.py" "$source" "$bundle/manifests/SOURCE.tsv"
```

The negative FINAL-R03 baseline test selects `test_dual_zero_lease` from the original assurance probes on FINAL-A. To reproduce the negative durability case, copy only the FINAL-B version of `tests/test_service.py` into a separate reconstructed FINAL-A tree and select `test_journal_syncs_parent_after_publication_and_removal`. No application code was changed in that negative reproduction. See the JUnit XML and logs for exact outcomes. All test inputs were simulated or temporary. No production, HAT, NVIDIA restoration, or kernel driver changes were made.
