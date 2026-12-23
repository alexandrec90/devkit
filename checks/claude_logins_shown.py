"""Measure for checks/claude-logins-shown.toml: does the logins tab show each PC's login?

Reads what the dashboard's page reads (`/api/state`) and compares it with the fleet strip on
the same page and with this PC's own `claude auth status`. Prints four `name = value` lines:

- `login_rows`: rows on the tab, 0 when the page did not answer;
- `pcs_without_a_row`: PCs on the fleet strip with no row on the tab;
- `unread_logins`: PCs that are answering whose row does not say signed in or signed out;
- `own_row_wrong`: 1 when this PC's row is not what its own CLI says.

Only counts are printed, never an account. Deliberately shares no code with the tab it
judges. Stdlib only: `acceptance.py` runs it with the machine's Python.
"""

from __future__ import annotations

import http.client
import json
import shutil
import socket
import subprocess
import sys
from pathlib import Path

PAGE_PORT = 8790
TIMEOUT = 60


def page_state() -> dict:
    """The page's data, `{}` when it could not be read."""
    connection = http.client.HTTPConnection("127.0.0.1", PAGE_PORT, timeout=TIMEOUT)
    try:
        connection.request("GET", "/api/state")
        said = json.loads(connection.getresponse().read())
    except (OSError, ValueError, http.client.HTTPException):
        return {}
    finally:
        connection.close()
    return said if isinstance(said, dict) else {}


def own_login() -> dict:
    """`claude auth status` on this PC, from where the native installer puts the CLI, then
    from PATH. `{}` when it could not be read."""
    installed = Path.home() / ".local" / "bin" / "claude.exe"
    program = str(installed) if installed.is_file() else shutil.which("claude")
    if not program:
        return {}
    try:
        done = subprocess.run(
            [program, "auth", "status"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT,
            check=False,
        )
        said = json.loads(done.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}
    return said if isinstance(said, dict) else {}


def answering(machine: dict) -> bool:
    return not (machine.get("offline") or machine.get("error") or machine.get("pending"))


def says(row: dict) -> bool:
    """Whether a row tells signed in from signed out: red is the tab's signed out."""
    return bool(row.get("checked")) and bool(row.get("logged_in") or row.get("state") == "fail")


def readings(state: dict, own: dict, here: str) -> dict[str, int]:
    logins = state.get("logins")
    found = logins.get("hosts") if isinstance(logins, dict) else None
    rows = {str(row.get("host", "")).lower(): row for row in found or []}
    machines = {str(m.get("host", "")).lower(): m for m in state.get("machines") or []}
    mine = rows.get(here, {})
    same = (
        "loggedIn" in own
        and says(mine)
        and bool(mine.get("logged_in")) == bool(own["loggedIn"])
        and mine.get("email", "") == (own.get("email") or "")
        and mine.get("plan", "") == (own.get("planTier") or own.get("subscriptionType") or "")
    )
    return {
        "login_rows": len(rows),
        "pcs_without_a_row": len(set(machines) - set(rows)),
        "unread_logins": sum(
            1
            for host, machine in machines.items()
            if answering(machine) and host in rows and not says(rows[host])
        ),
        "own_row_wrong": int(not same),
    }


def main() -> int:
    for name, value in readings(page_state(), own_login(), socket.gethostname().lower()).items():
        print(f"{name} = {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
