"""Verify the patched tree's modes and SHA-256 digests."""
import hashlib
import os
from pathlib import Path
import stat
import sys

root, manifest = map(Path, sys.argv[1:])
for line in manifest.read_text().splitlines()[1:]:
    expected_mode, expected_digest, name = line.split("\t")
    path = root / name
    if path.is_symlink():
        mode, content = "120000", os.fsencode(os.readlink(path))
    else:
        mode = "100755" if path.stat().st_mode & stat.S_IXUSR else "100644"
        content = path.read_bytes()
    if mode != expected_mode or hashlib.sha256(content).hexdigest() != expected_digest:
        raise SystemExit(f"manifest mismatch: {name}")
