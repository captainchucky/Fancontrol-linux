# FINAL-C NVIDIA restoration identity

The baseline is the completed FINAL-B candidate. Its HEAD commit is `c8135a71b77a73a00b5465ca8ce65f1a785920d4` and its corrected tracked tree is `8d7d569e29e2201444ab6440886ff1a4f41ad533`. The staged index and tracked working-tree status at entry are recorded in `manifests/baseline-working-tree-status.txt`. The corrections were present as unstaged tracked changes relative to HEAD. Before reproducing the finding, the working source matched the entire reviewed FINAL-B manifest. FINAL-C produces tree `d09d941d4574383d874309bc7102b55641aafd2b`. No new commit was created.

The original FINAL-R04 probe used the production NVIDIA output adapter with fake NVML responses. Baseline restoration after a mocked UUID change called the default-policy setter once and cleared ownership. The corrected probe rejected the changed UUID without a setter call and retained pending ownership.

## NVIDIA ownership and handback

- New recovery records contain the original GPU UUID and fan index alongside the original policy and target. Acquisition establishes identity before reading settings, checks the snapshot again before journaling, and verifies identity after journaling before issuing a policy command. Later speed commands also check identity around the submission.
- Restart validates the recorded UUID and index against the live handle before adoption. A legacy policy-and-target record remains replayable if the live identity matches the canonical UUID and fan index embedded in the journal key. A malformed record, a different live or recorded identity, an unavailable device, or a missing fan keeps recovery unresolved.
- Restoration checks identity before observing policy, before a required setter, and after final policy or target readback before clearing ownership. Saved manual mode still requires exact target and policy readback. Saved automatic or unavailable original policy still uses the default setter where needed. If the driver accepts the default setter but policy readback is unsupported, handback remains unresolved and the journal is retained.
- Supported manual-policy capability checks and the speed-command fallback for missing policy setters remain in place. Emergency verification still uses the original identity checks and now validates identity across automatic policy readback. No motherboard, watchdog, configuration interlock, or storage-durability implementation changed. The owner-approved FINAL-B automatic verified firmware handback policy and its documented complete-fault-record-loss boundary are preserved.

## NVML interface limits

NVML exposes UUID, fan indices and policy through queries and accepts a device handle and fan index for setters. The application checks separate query and setter results. The interfaces used here provide no atomic operation that verifies the UUID and fan identity as part of the setter. A device transition during a call can only be rejected or detected to the extent the driver reports it and subsequent identity verification observes it. Fan indices are not independent physical fan identities. [NVIDIA NVML device queries](https://docs.nvidia.com/deploy/nvml-api/latest/api/group__nvmlDeviceQueries.html) · [NVIDIA NVML device commands](https://docs.nvidia.com/deploy/nvml-api/latest/api/group__nvmlDeviceCommands.html)

A setter returning success is evidence of submission. Policy readback, when supported, is separate evidence of handback. Intended speed readback does not establish rotation or cooling. A missing getter leaves the automatic-policy transition unverified, even if the driver accepted the request. The simulated changed-UUID result does not establish that a particular physical driver reuses stale handles or exposes identical hot-plug behavior. No hardware was accessed. [NVIDIA NVML device queries](https://docs.nvidia.com/deploy/nvml-api/latest/api/group__nvmlDeviceQueries.html)

## Verification and reproduction

The baseline failure and all original probes were preserved. The new deterministic tests cover an identity change after journaling, command refusal on UUID change, fan disappearance and device-lost results, a change during the restoration setter, and ordinary, legacy, unavailable and mismatched restart records. Older test mocks that borrowed motherboard metadata now provide a real NVIDIA fixture identity. The pre-existing unsupported-policy test now distinguishes setter success from verified handback and verifies recovery once policy readback returns.

Apply `FINAL-C.patch` to verified FINAL-B or `FINAL-CUMULATIVE-WITH-ABC.patch` to the original integration commit. Both routes matched all tracked file hashes and modes. Run unprivileged with pytest, PySide6, dasbus and PyGObject. The complete suite needs private D-Bus local sockets.

```bash
mkdir -p "$evidence/logs" "$evidence/probes"
cp "$bundle/test_fault_probes.py" "$evidence/"
cp "$bundle/probes/"*.py "$evidence/probes/"
for selection in final-c final-b final-a targeted full shared; do
    bash "$bundle/run-regressions.sh" "$source" "$evidence" "$python" "$selection"
done
# Existing FINAL-B residual probe. It is expected to exit nonzero.
bash "$bundle/run-regressions.sh" "$source" "$evidence" "$python" storage-boundary
python3 "$bundle/manifests/verify-source.py" "$source" "$bundle/manifests/SOURCE.tsv"
```

To reproduce FINAL-R04 before correction, select `test_nvidia_ordinary_restore_refuses_changed_uuid` in the included original assurance probes on the verified FINAL-B tree. The associated device-lost probe is included in the same corrected run. Exact logs, tracebacks and JUnit XML are in `logs/`. No package, production service, kernel driver, or approved Jupiter profile was changed. Independent review precedes a kit update.
