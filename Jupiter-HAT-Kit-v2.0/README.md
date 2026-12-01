# Jupiter HAT kit v2.0

Prepared for independent review. **Physical HAT-03 remains blocked pending native checks and separate explicit owner authorization.** The existing production installation and signed Jupiter profile were left untouched.

Candidate `b0279901e7bbe1639a1d187288dfc160ed237578`, tree `d09d941d4574383d874309bc7102b55641aafd2b`, parent `c8135a71b77a73a00b5465ca8ce65f1a785920d4`. This is the reviewed WP1–WP5 source with INT-R01–R08 and FINAL-A/B/C. The local tag is `jupiter-hat-v2.0`. The Git bundle preserves the candidate commit and requires the original integration commit as a prerequisite. The source tarball is an importable staged payload.

- [HAT-03 procedure](ACCEPTANCE.md)
- [Operator checklist](OPERATOR-CHECKLIST.md)
- [Recovery and reconciliation](RECOVERY.md)
- [Residual limitations and prerequisites](FINDINGS.md)
- [Verification and reproduction](VERIFICATION.md)
- [Dependencies](DEPENDENCIES.json)

The profile template specifies the approved numerical limits and intentionally leaves host-specific paths, GPU identity and approval flags unfilled. Use the existing signed profile with verified sensor roles. The template is not signed or proof of mapping.

Stage unprivileged in a new directory. Keep the kit and staged source free of production state.

```bash
(cd "$KIT" && sha256sum -c KIT-SHA256SUMS)
(cd "$KIT/artifacts" && sha256sum -c SHA256SUMS)
mkdir -p "$STAGE"
tar -xzf "$KIT/artifacts/fancontrol-b027990-source.tar.gz" -C "$STAGE"
```

Kit v2.0 retains firmware-only observation separately from candidate acquisition. Firmware PWM can fall outside the manual envelope and is still recorded in the evidence. The candidate preflight and candidate itself require the approved starting envelope at their respective checks.
