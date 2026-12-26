"""Measure for checks/owed-step-shown.toml: does the dashboard show the owner's steps?

    owed_step_shown.py CHECKOUT

Reads what the dashboard's page reads (`/api/state` on its usual port) and compares it with
what `harness_triage.py` in CHECKOUT says awaits a person. Prints four `name = value` lines:

- `page_answers`: 1 when the page's data came back, else 0;
- `owed_steps`: steps the ledger says await a person;
- `owed_steps_not_shown`: those the page does not show, all of them when it did not answer.
  Left out when the ledger could not be read, and a missing reading is red;
- `dashboard_host_off`: 1 when Tailscale says the PC the page is served from is offline.

A page just opened is still reading, so it is read again for up to `SETTLE` seconds.
Deliberately shares no code with the page it judges. Stdlib only: `acceptance.py` runs it
with the machine's Python.
"""

from __future__ import annotations

import http.client
import json
import re
import subprocess
import sys
import time
import tomllib
from pathlib import Path

PAGE_PORT = 8790
TIMEOUT = 60
SETTLE = 60
RETRY = 3
NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)
AWAITS = re.compile(r"^\s*AWAITS A PERSON -- (?P<step>.+?) -- no fixer ", re.MULTILINE)


def said_by(argv: list[str]) -> str | None:
    """What `argv` printed, None when it could not run or failed."""
    try:
        done = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT,
            check=False,
            creationflags=NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def owed(text: str) -> set[str]:
    """Every step the triage report `text` says awaits a person."""
    return {named["step"].strip() for named in AWAITS.finditer(text)}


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


def shown(state: dict) -> set[str]:
    """The steps the page lists as the owner's."""
    rows = (state.get("passes") or {}).get("person") or []
    return {str(row.get("step", "")).strip() for row in rows if isinstance(row, dict)}


def host_off(registry: str, status: str) -> bool:
    """Whether the dashboard's host in `registry` (projects.toml) is offline in `status`
    (`tailscale status --json`)."""
    try:
        settings = tomllib.loads(registry).get("settings") or {}
        peers = json.loads(status).get("Peer") or {}
    except ValueError:
        return False
    entry = (settings.get("devkit.dashboards") or {}).get("devkit") or {}
    host = str(entry.get("host") or settings.get("devkit.dashboardHost") or "").lower()
    named = [p for p in peers.values() if str(p.get("HostName") or "").lower() == host]
    return bool(named) and not any(p.get("Online") for p in named)


def main(argv: list[str]) -> int:
    checkout = Path(argv[1])
    triage = said_by([sys.executable, str(checkout / "scripts" / "harness_triage.py")])
    steps = owed(triage or "")
    deadline = time.monotonic() + SETTLE
    state = page_state()
    while (not state or steps - shown(state)) and time.monotonic() < deadline:
        time.sleep(RETRY)
        state = page_state()
    registry = (checkout / "projects.toml").read_text(encoding="utf-8")
    status = said_by(["tailscale", "status", "--json"]) or ""
    print(f"page_answers = {int(bool(state))}")
    print(f"owed_steps = {len(steps)}")
    if triage is not None:  # unread, the bound value goes missing, which is red
        print(f"owed_steps_not_shown = {len(steps - shown(state))}")
    print(f"dashboard_host_off = {int(host_off(registry, status))}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
