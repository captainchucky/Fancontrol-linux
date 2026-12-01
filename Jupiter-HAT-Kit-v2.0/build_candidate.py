#!/usr/bin/env python3
"""Build an isolated, byte-reproducible application source payload."""

import argparse
import gzip
import hashlib
import json
import os
import subprocess
from pathlib import Path

REVISION = "b0279901e7bbe1639a1d187288dfc160ed237578"
TREE = "d09d941d4574383d874309bc7102b55641aafd2b"
ARTIFACT = "fancontrol-b027990-source.tar.gz"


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
    if git("rev-parse", f"{REVISION}^{{tree}}").decode().strip() != TREE:
        parser.error("candidate tree does not match the reviewed tree")
    archive = git("archive", "--format=tar", REVISION, "fancontrol", "LICENSE", "pyproject.toml")
    payload = gzip.compress(archive, mtime=0)
    args.out.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(payload).hexdigest()
    record = {
        "revision": REVISION,
        "git_tree": TREE,
        "integration_commit": "c8135a71b77a73a00b5465ca8ce65f1a785920d4",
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
