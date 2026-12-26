#!/usr/bin/env python3
"""Pushing what a container collector wrote on this machine to where the others can read it.

A collector whose container writes its bind-mounted disk reports healthy while none of
its data leaves that disk, so the other PC works from stale data with nothing failing.
`publish` beside its `handoff` (`collectors_config.Collector`) is the project's own push,
and the scheduled pass runs it on the one machine running the collector, so it follows a
`move` and a `failover` takeover with nothing to register on either side.

**It runs past the pass lock** (`collectors.PASS_LOCK`): a push of minutes would otherwise
hold up a `run-here` or a `move` typed meanwhile. The project's command has to stand
beside the running collector, so it stands beside those too.

**A failure is retried by the next pass**, and fails the pass only once the data has been
behind for `STALE`: a write to the pooled store needs both PCs up, so one being off
overnight is expected. The clock starts at the first try, so a push that has never worked
is found out too.

Tested in `tests/test_collector_publish.py`.
"""

from __future__ import annotations

import json
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Protocol

sys.path.insert(0, str(Path(__file__).resolve().parent))
import collector_tasks
import collectors_config as config

# Machine-local: `{project: {at, since}}`, epoch seconds. `at` is the last success, and
# `since` when the store was last known current, or first tried where it never was.
RECORD = Path("logs/collectors.published.json")
AT, SINCE = "at", "since"

# Seconds one push may take. Its pass's task limit has to hold it beside a restore and a
# start (`tests/test_install_collectors.py`), and a push cut short carries on from there,
# since it skips what the store already has.
TIMEOUT = 12 * 60
STALE = 24 * 60 * 60


class Reporter(Protocol):
    """`collectors.Report`, as far as this goes."""

    def say(self, line: str) -> None: ...
    def fail(self, line: str) -> None: ...


def load(path: Path) -> dict[str, dict]:
    """The record at `path`; empty when there is none that reads."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {name: row for name, row in raw.items() if isinstance(row, dict)}


def due(collector: config.Collector, row: dict, clock: float) -> bool:
    """Whether `collector` has a push that its last success, in `row`, leaves owed. A
    success stamped in the future is a clock since set back, and says nothing."""
    if not collector.publish:
        return False
    at = row.get(AT)
    if not isinstance(at, int | float):
        return True
    return not 0 <= clock - at < collector.publish_minutes * 60


def last_words(out: str, code: int) -> str:
    """The push's last line, which is where a command says how it ended."""
    lines = [line.strip() for line in out.splitlines() if line.strip()]
    return lines[-1] if lines else f"exit {code}"


def publish(
    running: Sequence[tuple[config.Collector, Path]],
    path: Path,
    report: Reporter,
    clock: Callable[[], float] = time.time,
    spawn: collector_tasks.Spawner = collector_tasks.spawn,
) -> None:
    """Run each push that is due among `running`, the collectors this machine runs with
    their checkouts, and keep in `path` when each last succeeded."""
    record = load(path)
    tried = False
    for collector, checkout in running:
        name, row = collector.project, record.get(collector.project, {})
        now = clock()
        if not due(collector, row, now):
            continue
        tried = True
        code, out = spawn(collector_tasks.resolve(collector.publish), checkout, TIMEOUT)
        said = last_words(out, code)
        if code == 0:
            record[name] = {AT: now, SINCE: now}
            report.say(f"{name}: published -- {said}")
            continue
        since = row.get(SINCE)
        since = since if isinstance(since, int | float) else now
        record[name] = {**row, SINCE: since}
        if now - since >= STALE:
            report.fail(f"{name}: nothing published for over a day -- {said}")
        else:
            report.say(f"{name}: publish failed, tried again next pass -- {said}")
    if tried:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
