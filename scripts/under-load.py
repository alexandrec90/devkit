#!/usr/bin/env python3
"""Run a command as if this PC's CPU were saturated, without saturating it for anyone else.

A session that has to see how something behaves on a busy PC used to write its own
burner. ebcc124f: on 2026-12-24 a robo QA session ran one spinning process per core for
460 s, at the normal priority every session's commands have. Every scheduled job runs
below normal, so for eight minutes none got a turn: the resource sampler did not start,
and social-scraper's scrape failed after three minutes of connects that could not finish,
against a database that had been up all along.

The command and the burners here run together at the *lowest* priority instead. Between
themselves they contend as they would on a saturated PC, and anything else that wants
the CPU takes it from both. Where the priority cannot be lowered nothing is run.

    python scripts/under-load.py [--workers N] [--after SECONDS] -- <command> [args...]

The exit code is the command's. The burners end with this process however it ends,
killed included: each one's stdin is a pipe only this process holds open.

Stdlib only. Tested in `tests/test_under_load.py`.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import low_priority

EXIT_REFUSED = 2
EXIT_NOT_FOUND = 127

# The read returns once the pipe's other end is closed, which the OS does for a killed
# parent too: no burner can outlive the run that wanted it.
BURNER = """
import os, sys, threading
def leave():
    sys.stdin.buffer.read()
    os._exit(0)
threading.Thread(target=leave, daemon=True).start()
while True:
    pass
"""


def start_burners(count: int) -> list[subprocess.Popen[bytes]]:
    """`count` processes that each keep one core busy until their stdin closes."""
    argv = [sys.executable, "-c", BURNER]
    return [subprocess.Popen(argv, stdin=subprocess.PIPE) for _ in range(count)]


def stop_burners(burners: Sequence[subprocess.Popen[bytes]]) -> None:
    for burner in burners:
        burner.kill()
    for burner in burners:
        burner.wait()
        if burner.stdin:
            burner.stdin.close()


@contextlib.contextmanager
def load(workers: int, after: float) -> Iterator[None]:
    """`workers` burners from `after` seconds in until the block ends."""
    burners: list[subprocess.Popen[bytes]] = []
    done = threading.Event()

    def begin() -> None:
        if not done.wait(after):
            burners.extend(start_burners(workers))

    starter = threading.Thread(target=begin)
    starter.start()
    if not after:
        starter.join()
    try:
        yield
    finally:
        done.set()
        starter.join()
        stop_burners(burners)


def run(
    command: Sequence[str],
    workers: int,
    after: float = 0,
    lower: Callable[[], bool] = low_priority.lowest,
) -> int:
    """`command`'s exit code, run under the load; refused where the load would be felt."""
    exe = shutil.which(command[0])
    if not exe:
        print(f"under-load: {command[0]} is not on PATH", file=sys.stderr)
        return EXIT_NOT_FOUND
    if not lower():
        print(
            "under-load: this PC refused the lowest priority, so the load would starve "
            "everything else on it; nothing was run",
            file=sys.stderr,
        )
        return EXIT_REFUSED
    with load(workers, after):
        return subprocess.run([exe, *command[1:]], check=False).returncode


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument(
        "--workers", type=int, default=os.cpu_count() or 1, help="cores to burn (default: all)"
    )
    parser.add_argument(
        "--after", type=float, default=0, help="seconds into the command the load begins"
    )
    parser.add_argument("command", nargs="+", help="what to run, after `--`")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return run(args.command, args.workers, args.after)


if __name__ == "__main__":
    sys.exit(main())
