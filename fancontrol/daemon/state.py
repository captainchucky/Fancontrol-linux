"""Remembering which outputs the daemon holds, in case it does not stop cleanly.

Stopping normally puts every ``pwm*_enable`` back the way the firmware had it.
Being killed does not, and the fan then stays pinned at whatever percentage it
was last given - a stuck fan that no later run will touch, because a fresh
daemon has no reason to think that output is anything to do with it.

So while an output is held, it is recorded here along with what restoring it
needs. The next start reads the file, tries to restore each listed output and removes only verified records.

The default file under ``/run`` survives daemon termination within the boot.
It does not provide evidence across reboot. Startup must independently verify
the boot and device registration before replay.
"""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
from pathlib import Path
from typing import Any, BinaryIO

DEFAULT_PATH = Path("/run/fancontrold/acquired.json")


def state_path(default: Path = DEFAULT_PATH) -> Path:
    return Path(os.environ.get("FANCONTROL_STATE", default))


def lock(path: Path) -> BinaryIO:
    """Serialize recovery and journal updates by processes using this path."""
    _ensure_directory(path.parent)
    stream = path.with_name(f"{path.name}.lock").open("ab")
    try:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        stream.close()
        raise OSError(f"cannot lock ownership journal {path}: {exc}") from exc
    return stream


def boot_id() -> str:
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def load(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (ValueError, OSError) as exc:
        raise OSError(f"cannot read ownership journal {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise OSError(f"invalid ownership journal {path}: expected an object")
    # Keep malformed entries on disk for review. The backend validates each
    # record against the discovered output before any recovery writes.
    return raw


def save(held: dict[str, Any], path: Path) -> None:
    temporary = None
    try:
        if not held:
            path.unlink(missing_ok=True)
            _sync_directory(path.parent)
            return
        _ensure_directory(path.parent)
        with tempfile.NamedTemporaryFile(
            mode="w", dir=path.parent, prefix=f".{path.name}.", delete=False
        ) as stream:
            temporary = Path(stream.name)
            json.dump(held, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        _sync_directory(path.parent)
    except OSError as exc:
        raise OSError(f"cannot update ownership journal {path}: {exc}") from exc
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _ensure_directory(path: Path) -> None:
    if not path.is_dir():
        _ensure_directory(path.parent)
        path.mkdir(exist_ok=True)
    # Also verify the directory entry on retry after a failed parent sync.
    if path.parent != path:
        _sync_directory(path.parent)
