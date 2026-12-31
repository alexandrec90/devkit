"""Measure for checks/idle-chrome-ended.toml: does a Chrome with no window get ended?

    idle_chrome_ended.py DEVKIT

DEVKIT is the installed checkout, whose `logs/` the job writes. Changes nothing. Prints:

- `idle_chromes_ended`: Chromes the job ended for having no window, since the install;
- `idle_chrome_left`: 1 when its latest pass found one it could not end or could not judge.

Deliberately shares no code with the job it judges. Stdlib only: `acceptance.py` runs it
with the machine's Python.
"""

from __future__ import annotations

import datetime as dt
import os
import sys
from collections.abc import Iterable
from pathlib import Path


def lines_of(path: Path) -> list[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []


def ended(history: Iterable[str], since: dt.datetime) -> int:
    """`<when> chrome pid <n>: no window open, ...` lines since the install."""
    count = 0
    for line in history:
        when, _, what = line.partition(" ")
        if not (what.startswith("chrome pid ") and "no window open" in what):
            continue
        try:
            count += dt.datetime.fromisoformat(when) >= since
        except ValueError:
            continue
    return count


def left(latest: Iterable[str]) -> int:
    return int(any(x.startswith("chrome pid ") and not x.endswith("-- reaped") for x in latest))


def main(argv: list[str]) -> int:
    logs = Path(argv[0]) / "logs"
    installed = os.environ.get("DEVKIT_ACCEPTANCE_SINCE")
    since = dt.datetime.fromisoformat(installed) if installed else dt.datetime.min
    if since.tzinfo is not None:
        since = since.astimezone().replace(tzinfo=None)
    print(f"idle_chromes_ended = {ended(lines_of(logs / 'reap-stale.history.log'), since)}")
    print(f"idle_chrome_left = {left(lines_of(logs / 'reap-stale.log'))}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
