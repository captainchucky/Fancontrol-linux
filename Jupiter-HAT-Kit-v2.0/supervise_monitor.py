#!/usr/bin/env python3
"""Independently supervise the read-only Jupiter monitor."""
import argparse
import json
import os
from pathlib import Path
import queue
import selectors
import stat
import subprocess
import sys
import threading
import time

from jupiter_monitor import finite, load_profile

STARTUP_SECONDS = 5.0


def boottime():
    return time.clock_gettime(time.CLOCK_BOOTTIME)


class Deadlines:
    def __init__(self, started, startup, gap):
        self.started = started
        self.deadline = started + startup
        self.gap = gap
        self.previous = None

    def check(self, now):
        if now >= self.deadline:
            if self.previous is None:
                raise ValueError("monitor startup deadline exceeded before readiness")
            raise ValueError("monitor silence or blocked read exceeded the sample gap")

    def observe(self, event, timestamp, now):
        self.check(now)
        if not finite(timestamp) or not self.started <= timestamp <= now:
            raise ValueError("invalid or stale monitor timestamp")
        if self.previous is None:
            if event != "ready":
                raise ValueError("monitor sent data before readiness")
        elif event != "sample" or not 0 < timestamp - self.previous < self.gap:
            raise ValueError("unexpected, nonmonotonic or excessively spaced monitor frame")
        if now - timestamp >= self.gap:
            raise ValueError("stale monitor frame")
        self.previous = timestamp
        self.deadline = timestamp + self.gap


class Evidence:
    """Keep output I/O out of the deadline loop. Allow one outstanding frame."""
    def __init__(self, stream):
        self.pending = queue.Queue(maxsize=1)
        self.done = threading.Event()
        self.done.set()
        self.error = None
        self.stream = stream
        threading.Thread(target=self.write, daemon=True).start()

    def write(self):
        while True:
            frame = self.pending.get()
            try:
                if frame is None:
                    return
                self.stream.write(frame + "\n")
                self.stream.flush()
            except (OSError, ValueError) as exc:
                self.error = exc
                return
            finally:
                self.done.set()

    def send(self, frame):
        if self.error or not self.done.is_set():
            raise ValueError("monitor evidence output blocked or failed")
        self.done.clear()
        self.pending.put_nowait(frame)

    def close(self):
        try:
            self.pending.put_nowait(None)
        except queue.Full:
            pass


def notify(reason):
    message = ("*** ABORT JUPITER ACCEPTANCE: " + reason[:380] + " ***\n").encode()
    # Regular files can block despite O_NONBLOCK. Use a foreground stderr
    # terminal, dedicated pipe or socket for alarms.
    try:
        fd = sys.stderr.fileno()
        mode = os.fstat(fd).st_mode
        if not (stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode) or os.isatty(fd)):
            return
        blocking = os.get_blocking(fd)
        try:
            os.set_blocking(fd, False)
            os.write(fd, message)
        finally:
            os.set_blocking(fd, blocking)
    except (OSError, ValueError):
        pass  # Exit 3 is the independent failure indication if even stderr is unavailable.


def supervise(command, gap, expected=None, *, startup=STARTUP_SECONDS, evidence=None,
              alarm=notify, clock=boottime):
    deadlines = Deadlines(clock(), startup, gap)
    try:
        child = subprocess.Popen(command, stdout=subprocess.PIPE)
    except OSError as exc:
        alarm(f"monitor failed to start: {exc}")
        return 3
    partial = b""
    count = 0
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(child.stdout, selectors.EVENT_READ)
            while True:
                now = clock()
                deadlines.check(now)
                if evidence and evidence.error:
                    raise ValueError(f"monitor evidence output failed: {evidence.error}")
                if not selector.select(min(deadlines.deadline - now, 0.1)):
                    continue
                deadlines.check(clock())
                chunk = os.read(child.stdout.fileno(), 65536)
                if not chunk:
                    status = child.wait(timeout=max(0.001, deadlines.deadline - clock()))
                    if status == 0 and expected is not None and count == expected and not partial:
                        if evidence and not evidence.done.wait(max(0, deadlines.deadline - clock())):
                            raise ValueError("monitor evidence output blocked at completion")
                        deadlines.check(clock())
                        if evidence and evidence.error:
                            raise ValueError(f"monitor evidence output failed: {evidence.error}")
                        return 0
                    raise ValueError(f"monitor exited unexpectedly (status {status}, samples {count})")
                partial += chunk
                if len(partial) > 1024 * 1024:
                    raise ValueError("oversized monitor frame")
                while b"\n" in partial:
                    frame, partial = partial.split(b"\n", 1)
                    try:
                        record = json.loads(frame)
                        event = record["event"]
                        timestamp = record["boottime"]
                    except (ValueError, TypeError, KeyError) as exc:
                        raise ValueError(f"invalid monitor output: {exc}") from exc
                    deadlines.observe(event, timestamp, clock())
                    if event == "ready":
                        continue
                    if record.get("ok") is not True:
                        raise ValueError(f"monitor reported: {record.get('issues', [])}")
                    count += 1
                    if expected is not None and count > expected:
                        raise ValueError("monitor exceeded its requested sample count")
                    if evidence:
                        evidence.send(frame.decode())
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        alarm(str(exc))
        return 3
    finally:
        child.stdout.close()
        if child.poll() is None:
            child.kill()  # Only the read-only monitor subprocess.
            try:
                child.wait(timeout=0.2)
            except subprocess.TimeoutExpired:
                pass  # A kernel-blocked monitor may remain pending.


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
        profile = load_profile(args.profile, approved=args.physical_read_only)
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
    evidence = Evidence(sys.stdout)
    try:
        result = supervise(command, profile["max_sample_gap_seconds"], args.samples, evidence=evidence)
    finally:
        evidence.close()
    if result:
        # A blocked buffered stream may hold a Python I/O lock. Do not flush
        # or join it during interpreter shutdown after an abort.
        os._exit(result)
    return result


if __name__ == "__main__":
    raise SystemExit(main())
