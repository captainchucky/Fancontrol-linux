# INT-R08 test journal isolation

The original integration commit is `c8135a71b77a73a00b5465ca8ce65f1a785920d4`. The working baseline was reconstructed from the reviewed INT-R01 through INT-R07 cumulative patch, including the INT-R01 follow-up.

## Reproduction and correction

Pointing the original service tests at one inherited `FANCONTROL_STATE` path produced 15 passes, one assertion failure, and 45 setup errors on the reviewed INT-R07 source. The assertion in `test_partial_shutdown_keeps_only_failed_record_and_can_retry` found a journal record left by `test_journal_exists_before_first_hardware_write`. The setup errors reported `BlockingIOError: [Errno 11]` wrapped as ownership-journal lock failures. The earlier assurance review of the original integration candidate recorded 41 setup errors. The current result reproduces the mechanism on the expanded test suite. Complete tracebacks and JUnit XML are preserved in `logs/shared-before.*`.

The test environment now overrides inherited configuration and journal paths for each test, including the watchdog backup derived from the journal path. It provides a private empty fake hwmon fallback, disables the real NVIDIA backend for tests, redirects XDG config and state, and clears the systemd notification target. Explicit fixtures can still substitute fake backends or paths within their own scenario. After the correction, the service suite passed with inherited config and journal sentinels deliberately supplied. Both sentinel files remained byte-for-byte unchanged and no associated lock or zero-lease backup appeared.

The service factory tracks all instances created by an in-process scenario. Teardown stops and joins service and calibration workers, closes journal descriptors and closes simulated backend registries. A live worker causes a test error. Teardown does not retry failed handback or delete journals to force a pass. A test can still assert incomplete recovery, close a descriptor to model a crash, or start a second service against the same journal to test a conflict. Those states remain within that test's temporary directory.

The D-Bus fixture retains an intentional module-scoped subprocess scenario for ordinary and zero-lease hardware. Each scenario has a distinct temporary tree, config, journals and fresh private bus. Tests inspect the resulting observations. The parent isolates the process group and terminates it on failed communication. The helper reaps every daemon it starts, including error paths. The existing SIGTERM, SIGKILL, restart and handback assertions remain in force.

INT-R08 changes test infrastructure only. It leaves application source and prior corrections unchanged. No broader application defect was addressed.

## Reproduction commands

Apply `INT-R08.patch` to the reviewed INT-R07 tree or apply `INT-R01-R08-cumulative.patch` to the original pinned commit. Both routes were checked against the same tracked-file SHA-256 and executable-mode manifest. Use a fresh evidence directory to avoid overwriting the included logs.

Use Linux and Bash as an unprivileged user. The full suite requires Python with pytest, PySide6, dasbus, PyGObject/Gio and GLib, plus `dbus-run-session` and permission to bind local Unix sockets. Qt runs offscreen. The bundle records the exact observed versions in `logs/dependencies.txt`. Third-party pytest plugin autoload is disabled to keep ordering reproducible. The headless selection excludes the GUI test module and masks Qt imports within the already provisioned interpreter. QtNetwork-dependent update tests then skip through their original dependency guard. They run in the complete suite. The private D-Bus selection combines the process lifecycle tests with introspection tests.

```bash
mkdir -p "$evidence/logs"
cp "$bundle/test_fault_probes.py" "$bundle/no_qt.py" "$bundle/shuffle_order.py" "$evidence/"
for selection in shared-empty shared targeted full repeat shuffled headless dbus; do
    bash "$bundle/run-regressions.sh" "$source" "$evidence" "$python" "$selection"
done
python3 "$bundle/manifests/verify-source.py" "$source" "$bundle/manifests/SOURCE.tsv"
```

The `repeat` selection invokes three consecutive complete pytest runs with the same outer test environment. Each test still receives fresh temporary paths on every run. The `shuffled` selection uses the included pytest collection hook and seed **80417**. All original INT-R01 through INT-R07 fault probes run in the `targeted` selection.

Run the negative reproduction on a separate reviewed INT-R07 tree. It is expected to exit nonzero.

```bash
bash "$bundle/run-regressions.sh" "$reviewed_int_r07_source" "$evidence" "$python" shared-before
```

The original preserved baseline invocation used an empty temporary directory for fallback hwmon and an initially absent shared journal.

```bash
scratch=$(mktemp -d)
cd "$reviewed_int_r07_source"
env FANCONTROL_STATE="$scratch/shared.json" FANCONTROL_DISABLE=nvidia \
    FANCONTROL_HWMON_ROOT="$scratch" PYTHONPATH="$PWD" PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 \
    "$python" -m pytest -vv --tb=long --junitxml="$evidence/logs/shared-before.xml" \
    tests/test_service.py > "$evidence/logs/shared-before.log" 2>&1
```

All verification used simulated hardware and temporary paths. Independent review remains pending.
