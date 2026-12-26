"""Measure for checks/d2-trader-collector-listed.toml: is a project's collector on the page?

    collector_listed.py PROJECT PC

PC is the one that has PROJECT's data. Reads what devkit's dashboard reads (`/api/state` on
its usual port) and changes nothing. Prints five `name = value` lines:

- `collector_listed`: 1 when the Jobs tab has a collector entry for PROJECT, on or off;
- `pcs_to_choose`: the PCs that entry's "runs on" control offers, 0 with no entry;
- `wrong_pcs_offered`: those of them that are not PC;
- `collector_on`: 1 when some PC is set to run it;
- `pcs_not_reported`: PCs that have not said what they run, which holds every control.

A page just opened is still reading, so it is read again for up to `SETTLE` seconds.
Deliberately shares no code with the page it judges. Stdlib only: `acceptance.py` runs it
with the machine's Python.
"""

from __future__ import annotations

import http.client
import json
import sys
import time

PAGE_PORT = 8790
TIMEOUT = 30
SETTLE = 45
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


def measured(state: dict, project: str, pc: str) -> dict[str, int]:
    """What `state` says of `project`'s collector, by the names the check bounds."""
    view = state.get("collectors")
    view = view if isinstance(view, dict) else {}
    rows = [r for r in view.get("collectors") or [] if r.get("project") == project]
    # The page offers a row's `only_on` alone where it has one, else every PC.
    offered: set[str] = set()
    for row in rows:
        offered.update([row["only_on"]] if row.get("only_on") else view.get("hosts") or [])
    return {
        "collector_listed": int(bool(rows)),
        "pcs_to_choose": len(offered),
        "wrong_pcs_offered": len(offered - {pc}),
        "collector_on": int(any(r.get("runs_on") for r in rows)),
        "pcs_not_reported": len(view.get("blind") or []),
    }


def main(argv: list[str]) -> int:
    deadline = time.monotonic() + SETTLE
    found = measured(page_state(), argv[1], argv[2])
    while (not found["pcs_to_choose"] or found["pcs_not_reported"]) and time.monotonic() < deadline:
        time.sleep(RETRY)
        found = measured(page_state(), argv[1], argv[2])
    for name, value in found.items():
        print(f"{name} = {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
