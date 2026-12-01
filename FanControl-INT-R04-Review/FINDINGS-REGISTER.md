# Findings disposition

| Finding | Disposition |
| --- | --- |
| INT-R01 | Reviewed zero-lease recovery and separate fault persistence follow-up retained. The original probe and follow-up regression passed. The prior dual-write failure limitation remains. |
| INT-R02 | Original starting-range probe and ordinary/emergency acquisition regressions passed. The two kernel operations remain separate. |
| INT-R03 | Both replacement probes and continuity regressions passed. Kernel interface limitations remain documented in the INT-R03 review. |
| INT-R04 | Corrected and verified in simulation. Changed configurations are rejected during active protection and step-down. Same-config reload preserves protection and requires fresh dwell. Failed handback prevents the new configuration from becoming active and retains recovery evidence. Independent review pending. |
| INT-R05 through INT-R08 | Prior dispositions remain open. |
| NVIDIA ordinary recovery and other observations | Prior dispositions remain open. |

HAT-03 remains blocked. No hardware acceptance phase advanced.
