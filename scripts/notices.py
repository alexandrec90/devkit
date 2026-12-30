#!/usr/bin/env python3
"""What devkit has to tell the owner, kept for the dashboard rather than pushed at them.

devkit's own jobs used to notify: an acceptance check that passed, waited or was handed
back (`acceptance.py`), a robo QA report (`robo_qa.py`), and the daily workspace report
(`workspace-status.py --notify`) went to the phone through the ntfy topic or to a toast
on the workstation. The owner turned all of that off on 2026-12-19: everything is on the
dashboard instead. So each of those calls `record` here, which appends one line to
`NOTICES` on the PC that ran it, and devkit's dashboard reads them back (`view`) as the
Needs you tab's history, every PC's merged. One caller pushes as well, `outcome_watch.py`,
which says why.

**A notice asks for the owner (`attention`) only while it stands** (`standing`): it is from a
job in `OWNER_SOURCES`, and nothing newer was said of the same thing (`key`). Until
2026-12-30 any job could set the flag and nothing took it back, so the tab said "30 need
you" over 30 failed checks, none of them the owner's to act on and most already being
measured again. A check that failed twice goes to a devkit session (`fix_checks.py`).

**Never raises.** A notice that cannot be written must not turn the job reporting it into
a failed one, so `record` says why on stderr and returns False.

This is devkit's channel only. A project's own alerts still go through the vendored
`devkit_notify.py`, and the `devkit-notify` listener still toasts them on the workstation.

    notices.py show     # this PC's notices as JSON, newest first

Stdlib only: the dashboard's console interpreter imports it. Tested in
`tests/test_notices.py`.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import sys
from collections.abc import Iterable
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
NOTICES = Path("logs") / "notices.jsonl"
# How many lines the file keeps, oldest dropped first: weeks of every source at once.
KEPT = 500
# How far back the page lists them, and the longest one asks for the owner.
DAYS = 14
TEXT_LIMIT = 4000
# The jobs whose notices may ask for the owner. Adding one is deciding that a person must
# act on what it says, as `harness_triage.PERSON_ONLY` is for a step.
OWNER_SOURCES = ("outcome",)


def _now() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


def _read(path: Path) -> list[dict]:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    rows = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def record(
    source: str,
    title: str,
    message: str,
    *,
    attention: bool = False,
    root: Path = REPO_ROOT,
    now: _dt.datetime | None = None,
) -> bool:
    """Keep one notice for the dashboard. Returns whether it was written; never raises.
    `source` is the job, or `job:key` for a notice whose place a later one with the same
    key takes (`standing`)."""
    source, _, key = source.partition(":")
    row = {
        "key": key,
        "at": (now or _now()).isoformat(timespec="seconds"),
        "source": source,
        "title": title[:TEXT_LIMIT],
        "message": message[:TEXT_LIMIT],
        "attention": bool(attention),
    }
    path = root / NOTICES
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        kept = [json.dumps(r) for r in _read(path)][-(KEPT - 1) :]
        tmp = path.with_suffix(".tmp")
        tmp.write_text("\n".join([*kept, json.dumps(row)]) + "\n", encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        print(f"notices: not kept: {type(exc).__name__}: {exc} ({title})", file=sys.stderr)
        return False
    return True


def _when(stamp: object) -> _dt.datetime | None:
    try:
        when = _dt.datetime.fromisoformat(str(stamp))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=_dt.timezone.utc)


def _about(row: dict) -> tuple[str, str]:
    return str(row.get("source", "")), str(row.get("key") or row.get("title", ""))


def standing(rows: Iterable[dict]) -> list[dict]:
    """One PC's `rows`, newest first, with `attention` left on only those that still ask for
    the owner. Read again where PCs are merged: one on an older devkit sends the raw flag."""
    seen: set[tuple[str, str]] = set()
    judged = []
    for row in rows:
        about = _about(row)
        asks = bool(row.get("attention")) and about[0] in OWNER_SOURCES and about not in seen
        seen.add(about)
        judged.append({**row, "attention": asks})
    return judged


def asked_once(rows: Iterable[dict]) -> list[dict]:
    """Every PC's `standing` rows, newest first, one alert that several raised asking once.
    One PC's "it is over" says nothing of another's alert, so only alerts are compared."""
    seen: set[tuple[str, str]] = set()
    judged = []
    for row in rows:
        asks = bool(row.get("attention")) and _about(row) not in seen
        if asks:
            seen.add(_about(row))
        judged.append({**row, "attention": asks})
    return judged


def view(root: Path = REPO_ROOT, now: _dt.datetime | None = None) -> dict:
    """What the dashboard draws: every notice of the last `DAYS`, newest first, and how
    many of them need the owner. Read off the file alone: the worker thread calls this."""
    since = (now or _now()) - _dt.timedelta(days=DAYS)
    rows = []
    for row in _read(root / NOTICES):
        when = _when(row.get("at"))
        if when is None or when < since:
            continue
        rows.append(
            {
                "at": str(row.get("at", "")),
                "source": str(row.get("source", "")),
                "title": str(row.get("title", "")),
                "message": str(row.get("message", "")),
                "key": str(row.get("key", "")),
                "attention": bool(row.get("attention")),
            }
        )
    # The later written comes first of two in one second: the file is in that order.
    rows.reverse()
    rows.sort(key=lambda row: str(row["at"]), reverse=True)
    rows = standing(rows)
    return {"notices": rows, "attention": sum(row["attention"] for row in rows)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("show",))
    parser.parse_args(argv)
    print(json.dumps(view(), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
