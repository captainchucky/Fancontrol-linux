"""Expected-safety probe for the complete-loss boundary, outside the app suite."""
import pytest

from fancontrol.core import config as config_module
from fancontrol.daemon import state
from tests.test_watchdog import enable, machine

pytest_plugins = ["tests.conftest"]


def test_all_fault_writes_fail_and_storage_recovers_before_restart(machine, monkeypatch):
    fake, start, journal = machine
    previous = start()
    first, _ = enable(previous)
    previous.config.settings.watchdog_seconds = 0
    previous.tick()
    key = previous._watchdogs.key(first)
    original = journal.read_bytes()
    acceptance = previous._acceptance_path.read_bytes()

    def unavailable(*_args, **_kwargs):
        raise OSError("injected total storage outage")

    with monkeypatch.context() as patch:
        patch.setattr(state, "save", unavailable)
        patch.setattr(config_module, "save_acceptance", unavailable)
        first.watchdog.path.write_text("60")
        assert previous.tick()["watchdogs"][key]["fault_persistence"] == "unavailable"
    assert journal.read_bytes() == original
    assert previous._acceptance_path.read_bytes() == acceptance
    previous._journal_lock.close()
    first.watchdog.path.write_text("0")

    before = len(fake.calls)
    restarted = start()
    status = restarted.get_status()
    assert status["configuration"]["reconciliation_required"]
    assert not restarted.config.settings.control_enabled
    observed = (status["watchdogs"][key]["fault"], len(fake.calls) - before,
                first.enable_path.read_text().strip(), journal.exists())
    assert observed[0] and observed[1:] == (0, "1", True), observed
