"""Measure for checks/outcome-watched.toml: is the owner told when this PC cannot start Claude?

    outcome_watched.py DEPLOYED

Compares what `scripts/outcome_watch.py` left under DEPLOYED's `logs/` with this PC's own
`claude auth status` and transcripts, sharing no code with it. Prints four `name = value` lines:

- `report_age_minutes`: how old this PC's report is, 99999 with none;
- `signed_out_untold`: 1 when signed out for `TOLD_WITHIN` with no alert in the last day;
- `report_wrong_about_login`: 1 when signed out and the report does not say so;
- `sessions_in_a_day`: automated sessions Claude answered here in the last 24 hours.

A login lost a moment ago is not in the report yet, so a miss is read again for up to `WAIT`,
longer than the time between two looks. A login that cannot be read at all prints no login
numbers, which `acceptance.py` counts as a miss. Stdlib only.
"""

from __future__ import annotations

import datetime as dt
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

WAIT = 30 * 60
RETRY = 60
TOLD_WITHIN = dt.timedelta(hours=1)
DAY = dt.timedelta(days=1)
NO_REPORT = 99999
TITLE = "Broken apps are not being fixed"
# How a session devkit starts opens, whatever kind it is.
OPENS = ("You are a fixer session, dispatched", "You are a robo QA session, dispatched")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def rows(path: Path) -> list[dict]:
    """Each JSON object on a line of `path`; none when it cannot be read."""
    found = []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            found.append(row)
    return found


def read(path: Path) -> dict:
    try:
        said = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return said if isinstance(said, dict) else {}


def when(stamp: object) -> dt.datetime | None:
    try:
        at = dt.datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=dt.UTC)


def signed_out() -> bool | None:
    """What this PC's CLI says; None when it cannot be asked."""
    installed = Path.home() / ".local" / "bin" / "claude.exe"
    program = str(installed) if installed.is_file() else shutil.which("claude")
    if not program:
        return None
    try:
        done = subprocess.run(
            [program, "auth", "status"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
            creationflags=NO_WINDOW,
        )
        return not json.loads(done.stdout)["loggedIn"]
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return None


def prompt(row: dict) -> str:
    message = row.get("message")
    said = message.get("content") if row.get("type") == "user" and isinstance(message, dict) else ""
    if isinstance(said, list):
        said = " ".join(str(p.get("text") or "") for p in said if isinstance(p, dict))
    return str(said or "").strip()


def session(found: list[dict]) -> str:
    """When the automated session in these transcript rows started; "" for any other, and for
    one Claude never answered."""
    asked = next((row for row in found if prompt(row)), None)
    if asked is None or not prompt(asked).startswith(OPENS):
        return ""
    replies = [row.get("message") for row in found if row.get("type") == "assistant"]
    real = any(isinstance(m, dict) and m.get("model") != "<synthetic>" for m in replies)
    return str(asked.get("timestamp") or "") if real else ""


def sessions(transcripts: Path, now: dt.datetime) -> int:
    started = set()
    for path in transcripts.glob("*/*.jsonl"):
        try:
            if path.stat().st_mtime < (now - DAY).timestamp():
                continue
        except OSError:
            continue
        stamp = session(rows(path))
        at = when(stamp)
        if at is not None and at >= now - DAY:
            started.add(stamp)
    return len(started)


def measure(deployed: Path, out: bool | None, now: dt.datetime) -> dict[str, int]:
    logs = deployed / "logs"
    report = read(logs / "outcome-watch" / "report.json")
    state = read(logs / "outcome-watch" / "state.json")
    at = when(report.get("when"))
    found = {"report_age_minutes": int((now - at).total_seconds() // 60) if at else NO_REPORT}
    if out is None:
        return found
    found["report_wrong_about_login"] = int(out and not report.get("signed_out"))
    first = state.get("first")
    seen = when(first.get("cannot-send")) if isinstance(first, dict) else None
    due = seen is None or now - seen >= TOLD_WITHIN
    # Told once a day, so an alert is at most a day and a look old.
    since = now - DAY - TOLD_WITHIN
    told = any(
        row.get("attention")
        and str(row.get("title", "")).startswith(TITLE)
        and (when(row.get("at")) or since) > since
        for row in rows(logs / "notices.jsonl")
    )
    found["signed_out_untold"] = int(out and due and not told)
    return found


def settled(found: dict[str, int]) -> bool:
    return (
        found["report_age_minutes"] <= TOLD_WITHIN.total_seconds() / 60
        and found.get("report_wrong_about_login") == 0
        and found.get("signed_out_untold") == 0
    )


def main(argv: list[str]) -> int:
    deployed, stop = Path(argv[0]), time.monotonic() + WAIT
    while True:
        now = dt.datetime.now(dt.UTC)
        found = measure(deployed, signed_out(), now)
        if settled(found) or time.monotonic() >= stop:
            break
        time.sleep(RETRY)
    found["sessions_in_a_day"] = sessions(Path.home() / ".claude" / "projects", now)
    for name, value in found.items():
        print(f"{name} = {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
