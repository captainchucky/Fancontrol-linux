# Findings disposition

INT-R08 is corrected in test infrastructure and verified in simulation. The inherited shared-journal failure reproduced on the reviewed INT-R07 tree and passed with the test fixtures isolated. Intentional same-scenario restart and conflict tests remain active. INT-R01 through INT-R07 were not changed by this patch.

## Outstanding observations for the final cumulative review

- INT-R01. If neither the primary journal nor its fallback captures a zero-lease ownership fault, a later restart can lack evidence after the fault condition disappears.
- INT-R03. Verify native hwmon descriptor reopening and access compatibility with the actual nct6687 registration. Simulation established pathname continuity only under its modeled conditions.
- INT-R04. A configuration rejected during an emergency can remain on disk. Verify restart behavior.
- INT-R05 and WP3-R03. The kernel ABI lacks an atomic expiry-aware renewal operation. A write may reach the kernel late despite the final userspace check.
- INT-R06. Blocking calibration reads can delay emergency takeover and verified handback. Hardware calls holding the service lock can delay status.
- INT-R07. Review permitted-stop eligibility when PWM feedback is unsupported.
- INT-R07. Review outputs without assigned tachometers. PWM-based renewal alone cannot establish rotation.
- WP1-R06. Parent-directory durability for journal publication and removal remains open.
- NVIDIA ordinary recovery and identity observations remain open. The earlier NVIDIA probe used an invalid fixture and did not establish the suspected application outcome.

HAT-03 remains blocked. No hardware phase advanced. Independent review precedes the final cumulative assurance review.
