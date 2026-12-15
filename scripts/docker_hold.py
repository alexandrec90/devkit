#!/usr/bin/env python3
"""Who stopped Docker on purpose, and until when: one file two unattended jobs share.

`machine-apps.py` stops an idle Docker so the elevated worker can upgrade it, and waits for
the worker. `collectors.py` starts a Docker it finds stopped, whoever stopped it. On
desktop-b9fc8vp, 2026-12-15, the first stopped Docker at 05:15, the second started it again
at 05:17, and the worker that came at 05:20 held the upgrade because "Docker is running".
Both run every night, so no night could have upgraded it.

So the stop is written down, and whatever would start Docker asks first. **A hold always
ends**: `until` is a time, and a job killed before its `release` leaves Docker to the next
`collectors.py` pass after that, not down for good.

The file is `NAME` in the devkit checkout's `logs/`. Stdlib only; tested in
`tests/test_docker_hold.py`.
"""

from __future__ import annotations

import json
from pathlib import Path

NAME = "docker-held.json"
UNTIL, WHY = "until", "why"


def hold(logs: Path, why: str, until: float) -> None:
    """Keep Docker stopped until `until` (POSIX), for `why`."""
    logs.mkdir(parents=True, exist_ok=True)
    (logs / NAME).write_text(json.dumps({UNTIL: until, WHY: why}) + "\n", encoding="utf-8")


def release(logs: Path) -> None:
    """End the hold; no hold is fine."""
    (logs / NAME).unlink(missing_ok=True)


def held(logs: Path, now: float) -> str:
    """Why Docker is being kept stopped at `now`, or "" when it is not: no hold, one that
    has ended, or one that will not read, since a broken file must not keep Docker down."""
    try:
        record = json.loads((logs / NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if not isinstance(record, dict):
        return ""
    until = record.get(UNTIL)
    if not isinstance(until, (int, float)) or now >= until:
        return ""
    return str(record.get(WHY) or "another job stopped it")
