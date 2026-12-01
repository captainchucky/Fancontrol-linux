# Jupiter HAT evidence sheet

- Phase / case ID / kit version:
- Approval reference, date/time and physical scope:
- Operator and independent observer:
- Candidate commit and artifact SHA-256:
- Interpreter/version, dependency inventory and prefix:
- Production RPM NEVRAs, signed backup copies and artifact hashes:
- Production unit/drop-ins, enable/active state and config hashes:
- Original recovery journal location, boot ID and evidence copy:
- Candidate config/profile hashes, candidate journal location:
- Verified board, CPU, GPU, driver revision and brute-force evidence:
- Physical header map with approval source:
- Calibration disabled and NVIDIA outside candidate control:
- Intended stimulus and timing; approved fallback or stop path:

## Approved bounds (owner fills and signs before physical use)

| Signal | Source / hardware identity | Limit and unit | Freshness/settling allowance | Approval |
| --- | --- | --- | --- | --- |
| CPU temperature | | | | |
| GPU temperature | | | | |
| Relevant board temperatures | | | | |
| Pump RPM | | | | |
| CPU fan and PWM4 minimum RPM | | | | |
| Other required fan RPM | | | | |
| PWM4 physical limits and starting duty | | | | |
| Monitoring sample gap and safe idle soak | | | | |
| Watchdog configured timeout (if separately approved) | | | | |

## Chronology and evidence

| UTC | Monotonic elapsed | Phase/action | Candidate request, shaped and accepted PWM | Independent PWM, mode, temps, RPM | Watchdog value/decision | Outcome |
| --- | --- | --- | --- | --- | --- | --- |

- Read-only preflight and safety audit:
- Initial firmware status and monitor health:
- Candidate status and independent trace files:
- Aborts, threshold reached and operator response:
- Firmware mode verification and adequate cooling through soak:
- Pending/unrelated recovery records preserved:
- Rollback checks against original package, state and configuration:
- Post-test telemetry, evidence hashes and location:
- Result (pass, fail, blocked), limitations and independent approval:

## Independent read-only evidence

- Profile-free inventory file, timestamp, and missing attributes
- Signed GPU source and temperature threshold, with GPU UUID and PCI location if using NVIDIA
- Approved PWM4 percentages, inclusive raw range, and renderer cross-check
- Production service state and effective journal path
- Candidate journal path, known competing processes, and unresolved records
- Snapshot timestamp, operator exclusivity confirmation, and separate phase authorization
- Supervisor age/gap settings, monitoring evidence, and any abort text and exit status
- Operator action time and firmware mode, lease, RPM and thermal evidence after handback
