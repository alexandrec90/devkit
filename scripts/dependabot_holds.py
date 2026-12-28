#!/usr/bin/env python3
"""Which updates a `dependabot.yml` holds back by name, and until when.

An `ignore` naming a dependency closed its gap for good: nothing said what was held, or for
how long, and the reading that should have shown it left the name out (2026-12-27). So a
hold is good only while a date beside it says when somebody looks again:

    # Nextcloud 35 supports 12.3 at most. look again 2027-03-26
    - dependency-name: "mariadb"

The date stands in the comment above the entry or on its line, at most `LIMIT` ahead. One
with no date, or whose day has come, is a gap `update_coverage` sends a fixer at.

Left alone: `*`, which holds majors back for a session of their own; devkit's own rev,
which the adoption moves; and the runtimes, which `update_coverage` reads where they are
pinned. Tested in `tests/test_dependabot_holds.py`.
"""

from __future__ import annotations

import datetime as _dt
import fnmatch
import re
from collections.abc import Iterable
from dataclasses import dataclass

LIMIT = _dt.timedelta(days=180)
EXEMPT = frozenset({"", "devkit", "python", "node"})
_NAME = re.compile(r"\s*-?\s*dependency-name:\s*['\"]?([^\s'\"#]+)['\"]?\s*(#.*)?")
_AGAIN = re.compile(r"look again\s+(\d{4}-\d{2}-\d{2})", re.I)


@dataclass(frozen=True)
class Hold:
    """One name the config leaves out. `until` is "" when no date stands beside it."""

    name: str
    until: str = ""

    def good(self, today: _dt.date) -> bool:
        try:
            until = _dt.date.fromisoformat(self.until)
        except ValueError:
            return False
        return today < until <= today + LIMIT

    def covers(self, name: str) -> bool:
        return fnmatch.fnmatchcase(name.lower(), self.name.lower())


def holds(config: str | None) -> list[Hold]:
    """Every hold in the config, once each. A comment speaks for all the names under it,
    up to the next comment or the end of the list."""
    found: dict[str, Hold] = {}
    said: list[str] = []
    fresh = False
    for line in (config or "").splitlines():
        text = line.strip()
        if text.startswith("#"):
            said = [*said, text] if fresh else [text]
            fresh = True
            continue
        fresh = False
        named = _NAME.fullmatch(line)
        if named is None:
            if not text.startswith(("update-types:", "versions:", "- ")):
                said = []
            continue
        if named[1].strip("*").lower() in EXEMPT:
            continue
        dates = _AGAIN.findall(" ".join([*said, named[2] or ""]).replace("# ", ""))
        found.setdefault(named[1], Hold(named[1], dates[-1] if dates else ""))
    return list(found.values())


def holding(name: str, held: Iterable[Hold], today: _dt.date) -> Hold | None:
    """The good hold that covers `name`, if any does."""
    return next((hold for hold in held if hold.good(today) and hold.covers(name)), None)
