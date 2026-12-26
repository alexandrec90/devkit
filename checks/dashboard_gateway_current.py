"""Measure for checks/dashboard-gateway-current.toml: is the running gateway's code current?

    dashboard_gateway_current.py CHECKOUT

Reads which process is the dashboard gateway (`logs/dashboards.state.json` in CHECKOUT) and
when it started, then walks CHECKOUT's reflog for the first move since that changed a file
the gateway runs from. Prints:

- `gateways_running`: 1 when that process is there;
- `hours_on_replaced_code`: the hours since that move, 0 when there was none. Hours before
  `DEVKIT_ACCEPTANCE_SINCE`, when that is set, do not count.

Stdlib only: `acceptance.py` runs it with the machine's Python.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)
Move = tuple[dt.datetime, str]


def said_by(argv: Sequence[str], cwd: Path) -> str:
    """What `argv` printed, "" when it could not run or failed."""
    try:
        done = subprocess.run(
            list(argv),
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
            creationflags=NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout if done.returncode == 0 else ""


def when(text: str) -> dt.datetime | None:
    try:
        return dt.datetime.fromisoformat(text.strip()).astimezone()
    except ValueError:
        return None


def started_at(checkout: Path) -> dt.datetime | None:
    """When the gateway the state file names started; None when it is not running."""
    try:
        state = json.loads((checkout / "logs" / "dashboards.state.json").read_text("utf-8"))
        pid = int(state["pid"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    asked = (
        f"$p = Get-Process -Id {pid} -ErrorAction Stop;"
        " if ($p.ProcessName -like 'python*') { $p.StartTime.ToString('yyyy-MM-ddTHH:mm:sszzz') }"
    )
    return when(said_by(["powershell", "-NoProfile", "-Command", asked], checkout))


def moves(reflog: str) -> list[Move]:
    """The checkout's moves, oldest first, off `git reflog --format='%gd %H' --date=iso-strict`."""
    found: list[Move] = []
    for line in reflog.splitlines():
        ref, _, sha = line.rpartition(" ")
        stamp = when(ref.partition("{")[2].rstrip("}"))
        if stamp is not None and sha:
            found.append((stamp, sha))
    return found[::-1]


def replaced_at(
    history: Sequence[Move], started: dt.datetime, changed: Callable[[str, str], bool]
) -> dt.datetime | None:
    """When the checkout first moved to a commit that changes the code it held at `started`.
    None when it never did, or when it has moved back since."""
    before = [sha for stamp, sha in history if stamp <= started]
    after = [move for move in history if move[0] > started]
    if not after:
        return None
    ran = before[-1] if before else after[0][1]
    if not changed(ran, after[-1][1]):
        return None
    return next(stamp for stamp, sha in after if changed(ran, sha))


def gateway_files(checkout: Path) -> list[str]:
    """The files a gateway runs from: its own modules and the registry."""
    sys.path.insert(0, str(checkout / "scripts"))
    import dashboards

    return [str(path) for path in dashboards.own_sources()] + [str(checkout / "projects.toml")]


def local_now() -> dt.datetime:
    return dt.datetime.now().astimezone()


def main(argv: list[str], clock: Callable[[], dt.datetime] = local_now) -> int:
    checkout = Path(argv[1]).resolve()
    started = started_at(checkout)
    hours = 0.0
    if started is not None:
        files = gateway_files(checkout)

        def changed(old: str, new: str) -> bool:
            return bool(
                said_by(["git", "diff", "--name-only", old, new, "--", *files], checkout).strip()
            )

        log = said_by(["git", "reflog", "--format=%gd %H", "--date=iso-strict", "HEAD"], checkout)
        replaced = replaced_at(moves(log), started, changed)
        print(f"started {started.isoformat()}, its code replaced {replaced or 'never'}")
        if replaced is not None:
            since = when(os.environ.get("DEVKIT_ACCEPTANCE_SINCE", "")) or replaced
            waited = clock() - max(replaced, since)
            hours = max(0.0, waited.total_seconds() / 3600)
    print(f"gateways_running = {int(started is not None)}")
    print(f"hours_on_replaced_code = {hours:.2f}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
