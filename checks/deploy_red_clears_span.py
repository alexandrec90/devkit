"""Measure for checks/deploy-red-clears.toml: does a red deploy clear, and are only the
fixers sent since the last clean deploy counted?

devkit #1209 promises both about pathswitch, whose records live only on DESKTOP-ML5F3PJ.
So this reads that PC over SSH and prints four `name = value` lines:

- `reached`: 1 when the PC answered, else 0;
- `cleared`: 1 when its deploy record shows a clean deploy since #1209 merged: the record
  itself, or the `last_passed` a later red carries;
- `early_escalations`: `fixers-exhausted` rows for pathswitch's deploy filed since that
  clean deploy, with fewer than two deploy fixers sent since it;
- `health_sent_on_red`: passes that sent a pathswitch runtime health fixer after the
  deploy that is still red.

Stdlib only: `acceptance.py` runs it with the machine's Python.
"""

from __future__ import annotations

import datetime as _dt
import json
import subprocess
import sys

HOST = "desktop-ml5f3pj"
LOGS = r"C:\Users\alexa\vs-code\devkit\logs"
RECORD = LOGS + r"\deploy\pathswitch\result.json"
HISTORY = LOGS + r"\fix-pass.history.jsonl"
EVENTS = LOGS + rf"\harness-events-{HOST}.log"  # `harness_events`' shard for that PC
# When #1209 merged. A clean deploy before it says nothing about the change.
MERGED = _dt.datetime(2026, 12, 23, 4, 31, 36, tzinfo=_dt.UTC)
# Sessions a problem gets before it is escalated (`fix_ledger.ATTEMPTS`).
ATTEMPTS = 2
DEPLOY_SENT = "pathswitch origin/main (deploy) -- dispatch"
HEALTH_SENT = "pathswitch origin/main (runtime health) -- dispatch"
ESCALATED = "detail=fixers-exhausted: pathswitch origin/main (deploy)"
# Printed between the answers, so one SSH round trip reads all three files.
SEPARATOR = "==8<=="
NOTHING = {"reached": 0, "cleared": 0, "early_escalations": 0, "health_sent_on_red": 0}


def remote_command() -> str:
    """One line for the remote PC, read the same by either shell its sshd may start."""
    # `^<` because cmd.exe would read a bare `<` as a redirection.
    mark = f"echo {SEPARATOR.replace('<', '^<')}"
    reads = [f"type {RECORD}", mark, f"findstr /C:pathswitch {HISTORY}", mark]
    return f'cmd /c "{" & ".join([*reads, f"findstr /C:fixers-exhausted {EVENTS}"])}"'


def when(stamp: object) -> _dt.datetime | None:
    """A record's stamp, aware. A bare one is local time, and every PC shares a zone."""
    try:
        return _dt.datetime.fromisoformat(str(stamp)).astimezone(_dt.UTC)
    except (OSError, OverflowError, ValueError):
        return None


def rows(text: str) -> list[dict]:
    """The JSON objects in `text`, one a line; a line cut short is passed over."""
    found = []
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            found.append(row)
    return found


def sent_after(history: list[dict], name: str, since: _dt.datetime) -> int:
    """Passes that sent `name` after `since`."""
    count = 0
    for row in history:
        at = when(row.get("when"))
        count += bool(at and at > since and name in (row.get("sent") or []))
    return count


def readings(output: str) -> dict[str, int]:
    """The four counts, from what the PC printed."""
    record_text, _, rest = output.partition(SEPARATOR)
    history_text, _, events = rest.partition(SEPARATOR)
    found = {**NOTHING, "reached": 1}
    try:
        record = json.loads(record_text)
    except ValueError:
        return found
    red = record.get("status") != "passed"
    finished = when(record.get("finished"))
    passed = when(record.get("last_passed")) if red else finished
    history = rows(history_text)
    if red and finished:
        found["health_sent_on_red"] = sent_after(history, HEALTH_SENT, max(finished, MERGED))
    if passed is None or passed <= MERGED:
        return found
    found["cleared"] = 1
    if sent_after(history, DEPLOY_SENT, passed) < ATTEMPTS:
        filed = [when(ln.split("\t", 1)[0]) for ln in events.splitlines() if ESCALATED in ln]
        found["early_escalations"] = sum(1 for at in filed if at and at > passed)
    return found


def main() -> int:
    try:
        done = subprocess.run(
            ["ssh", "-o", "ConnectTimeout=15", "-o", "BatchMode=yes", HOST, remote_command()],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )
        # 255 is ssh's own failure; a `findstr` that matched nothing is 1.
        found = NOTHING if done.returncode == 255 else readings(done.stdout)
    except (OSError, subprocess.TimeoutExpired):
        found = NOTHING
    for name, value in found.items():
        print(f"{name} = {value}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
