# Source integrity to date

Reconstruction was performed in a temporary clone. The earlier integration archive supplied the existing cumulative patch, preserved under `manifests/`. The staged patch applied cleanly to pristine `d036f9d`. Both `git write-tree` on the applied index and `git rev-parse c8135a7^{tree}` returned `7bc404cd0c90a1e052ffda6b5ceffcb97561e746`. Git tree equality includes tracked bytes, paths and Git executable modes. The application checkout was not edited.

```bash
git clone --shared --no-checkout "$repo" "$temporary/source"
cd "$temporary/source"
git checkout --detach d036f9d
git apply --check --index "$bundle/manifests/FanControl-WP1-WP5.patch"
git apply --index "$bundle/manifests/FanControl-WP1-WP5.patch"
git write-tree
git rev-parse c8135a71b77a73a00b5465ca8ce65f1a785920d4^{tree}
```

HAT v1.0.4 metadata names the same pinned tree and lists payload SHA-256 `b3deeea4e93764a4857c12ccc2df9ff73e47d64fa0eab6c4e594424cd6044264`. The prior HAT kit delivery verified the payload hash and compared its application files to the pinned checkout. This review had inspected the HAT builder, which archives only `fancontrol/`, `LICENSE` and `pyproject.toml`. Fresh archive-to-tree byte and mode comparison, complete source-file digest manifest, and final dependency/packaging consistency review were pending at the stop request. `SHA256SUMS` covers evidence included in this interim ZIP.
