"""Measure for checks/taken-step-gone.toml: is every step the page asks for still owed?

    taken_step_gone.py CHECKOUT

Reads what the dashboard's page reads (`/api/state` on its usual port), asks each PC it
hears from which steps its own open ledger rows await a person for, and compares. Prints:

- `page_answers`: 1 when the page's data came back, else 0;
- `steps_shown`: the steps the page asks of the owner;
- `pcs_read`: the PCs that said what they await;
- `steps_nobody_awaits`: steps shown that a PC named beside them does not await. Left out
  when a PC the page hears from could not be asked, or the page has not heard from every PC
  yet (`complete`), and a missing reading is red.

A PC that is off cannot be asked, so a step owed on it is not judged. The page asks the other
PCs every two minutes, so a step just taken is read again for up to `SETTLE` seconds.

Each PC is asked by a program of this file's own, on its stdin, and never by the page's code.
Only counts are printed. Stdlib only: `acceptance.py` runs it with the machine's Python.
"""

from __future__ import annotations

import http.client
import json
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PAGE_PORT = 8790
TIMEOUT = 60
SETTLE = 150
RETRY = 15
NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# Prints the steps one PC's own open rows await, as its last line.
ASK = """
import json, sys
from pathlib import Path
root = Path({root!r})
root = root if root.is_absolute() else Path.home() / root
sys.path.insert(0, str(root / "scripts"))
import harness_triage as triage
own = (triage.harness_events.host_name(), triage.harness_events.UNKNOWN_HOST)
rows = [i for i in triage.open_items(triage.load(root)) if i.host in own]
print(json.dumps(sorted({{triage.person_step(i) for i in rows}} - {{""}})))
"""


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


def shown(state: dict) -> list[tuple[str, set[str]]]:
    """`(step, the PCs named beside it)` for each step the page asks of the owner."""
    rows = (state.get("passes") or {}).get("person") or []
    return [
        (str(row.get("step", "")).strip(), {str(h).lower() for h in row.get("hosts") or []})
        for row in rows
        if isinstance(row, dict)
    ]


def heard(state: dict) -> tuple[set[str], set[str]]:
    """The PCs on the page's fleet strip: those it hears from, and the rest."""
    there, silent = set(), set()
    for machine in state.get("machines") or []:
        quiet = machine.get("offline") or machine.get("error") or machine.get("pending")
        (silent if quiet else there).add(str(machine.get("host", "")).lower())
    return there, silent


def complete(state: dict) -> bool:
    """Whether the page has every PC's answer. One just opened lists its own PC alone, then
    the others as pending, and shows none of their steps: on 2026-12-31 it read as right
    with one PC of four heard from."""
    machines = state.get("machines") or []
    return len(machines) > 1 and not any(machine.get("pending") for machine in machines)


def argv_for(host: str, checkout: Path) -> tuple[list[str], str]:
    """What runs a program from stdin on `host`, and where devkit is there."""
    if host == socket.gethostname().lower():
        return [sys.executable, "-"], str(checkout)
    sys.path.insert(0, str(checkout / "scripts"))
    import fleet

    argv = fleet.remote_for(host, checkout, "x.py", facts=fleet.known_here(checkout))
    return [*argv[:-1], "-"], argv[-1].rsplit("/scripts/", 1)[0]


def awaited(host: str, checkout: Path) -> set[str] | None:
    """The steps `host`'s own open rows await a person for; None when it could not say."""
    argv, root = argv_for(host, checkout)
    try:
        done = subprocess.run(
            argv,
            input=ASK.format(root=root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT,
            check=False,
            creationflags=NO_WINDOW,
        )
        said = json.loads(done.stdout.strip().splitlines()[-1])
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None
    return {str(step) for step in said} if isinstance(said, list) else None


def wrong(
    steps: list[tuple[str, set[str]]], owed: dict[str, set[str] | None], silent: set[str]
) -> int:
    """How many of `steps` are not awaited where the page says. One with no PC beside it is
    any PC's, so it is judged only when none is silent."""
    count = 0
    for step, hosts in steps:
        if hosts:
            count += any(step not in (owed[h] or ()) for h in hosts if h in owed)
        elif not silent:
            count += not any(step in (found or ()) for found in owed.values())
    return count


def readings(state: dict, checkout: Path) -> dict[str, int]:
    steps = shown(state)
    there, silent = heard(state)
    with ThreadPoolExecutor() as pool:
        hosts = sorted(there)
        owed = dict(zip(hosts, pool.map(lambda host: awaited(host, checkout), hosts), strict=True))
    found = {
        "page_answers": int(bool(state)),
        "steps_shown": len(steps),
        "pcs_read": sum(1 for said in owed.values() if said is not None),
    }
    if complete(state) and there and None not in owed.values():
        found["steps_nobody_awaits"] = wrong(steps, owed, silent)
    return found


def main(argv: list[str]) -> int:
    checkout = Path(argv[1])
    deadline = time.monotonic() + SETTLE
    found = readings(page_state(), checkout)
    while found.get("steps_nobody_awaits") != 0 and time.monotonic() < deadline:
        time.sleep(RETRY)
        found = readings(page_state(), checkout)
    for name, value in found.items():
        print(f"{name} = {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
