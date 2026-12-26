"""Measure for checks/app-worktrees-shown.toml: an app's worktrees coming up on screen.

Reads the dashboard gateway's log (`logs/dashboards.log` in the devkit checkout) from
`DEVKIT_ACCEPTANCE_SINCE` on, when that is set, and prints four `name = value` lines about
one app:

- `worktrees_shown`: times one of its worktrees started serving;
- `failed_starts`: times it, or a worktree of it, was asked for and did not start;
- `slowest_start_seconds`: the longest of those starts;
- `most_awake_at_once`: the most of its servers up at one moment.

Stdlib only: `acceptance.py` runs it with the machine's Python.
"""

from __future__ import annotations

import datetime as dt
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

LINE = re.compile(r"^(?P<when>\S+) (?P<who>[^\s:]+): (?P<said>.*)$")
AWAKE = re.compile(r"^awake on \d+ after (?P<seconds>[\d.]+)s$")
FAILED = "could not wake: "
# What the gateway logs as it stops one, or finds it stopped.
ENDED = re.compile(r"asleep$|^exited \(|^stopped answering$|^stopped: ")
STARTING = re.compile(r"^\S+ gateway \d+ starting$")


@dataclass
class Tally:
    shown: int = 0
    failed: int = 0
    slowest: float = 0.0
    most: int = 0
    up: set[str] = field(default_factory=set)


def local_time(text: str) -> dt.datetime | None:
    try:
        return dt.datetime.fromisoformat(text).astimezone()
    except ValueError:
        return None


def tally(lines: list[str], app: str, since: dt.datetime | None = None) -> Tally:
    """What the log says of `app` and its worktrees, which it names `<app>/<worktree>`."""
    seen = Tally()
    for line in lines:
        if STARTING.match(line):
            seen.up.clear()  # a gateway takes its servers with it
            continue
        found = LINE.match(line)
        if found is None:
            continue
        when, who, said = found["when"], found["who"], found["said"]
        stamp = local_time(when)
        if stamp is None or who.partition("/")[0] != app or (since and stamp < since):
            continue
        if awake := AWAKE.match(said):
            seen.shown += "/" in who
            seen.slowest = max(seen.slowest, float(awake["seconds"]))
            seen.up.add(who)
            seen.most = max(seen.most, len(seen.up))
        elif said.startswith(FAILED):
            seen.failed += 1
        elif ENDED.search(said):
            seen.up.discard(who)
    return seen


def main(argv: list[str]) -> int:
    log = Path(argv[1]) / "logs" / "dashboards.log"
    try:
        lines = log.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        print(f"error: cannot read {log}: {exc}")
        return 1
    seen = tally(lines, argv[2], local_time(os.environ.get("DEVKIT_ACCEPTANCE_SINCE", "")))
    print(f"worktrees_shown = {seen.shown}")
    print(f"failed_starts = {seen.failed}")
    print(f"slowest_start_seconds = {seen.slowest}")
    print(f"most_awake_at_once = {seen.most}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
