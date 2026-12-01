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
export FANCONTROL_HWMON_ROOT="$test_root/empty" PYTHONPATH="$source_root"
export PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 PYTHONDONTWRITEBYTECODE=1
unset FANCONTROL_STATE FANCONTROL_CONFIG DBUS_SESSION_BUS_ADDRESS DBUS_SYSTEM_BUS_ADDRESS
run() {
    local label=$1
    shift
    (
        set -x
        "$python" -m pytest -vv -ra --tb=long --junitxml="$evidence/logs/$label.xml" "$@"
    ) > "$evidence/logs/$label.log" 2>&1
}
case "${4:-full}" in
    full) run full ;;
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
