#!/usr/bin/env python3
"""How much the fix pass may spend on one problem, and what happens when that runs out.

`fix_cycle.py` decides the order of what goes; this decides whether each may go now.
There is no "needs a human" answer anywhere in it. A problem the ledger shows fixers
could not move is escalated -- a finding on the harness-defect ledger, which the devkit
session takes over -- and gets fresh fixers once that finding is resolved. The devkit
session has nothing above it, so its own exhaustion backs off instead of stopping.

There is one daily fuse, and it is on a source rather than on the pass. A cap on all
sessions per day, set for a pass nobody was watching, was removed: the first supervised
run showed what one costs -- two dead launches spent the devkit target's four and held a
21-item backlog for the rest of the day. What stops a pass that reads wrong is the
supervisor's spend watch (`fix-pass-supervise.py`) and a person reading it. Dependabot
is the exception (`DEPENDABOT_DAILY`): it was added as an input on 2026-10-04 while the
devkit ledger session was already going out a dozen times a day, and an alert backlog
is the kind of red that can always find one more session to spend. Its cap holds only
its own sessions -- updates are free, and the devkit session is never held by it.

Tested in `tests/test_fix_budget.py`.
"""

from __future__ import annotations

import datetime as _dt
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fix_findings
import fix_ledger
import fix_plan
import fix_reports

DEVKIT = "devkit"


# --- the budget -------------------------------------------------------------------------


def is_blind(decision: fix_plan.Decision) -> bool:
    """No failure under it has any evidence: no test id, no lint line, no failed step."""
    return all(fix_plan.names_nothing(f.signature) for f in decision.failures)


@dataclass(frozen=True)
class Budget:
    """What `budget` allows one decision: go, or wait with why -- and what to file."""

    go: bool
    why: str = ""
    finding: fix_findings.Finding | None = None
    # The effort a session goes at when the ladder has climbed; "" leaves the launch be.
    effort: str = ""


# How long the devkit session waits before trying a problem it has already failed
# `ATTEMPTS` times, by how many rounds past that it is. It is the top of the ladder --
# nothing above it to escalate to -- so it never stops, it slows down, and each retry
# goes at `TOP_EFFORT`. A harness change it merges in between is a changed backlog, so a
# new problem with a fresh budget, not a retry.
BACKOFF = (
    _dt.timedelta(hours=1),
    _dt.timedelta(hours=2),
    _dt.timedelta(hours=4),
    _dt.timedelta(hours=8),
)
TOP_EFFORT = "max"


# What a site a fix waits on reads as once it answers (`fix_waits.site_state`).
ANSWERS = "ANSWERS"
# What a wait reads as once it is over -- a PR that can no longer change, a site back up:
# the next fixer goes. Anything else -- open, or unreadable -- keeps the problem waiting.
SETTLED = frozenset({"MERGED", "CLOSED", ANSWERS})
# How `budget`'s hold on a wait opens, with the URL after it: `site_held` reads it back.
WAITS_ON = "waits on "


def site_held(why: object) -> str:
    """The site a recorded hold's reason says it waits on, or "": a PR is no site."""
    text = str(why)
    if not text.startswith(WAITS_ON):
        return ""
    url = text.removeprefix(WAITS_ON).partition(": ")[0]
    return "" if fix_reports.PR_URL.fullmatch(url) else url


def _unreadable(url: str) -> str:
    return ""


def budget(
    decision: fix_plan.Decision,
    ledger: dict[str, dict],
    now: _dt.datetime,
    escalated: fix_findings.Escalation = fix_findings.NOT_ESCALATED,
    pr_state: Callable[[str], str] = _unreadable,
) -> Budget:
    """Whether this dispatch goes now; when it does not, why, and whether to file that.

    There is no "needs a human" answer. An update or a re-run is free and always goes. A problem
    the ledger has escalated waits for the devkit session that has it (`escalated.open`)
    and, once that is resolved, starts over with fresh fixers (`resolved_at` is the
    `since` every ledger read takes). A fixer's blocked report is escalated the same way.
    A problem `fix_ledger.ATTEMPTS` fixers left unchanged -- one, when there is no
    evidence to tell progress by -- is escalated too, except a conflict whose head has
    moved since (`fix_ledger.moved_on`): a resolver pushes only a merge that resolved,
    so a new conflict at a new commit is the base moving again (devkit #390). The
    devkit session's own exhaustion backs off instead (`BACKOFF`).

    A fixer that found its fix waits on another PR, or on a site that is down
    (`fix_ledger.waiting_on`), holds the problem, unescalated, while `pr_state` reads that
    URL as anything but `SETTLED`: no session can merge the one or mend the other, so
    neither another fixer nor the devkit session moves it.
    """
    if decision.action in fix_plan.NO_SESSION:
        # Free, so never rationed -- but made once per head (or tip), like everything else.
        when = fix_ledger.already_sent(decision, ledger, now)
        return Budget(False, f"already dispatched at {when}") if when else Budget(True)
    if escalated.open:
        return Budget(False, "escalated: the devkit session has it on the harness ledger")
    since = since_for(decision, escalated)
    if (url := fix_ledger.waiting_on(decision, ledger, since)) and (
        state := pr_state(url)
    ) not in SETTLED:
        return Budget(False, f"{WAITS_ON}{url}: {state.lower() or 'its state is unreadable'}")
    if reason := fix_ledger.blocked_reason(decision, ledger, since):
        return _escalate(decision, "fixer-blocked", f"a fixer reported it blocked: {reason}")
    if why := _in_flight(decision, ledger, now, since):
        return Budget(False, why)
    made = fix_ledger.attempts(decision, ledger, since)
    limit = fix_ledger.BLIND_ATTEMPTS if is_blind(decision) else fix_ledger.ATTEMPTS
    rebased = decision.action == fix_plan.RESOLVE and fix_ledger.moved_on(decision, ledger)
    if made >= limit and not rebased:
        return spent(decision, ledger, now, made, limit)
    if over := over_daily_cap(decision, ledger, now):
        return Budget(False, over)
    return Budget(True)


def _in_flight(
    decision: fix_plan.Decision, ledger: dict[str, dict], now: _dt.datetime, since: str
) -> str:
    """Why a session already sent stands in for this one, or "" when none does."""
    if when := fix_ledger.already_sent(decision, ledger, now, since):
        return f"already dispatched at {when}"
    if when := fix_ledger.open_medium_session(decision, ledger, now, since):
        return f"a medium tier session went at {when}; one per project at a time"
    if when := fix_ledger.open_branch_session(decision, ledger, now, since):
        return f"a session went at this failure at {when}, seen on an earlier commit"
    return ""


def since_for(decision: fix_plan.Decision, escalated: fix_findings.Escalation) -> str:
    """The stamp this problem's ledger entries count after: the later of its escalation's
    resolution and the last time a branch under it passed its gate (`Failure.green_at`).

    `fix_ledger.problem_key` drops the commit so a fixer that pushed and left the same
    tests red is the same problem. On a default branch that also joined every failure
    of one coarse signature for the life of the ledger: carameli master's pip-audit
    `Lint / Lint` on 2026-10-22 was escalated fixers-exhausted with no fixer sent, its
    two attempts spent on 09-29 and 10-06 at other lint failures, though master had
    passed on 10-19 (430656bd). A branch that passed in between was fixed in between.
    """
    latest = escalated.resolved_at
    for stamp in (f.green_at for f in decision.failures):
        if stamp and fix_findings.after(latest, stamp):
            latest = stamp
    return latest


# Dependabot sessions per rolling day, machine-wide: its runs, its unanswered alerts and
# its red PRs together, and what no updater moves (`update_coverage`). Two covers one
# project's alert backlog and its retry; the third came with `COVERAGE_DAILY`.
DEPENDABOT_DAILY = 3
# How many of them may be coverage's. Its backlog began at some twenty projects on an old
# Python, which would take every session for a week and leave an alert waiting behind it.
COVERAGE_DAILY = 2
DAY = _dt.timedelta(hours=24)
# How a capped decision's reason starts; `fix_stall.TRACKED` names it.
DAILY_CAPPED = "dependabot daily cap"


def over_daily_cap(decision: fix_plan.Decision, ledger: dict[str, dict], now: _dt.datetime) -> str:
    """Why a Dependabot session waits for tomorrow, or "" when it may go.

    Only a session of its own: a folded devkit session that carries a Dependabot PR among
    the harness failures is the harness's, and is never held by this.
    """
    if decision.action == fix_plan.UPSTREAM or not any(
        fix_plan.is_dependabot(f) for f in decision.failures
    ):
        return ""
    sent = fix_ledger.sent_since(ledger, fix_plan.DEPENDABOT, now - DAY)
    coverage = all(fix_plan.is_coverage(f) for f in decision.failures)
    cap = COVERAGE_DAILY if coverage else DEPENDABOT_DAILY
    if sent < cap:
        return ""
    return f"{DAILY_CAPPED}: {sent} of {cap} sessions sent in the last 24h"


def source(decision: fix_plan.Decision) -> str:
    """The ledger source a dispatch is recorded under: what `over_daily_cap` counts.

    A free action has none: stamped, four updates of one Dependabot PR behind its base
    spent the day's cap and held another's conflict resolver (2026-10-11).
    """
    if decision.action == fix_plan.UPSTREAM or decision.action in fix_plan.NO_SESSION:
        return ""
    return fix_plan.DEPENDABOT if any(fix_plan.is_dependabot(f) for f in decision.failures) else ""


def spent(
    decision: fix_plan.Decision, ledger: dict[str, dict], now: _dt.datetime, made: int, limit: int
) -> Budget:
    """What a problem that has had `made` of its `limit` sessions gets: the devkit session
    backs off, an unjudged health red waits, anything else is escalated."""
    if decision.action == fix_plan.UPSTREAM:
        return _back_off(decision, ledger, now, made - limit)
    if why := unjudged_health(decision):
        return Budget(False, why)
    return _exhausted(decision, made)


def unjudged_health(decision: fix_plan.Decision) -> str:
    """Why a spent runtime health red is not escalated yet, or "" when it may be.

    Its red read is at a commit its base has moved past, so the last fixer's merged fix
    has not been through a health run: only a deploy and the run after it judge that
    (`fix_plan.local_hold` holds once the deploy is recorded). tvshell's #94 merged at
    02:14 on 2026-12-11, its deploy finished at 02:34, and a pass planned between the two
    filed fixers-exhausted at 02:35 against the read from before the merge (a3f804f7).
    Not a send: it only keeps the count from reading an unjudged fix as one that failed,
    and a wait past a day is `fix_stall`'s.
    """
    failures = decision.failures
    if not failures or any(
        f.kind != fix_plan.LOCAL or f.workflow != fix_plan.RUNTIME_HEALTH for f in failures
    ):
        return ""
    first = failures[0]
    if first.tip in ("", first.sha):
        return ""
    return (
        f"{fix_plan.describe(first)}; its red read is at {first.sha[:9]} and origin/"
        f"{first.base} has moved to {first.tip[:9]}: the health run after its deploy "
        "judges the last fixer's fix before the fixers count as spent"
    )


def _exhausted(decision: fix_plan.Decision, made: int) -> Budget:
    if is_blind(decision):
        # A blind failure is the evidence reader's defect before it is anyone's: the
        # gate failed and `gate_evidence` could not say where.
        why = f"{made} session(s) sent with no failing id to tell progress by -- the gate "
        return _escalate(decision, "blind-evidence", why + "evidence names nothing")
    why = f"{made} fixer session(s) left it red and unchanged"
    return _escalate(decision, "fixers-exhausted", why)


def _escalate(decision: fix_plan.Decision, kind: str, why: str) -> Budget:
    first = decision.failures[0]
    finding = fix_findings.Finding(
        kind,
        first.project,
        f"{_names(decision)}: {why}; {fix_plan.describe(first)}",
        key=fix_ledger.problem_key(decision),
        evidence=first.url or first.tree,
    )
    return Budget(False, f"escalated to the devkit session: {why}", finding)


def _back_off(
    decision: fix_plan.Decision, ledger: dict[str, dict], now: _dt.datetime, rounds: int
) -> Budget:
    wait = BACKOFF[min(rounds, len(BACKOFF) - 1)]
    last = fix_ledger.last_sent(decision, ledger)
    try:
        due = _dt.datetime.fromisoformat(last) + wait
    except ValueError:
        due = now
    if due.tzinfo is None:
        due = due.replace(tzinfo=_dt.UTC)
    if now < due:
        return Budget(
            False, f"backing off: retried at {TOP_EFFORT} effort after {due:%Y-%m-%d %H:%M}"
        )
    return Budget(True, effort=TOP_EFFORT)


def _names(decision: fix_plan.Decision) -> str:
    return ", ".join(f"{f.project} {fix_plan.name_of(f)}" for f in decision.failures)
