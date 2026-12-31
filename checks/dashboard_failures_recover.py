"""Measure for checks/dashboard-failures-recover.toml: what became of each dashboard that
did not start.

Reads the dashboard gateway's log (`logs/dashboards.log` in the devkit checkout) from
`DEVKIT_ACCEPTANCE_SINCE` on, when that is set, and prints three `name = value` lines about
the dashboards this PC runs itself:

- `failed_starts`: times one was asked for and did not start;
- `left_failed`: those failing for 90 minutes that neither started nor reached a fixer;
- `left_failed_with_docker_up`: those that failed on Docker being down and have not been
  tried for half an hour, though Docker answers now.

Stdlib only: `acceptance.py` runs it with the machine's Python.
"""

from __future__ import annotations

import datetime as dt
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

LINE = re.compile(r"^(?P<when>\S+) (?P<who>[^\s:]+): (?P<said>.*)$")
ELSEWHERE = re.compile(r"^runs on \S+; forwarded over ssh$")
AWAKE = re.compile(r"^(awake on \d+ after |found awake, adopted$)")
FAILED = re.compile(r"^could not wake: ")
DOCKER = re.compile(r"Docker is not answering|docker API|docker daemon|docker compose up")
REPORTED = re.compile(r"^failing for \d+ min; on the ledger for a fixer$")

REACHED_WITHIN = dt.timedelta(minutes=90)
TRIED_WITHIN = dt.timedelta(minutes=30)


@dataclass
class Failing:
    """One dashboard's failures since it last served."""

    first: dt.datetime
    last: dt.datetime
    docker: bool = False
    reported: bool = False


def local_time(text: str) -> dt.datetime | None:
    try:
        return dt.datetime.fromisoformat(text).astimezone()
    except ValueError:
        return None


def read(lines: list[str], since: dt.datetime | None = None) -> tuple[int, list[Failing]]:
    """How often a dashboard of this PC failed to start, and those still failing."""
    parsed = [found for line in lines if (found := LINE.match(line))]
    away = {found["who"] for found in parsed if ELSEWHERE.match(found["said"])}
    failures = 0
    failing: dict[str, Failing] = {}
    for found in parsed:
        who, said, stamp = found["who"], found["said"], local_time(found["when"])
        if stamp is None or who in away or (since and stamp < since):
            continue
        if FAILED.match(said):
            failures += 1
            one = failing.setdefault(who, Failing(stamp, stamp))
            one.last, one.docker = stamp, bool(DOCKER.search(said))
        elif AWAKE.match(said):
            failing.pop(who, None)
        elif REPORTED.match(said) and who in failing:
            failing[who].reported = True
    return failures, list(failing.values())


def docker_answers() -> bool:
    argv = ["docker", "version", "--format", "{{.Server.Version}}"]
    try:
        done = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0 and bool(done.stdout.strip())


def main(argv: list[str]) -> int:
    log = Path(argv[1]) / "logs" / "dashboards.log"
    try:
        lines = log.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        print(f"error: cannot read {log}: {exc}")
        return 1
    now = dt.datetime.now().astimezone()
    failures, failing = read(lines, local_time(os.environ.get("DEVKIT_ACCEPTANCE_SINCE", "")))
    left = [one for one in failing if not one.reported and now - one.first > REACHED_WITHIN]
    untried = [one for one in failing if one.docker and now - one.last > TRIED_WITHIN]
    print(f"failed_starts = {failures}")
    print(f"left_failed = {len(left)}")
    print(f"left_failed_with_docker_up = {len(untried) if untried and docker_answers() else 0}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
