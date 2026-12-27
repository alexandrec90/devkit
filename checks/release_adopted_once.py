"""Measure for checks/release-adopted-once.toml: does one release get one adoption per project.

Two readings, printed as `name = value` lines:

- `releases_adopted_twice`: adoption PRs GitHub lists, in every repository of devkit's owner,
  that were opened while another for the same release was still open there. Only releases that
  carry this check count, since the fix came with it and devkit has no install to count from.
  Until it is committed, every release of the last day does, which shows the symptom.
- `runs_overlapped`, `runs_that_adopted`, `runs_failed`: two processes run the checkout's own
  `upgrade-project.adopt_claimed` on devkit's origin, for a release that does not exist, the
  second while the first is held inside its adoption. Only the adoption itself is replaced, by
  a line saying it began, so no box is cut and no PR opened; the claim is given back.

Stdlib only: `acceptance.py` runs it with the machine's Python.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path

CHECK = "checks/release-adopted-once.toml"
TITLE = re.compile(r"^Adopt devkit (v\d+\.\d+\.\d+)\b")
ADOPTING = "probe: adopting"
FIELDS = "repository,title,number,createdAt,closedAt,state"
# One run is a claim, a question to GitHub and a release: seconds.
RUN_SECONDS = 120.0


def when(text: str) -> dt.datetime:
    """A time from GitHub or git, in UTC."""
    return dt.datetime.fromisoformat(text).astimezone(dt.UTC)


def adopted_twice(
    prs: Iterable[dict], since: dt.datetime, releases: set[str] | None = None
) -> list[str]:
    """Each adoption PR opened after `since` while an earlier one for its release was open,
    of `releases` alone when given.

    One opened after the other closed is a retry or a re-landing, not a duplicate."""
    found: list[str] = []
    open_until: dict[tuple[str, str], tuple[int, dt.datetime]] = {}
    for pr in sorted(prs, key=lambda pr: (when(pr["createdAt"]), pr["number"])):
        title = TITLE.match(pr["title"])
        if title is None or when(pr["createdAt"]) < since:
            continue
        if releases is not None and title[1] not in releases:
            continue
        key = (pr["repository"]["name"], title[1])
        is_open = pr["state"].lower() == "open"
        closed = dt.datetime.max.replace(tzinfo=dt.UTC) if is_open else when(pr["closedAt"])
        first = open_until.get(key)
        if first and when(pr["createdAt"]) < first[1]:
            found.append(f"{key[0]} #{pr['number']} beside #{first[0]}, {key[1]}")
        if first is None or closed > first[1]:
            open_until[key] = (pr["number"], closed)
    return found


def gh(*args: str) -> str:
    """gh's answer. A failure raises in its own words: no reading is not a clean one."""
    done = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=60, check=False)
    if done.returncode:
        raise RuntimeError(f"gh {args[0]} failed: {done.stderr.strip()}")
    return done.stdout


def git(checkout: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=checkout, capture_output=True, text=True, check=True)
    return done.stdout.strip()


def counted(checkout: Path) -> tuple[dt.datetime, set[str] | None]:
    """The time to count from, and the releases to count: None for all of them."""
    added = git(checkout, "log", "-1", "--diff-filter=A", "--format=%H %cI", "--", CHECK)
    if not added:
        return dt.datetime.now(dt.UTC) - dt.timedelta(days=1), None
    sha, at = added.split()
    return when(at), set(git(checkout, "tag", "--contains", sha).split())


def history(checkout: Path) -> list[str]:
    since, releases = counted(checkout)
    owner = re.split(r"[/:]", git(checkout, "remote", "get-url", "origin"))[-2]
    query = ["Adopt devkit in:title", "--owner", owner, "--created", f">={since:%Y-%m-%d}"]
    found = gh("search", "prs", *query, "--limit", "1000", "--json", FIELDS)
    return adopted_twice(json.loads(found), since, releases)


def adopt(checkout: Path, tag: str, hold: bool) -> int:
    """One run, in its own process; held inside the adoption until its stdin says otherwise."""
    sys.path[:0] = [str(checkout / "scripts" / name) for name in ("precommit", "hooks", ".")]
    from _loader import load_by_path

    upgrade = load_by_path("upgrade_project", checkout / "scripts" / "upgrade-project.py")

    def adopting(name: str, *_rest: object) -> object:
        print(ADOPTING, flush=True)
        if hold:
            sys.stdin.readline()
        return upgrade.Outcome(name, 0)

    upgrade.upgrade_one = adopting
    return upgrade.adopt_claimed("devkit", checkout, tag).code


def overlapping(checkout: Path) -> tuple[int, int, int]:
    """`(runs overlapped, runs that adopted, runs that failed)`."""
    tag = f"adopted-once-probe-{os.getpid()}"
    command = [sys.executable, "-u", __file__, str(checkout), tag]
    first = subprocess.Popen(
        [*command, "hold"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )
    said = []
    for line in first.stdout or ():
        said.append(line)
        if line.startswith(ADOPTING):
            break
    try:
        second = subprocess.run(
            command, stdout=subprocess.PIPE, text=True, timeout=RUN_SECONDS, check=False
        )
        overlapped = first.poll() is None
    finally:
        rest, _ = first.communicate("go on\n", timeout=RUN_SECONDS)
    text = "".join(said) + rest + second.stdout
    print(text, end="", file=sys.stderr)
    failed = sum(code != 0 for code in (first.returncode, second.returncode))
    return int(overlapped), text.count(ADOPTING), failed


def main(argv: list[str]) -> int:
    checkout = Path(argv[1]).resolve()
    if len(argv) > 2:
        return adopt(checkout, argv[2], len(argv) > 3)
    twice = history(checkout)
    for line in twice:
        print(line)
    print(f"releases_adopted_twice = {len(twice)}")
    overlapped, adopted, failed = overlapping(checkout)
    print(f"runs_overlapped = {overlapped}")
    print(f"runs_that_adopted = {adopted}\nruns_failed = {failed}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
