"""Remembering which outputs the daemon holds, in case it does not stop cleanly.

Stopping normally puts every ``pwm*_enable`` back the way the firmware had it.
Being killed does not, and the fan then stays pinned at whatever percentage it
was last given - a stuck fan that no later run will touch, because a fresh
daemon has no reason to think that output is anything to do with it.

So while an output is held, it is recorded here along with what restoring it
needs. The next start reads the file, tries to restore each listed output and removes only verified records.

The file lives under ``/run``, which is exactly the right lifetime: it survives
a crash, and a reboot wipes it because a reboot reloads the driver and resets
the outputs anyway.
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
    path.parent.mkdir(parents=True, exist_ok=True)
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
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", dir=path.parent, prefix=f".{path.name}.", delete=False
        ) as stream:
            temporary = Path(stream.name)
            json.dump(held, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except OSError as exc:
        raise OSError(f"cannot update ownership journal {path}: {exc}") from exc
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
