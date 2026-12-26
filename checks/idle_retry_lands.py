"""Measure for checks/idle-retry-updates-wsl.toml: whether stopping Docker bought the update.

Reads `logs/machine-apps.log` in the devkit checkout and WSL's own record of its version.
The log counts from `DEVKIT_ACCEPTANCE_SINCE` or from 12 hours after the elevated worker
here was installed, the later: the worker refuses the request, a merge reaches it only by
a reinstall, and the window open at that moment is the old copy's. Prints two `name = value` lines:

- `wsl_moved`: 1 when the installed WSL is newer than `STUCK_AT`, else 0;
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


def stops_refused(log: str, since: dt.datetime | None) -> int:
    """How many runs from `since` on stopped Docker and had their request dropped."""
    parts = RUN.split(log)
    runs = zip(parts[1::2], parts[2::2], strict=True)
    return sum(
        STOPPED in body and DROPPED in body
        for when, body in runs
        if since is None or dt.datetime.strptime(when, "%Y-%m-%d %H:%M") >= since
    )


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
    print(f"wsl_moved = {wsl}")
    print(f"stops_refused = {stops_refused(log, since)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
