# HAT-03 supervised PWM4 procedure

This procedure is for use only after independent kit review, separate permission for read-only native checks, and explicit owner authorization for any actuation. Do not install this candidate or alter the existing production installation, its configuration, or its recovery records. Do not advance to another acceptance phase from this procedure.

## Approved limits and scope

| Parameter | Required |
| --- | --- |
| Controlled output | PWM4 bottom intake only |
| Unselected outputs | CPU fan, pump and the other five unselected motherboard outputs remain firmware controlled |
| GPU | Existing NVIDIA fan control remains untouched. Telemetry query is read-only |
| Thermal ceilings | CPU 75 °C, GPU 65 °C, VRM and PCH 60 °C each |
| Minimum RPM | Pump 2,000, CPU fan 600, bottom fan 800 |
| PWM4 manual envelope | 40–70%, integer raw 102–178 inclusive |
| Sampling | 1 s interval, 2 s maximum age, 3 s maximum gap |
| NVIDIA query | 1 s timeout, verified GPU UUID and PCI identity |
| Initial watchdog and calibration | Watchdog zero. Launch the daemon with `--disable-calibration` |

Use the previously approved mapping. Confirm the signed profile identifies separate VRM and PCH readings in the `vrm` and `pch` roles and the exact approved tachometers. The template is not an approved profile. Never change a ceiling, minimum, mapping or timeout to obtain a pass.

## Native read-only preparation

Verify the local candidate identity, payload checksum and dependencies. Under separate read-only permission, collect firmware baseline and verify candidate descriptor reads with the same execution identity, procfs environment and staging intended for HAT-03.

```bash
"$PYTHON" "$KIT/jupiter_monitor.py" preflight --sys-root /sys --physical-read-only --profile "$PROFILE"
PYTHONPATH="$STAGE" "$PYTHON" "$KIT/descriptor_check.py" \
  --sys-root /sys --physical-read-only --profile "$PROFILE"
```

Record nct6687 driver identity and registration, visible `/proc/self/fd`, relevant permissions and readbacks for PWM4, mode and watchdog. These read checks cannot establish native write behavior. Before actuation, verify the authorized execution identity can access the intended attributes without expanding permissions or reaching unrelated controllers. Native mode-write and verified readback evidence can be collected only within separately authorized scope. Stop if the registry differs or driver compatibility remains unestablished. A firmware-only raw duty outside the manual range is informational here.

## Candidate configuration and exclusivity

Use a new private directory on an appropriate filesystem supporting file and directory fsync. Candidate config and journal must share that dedicated directory, away from production state. Verify the directory and inherited environment are isolated. Use only a separately approved initial idle duty.

```bash
PYTHONPATH="$STAGE" "$PYTHON" "$KIT/prepare_config.py" --sys-root /sys --physical-read-only \
  --profile "$PROFILE" --output "$TEST_CONFIG" --idle-duty "$APPROVED_IDLE_DUTY"
"$PYTHON" "$KIT/pre_actuation.py" --sys-root /sys --physical-read-only \
  --profile "$PROFILE" --production-journal "$PRODUCTION_JOURNAL" \
  --candidate-journal "$CANDIDATE_JOURNAL" --candidate-config "$TEST_CONFIG"
```

The gate checks visible competitors, expected inactive production state, journal paths, fresh candidate namespace, in-range starting PWM4, and firmware ownership. The authorized operator must establish production quiescence through an approved separately controlled procedure. This kit does not change services. A process snapshot cannot exclude every possible writer. Do not bypass the gate or adjust firmware to force an in-range reading. Independently verify the config has exactly one PWM4 control, normal and emergency bounds, master off, restore on exit and watchdog zero. Capture its hash and review the resolved hardware ID and sensor bindings with the second operator.

## Supervision and authorization boundary

Start independent read-only monitoring before any write. It must stay live through candidate acquisition, the held interval and handback. Start the applicable transition monitor and wait for a healthy sample before retiring the previous monitor. Use `pwm4-transition` through authorized acquisition/handback, `pwm4-held` for the held interval, and `firmware` once handback is confirmed. Do not hand over with a monitoring gap. Keep the evidence stream drained and the abort stream visible.

```bash
"$PYTHON" "$KIT/supervise_monitor.py" --sys-root /sys --physical-read-only \
  --profile "$PROFILE" --phase pwm4-transition
```

Within the separate authorized session, use the staged interpreter and private D-Bus with explicit `--session --config "$TEST_CONFIG" --disable-calibration`, `FANCONTROL_DISABLE=nvidia`, `PYTHONPATH="$STAGE"` and `FANCONTROL_STATE="$CANDIDATE_JOURNAL"`. Avoid inherited production notification and bus targets. Keep master disabled when the daemon starts. Verify the actual config, status and acceptance snapshot (an open disabled session), the calibration refusal and no hardware change. After explicit owner authorization and operator confirmation of the latest safe starting readings, issue only the approved bounded PWM4 changes at idle. Verify target, measured settling, independent temperature/RPM, watchdog zero and all unselected output modes. Use no calibration, deliberate heating or later-phase stimulus.

## Abort and verified handback

Abort on ceiling reached, threatening rise, low or missing RPM, stale readings, excess sample gap, monitor loss, out-of-range manual PWM, changed registration, unexpected header mode, nonzero watchdog, command/ownership/persistence error or uncertain handback. A missing alarm message does not make a supervisor nonzero exit acceptable. Remove optional load and request master disable if safe. Require a verified and persisted disable receipt, firmware mode 2 on all eight outputs, watchdog zero, no unaccounted ownership, and independently safe thermals/RPM for the approved verification interval.

An independent operator must have an approved safe-shutdown route outside FanControl and D-Bus. If disable or handback is unverified, the service is blocked, or cooling is uncertain, use that route without waiting on the candidate. The monitor reports failures and does not actuate. Review [recovery and reconciliation](RECOVERY.md) before any restart. Record both disposition and retained evidence. Stop at HAT-03.
