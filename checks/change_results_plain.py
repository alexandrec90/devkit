"""Measure for checks/change-results-plain.toml: can the Changes tab be read by its owner?

    change_results_plain.py CHECKOUT

Reads what the page draws from (`/api/state` on its usual port) and this PC's own trail
(`logs/changes/` in CHECKOUT). Prints:

- `changes_listed`: changes the page has;
- `columns_unexplained`: result columns called "Medium" or with no explanation, 1 when the
  page names no columns at all;
- `cells_repeating_their_column`: results with no word of their own;
- `results_not_shown`: deploy and QA results in this PC's trail that the page shows as none;
- `flags_in_jargon`: flags whose sentence carries a commit id, a script or an exit code.

A page just opened is still reading, so it is read again until every PC has answered it,
for up to `SETTLE` seconds: a peer's first answer can take minutes. An open page answers
at once.
Deliberately shares no code with the page it judges. Stdlib only: `acceptance.py` runs it
with the machine's Python.
"""

from __future__ import annotations

import http.client
import json
import re
import sys
import time
from pathlib import Path

PAGE_PORT = 8790
TIMEOUT = 60
SETTLE = 240
RETRY = 5
JUDGED = ("passed", "failed", "reported")
JARGON = re.compile(r"\b(?=[0-9a-f]*\d)[0-9a-f]{7,40}\b|\w\.py\b|\bexited \d|\bred since\b")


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


def own_results(checkout: Path) -> set[tuple[str, str, str]]:
    """`(project, change, stage)` of each deploy and QA result in this PC's trail."""
    found = set()
    for path in sorted((checkout / "logs" / "changes").glob("*.json")):
        try:
            records = json.loads(path.read_text(encoding="utf-8")).get("records") or {}
        except (OSError, ValueError):
            continue
        for key, record in records.items():
            for stage in ("deploy", "qa"):
                seen = (record.get("stages") or {}).get(stage) or {}
                if seen.get("status") in JUDGED:
                    found.add((path.stem, key, stage))
    return found


def measured(changes: dict, own: set[tuple[str, str, str]]) -> dict[str, int]:
    """Every value printed, off the page's `changes` section and this PC's results."""
    listed = changes.get("changes") or []
    columns = changes.get("stages") or []
    names = {c.get("key"): str(c.get("name", "")).lower() for c in columns}
    unexplained = [c for c in columns if not c.get("about") or names[c.get("key")] == "medium"]
    repeating = hidden = jargon = 0
    for change in listed:
        for stage, seen in change["stages"].items():
            label = str(seen.get("label", "")).lower()
            # "Deployed" is itself a result, so it may say so under its own heading.
            repeating += not label or (label == names.get(stage) and label != "deployed")
        for member in change["members"]:
            for stage in ("deploy", "qa"):
                held = (change["project"], member["key"], stage) in own
                hidden += held and member["stages"][stage]["status"] not in JUDGED
        for flag in change["flags"]:
            text = flag.get("text", "") if isinstance(flag, dict) else str(flag)
            jargon += not text or bool(JARGON.search(text))
    return {
        "changes_listed": len(listed),
        "columns_unexplained": len(unexplained) if columns else 1,
        "cells_repeating_their_column": repeating,
        "results_not_shown": hidden,
        "flags_in_jargon": jargon,
    }


def still_reading(state: dict, values: dict[str, int]) -> bool:
    """Whether another read could change the answer: no change listed yet, or a result not
    shown while the page still waits for a PC. Once every PC answered, it is final."""
    if not values["changes_listed"]:
        return True
    waits = (state.get("changes") or {}).get("missing") or len(state.get("machines") or []) < 2
    return bool(values["results_not_shown"] and waits)


def main(argv: list[str]) -> int:
    own = own_results(Path(argv[1]))
    deadline = time.monotonic() + SETTLE
    while True:
        state = page_state()
        values = measured(state.get("changes") or {}, own)
        if not still_reading(state, values) or time.monotonic() >= deadline:
            break
        time.sleep(RETRY)
    for name, value in values.items():
        print(f"{name} = {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
