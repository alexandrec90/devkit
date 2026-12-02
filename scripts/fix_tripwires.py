#!/usr/bin/env python3
"""Tripwires: outcomes that mean the loop is not closing, filed on the pass they trip.

Every other check in the pass reads the pass's own decisions, so it shares their blind
spots: on 2026-12-01 ten green adoption PRs sat unmerged all day while every record said
"held until the newest release is adopted", a reason the stall check counted as tracked.
These read the outcome instead -- GitHub's open PRs and default-branch runs, and the
dispatch ledger's send counts -- and trip without asking why the pass thinks it is fine:

- **a PR open past `PR_OPEN_AFTER`**, whatever its colour (a person's `hold` aside);
- **a green, `automerge`-labelled PR unmerged past `GREEN_UNMERGED_AFTER`**: the gate is
  minutes, so one still open is a merge that is not happening;
- **a default branch red past `RED_MAIN_AFTER`**, dated from the first red run of its
  unbroken red streak;
- **one problem sent `SPIRAL_SENDS` fixers within `SPIRAL_WINDOW`**: fixers spiralling.

A tripwire is a `fix-pass-finding` like any other, so the same pass sends the devkit
session at it, with no daily job and no person between. Its detail is stable across
passes (no counts, no times) so it is filed once, and `cleared` retires it on the first
pass that reads its project and no longer trips it. A project `gh` could not read
retires nothing: an outage is not a fix.

Tested in `tests/test_fix_tripwires.py`.
"""

from __future__ import annotations

import datetime as _dt
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import broken_pr_menu as menu
import fix_findings
import fix_ledger
import fix_plan
import gate_evidence
import sweep

KIND = "tripwire"
PR_OPEN_AFTER = _dt.timedelta(hours=12)
GREEN_UNMERGED_AFTER = _dt.timedelta(hours=2)
RED_MAIN_AFTER = _dt.timedelta(hours=6)
SPIRAL_SENDS = 4
SPIRAL_WINDOW = _dt.timedelta(hours=48)
AUTOMERGE_LABEL = sweep.AUTOMERGE_LABEL
HOLD_LABEL = "hold"  # a person's hold (`merge-dependabot-prs.HOLD_LABEL`): theirs, not a stall
PR_FIELDS = "number,title,createdAt,isDraft,labels,mergeable,statusCheckRollup"
RUN_LIMIT = 30
GREEN = frozenset({"SUCCESS", "SKIPPED", "NEUTRAL"})
SPIRAL = "<spiral>"  # stands in `Trips.read` for the dispatch ledger, always readable
# What every tripwire asks of the session it sends, after saying what tripped.
ASK = "get it moving now, then fix what in devkit let it sit unnoticed"


@dataclass
class Trips:
    """What one pass tripped, and which projects it could read: only those retire."""

    findings: list[fix_findings.Finding] = field(default_factory=list)
    read: set[str] = field(default_factory=set)


# --- pure checks ------------------------------------------------------------------------


def _when(stamp: object) -> _dt.datetime | None:
    try:
        moment = _dt.datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=_dt.UTC)


def _older(stamp: object, now: _dt.datetime, after: _dt.timedelta) -> bool:
    moment = _when(stamp)
    return moment is not None and now - moment >= after


def _labels(row: dict) -> set[str]:
    return {
        str(entry.get("name", "")) if isinstance(entry, dict) else str(entry)
        for entry in row.get("labels") or []
    }


def _green(row: dict) -> bool:
    """Every check green at its newest run (`menu.current_checks`), and some check ran."""
    rollup = row.get("statusCheckRollup")
    current = menu.current_checks(rollup if isinstance(rollup, list) else [])
    verdicts = {str(n.get("conclusion") or n.get("state") or "").upper() for n in current}
    return bool(verdicts) and verdicts <= GREEN


def _hours(span: _dt.timedelta) -> int:
    return int(span.total_seconds() // 3600)


def pr_trips(project: str, rows: Iterable[object], now: _dt.datetime) -> list[fix_findings.Finding]:
    """A finding per open PR that has sat too long: green and labelled past
    `GREEN_UNMERGED_AFTER`, any other past `PR_OPEN_AFTER`. One per PR, the sharper first."""
    found = []
    for row in rows:
        if not isinstance(row, dict) or HOLD_LABEL in _labels(row):
            continue
        number, created = row.get("number"), row.get("createdAt")
        mergeable = str(row.get("mergeable", "")).upper() != "CONFLICTING"
        if (
            AUTOMERGE_LABEL in _labels(row)
            and not row.get("isDraft")
            and mergeable
            and _green(row)
            and _older(created, now, GREEN_UNMERGED_AFTER)
        ):
            what = f"green and labelled {AUTOMERGE_LABEL}, unmerged past {_hours(GREEN_UNMERGED_AFTER)}h"
        elif _older(created, now, PR_OPEN_AFTER):
            what = f"open past {_hours(PR_OPEN_AFTER)}h"
        else:
            continue
        detail = f"{project} #{number} {what} -- {ASK}"
        found.append(fix_findings.Finding(KIND, project, detail))
    return found


def red_since(runs: Iterable[object]) -> str:
    """When the default branch's unbroken red streak began, ISO; "" when it is not red.

    `runs` newest first. Runs with no verdict (cancelled, skipped, in progress) neither
    start nor break the streak (`gate_evidence.NO_VERDICT`)."""
    since = ""
    for run in runs:
        if not isinstance(run, dict) or str(run.get("status", "")) != "completed":
            continue
        conclusion = str(run.get("conclusion", "")).lower()
        if conclusion in gate_evidence.NO_VERDICT:
            continue
        if conclusion == "success":
            break
        since = str(run.get("createdAt", "") or since)
    return since


def red_main_trip(
    project: str, base: str, runs: Iterable[object], now: _dt.datetime
) -> list[fix_findings.Finding]:
    since = red_since(runs)
    if not since or not _older(since, now, RED_MAIN_AFTER):
        return []
    detail = f"{project} {base} red past {_hours(RED_MAIN_AFTER)}h -- {ASK}"
    return [fix_findings.Finding(KIND, project, detail)]


def spiral_trips(ledger: dict, now: _dt.datetime) -> list[fix_findings.Finding]:
    """A finding per problem sent `SPIRAL_SENDS` or more fixers, counting every key under
    it last sent within `SPIRAL_WINDOW`: a new commit is a new key, the same problem."""
    sent: dict[str, int] = {}
    for key, entry in ledger.items():
        # The ledger session is re-sent at each new backlog by design, a different
        # defect each time: six on 2026-12-01, every one merged. That is not a spiral.
        if fix_ledger.key_kind(str(key)) == fix_plan.LEDGER or fix_ledger.is_upstream(str(key)):
            continue
        problem = fix_ledger.problem_of(str(key), entry)
        if not problem or not isinstance(entry, dict):
            continue
        last = _when(entry.get("when"))
        if last is None or now - last > SPIRAL_WINDOW:
            continue
        sent[problem] = sent.get(problem, 0) + fix_ledger.sends(entry)
    found = []
    for problem, count in sorted(sent.items()):
        if count < SPIRAL_SENDS:
            continue
        parts = problem.split(":")
        project = parts[1] if len(parts) > 1 and parts[1] else "devkit"
        detail = (
            f"{problem} sent {SPIRAL_SENDS}+ fixers in {_hours(SPIRAL_WINDOW)}h without "
            f"going green -- stop resending; find why each fixer fails and fix that"
        )
        found.append(fix_findings.Finding(KIND, project, detail))
    return found


# --- reading GitHub ---------------------------------------------------------------------


def _base(project_dir: Path) -> str:
    """origin's default branch; `main` where the clone never recorded one."""
    found = sweep.git_for(project_dir)("symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    name = found.stdout.strip() if found.returncode == 0 else ""
    return name.partition("/")[2] or "main"


def read_project(
    project_dir: Path, now: _dt.datetime, gh_for: Callable = sweep.gh_for
) -> list[fix_findings.Finding] | None:
    """Every GitHub tripwire for one project; None when `gh` could not list its PRs."""
    gh = gh_for(project_dir)
    rows = gate_evidence.gh_json(
        gh("pr", "list", "--state", "open", "--limit", "100", "--json", PR_FIELDS)
    )
    if not isinstance(rows, list):
        return None
    name = project_dir.name
    found = pr_trips(name, rows, now)
    base = _base(project_dir)
    runs = gate_evidence.default_branch_runs(gh, base, limit=RUN_LIMIT)
    return found + red_main_trip(name, base, runs, now)


def tripped(
    root: Path,
    projects: Iterable[str],
    ledger_path: Path,
    now: _dt.datetime,
    gh_for: Callable = sweep.gh_for,
) -> Trips:
    """Every tripwire across the workspace, devkit included; the projects read."""
    trips = Trips()
    for name in sorted({*projects, "devkit"}):
        project_dir = root / name
        if not project_dir.is_dir():
            continue
        found = read_project(project_dir, now, gh_for)
        if found is None:
            continue
        trips.read.add(name)
        trips.findings += found
    trips.findings += spiral_trips(fix_ledger.read_ledger(ledger_path), now)
    trips.read.add(SPIRAL)
    return trips


def cleared(trips: Trips, items: Iterable) -> list:
    """Each open tripwire item that this pass could judge and no longer trips."""
    live = {finding.headline for finding in trips.findings}
    gone = []
    for item in items:
        detail = str(item.fields.get("detail", ""))
        if not detail.startswith(f"{KIND}: ") or detail in live:
            continue
        spiral = " fixers in " in detail and "without going green" in detail
        judged = SPIRAL if spiral else str(item.fields.get("project", ""))
        if judged in trips.read:
            gone.append(item)
    return gone
