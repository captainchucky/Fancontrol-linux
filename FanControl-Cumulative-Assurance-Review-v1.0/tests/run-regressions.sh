#!/bin/bash
# Run unprivileged, with an existing Python environment and private D-Bus support.
set -eu
source_root="$(realpath "$1")"
bundle="$(realpath "$2")"
python="$(realpath -s "$3")"
test_root="$(mktemp -d)"
cd "$source_root"
mkdir -p "$test_root"/{empty,home,config,state,runtime,tmp}
chmod 700 "$test_root/runtime"
export HOME="$test_root/home" XDG_CONFIG_HOME="$test_root/config"
export XDG_STATE_HOME="$test_root/state" XDG_RUNTIME_DIR="$test_root/runtime"
export TMPDIR="$test_root/tmp" QT_QPA_PLATFORM=offscreen
export FANCONTROL_DISABLE=nvidia FANCONTROL_HWMON_ROOT="$test_root/empty"
export PYTHONPATH="$source_root:$bundle/tests" PYTEST_DISABLE_PLUGIN_AUTOLOAD=1
unset FANCONTROL_STATE FANCONTROL_CONFIG DBUS_SESSION_BUS_ADDRESS DBUS_SYSTEM_BUS_ADDRESS
export PYTHONDONTWRITEBYTECODE=1
run() {
  local name="$1" result=0
  shift
  { set -x; "$python" -m pytest -vv -ra --tb=long --junitxml="$bundle/logs/$name.xml" "$@" || result=$?; set +x; } > "$bundle/logs/$name.log" 2>&1
  printf '%s %s\n' "$name" "$result" >> "$bundle/logs/exits.txt"
}
run headless -p no_qt --ignore=tests/test_gui.py
run full
run private-dbus tests/test_daemon_lifecycle.py tests/test_dbus_interface.py
run repeat-1
run repeat-2
export FANCONTROL_TEST_SEED=72103
run shuffled-72103 -p shuffle_order
FANCONTROL_STATE="$test_root/shared.json" run shared-journal tests/test_service.py
