"""Measure for checks/release-resumes-dead-run.toml: how long the fix pass held off a release.

Reads the fix pass's history (`logs/fix-pass.history.jsonl` in the devkit checkout) from
`SINCE` on, the deploy of devkit #1183, and prints two `name = value` lines:

- `inflight_refusals`: passes that refused to start a release because a release PR was
  "already in flight";
- `longest_hold_minutes`: for the release PR held longest, the minutes from its first
  such refusal to its last.

Stdlib only: `acceptance.py` runs it with the machine's Python.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import sys
from pathlib import Path

SINCE = dt.datetime(2026, 12, 19, 19, 0, tzinfo=dt.UTC)
IN_FLIGHT = re.compile(r"release PR #(\d+) is already in flight")


def holds(lines: list[str], since: dt.datetime = SINCE) -> dict[int, list[dt.datetime]]:
    """When each release PR was refused as in flight, from `since` on."""
    seen: dict[int, list[dt.datetime]] = {}
    for line in lines:
        try:
            row = json.loads(line)
            when = dt.datetime.fromisoformat(str(row["when"]))
        except (ValueError, KeyError, TypeError):
            continue
        found = IN_FLIGHT.search(str(row.get("release") or ""))
        if found and when >= since:
            seen.setdefault(int(found.group(1)), []).append(when)
    return seen


def main(argv: list[str]) -> int:
    history = Path(argv[1]) / "logs" / "fix-pass.history.jsonl"
    try:
        lines = history.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        print(f"error: cannot read {history}: {exc}")
        return 1
    seen = holds(lines)
    spans = [(max(stamps) - min(stamps)).total_seconds() / 60 for stamps in seen.values()]
    print(f"inflight_refusals = {sum(len(stamps) for stamps in seen.values())}")
    print(f"longest_hold_minutes = {round(max(spans, default=0))}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
