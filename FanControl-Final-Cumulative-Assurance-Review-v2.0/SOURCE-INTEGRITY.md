# Source integrity and exact candidate

- Upstream baseline `d036f9d9f3c03be0283395024ada2ebc32087204`, version 1.1.1. The recorded linear work-package chain is WP1 `af95f07`, WP2 `33ef753`, WP3 `47d06a3`, WP4 `b4f42ea`, WP5 `c8135a7`. Full commit, parent and tree IDs appear in the history manifest.
- The current branch is `enhancement/reliable-fan-control`, HEAD `c8135a71b77a73a00b5465ca8ce65f1a785920d4`. The index was clean relative to HEAD. The tracked working tree contained the reviewed unstaged changes. Untracked artifacts and the pre-existing inventory are recorded in the status capture, and are not part of the candidate.
- The exact reviewed candidate is Git tree **`67e9de4592fb46a1024759edb962949938328dbb`**, reconstructed from pinned HEAD plus `FINAL-CUMULATIVE.patch`. There is no separate commit for that tree. The patch and source manifest digests are recorded in `manifests/candidate-identity.json`. This identifies the reviewed baseline; any approved fix intended for HAT-03 creates a different candidate identity and requires a new manifest.
- Sequential reconstruction from pristine upstream applied the WP1–WP5 patch and reproduced the original integration tree. It then applied INT-R01, the INT-R01 follow-up, and INT-R02 through INT-R08 in order. This matched the pinned-commit cumulative reconstruction and every tracked working-tree file, including Git executable modes. `manifests/INT-R08-only.txt` lists seven test files and no application files.
- The v1.0.4 payload was checked against its published checksum and compared with an archive of the original pinned application's `fancontrol/`, `LICENSE`, and `pyproject.toml`, including modes. The corrected application subset has its own file hash manifest. No new deployment payload was generated.

The complete source manifest includes every tracked path, mode, and SHA-256. The dependency manifest records build backend, Python constraint, runtime and optional metadata, plus platform prerequisites for the verification and candidate process. Observed Python, pytest, Qt, D-Bus, Gio/GLib versions came from the existing provisioned environment. The Fedora spec declares Python D-Bus, GObject and Qt dependencies. The Arch check dependency is pytest, with its runtime package listing Python, GObject, D-Bus, PySide6 and systemd. Direct-source and existing-package verification are distinct. No RPM or wheel was built or installed, and no native compatibility claim is based on the simulated environment.

## Reconstruct

```bash
pinned=c8135a71b77a73a00b5465ca8ce65f1a785920d4
mkdir -p "$cumulative"
git -C "$repo" archive "$pinned" | tar -x -C "$cumulative"
(cd "$cumulative" && git apply --check "$bundle/FINAL-CUMULATIVE.patch" && git apply "$bundle/FINAL-CUMULATIVE.patch")
python3 "$bundle/manifests/verify-source.py" "$cumulative" "$bundle/manifests/SOURCE.tsv"

git clone --shared --no-checkout "$repo" "$sequential"
(
    cd "$sequential"
    git checkout --detach d036f9d
    git apply --index "$bundle/patches/WP1-WP5.patch"
    test "$(git write-tree)" = "$(git rev-parse "$pinned^{tree}")"
    git apply --index "$bundle/patches/INT-R01.patch"
    git apply --index "$bundle/patches/INT-R01-follow-up.patch"
    for n in 02 03 04 05 06 07 08; do git apply --index "$bundle/patches/INT-R$n.patch"; done
    test "$(git write-tree)" = 67e9de4592fb46a1024759edb962949938328dbb
)
python3 "$bundle/manifests/verify-source.py" "$sequential" "$bundle/manifests/SOURCE.tsv"
```
