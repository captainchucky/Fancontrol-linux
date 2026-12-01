# Findings disposition

| Finding | Disposition |
| --- | --- |
| INT-R01 | Reviewed correction and fault-save follow-up preserved. Original restart probe and fault-persistence regression passed. Prior dual-write-failure limitation remains open. |
| INT-R02 | Preserved. The original starting-range probe and normal/emergency acquisition tests passed. The driver interface still exposes separate observation and mode-write operations. |
| INT-R03 | Corrected and verified in simulation. Verified descriptors prevent pathname substitution from redirecting writes. Incomplete restoration remains visible and journaled. Kernel interface limitations are documented in the review. Independent review pending. |
| INT-R04 through INT-R08 | Prior dispositions remain open. |
| NVIDIA ordinary recovery and other observations | Prior dispositions remain open. |

HAT-03 remains blocked. No hardware acceptance phase advanced.
