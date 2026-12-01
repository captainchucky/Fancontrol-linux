#!/usr/bin/env python3
"""Build an isolated, byte-reproducible application source payload."""

import argparse
import gzip
import hashlib
import json
import os
import subprocess
from pathlib import Path

REVISION = "c8135a71b77a73a00b5465ca8ce65f1a785920d4"
ARTIFACT = "fancontrol-c8135a7-source.tar.gz"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if os.geteuid() == 0:
        parser.error("build as an unprivileged user")

    def git(*cmd):
        return subprocess.check_output(["git", "-C", str(args.repo), *cmd])

    if git("rev-parse", f"{REVISION}^{{commit}}").decode().strip() != REVISION:
        parser.error("pinned commit not found")
    archive = git("archive", "--format=tar", REVISION, "fancontrol", "LICENSE", "pyproject.toml")
    payload = gzip.compress(archive, mtime=0)
    args.out.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(payload).hexdigest()
    record = {
        "revision": REVISION,
        "git_tree": git("rev-parse", f"{REVISION}^{{tree}}").decode().strip(),
        "artifact": ARTIFACT,
        "sha256": digest,
        "type": "importable source payload, no RPM or wheel",
    }
    with (args.out / ARTIFACT).open("xb") as stream:
        stream.write(payload)
    (args.out / "SHA256SUMS").write_text(f"{digest}  {ARTIFACT}\n")
    (args.out / "candidate.json").write_text(json.dumps(record, indent=2) + "\n")
    print(json.dumps(record, indent=2))


if __name__ == "__main__":
    main()
