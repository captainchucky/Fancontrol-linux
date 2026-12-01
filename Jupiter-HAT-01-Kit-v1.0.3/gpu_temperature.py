"""Identity-bound NVIDIA temperature query."""
import csv
import math
import re
import subprocess


TEMPERATURE = re.compile(r"[+-]?[0-9]+(?:\.[0-9]+)?")
UUID = re.compile(r"GPU-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)


def pci_identity(value):
    match = isinstance(value, str) and re.fullmatch(r"([0-9a-f]{4}|[0-9a-f]{8}):([0-9a-f]{2}):([0-9a-f]{2})\.([0-7])", value.lower())
    if not match:
        raise ValueError("invalid GPU PCI bus ID")
    return tuple(int(part, 16) for part in match.groups())


def bounded_query(argv, *, timeout):
    """Return on a timeout even if a killed driver query is still blocked."""
    process = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    try:
        stdout, _ = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        try:
            process.wait(timeout=0.05)
        except subprocess.TimeoutExpired:
            pass
        raise
    finally:
        process.stdout.close()
    return subprocess.CompletedProcess(argv, process.returncode, stdout)


def query(spec, *, physical, runner=None):
    if runner is None and not physical:
        raise ValueError("NVIDIA query is unavailable for a fake sysfs root without an injected source")
    runner = bounded_query if runner is None else runner
    try:
        result = runner(
            ["/usr/bin/nvidia-smi", f"--id={spec['uuid']}",
             "--query-gpu=uuid,pci.bus_id,temperature.gpu", "--format=csv,noheader,nounits"],
            timeout=spec["timeout_seconds"],
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError("NVIDIA temperature query timed out") from exc
    if result.returncode:
        raise ValueError(f"NVIDIA GPU unavailable (query exit {result.returncode})")
    try:
        rows = list(csv.reader(result.stdout.splitlines(), skipinitialspace=True, strict=True))
    except csv.Error as exc:
        raise ValueError("malformed NVIDIA GPU temperature record") from exc
    if len(rows) != 1 or len(rows[0]) != 3:
        raise ValueError("expected exactly one NVIDIA GPU temperature record")
    uuid, pci, temperature = (field.strip() for field in rows[0])
    if uuid.lower() != spec["uuid"].lower() or pci_identity(pci) != pci_identity(spec["pci_bus_id"]):
        raise ValueError("NVIDIA GPU identity mismatch")
    if not TEMPERATURE.fullmatch(temperature):
        raise ValueError("invalid NVIDIA GPU temperature")
    value = float(temperature)
    if not math.isfinite(value) or not -50 < value < 200:
        raise ValueError("NVIDIA GPU temperature outside valid range")
    return value
