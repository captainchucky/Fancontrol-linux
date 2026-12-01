# Findings disposition

| Finding | Disposition |
| --- | --- |
| FINAL-R01 and FINAL-R02 | FINAL-A configuration protections preserved. Both original probes passed. |
| FINAL-R03 | Original dual-journal-write failure corrected in simulation when the existing configuration interlock can record the fault. Unreadable interlock and ongoing storage failure withhold zero-lease replay. Total loss followed by storage recovery before restart remains an explicitly reproduced residual limitation. Independent review and owner disposition required. |
| FINAL-R05 and WP1-R06 | Directory durability sequence corrected and verified with syscall ordering and injected failures. Physical power-loss and unsupported filesystem behavior are unverified. |
| FINAL-R04 and FINAL-R06 through FINAL-R10 | Previous findings remain open. |

HAT-03 remains blocked. Await independent review before FINAL-C.
