# Fault-injection evidence to date

Existing tests cited below were executed in the full run. Probe names and assertions are indexed in FINDINGS-REGISTER.md. No additional runs were made for this interim handoff.

| Scenario | Expected safe result | Observed and evidence |
| --- | --- | --- |
| Journal persistence failure before acquisition | No manual mode or PWM write | Pass in `test_failed_journal_save_prevents_hardware_writes` and watchdog `test_journal_failure_never_leaves_unrecorded_manual_control`. |
| Emergency intent persistence failure | No emergency hardware mutation without intent | Pass in `test_failed_intent_persistence_prevents_emergency_hardware_writes`. |
| Termination after hardware mutation | Preserve recovery record and restore on compatible restart | Private-bus lifecycle actually kills an ordinary simulated daemon. Mode remains pinned until next startup, which restores it. Zero-lease watchdog-capable restart simulation fails, INT-R01. |
| Restart with unresolved emergency record | Retain evidence, require verified offline acknowledgement | Pass in `test_crash_during_emergency_retains_recovery_until_automatic_mode_verified` and parametrized `test_terminal_safety_fault_blocks_restart_and_requires_verified_offline_ack`, including fault-save failure. |
| Replacement around acquisition/restoration | Reject unrelated write, retain recovery evidence | Earlier replacement is rejected by baseline tests. Replacement after final identity check is written in both probes, INT-R03. |
| Renewal with incomplete convergence | Renew only with appropriately fresh positive evidence | Existing `test_watchdog_renews_during_measured_progress_but_stuck_pwm_loses_protection` and `test_watchdog_checks_fresh_sampling_at_renewal_boundary` pass. Incomplete PWM convergence plus assigned zero RPM still renewed, INT-R07. |
| Emergency enters existing convergence failure | Preserve failure and withhold unhealthy renewal | Baseline `test_emergency_does_not_clear_an_existing_failed_feedback_episode` and `test_emergency_feedback_controls_watchdog_renewal` pass. |
| Missing observations during recovery | Reset/hold recovery | Baseline `test_failsafe_recovery_dwell_restarts_on_intermittent_failure` and `test_recovery_requires_continuous_fresh_observations` pass. |
| Suspend or scheduling gap | Exclude elapsed gap from evidence, withhold affected renewal | Continuous-observation cases pass. App offset guards inspected. Real suspend and kernel behavior were not tested. |
| Reload during emergency | Preserve protection until verified recovery | Same-config reload passes existing watchdog lifecycle test. Reload with critical disabled clears the critical state, INT-R04. |
| Calibration cancellation during emergency | Prevent further calibration commands and report delay in handback | Baseline blocked-read cancellation and subsequent takeover pass when the fake read returns. Master disable can return success before handback, INT-R06. |
| One of several restorations fails | Continue releasing unrelated outputs and retain failed records | Existing `test_partial_shutdown_keeps_only_failed_record_and_can_retry` and `test_restore_isolates_unexpected_exception` passed with isolated journals. Contaminated run reproduced an extra unrelated old record. |
| Hardware exceeds deadline | Withhold late renewal and expose failure | Existing slow-read/slow-iteration tests pass. A delayed read inside renewal itself produced a late submission, INT-R05. |
| Firmware PWM drifts between gate and first actuation | Remain firmware until starting range is satisfied at acquisition | Fake mode write captured raw 97 after an earlier in-range value, INT-R02. |
| Ordinary NVIDIA identity changes before restore | Refuse write to changed identity | Probe invalid because fixture used FakePwm. Unresolved. |
