"""Measure for checks/idle-retry-updates-wsl.toml and checks/owed-run-lands-wsl.toml: whether
a pass nobody's use of the PC held back brought the WSL update.

Reads `logs/machine-apps.log` in the devkit checkout and WSL's own record of its version.
The log counts from `DEVKIT_ACCEPTANCE_SINCE` or from 12 hours after the elevated worker
here was installed, the later: the worker refuses the request, a merge reaches it only by
a reinstall, and the window open at that moment is the old copy's. Prints `name = value` lines:

- `idle_passes`: passes that could have updated WSL (`could_update`), whatever came of it.
  This is the case the checks wait for, so it counts the occasion and never the success:
  counting the success read a pass that failed as one still to come;
- `wsl_left_behind`: 1 when there was such a pass and WSL is still at `STUCK_AT`, else 0;
- `wsl_moved`: 1 when the installed WSL is newer than `STUCK_AT`, else 0. For the reader:
  the two above can hold together only when it is 1;
- `stops_refused`: passes that stopped Docker Desktop for an upgrade and were then told
  their request was dropped.

Stdlib only: `acceptance.py` runs it with the machine's Python.
"""

from __future__ import annotations

import datetime as dt
import os
import re
import subprocess
import sys
from pathlib import Path

STUCK_AT = (2, 6, 3)
RUN = re.compile(r"^=== (\d{4}-\d\d-\d\d \d\d:\d\d)$", re.M)
STOPPED = "stopped Docker Desktop for its upgrade"
DROPPED = "request dropped"
# What a pass says when it could not have updated WSL: Docker was up under someone using the
# PC, winget could not be reached for a listing, or it was run by hand to report only.
NO_CHANCE = (
    "held Docker and WSL for another night: someone is using this PC",
    "offline: winget's listing",
    "dry run -- pass --yes to upgrade",
)
WORKER = Path(r"C:\ProgramData\devkit\elevated\elevated_worker.py")
# `elevated_worker.APPS_EVERY`.
WINDOW = dt.timedelta(hours=12)
WSL_RECORD = (
    r"C:\Windows\System32\reg.exe",
    "query",
    # A registry key, which the scanner takes for one of the other kind.
    r"HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Lxss\MSI",  # pragma: allowlist secret
    "/v",
    "Version",
)
VERSION = re.compile(r"^\s*Version\s+REG_SZ\s+(\d+(?:\.\d+)+)\s*$", re.M)


def local_time(text: str) -> dt.datetime | None:
    """`text` as a local, zoneless moment, which is how the artifact stamps its runs."""
    try:
        moment = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    return moment.astimezone().replace(tzinfo=None) if moment.tzinfo else moment


def counted_from(since: str, worker: Path) -> dt.datetime | None:
    """The later of `since` and one rate-limit window past `worker`'s install, None when
    neither is known. A window the copy before it opened says nothing of what it held."""
    known = [moment] if (moment := local_time(since)) else []
    try:
        known.append(dt.datetime.fromtimestamp(worker.stat().st_mtime) + WINDOW)
    except OSError:
        pass  # No worker here: nothing was refused by one, so `since` alone decides.
    return max(known, default=None)


def runs_from(log: str, since: dt.datetime | None) -> list[str]:
    """What each run from `since` on said, every run when it is None."""
    parts = RUN.split(log)
    return [
        body
        for when, body in zip(parts[1::2], parts[2::2], strict=True)
        if since is None or dt.datetime.strptime(when, "%Y-%m-%d %H:%M") >= since
    ]


def could_update(body: str) -> bool:
    """Whether a run had its chance at WSL: any that does not say why not (`NO_CHANCE`). So
    a Docker that would not stop or answer, a worker that held WSL again, dropped the
    request or failed, and a run that never saw WSL behind are all chances it wasted."""
    return not any(why in body for why in NO_CHANCE)


def stops_refused(runs: list[str]) -> int:
    """How many of `runs` stopped Docker and had their request dropped."""
    return sum(STOPPED in body and DROPPED in body for body in runs)


def moved(record: str) -> int | None:
    """1 when WSL's record names a version past `STUCK_AT`, 0 when not, None unread."""
    found = VERSION.search(record)
    if found is None:
        return None
    return int(tuple(int(part) for part in found[1].split("."))[:3] > STUCK_AT)


def main(argv: list[str]) -> int:
    path = Path(argv[1]) / "logs" / "machine-apps.log"
    try:
        log = path.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"error: cannot read {path}: {exc}")
        return 1
    done = subprocess.run(WSL_RECORD, capture_output=True, text=True, timeout=30, check=False)
    wsl = moved(done.stdout)
    if wsl is None:
        print("error: WSL's record of its version could not be read")
        return 1
    since = counted_from(os.environ.get("DEVKIT_ACCEPTANCE_SINCE", ""), WORKER)
    runs = runs_from(log, since)
    idle_passes = sum(could_update(body) for body in runs)
    print(f"idle_passes = {idle_passes}")
    print(f"wsl_left_behind = {int(idle_passes > 0 and not wsl)}")
    print(f"wsl_moved = {wsl}")
    print(f"stops_refused = {stops_refused(runs)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
