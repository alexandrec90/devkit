"""Measure for checks/deploy-red-clears.toml: does a red deploy clear, and are only the
fixers sent since the last clean deploy counted?

devkit #1209 promises both about pathswitch, whose records live only on DESKTOP-ML5F3PJ.
So this reads that PC over SSH and prints five `name = value` lines:

- `reached`: 1 when the PC answered and all three files could be read, else 0, which fails
  the check: the other zeros are no evidence then. A PC that is off never gets this far,
  since the check's first step is an ssh that `acceptance.py` holds the check on;
- `cleared`: 1 when its deploy record shows a clean deploy since #1209 merged: the record
  itself, or the `last_passed` a later red carries;
- `fixers_after_clean`: fixers sent at a deploy that went red again after such a clean
  deploy. Before one is sent, nothing has tested what the count starts from;
- `early_escalations`: `fixers-exhausted` rows for pathswitch's deploy filed since the
  merge, each with fewer than two deploy fixers sent between the last clean deploy before
  it and it;
- `health_sent_on_red`: passes since the merge that sent a pathswitch runtime health
  fixer while its deploy was red.

**The last two are read over the whole time since the merge**, not off the deploy record's
latest state: a later clean deploy once set both back to 0. The record keeps one deploy,
so the earlier ones come from the fix pass's history, which names a red deploy at every
pass until it clears. A pass that names none is clean, except after an escalation: the
pass stops naming a red it gave up on, so those are neither, until something says more.

Stdlib only: `acceptance.py` runs it with the machine's Python.
"""

from __future__ import annotations

import datetime as _dt
import json
import subprocess
import sys
from dataclasses import dataclass

HOST = "desktop-ml5f3pj"
LOGS = r"C:\Users\alexa\vs-code\devkit\logs"
RECORD = LOGS + r"\deploy\pathswitch\result.json"
HISTORY = LOGS + r"\fix-pass.history.jsonl"
EVENTS = LOGS + rf"\harness-events-{HOST}.log"  # `harness_events`' shard for that PC
# When #1209 merged. A clean deploy before it says nothing about the change.
MERGED = _dt.datetime(2026, 12, 23, 4, 31, 36, tzinfo=_dt.UTC)
# Sessions a problem gets before it is escalated (`fix_ledger.ATTEMPTS`).
ATTEMPTS = 2
DEPLOY = "pathswitch origin/main (deploy)"
HEALTH = "pathswitch origin/main (runtime health)"
# What a sent line says was done, first word: `fix_send` adds the effort and a note after it.
DISPATCHED = "dispatch"
# Every finding is read, not only the escalations: none at all is a file that was not read.
FINDING = "event=fix-pass-finding"
ESCALATED = f"detail=fixers-exhausted: {DEPLOY}"
# Where a history row names what it found red (`fix_cycle.history_line`).
NAMED_IN = ("sent", "waiting", "capped", "skipped")
# Printed between the answers, so one SSH round trip reads all three files.
SEPARATOR = "==8<=="
NOTHING = {
    "reached": 0,
    "cleared": 0,
    "fixers_after_clean": 0,
    "early_escalations": 0,
    "health_sent_on_red": 0,
}
RED, CLEAN, UNKNOWN = "red", "clean", "unknown"


@dataclass(frozen=True)
class Pass:
    """One fix pass: when it started, how the deploy stood, and what it sent."""

    at: _dt.datetime
    deploy: str
    sent: tuple[str, ...]

    def sent_at(self, name: str) -> bool:
        """Whether this pass opened a session at `name`. A line is `<names> -- dispatch`,
        then maybe ` at effort high` or ` (claim failed open: ...)`; one that says
        `FAILED to dispatch` opened none."""
        for line in self.sent:
            names, _, done = str(line).partition(" -- ")
            if name in names.split(", ") and done.split(" ", 1)[0] == DISPATCHED:
                return True
        return False


def remote_command() -> str:
    """One line for the remote PC, read the same by either shell its sshd may start."""
    # `^<` because cmd.exe would read a bare `<` as a redirection.
    mark = f"echo {SEPARATOR.replace('<', '^<')}"
    reads = [f"type {RECORD}", mark, f"type {HISTORY}", mark, f"findstr /C:{FINDING} {EVENTS}"]
    return f'cmd /c "{" & ".join(reads)}"'


def when(stamp: object) -> _dt.datetime | None:
    """A record's stamp, aware. A bare one is local time, and every PC shares a zone."""
    try:
        return _dt.datetime.fromisoformat(str(stamp)).astimezone(_dt.UTC)
    except (OSError, OverflowError, ValueError):
        return None


def rows(text: str) -> list[tuple[_dt.datetime, dict]]:
    """The dated JSON objects in `text`, one a line, oldest first; a line cut short is
    passed over, and so is a switched-off pass, which looked at no deploy."""
    found = []
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        at = when(row.get("when")) if isinstance(row, dict) else None
        if at and row.get("mode") != "off":
            found.append((at, row))
    return sorted(found, key=lambda pair: pair[0])


def escalations(events: str) -> list[_dt.datetime]:
    stamps = [when(line.split("\t", 1)[0]) for line in events.splitlines() if ESCALATED in line]
    return sorted(at for at in stamps if at)


def passes(
    history: list[tuple[_dt.datetime, dict]],
    given_up: list[_dt.datetime],
    passed: _dt.datetime | None,
) -> list[Pass]:
    """Each pass with how the deploy stood, `passed` being its last clean deploy on record."""
    found: list[Pass] = []
    starts = [at for at, _ in history]
    # The escalation a red may have gone unnamed since, None once a pass named it again.
    silent = max((e for e in given_up if starts and e < starts[0]), default=None)
    for (at, row), end in zip(history, [*starts[1:], None], strict=True):
        named = any(DEPLOY in str(name) for key in NAMED_IN for name in row.get(key) or ())
        # The pass that escalates a red does not name it either: its event does.
        escalated = [e for e in given_up if at <= e and (end is None or e < end)]
        if named or escalated:
            state, silent = RED, max(escalated, default=None)
        elif silent is None or (passed is not None and silent < passed <= at):
            state = CLEAN
        else:
            state = UNKNOWN
        found.append(Pass(at, state, tuple(row.get("sent") or ())))
    return found


def last_clean(
    seen: list[Pass], passed: _dt.datetime | None, before: _dt.datetime
) -> _dt.datetime | None:
    """The latest time before `before` the deploy is known to have been clean."""
    known = [p.at for p in seen if p.deploy == CLEAN and p.at < before]
    if passed and passed < before:
        known.append(passed)
    return max(known, default=None)


def is_early(seen: list[Pass], passed: _dt.datetime | None, at: _dt.datetime) -> bool:
    """Whether the escalation at `at` came before the red it names had its fixers. One
    whose clean deploy is older than the history kept cannot be told, so it is not."""
    clean = last_clean(seen, passed, at)
    if clean is None or clean < seen[0].at:
        return False
    return sum(clean < p.at <= at and p.sent_at(DEPLOY) for p in seen) < ATTEMPTS


def was_red(seen: list[Pass], one: Pass, record: dict, passed: _dt.datetime | None) -> bool:
    """Whether the deploy was red at pass `one`: the pass says so, or the record is still
    red from a deploy before it."""
    if one.deploy == RED:
        return True
    finished = when(record.get("finished"))
    if record.get("status") == "passed" or finished is None:
        return False
    # The record's own time moves with every retry, so a pass that named this red counts too.
    since = [finished, *(p.at for p in seen if p.deploy == RED and (not passed or p.at > passed))]
    return min(since) < one.at and (passed is None or passed < one.at)


def readings(output: str) -> dict[str, int]:
    """The five counts, from what the PC printed."""
    record_text, _, rest = output.partition(SEPARATOR)
    history_text, _, events = rest.partition(SEPARATOR)
    history = rows(history_text)
    try:
        record = json.loads(record_text)
    except ValueError:
        record = None
    # A file that could not be read shows no symptom, and must not read as there being none.
    if not isinstance(record, dict) or not history or FINDING not in events:
        return dict(NOTHING)
    passed = when(record.get("finished" if record.get("status") == "passed" else "last_passed"))
    given_up = escalations(events)
    seen = passes(history, given_up, passed)
    cleared = passed is not None and passed > MERGED

    def after_clean(one: Pass) -> bool:
        clean = last_clean(seen, passed, one.at)
        return clean is not None and clean > MERGED

    since = [p for p in seen if p.at > MERGED]
    return {
        "reached": 1,
        "cleared": int(cleared),
        "fixers_after_clean": sum(cleared and p.sent_at(DEPLOY) and after_clean(p) for p in since),
        "early_escalations": sum(e > MERGED and is_early(seen, passed, e) for e in given_up),
        "health_sent_on_red": sum(
            p.sent_at(HEALTH) and was_red(seen, p, record, passed) for p in since
        ),
    }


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
