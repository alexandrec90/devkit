#!/usr/bin/env python3
"""How many Claude sessions this PC may start by itself in a day, whatever starts them.

    session_budget.py        # what was sent in the last day, and what is left

In the week of 2026-12-22 automation started 695 sessions and spent 85% of the owner's
tokens, over half of it on devkit itself: 59% of the harness's fixes since 12-15 changed
code under a week old. Each job had its own reason to send one more session and nothing
counted them together. This does. Every job that starts a session asks `over` (or
`refusal`) before it claims or cuts anything, and calls `record` once one has opened.

- **`DAILY` sessions in any rolling day**, and at most `OTHERS_DAILY` of them for
  anything but a red project's fixer, so a red app always finds room.
- **`SHARE` bounds each other source.** The devkit backlog gets one. The fleet audit gets
  none: it cost the most per session, and only ever changed devkit.
- **One PC dispatches** (`devkit.fixPass`), so its count is the fleet's. A queued task
  pinned to another PC can run nowhere else, so that PC may start `ELSEWHERE_DAILY`.

A refusal is a wait, never a loss: what was refused is offered again on the next fire. Its
text starts with `HELD`, which `fix_stall.TRACKED` reads as a wait somebody owns. Two jobs
that ask within the same second can both go, which is one session over and not worth a lock.

Tested in `tests/test_session_budget.py`.
"""

from __future__ import annotations

import datetime as _dt
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import machine_role

REPO_ROOT = Path(__file__).resolve().parents[1]
LOG = Path("logs") / "session-budget.jsonl"

DAILY = 5
OTHERS_DAILY = 3
ELSEWHERE_DAILY = 1
DAY = _dt.timedelta(hours=24)

FIXER = "fixer"  # a red project: its gate, tiers, health, conflicts, updates
HARNESS = "harness"  # devkit's own reds and backlog
QA = "qa"
CHECK = "check"  # an acceptance checker
TASK = "task"  # an after-merge queue task
AUDIT = "audit"
# The watchdog's rescue is not here: it goes when the pass that counts is what broke, and it
# has gone once in a month.

SHARE = {FIXER: DAILY, HARNESS: 1, QA: 2, CHECK: 1, TASK: 2, AUDIT: 0}

HELD = "held: the daily session budget"
ANOTHER_PC = "held: another PC dispatches sessions (devkit.fixPass)"


def _now() -> _dt.datetime:
    return _dt.datetime.now(_dt.UTC)


def sent(root: Path, now: _dt.datetime | None = None) -> list[str]:
    """The source of each session started from the devkit checkout `root` in the day up to
    `now`. A line that cannot be read counts as nothing."""
    since = (now or _now()) - DAY
    try:
        lines = (root / LOG).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    found = []
    for line in lines:
        try:
            row = json.loads(line)
            when = _dt.datetime.fromisoformat(row["when"])
            if when > since:
                found.append(str(row["source"]))
        except (ValueError, KeyError, TypeError):
            continue
    return found


def over(root: Path, source: str, now: _dt.datetime | None = None, *, daily: int = DAILY) -> str:
    """Why `source` may not start a session now, or "" when it may."""
    share = min(SHARE[source], daily)
    if not share:
        return f"{HELD} gives {source} sessions none"
    started = sent(root, now)
    if len(started) >= daily:
        return f"{HELD} is spent: {len(started)} of {daily} in the last 24h"
    mine = started.count(source)
    if mine >= share:
        return f"{HELD} is spent for {source}: {mine} of {share} in the last 24h"
    others = sum(1 for name in started if name != FIXER)
    if source != FIXER and others >= OTHERS_DAILY:
        return f"{HELD} keeps the rest for red projects: {others} of {OTHERS_DAILY} others sent"
    return ""


def refusal(
    root: Path, source: str, now: _dt.datetime | None = None, *, pinned: bool = False
) -> str:
    """`over`, for a job that runs on every PC: one that does not dispatch starts only what
    is `pinned` to it, `ELSEWHERE_DAILY` a day."""
    if machine_role.dispatches_beside(root):
        return over(root, source, now)
    return over(root, source, now, daily=ELSEWHERE_DAILY) if pinned else ANOTHER_PC


def held(why: str) -> bool:
    """Whether `why` is one of this module's waits."""
    return why.startswith((HELD, ANOTHER_PC))


def record(root: Path, source: str, what: str, now: _dt.datetime | None = None) -> None:
    """Count one session that opened. A log that cannot be written is said, not raised: the
    session is already running."""
    row = {"when": (now or _now()).isoformat(timespec="seconds"), "source": source, "what": what}
    try:
        (root / LOG).parent.mkdir(parents=True, exist_ok=True)
        with (root / LOG).open("a", encoding="utf-8") as log:
            log.write(json.dumps(row) + "\n")
    except OSError as error:
        print(f"session budget: not counted, {error}", flush=True)


def main() -> int:
    started = sent(REPO_ROOT)
    print(f"{len(started)} of {DAILY} sessions started here in the last 24h")
    for source, share in SHARE.items():
        why = over(REPO_ROOT, source)
        print(f"  {source}: {started.count(source)} of {share}{f' -- {why}' if why else ''}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
