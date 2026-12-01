import pytest

from fancontrol.daemon.service import FanControlService
from fancontrol.hw.hwmon import HwmonBackend
from fancontrol.hw.registry import HardwareRegistry
from fancontrol.hw.simulator import Simulator


@pytest.fixture(autouse=True)
def isolated_test_environment(tmp_path, monkeypatch):
    empty_hwmon = tmp_path / "empty-hwmon"
    empty_hwmon.mkdir()
    monkeypatch.setenv("FANCONTROL_HWMON_ROOT", str(empty_hwmon))
    monkeypatch.setenv("FANCONTROL_DISABLE", "nvidia")
    monkeypatch.setenv("FANCONTROL_CONFIG", str(tmp_path / "config.json"))
    monkeypatch.setenv("FANCONTROL_STATE", str(tmp_path / "acquired.json"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    monkeypatch.delenv("NOTIFY_SOCKET", raising=False)


@pytest.fixture
def service_factory(isolated_test_environment):
    services = []

    def create(**kwargs):
        service = FanControlService(**kwargs)
        services.append(service)
        return service

    yield create

    for service in services:
        service.stop()
    leaked_workers = []
    registries = {}
    for service in reversed(services):
        registries[id(service.registry)] = service.registry
        running = []
        for worker in (service._thread, service._calibration_thread):
            if worker is not None:
                worker.join(timeout=2)
                if worker.is_alive():
                    running.append(worker.name)
        leaked_workers.extend(running)
        if not running and service._journal_lock is not None:
            service._journal_lock.close()
    assert not leaked_workers, f"simulated daemon workers did not stop: {leaked_workers}"
    for registry in registries.values():
        registry.close()


@pytest.fixture
def simulator(tmp_path):
    """A fake hwmon tree that reacts to the PWM values written to it."""

    sim = Simulator(tmp_path / "hwmon")
    sim.default_layout()
    sim.build()
    return sim


@pytest.fixture
def registry(simulator):
    reg = HardwareRegistry(backends=[HwmonBackend(root=simulator.root)])
    reg.discover()
    return reg


@pytest.fixture
def gigabyte_machine(tmp_path):
    """A machine shaped like the one the sample configuration came from.

    A Gigabyte board with an IT8689E super-I/O and six fan headers, an Intel
    CPU behind ``coretemp``, and an RTX 3070 with two fans.
    """

    from fancontrol.hw.simulator import Chip, Zone

    sim = Simulator(tmp_path / "hwmon")
    sim.chips = [
        Chip(
            dirname="hwmon0",
            name="it8689",
            zones=[
                Zone("fan1", max_rpm=3013), Zone("fan2", max_rpm=3013),
                Zone("fan3", max_rpm=1957), Zone("fan4", max_rpm=3013),
                Zone("fan5", max_rpm=422), Zone("fan6", max_rpm=3000),
            ],
        ),
        Chip(
            dirname="hwmon1",
            name="coretemp",
            # coretemp labels the package first, then one channel per core.
            extra_temps=["Package id 0", "Core 0", "Core 1", "Core 2", "Core 3"],
            has_pwm=False,
        ),
    ]
    sim.build()
    return sim


@pytest.fixture
def gigabyte_registry(gigabyte_machine):
    from .fake_nvidia import FakeNvidiaBackend

    reg = HardwareRegistry(
        backends=[HwmonBackend(root=gigabyte_machine.root), FakeNvidiaBackend()]
    )
    reg.discover()
    return reg


@pytest.fixture
def mock_nvidia_output():
    from unittest.mock import Mock

    from fancontrol.hw.base import DeviceInfo
    from fancontrol.hw.nvidia import NvidiaPwmOutput

    uuid = "GPU-example"
    device = DeviceInfo(key=uuid, chip="nvidia", label="Mock GPU", backend="nvidia", details={"uuid": uuid})
    nvml = Mock()
    nvml.device_uuid.return_value = uuid
    nvml.num_fans.return_value = 1
    return NvidiaPwmOutput(id=f"nvidia:{uuid}:pwm0", name="GPU fan", device=device, nvml=nvml), nvml
