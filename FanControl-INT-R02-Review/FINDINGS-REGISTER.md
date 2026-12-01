# Findings disposition

| Finding | Disposition |
| --- | --- |
| INT-R01 | Reviewed correction retained. Original restart probe passes. Separate follow-up reproduces the primary fault-save gap and verifies restart latching through the backup. Loss of both writes remains a residual limitation. |
| INT-R02 | Corrected and verified in simulated hwmon. The last user-space read precedes the mode write. The interface does not make those operations atomic. Independent review pending. |
| INT-R03 through INT-R08 | Prior cumulative-review dispositions remain open and outside this patch. |
| NVIDIA ordinary recovery and other unresolved observations | Prior status remains open. |

HAT-03 remains blocked. This bundle does not authorize actuation.
