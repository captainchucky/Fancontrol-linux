#!/usr/bin/env python3
"""Independently supervise the read-only Jupiter monitor."""
import argparse
import json
import os
from pathlib import Path
import selectors
import subprocess
import sys
import time

from jupiter_monitor import finite, load_profile


def supervise(command, gap, expected=None, *, emit=print, alarm=None):
    if alarm is None:
        def alarm(reason):
            print(f"*** ABORT JUPITER ACCEPTANCE: {reason} ***", file=sys.stderr, flush=True)

    def abort(reason):
        alarm(reason)
        return 3

    try:
        child = subprocess.Popen(command, stdout=subprocess.PIPE)
    except OSError as exc:
        return abort(f"monitor failed to start: {exc}")
    boot = lambda: time.clock_gettime(time.CLOCK_BOOTTIME)
    deadline = boot() + gap
    partial = b""
    previous, count = None, 0
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(child.stdout, selectors.EVENT_READ)
            while True:
                remaining = deadline - boot()
                if remaining <= 0:
                    return abort("monitor silence or blocked read exceeded the sample gap")
                if not selector.select(min(remaining, 0.2)):
                    continue
                if boot() >= deadline:
                    return abort("monitor exceeded the sample gap")
                chunk = os.read(child.stdout.fileno(), 65536)
                if not chunk:
                    status = child.poll()
                    if status is None:
                        try:
                            status = child.wait(timeout=min(gap, max(0.001, deadline - boot())))
                        except subprocess.TimeoutExpired:
                            return abort("monitor closed its output without exiting")
                    if status == 0 and expected is not None and count == expected and not partial:
                        return 0
                    return abort(f"monitor exited unexpectedly (status {status}, samples {count})")
                partial += chunk
                if len(partial) > 1024 * 1024:
                    return abort("oversized monitor frame")
                while b"\n" in partial:
                    frame, partial = partial.split(b"\n", 1)
                    try:
                        sample = json.loads(frame)
                        timestamp = sample["monotonic"]
                        if sample["event"] != "sample" or not finite(timestamp):
                            raise ValueError("invalid monitor sample")
                    except (ValueError, TypeError, KeyError) as exc:
                        return abort(f"invalid monitor output: {exc}")
                    age = time.monotonic() - timestamp
                    if age < 0 or age >= gap or previous is not None and not 0 < timestamp - previous < gap:
                        return abort("stale, nonmonotonic or excessively spaced monitor samples")
                    if sample.get("ok") is not True:
                        emit(frame.decode())
                        return abort(f"monitor reported: {sample.get('issues', [])}")
                    count += 1
                    if expected is not None and count > expected:
                        return abort("monitor exceeded its requested sample count")
                    previous = timestamp
                    deadline = boot() + gap - age
                    emit(frame.decode())
    finally:
        child.stdout.close()
        if child.poll() is None:
            child.kill()  # Only the read-only monitor subprocess.
            try:
                child.wait(timeout=0.2)
            except subprocess.TimeoutExpired:
                pass  # A kernel-blocked monitor may remain pending until its driver call returns.


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", required=True, type=Path)
    parser.add_argument("--sys-root", required=True, type=Path)
    parser.add_argument("--physical-read-only", action="store_true")
    parser.add_argument("--phase", default="firmware",
                        choices=("firmware", "pwm4-held", "pwm4-transition", "watchdog-held", "watchdog-transition"))
    parser.add_argument("--samples", type=int)
    args = parser.parse_args()
    try:
        profile = load_profile(args.profile)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    if args.samples is not None and args.samples < 1:
        parser.error("--samples must be positive")
    command = [sys.executable, str(Path(__file__).with_name("jupiter_monitor.py")), "monitor",
               "--profile", str(args.profile), "--sys-root", str(args.sys_root), "--phase", args.phase]
    if args.physical_read_only:
        command.append("--physical-read-only")
    if args.samples is not None:
        command.extend(["--samples", str(args.samples)])
    return supervise(command, profile["max_sample_gap_seconds"], args.samples,
                     emit=lambda frame: print(frame, flush=True))


if __name__ == "__main__":
    raise SystemExit(main())
