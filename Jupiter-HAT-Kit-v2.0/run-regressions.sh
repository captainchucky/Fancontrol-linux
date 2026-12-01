#!/bin/bash
set -eu
source_root=$(realpath "$1")
evidence=$(realpath "$2")
python=$3
cd "$source_root"
test_root=$(mktemp -d)
mkdir -p "$test_root"/{empty,tmp,config,state,runtime}
chmod 700 "$test_root/runtime"
export TMPDIR="$test_root/tmp" XDG_CONFIG_HOME="$test_root/config"
export XDG_STATE_HOME="$test_root/state" XDG_RUNTIME_DIR="$test_root/runtime"
export QT_QPA_PLATFORM=offscreen FANCONTROL_DISABLE=nvidia
export FANCONTROL_HWMON_ROOT="$test_root/empty" PYTHONPATH="$source_root:$evidence"
export PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 PYTHONDONTWRITEBYTECODE=1
unset FANCONTROL_STATE FANCONTROL_CONFIG DBUS_SESSION_BUS_ADDRESS DBUS_SYSTEM_BUS_ADDRESS
run() {
    local label=$1
    shift
    (
        set -x
        "$python" -m pytest -vv -ra --tb=long --junitxml="$evidence/evidence/regression/$label.xml" "$@"
    ) > "$evidence/evidence/regression/$label.log" 2>&1
}
case "${4:-full}" in
    full) run full ;;
    residual) run residual "$evidence/probes/test_residual_assurance.py" ;;
    final-a) run final-a "$evidence/probes/test_residual_assurance.py" -k "test_rejected_critical_disable or test_master_disable_save_failure" ;;
    final-b) run final-b "$evidence/probes/test_residual_assurance.py" -k test_dual_zero_lease ;;
    final-c) run final-c "$evidence/probes/test_residual_assurance.py" -k "test_nvidia_ordinary_restore or test_nvidia_restore_retains" ;;
    storage-boundary) run storage-boundary "$evidence/probes/test_complete_storage_loss.py" ;;
    repeat)
        for run_index in 1 2 3; do run "consecutive-$run_index"; done
        ;;
    shuffled) FANCONTROL_TEST_SEED=80417 run shuffled-80417 -p shuffle_order ;;
    headless) run headless -p no_qt --ignore=tests/test_gui.py ;;
    dbus) run private-dbus tests/test_daemon_lifecycle.py tests/test_dbus_interface.py ;;
    shared-empty) FANCONTROL_STATE="$test_root/shared.json" run shared-empty tests/test_service.py ;;
    shared-before)
        FANCONTROL_STATE="$test_root/shared.json" run shared-before tests/test_service.py
        ;;
    shared)
        printf '%s\n' '{"sentinel":true}' > "$test_root/shared.json"
        cp "$test_root/shared.json" "$test_root/shared-original.json"
        printf '%s\n' '{"config_sentinel":true}' > "$test_root/shared-config.json"
        cp "$test_root/shared-config.json" "$test_root/shared-config-original.json"
        FANCONTROL_STATE="$test_root/shared.json" FANCONTROL_CONFIG="$test_root/shared-config.json" \
            run shared-after tests/test_service.py
        cmp "$test_root/shared.json" "$test_root/shared-original.json"
        cmp "$test_root/shared-config.json" "$test_root/shared-config-original.json"
        test ! -e "$test_root/shared.json.lock"
        test ! -e "$test_root/shared.json.zero-lease-faults"
        printf '%s\n' 'Inherited journal and config sentinels verified unchanged and no associated lock or backup created.' \
            > "$evidence/evidence/regression/shared-sentinels.txt"
        ;;
    targeted)
        run r01-original "$evidence/test_fault_probes.py" -k test_zero_lease_restart_restores_jupiter_like_output
        run r02-original "$evidence/test_fault_probes.py" -k test_master_enable_rechecks_firmware_start_range_on_first_manual_mutation
        run original-r03 "$evidence/test_fault_probes.py" -k test_replacement_between_identity_check_and_mode_write
        run original-r04 "$evidence/test_fault_probes.py" -k test_reload_cannot_clear_critical
        run original-r05 "$evidence/test_fault_probes.py" -k test_late_renewal
        run original-r06 "$evidence/test_fault_probes.py" -k test_master_disable_waits
        run original-r07 "$evidence/test_fault_probes.py" -k test_renewal_with_unverified_zero
        run targeted tests/test_hwmon.py tests/test_service.py tests/test_watchdog.py tests/test_safety.py tests/test_safety_checkpoint.py
        ;;
    *) exit 2 ;;
esac
