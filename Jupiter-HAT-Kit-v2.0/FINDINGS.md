# Residual limitations and readiness

**Kit preparation and simulated verification complete. Physical HAT-03 remains blocked pending independent kit review, native checks and separate explicit owner authorization.**

| Item | Remaining prerequisite or limitation |
| --- | --- |
| Signed profile and prior HAT-02D evidence | The physical mapping and firmware baseline were reported previously. The signed profile and host paths were not supplied for this preparation. Confirm the signed profile, exact role mapping, raw evidence and authorization before use. The numerical limits are preserved and enforced by the physical-profile validator. |
| Native nct6687 compatibility | Mocked hwmon proved the candidate descriptor read path, not native driver behavior. Verify real registration, procfs reopen, permissions and driver limits under the intended execution identity. Physical write behavior requires separately authorized evidence. |
| Starting PWM continuity | Independent observational preflight and candidate acquisition are separate. The final userspace PWM read and mode write are also separate kernel operations. A read-only witness cannot exclude a short transient. |
| Persistent storage | Candidate state must reside on a filesystem providing usable file and directory fsync. Namespace visibility is insufficient after failed sync. Preserve accepted config, journals, lock and recovery metadata. |
| FINAL-B complete-storage-loss boundary | The owner-approved automatic verified firmware handback policy is preserved. A transient loss of every fault-record destination can leave the old journal indistinguishable from a normal zero-lease interruption when storage returns. The separate residual probe still demonstrated replay while FINAL-A kept automatic control disabled. |
| HAT-03 abort and crash | With watchdog zero, process loss can leave manual mode pinned. An independent operator and abort path are mandatory. Verified mode 2 alone does not establish cooling effectiveness. |
| Watchdog timing and rotation | HAT-03 uses watchdog zero. The existing kernel interface cannot guarantee atomic expiry-aware renewal. Later stages require separate approval and evidence covering actual timing, mapped tachometers and feedback limitations. |
| Calibration | Daemon-wide disablement is required. An enabled worker could still be delayed by hardware I/O; this stage excludes it. |
| NVIDIA | No NVIDIA fan control is used. Corrected NVIDIA recovery was verified with mocked NVML only. Real handle lifetime, policy capability and physical readback remain separate future acceptance evidence. |
