"""The daemon's start and stop, exercised as a real process on a real bus.

This is the only test that runs the daemon the way systemd does. It exists
because of a bug nothing else could have caught: SIGTERM ran the handler and
logged "shutting down", but the GLib main loop was never told to quit, so the
process sat there until systemd killed it twenty seconds later - and the step
that hands every fan back to the firmware never ran. The machine was left with
its fans stuck wherever the daemon had last set them, on every reboot.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("dasbus", reason="the daemon needs dasbus to publish itself")

HELPER = Path(__file__).resolve().parent / "daemon_lifecycle_helper.py"

pytestmark = pytest.mark.skipif(
    shutil.which("dbus-run-session") is None,
    reason="dbus-run-session is needed to give the daemon a private bus",
)


def _helper_env() -> dict[str, str]:
    """Let the helper import the same fancontrol these tests import.

    pytest puts the source tree on its own sys.path, which a child process
    does not inherit; without this the helper only worked where the program
    happened to be installed too, and failed in a packager's check().
    """

    import fancontrol

    source = str(Path(fancontrol.__file__).resolve().parent.parent)
    paths = [source, *filter(None, os.environ.get("PYTHONPATH", "").split(os.pathsep))]
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(paths)}
    for key in ("DBUS_SESSION_BUS_ADDRESS", "DBUS_SYSTEM_BUS_ADDRESS", "NOTIFY_SOCKET"):
        env.pop(key, None)
    return env


@pytest.fixture(scope="module", params=[False, True], ids=["ordinary", "zero-lease"])
def lifecycle(tmp_path_factory, request):
    workdir = tmp_path_factory.mktemp("lifecycle")
    extra = ["--watchdog-capable"] if request.param else []
    with subprocess.Popen(
        ["dbus-run-session", "--", sys.executable, str(HELPER), str(workdir), *extra],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True,
        cwd=str(Path(__file__).resolve().parent.parent),
        env=_helper_env(),
    ) as process:
        try:
            stdout, stderr = process.communicate(timeout=180)
        except BaseException:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.communicate(timeout=5)
            raise
    if process.returncode != 0 or not stdout.strip():
        pytest.fail(f"helper failed: {process.returncode}\n{stdout}\n{stderr}")
    return {**json.loads(stdout.strip().splitlines()[-1]),
            "watchdog_capable": request.param}


def test_the_daemon_publishes_itself(lifecycle):
    assert lifecycle["published"] is True, lifecycle.get("log", "")


def test_it_takes_the_fan_over_while_running(lifecycle):
    assert lifecycle["enable_while_running"] == "1"


def test_sigterm_ends_it_promptly(lifecycle):
    """Without loop.quit() this sat until systemd aborted it."""

    assert lifecycle["exit_seconds"] is not None, "the daemon did not exit within 10s"
    assert lifecycle["exit_seconds"] < 5


def test_it_exits_cleanly_rather_than_being_killed(lifecycle):
    assert lifecycle["returncode"] == 0


def test_the_firmware_gets_the_fan_back(lifecycle):
    """The part that actually matters: a stuck fan is a hot machine."""

    assert lifecycle["enable_after_stop"] == "2"
    assert lifecycle["shutdown_state_removed"] is True


def test_it_says_so_in_the_log(lifecycle):
    assert "restored acquired outputs to their saved settings" in lifecycle["log"]


# ----------------------------------------------------------------------
# what happens when it is killed rather than stopped


def test_a_held_output_is_recorded_while_running(lifecycle):
    assert lifecycle["crash_enable_while_running"] == "1"
    assert lifecycle["crash_state_file_written"] is True
    seconds = list(lifecycle["crash_watchdog_markers"].values())
    assert seconds == ([0] if lifecycle["watchdog_capable"] else [])


def test_killing_it_leaves_the_fan_pinned(lifecycle):
    """The situation the recovery exists for: nothing handed the fan back."""

    assert lifecycle["crash_enable_after_kill"] == "1"


def test_the_next_start_hands_the_fan_back(lifecycle):
    """Every control is switched off, so only the recovery can explain this."""

    assert lifecycle["crash_enable_after_recovery"] == "2"
    assert "held by a previous run" in lifecycle["crash_recovery_log"]
    assert lifecycle["crash_state_removed_after_recovery"] is True
    if lifecycle["watchdog_capable"]:
        assert lifecycle["watchdog_after_recovery"] == "0"
