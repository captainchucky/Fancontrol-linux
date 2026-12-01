# Jupiter HAT-03 readiness

**Blocked pending application corrections and later explicit operator authorization.**

The initial scope remains PWM4 bottom intake only, with the CPU fan, pump and other motherboard outputs under firmware, NVIDIA fan control unchanged, watchdog zero, calibration disabled, independent temperature and RPM monitoring, and verified firmware handback. Nothing in this review expands that scope.

| Approved requirement supplied for review | Value |
| --- | --- |
| Thermal ceilings | CPU 75 °C, GPU 65 °C, VRM 60 °C, PCH 60 °C |
| RPM minimums | Pump 2,000, CPU fan 600, bottom intake 800 |
| PWM4 manual envelope | 40–70%, raw 102–178 inclusive |
| Monitor timing | 1 s interval, 2 s maximum age, 3 s maximum gap |
| NVIDIA read-only query timeout | 1 s |
| Watchdog and calibration | Watchdog disabled. Calibration disabled at daemon entry. |

The mapping and HAT-02D pass were reported earlier. The signed physical profile and raw HAT-02D evidence were not provided to this review. Compare the exact signed profile and authorization records before any subsequent stage. The v1.0.4 acceptance profile template and existing artifacts were untouched.

Apply the approved outcome for FINAL-R01, FINAL-R02 and FINAL-R03 before relying on master-disable or restart recovery. Pending calibration handback is detectable but remains outside this stage. Use `--disable-calibration` on the actual daemon invocation and verify it via its D-Bus calibration call rejection in the fake procedure. The application CLI forwards the flag to the service, and its common calibration entry enforces it. Verify NVIDIA is excluded by `FANCONTROL_DISABLE=nvidia`; independent GPU telemetry remains read-only. Confirm `restore_on_exit`, fresh registry identity, isolated per-session configuration/recovery files and lack of simultaneous ownership before authorizing any mutation.

A crash with the watchdog disabled can leave the last duty and manual mode pinned. Restart is a distinct action and, under the residual findings, must not be treated as a reliable independent abort. A supervised test must have a verified abort owner and an independent response path even if D-Bus or the hardware call blocks. Verify raw limits and continuous independent observations during transitions, confirm both mode and acceptable temperatures/RPM after handback, and preserve unresolved journal records. Mode alone cannot establish cooling effectiveness.

Native descriptor compatibility and remaining kernel interface risks require the separately authorized evidence described in the kit update requirements. No physical actuation took place and no later phase is authorized.
