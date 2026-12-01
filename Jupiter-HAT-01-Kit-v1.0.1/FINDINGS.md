# HAT-01 finding register for v1.0.1

| Finding | Status and evidence | Physical review still required |
| --- | --- | --- |
| HAT-R01 GPU monitoring | Addressed in simulation. Seven GPU tests exercise the read-only query, identity mismatch, invalid values, unavailable device, timeout and freshness. | Verify the intended board's GPU UUID and PCI location, installed query executable and sampling latency. NVIDIA actuation remains disabled. |
| HAT-R02 Exclusive access | Addressed in simulation. The gate checks systemd state, recognized processes, both recovery journals and relevant hardware modes. Rehearsal blocks an unresolved journal and leaves it unchanged. | Confirm actual service configuration and journal paths and review all other access paths. This snapshot cannot reserve sysfs or discover arbitrary writers. |
| HAT-R03 Monitoring supervision | Addressed in simulation. Synthetic blocked and terminated monitor subprocesses raise abort. Fake D-Bus rehearsal exercises temperature and unexpected mode aborts through the supervisor. | Verify alarm visibility, independent operator response and rollback communication. Linux uninterruptible I/O may outlive the alarm. |
| HAT-R04 PWM quantization | Addressed in simulation. Candidate normal and emergency endpoints agree with monitor bounds, adjacent out-of-range values are rejected, and an empty integer interval blocks. | Confirm approved physical bounds and iterate only within a separately authorized test range. |
| Profile-free inventory | Included and rehearsed against fake hwmon. | Confirm device identities, header assignments, driver flags, and sensor availability on Jupiter under HAT-02 approval. |
| Firmware cooling effectiveness | Open for HAT-05. Simulated handback verified mode 2 and zero watchdog. | Confirm cooling remains adequate under the approved physical observation protocol. |
| WP1-R06 / WP3-R03 | Deferred candidate limitations. Directory durability and late watchdog renewal remain as previously documented. | Preserve these limitations in the physical phase evidence. |

All physical phases remain pending. Candidate commit `c8135a7` is unchanged.
