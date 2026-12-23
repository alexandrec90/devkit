"""Measure for checks/claude-logins-shown.toml: does the logins tab show each PC's login?

Reads what the dashboard's page reads (`/api/state`) and compares it with the fleet strip on
the same page and with this PC's own `claude auth status`. Prints four `name = value` lines:

- `login_rows`: rows on the tab, 0 when the page did not answer;
- `pcs_without_a_row`: PCs on the fleet strip with no row on the tab;
- `unread_logins`: PCs that are answering whose row does not say signed in or signed out;
- `own_row_wrong`: 1 when this PC's row is not what its own CLI says: signed in, how, the
  account, the plan and when it expires.

A page that was just opened is still reading its PCs, so it is read again until every row
is in, for up to `SETTLE` seconds, and then judged as it stands.

Only counts are printed, never an account. Deliberately shares no code with the tab it
judges. Stdlib only: `acceptance.py` runs it with the machine's Python.
"""

from __future__ import annotations

import datetime as _dt
import http.client
import json
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

PAGE_PORT = 8790
TIMEOUT = 60
# A page opened on 2026-12-23 had every row right 25 seconds later.
SETTLE = 60
RETRY = 3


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


def by_host(found: object) -> dict[str, dict]:
    listed = found if isinstance(found, list) else []
    return {str(row.get("host", "")).lower(): row for row in listed}


def login_rows(state: dict) -> dict[str, dict]:
    logins = state.get("logins")
    return by_host(logins.get("hosts")) if isinstance(logins, dict) else {}


def settled(state: dict, here: str) -> bool:
    """Whether the page has heard from this PC and from every other one that is on."""
    rows, machines = login_rows(state), by_host(state.get("machines"))
    if any(machine.get("pending") for machine in machines.values()):
        return False
    due = {here, *(host for host, machine in machines.items() if answering(machine))}
    return all(says(rows.get(host, {})) for host in due)


def settled_page(here: str) -> dict:
    """The page once it is `settled`, or as it stands `SETTLE` seconds on."""
    deadline = time.monotonic() + SETTLE
    while not settled(state := page_state(), here) and time.monotonic() < deadline:
        time.sleep(RETRY)
    return state


def moment(stamp: object) -> object:
    """`stamp` as an instant to the second: the page writes local time and the CLI UTC with
    milliseconds. None for none; anything unreadable stays itself, equal to nothing else."""
    if not stamp:
        return None
    try:
        return int(_dt.datetime.fromisoformat(str(stamp)).timestamp())
    except (OSError, OverflowError, ValueError):
        return str(stamp)


def is_own(row: dict, own: dict) -> bool:
    """Whether `row` says all of what this PC's own CLI does."""
    return (
        "loggedIn" in own
        and says(row)
        and bool(row.get("logged_in")) == bool(own["loggedIn"])
        and row.get("method", "") == (own.get("authMethod") or "")
        and row.get("email", "") == (own.get("email") or "")
        and row.get("plan", "") == (own.get("planTier") or own.get("subscriptionType") or "")
        and moment(row.get("expires")) == moment(own.get("loginExpiresAt"))
    )


def readings(state: dict, own: dict, here: str) -> dict[str, int]:
    rows, machines = login_rows(state), by_host(state.get("machines"))
    return {
        "login_rows": len(rows),
        "pcs_without_a_row": len(set(machines) - set(rows)),
        "unread_logins": sum(
            1
            for host, machine in machines.items()
            if answering(machine) and host in rows and not says(rows[host])
        ),
        "own_row_wrong": int(not is_own(rows.get(here, {}), own)),
    }


def main() -> int:
    here = socket.gethostname().lower()
    for name, value in readings(settled_page(here), own_login(), here).items():
        print(f"{name} = {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
