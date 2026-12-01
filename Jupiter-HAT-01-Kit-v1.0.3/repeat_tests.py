#!/usr/bin/env python3
"""Repeat only the simulated kit suite, optionally with CPU contention."""
import argparse
import os
from pathlib import Path
import subprocess
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, required=True)
    parser.add_argument("--contend", action="store_true")
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs must be positive")
    burners = []
    try:
        if args.contend:
            cpu = min(os.sched_getaffinity(0))
            os.sched_setaffinity(0, {cpu})
            for _ in range(3):
                burners.append(subprocess.Popen([sys.executable, "-c", "while True: pass"]))
        for index in range(args.runs):
            print(f"Run {index + 1}/{args.runs}, CPU contention={args.contend}", flush=True)
            subprocess.run([sys.executable, "-m", "unittest", "-v", "test_kit"],
                           cwd=Path(__file__).resolve().parent, timeout=40, check=True)
    finally:
        for process in burners:
            process.terminate()
        for process in burners:
            process.wait()


if __name__ == "__main__":
    main()
