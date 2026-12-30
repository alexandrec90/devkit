#!/usr/bin/env python3
"""What devkit has to tell the owner, kept for the dashboard rather than pushed at them.

devkit's own jobs used to notify: an acceptance check that passed, waited or was handed
back (`acceptance.py`), a robo QA report (`robo_qa.py`), and the daily workspace report
(`workspace-status.py --notify`) went to the phone through the ntfy topic or to a toast
on the workstation. The owner turned all of that off on 2026-12-19: everything is on the
dashboard instead. So each of those calls `record` here, which appends one line to
`NOTICES` on the PC that ran it, and devkit's dashboard reads them back (`view`) as the
Notices tab, every PC's merged. One caller pushes as well, `outcome_watch.py`, which says why.

A notice that says the owner must act (`attention`) colours the page amber while it is
younger than `DAYS`. Everything else is shown and nothing more, a check that failed twice
included: a devkit session takes that one (`fix_checks.py`).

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
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
NOTICES = Path("logs") / "notices.jsonl"
# How many lines the file keeps, oldest dropped first: weeks of every source at once.
KEPT = 500
# How far back the page lists them, and how long one needing the owner colours it.
DAYS = 14
TEXT_LIMIT = 4000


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
    """Keep one notice for the dashboard. Returns whether it was written; never raises."""
    row = {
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
                "attention": bool(row.get("attention")),
            }
        )
    rows.sort(key=lambda row: str(row["at"]), reverse=True)
    return {"notices": rows, "attention": sum(row["attention"] for row in rows)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("show",))
    parser.parse_args(argv)
    print(json.dumps(view(), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
