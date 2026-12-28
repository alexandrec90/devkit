#!/usr/bin/env python3
"""Nothing the fix pass holds, caps or skips may sit there: past a day, it is a finding.

Every wait the pass makes is reasonable on the pass that makes it -- a red local run held
for the next scheduled one, a release PR red by construction until its tag exists, an
adoption the upgrade sweep is about to close. Each is also a way for something to sit for a week
with a sensible sentence beside it, because the record is rewritten every half hour and
nobody reads the one before. `fix-pass.history.jsonl` keeps the waits by name
(`fix_cycle.history_line`), so how long each has lasted is a question with an answer.

A wait that has lasted `STALL_AFTER` (`stall_after`: two nights for the nightly tier, three
days for a site that is down) is filed: a local tier that is not re-running, a
release pipeline that is not releasing, a sweep that is not closing. What the pass is
already tracking elsewhere -- an escalation the devkit session has, a back-off, a
session in flight, a hold behind the red harness or an open adoption -- is not filed
twice.

**The blockers those holds wait on are not exempt** (`blocking`). A hold behind an
adoption is tracked only while something is moving that adoption, and on 2026-12-01
nothing was: ten green v0.11.111 adoptions sat unmerged all day (a superseded cancelled
run read as red), every project's PRs and fixers held behind them, and the pass filed
nothing because every wait it made named an exempt blocker. So the blocker itself -- a
project's unmerged adoption, the red harness gate -- is filed once it has lasted
`BLOCKER_STALL_AFTER`, one finding per blocker however many holds sit behind it, and the
devkit session that drains the ledger is sent at why it has not moved. That is judged by
`blocking`, once the pass knows its own harness and adoptions, not off the line before.

Tested in `tests/test_fix_stall.py`.
"""

from __future__ import annotations

import datetime as _dt
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fix_budget
import fix_cycle
import fix_findings
import fix_plan
import session_budget

STALL_AFTER = _dt.timedelta(hours=24)
# A hold for the nightly local run waits on a job that fires once a day and then waits for
# the PC to go idle (`e2e-pass.py`), so at a day it has had one chance, and that one may
# still be waiting. tvshell's was held at 09:00, and filed at 09:00 the next day with
# that day's run started and not yet idle (09f80e67). Two nights with no re-test is a tier
# that is not re-running.
NIGHTLY_STALL_AFTER = _dt.timedelta(hours=48)
# A hold on a site that is down waits on another company, so a session sent at it at a day
# only writes the same wait again: d2runewizard.com's outage of 2026-12-15 cost one a day
# (1afa04c9, eec9c73c). Past this the outage is the site's normal state, and there is
# something to decide: replace the source, or retire what reads it. It has to fit in
# `fix-pass.HISTORY_KEEP`, about five days of passes, or no wait could reach it.
SITE_STALL_AFTER = _dt.timedelta(hours=72)
KIND = "stalled"
FIELDS = ("waiting", "skipped")
# What the exempt holds wait on. An adoption's gate takes minutes and its merge is the
# pass's own, and the harness gate has a devkit session at it every pass, so either one
# still standing after a few hours is a loop that is not closing -- and every project
# fixer waits on it meanwhile, so a day (`STALL_AFTER`) is far too long to notice.
BLOCKING = "blocking"
BLOCKER_STALL_AFTER = _dt.timedelta(hours=3)
HARNESS_BLOCKER = "devkit harness"
# Fixed text, no counts or shas: a finding is filed only when no open one shares its detail.
ADOPTION_WHY = (
    "the newest devkit release's adoption has not merged; every other PR and fixer in "
    "the project is held behind it -- find why the pass is not merging or fixing it"
)
HARNESS_WHY = (
    "the harness has stayed red; every project fixer is held behind it -- find why "
    "the devkit session is not turning it green"
)
# What each `fix_cycle.harness_state` reason makes red, without its count. The bare
# `HARNESS_WHY` said "the harness gate" while devkit's gate was green and only
# harness-classed project failures were open, which sent the devkit session to a green
# gate first (bc3bd7ff).
HARNESS_CAUSES = (
    (
        "harness failure(s) open",
        "harness-classed failures are open (named by fix-pass.log "
        "and fix-pass.history.jsonl's harness_failures)",
    ),
    ("default-branch gate is red", "devkit's default-branch gate is red"),
    ("default-branch gate could not be read", "devkit's default-branch gate could not be read"),
)


def harness_why(reasons: list) -> str:
    """`HARNESS_WHY` naming what holds the harness red, in fixed text: a finding is filed
    only when no open one shares its detail, so no count rides in it."""
    causes = [cause for marker, cause in HARNESS_CAUSES if any(marker in str(r) for r in reasons)]
    if not causes:
        return HARNESS_WHY
    return f"{HARNESS_WHY}; red because {' and '.join(causes)}"


# Waits some other part of the loop already owns, by how the reason starts. A full
# Dependabot cap frees itself within the day, and filing it as a stall would send the
# devkit session the cap exists to save.
TRACKED = (
    "escalated",
    "backing off",
    "already dispatched",
    "held until the devkit session",
    # A PR held behind the red harness or behind its project's open adoption waits on
    # something already a finding: the ledger groups or the devkit gate that make the
    # harness red, the adoption PR with its own decision. Filed as a stall, the hold went
    # onto the harness ledger and kept the harness red, so it held itself, and its
    # adoption with it: carameli #526 and #530, 2026-11-21 (39517cbb, 4e79a5bd).
    fix_cycle.HELD_FOR_HARNESS,
    fix_cycle.HELD_FOR_ADOPTION,
    # Another PC's claim, which frees itself at its TTL (`fix_claims.CLAIMED_BY`). The one
    # hold a claim makes: one that could not be made sends anyway.
    "claimed by",
    # A workstation leaving a send to a worker (`job_claims.HELD_FOR_WORKER`), which ends
    # on its own at `job_claims.WORKER_FIRST`. Spelled out for the line above's reason.
    "held for a worker",
    fix_budget.DAILY_CAPPED,
    # The day's sessions are spent, on purpose: tomorrow's pass sends it.
    session_budget.HELD,
)


def read_history(path: Path) -> list[dict]:
    """The passes that judged something, oldest first (`fix_cycle.judged`)."""
    rows = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return fix_cycle.judged(rows)


def streaks(history: list[dict], field: str) -> dict[str, tuple[str, str]]:
    """`name -> (since, latest why)` for every name in the newest pass's `field`, where
    `since` is the first pass of the unbroken run of passes that carried it.

    A pass that carried it for a `TRACKED` reason breaks the run: the loop owned the
    wait then, so a day of Dependabot cap ending in half an hour behind a red harness
    is half an hour of harness hold, not a day of it.

    The latest why is the newest one that is not an `interruption`: a pass whose code
    moved under it held d2-trader's wait on d2runewizard.com, three days' leeway as a site
    outage, for one pass, and the stall was judged on that pass's reason at one day, its
    shas in the detail (9c71ef10)."""
    if not history:
        return {}
    newest = history[-1].get(field)
    if not isinstance(newest, dict):
        return {}
    found: dict[str, tuple[str, str]] = {}
    for name, why in newest.items():
        since = str(history[-1].get("when", ""))
        latest = str(why)
        for row in reversed(history[:-1]):
            carried = row.get(field)
            if not isinstance(carried, dict) or name not in carried or tracked(carried[name]):
                break
            since = str(row.get("when", since))
            if interruption(latest) and not interruption(carried[name]):
                latest = str(carried[name])
        found[name] = (since, latest)
    return found


def interruption(why: object) -> bool:
    """Whether a wait's reason is one pass declining to decide (`fix_cycle.CODE_MOVED`),
    which the watchdog's rerun decides at once: it says nothing of what the wait is on."""
    return str(why).startswith(fix_cycle.CODE_MOVED)


def blockers(row: dict) -> dict[str, str]:
    """`name -> why` for each blocker one pass recorded: a project still adopting the
    newest release (`<project> adoption`), and the harness gate when it was red."""
    found: dict[str, str] = {}
    adopting = row.get("adopting")
    if isinstance(adopting, list):
        for project in adopting:
            found[f"{project} adoption"] = ADOPTION_WHY
    harness = row.get("harness")
    if isinstance(harness, list) and harness:
        found[HARNESS_BLOCKER] = harness_why(harness)
    return found


def blocker_streaks(history: list[dict]) -> dict[str, tuple[str, str]]:
    """`name -> (since, why)` for every blocker in the newest pass, `since` being the first
    pass of its unbroken run. A pass that did not carry it ends the run."""
    if not history:
        return {}
    found: dict[str, tuple[str, str]] = {}
    for name, why in blockers(history[-1]).items():
        since = str(history[-1].get("when", ""))
        for row in reversed(history[:-1]):
            if name not in blockers(row):
                break
            since = str(row.get("when", since))
        found[name] = (since, why)
    return found


def stall_after(name: str, why: object = "") -> _dt.timedelta:
    """How long the wait `name` may last before it is a stall: `SITE_STALL_AFTER` where
    `why` is a site that is down, `NIGHTLY_STALL_AFTER` for one on the nightly local tier,
    `STALL_AFTER` for every other."""
    if fix_budget.site_held(why):
        return SITE_STALL_AFTER
    nightly = name.endswith(f"({fix_plan.LOCAL_E2E_NAME})")
    return NIGHTLY_STALL_AFTER if nightly else STALL_AFTER


def stalled(
    history: list[dict], now: _dt.datetime, after: _dt.timedelta | None = None
) -> list[fix_findings.Finding]:
    """A finding for each wait nothing else is tracking that is older than `after`, or
    than its own `stall_after` when none is given. Blockers are `blocking`'s."""
    found = []
    for field in FIELDS:
        for name, (since, why) in sorted(streaks(history, field).items()):
            if tracked(why) or not _older(since, now, after or stall_after(name, why)):
                continue
            project = name.split(" ", 1)[0]
            detail = f"{field} since {since[:16]}: {name} -- {why}"
            found.append(fix_findings.Finding(KIND, project, detail))
    return found


def blocking(
    history: list[dict],
    now: _dt.datetime,
    harness: fix_cycle.Harness,
    after: _dt.timedelta | None = None,
) -> list[fix_findings.Finding]:
    """A finding for each blocker this pass still sees (`harness`, its own verdict) whose
    unbroken run is older than `after`, `BLOCKER_STALL_AFTER` by default.

    Judged on this pass's own state, never on the newest history line alone: that line is
    the pass before, up to ten minutes old. The 21:44 pass of 2026-12-01 filed
    personal-website's adoption as unmerged in the pass that merged it, and the harness as
    red with devkit's gate green since 21:37, both off the 21:32 line, and the devkit
    session was sent at what had already ended."""
    row = {
        "when": now.isoformat(timespec="seconds"),
        "adopting": list(harness.adopting),
        "harness": "clean" if harness.clean else list(harness.reasons),
    }
    found = []
    for name, (since, why) in sorted(blocker_streaks([*history, row]).items()):
        if not _older(since, now, after or BLOCKER_STALL_AFTER):
            continue
        project = name.split(" ", 1)[0]
        detail = f"{BLOCKING} since {since[:16]}: {name} -- {why}"
        found.append(fix_findings.Finding(KIND, project, detail))
    return found


def waited_name(detail: str) -> str:
    """The wait a `stalled` finding's ledger detail names (`stalled: <field> since
    <when>: <name> -- <why>`), or "" for a detail of another shape."""
    kind, sep, rest = detail.partition(": ")
    if kind != KIND or not sep:
        return ""
    head, sep, rest = rest.partition(": ")
    if not sep or not head.startswith(tuple(f"{field} since " for field in (*FIELDS, BLOCKING))):
        return ""
    name, sep, _ = rest.partition(" -- ")
    return name if sep else ""


def ended(history: list[dict], items: list) -> list:
    """Each open `stalled` item in `items` whose wait the newest pass no longer made.

    Nothing else retires one, and the wait it names is gone once its cause is fixed: six
    local-e2e stalls a pass running the code before #787 filed sat open after the next
    pass stopped making them, each one more group sent to a devkit session. An empty
    history proves nothing, so it retires nothing.

    A wait the newest pass still made, for a reason now `tracked`, has ended as a stall
    too: its owner -- a person's step, an escalation -- has it, and `stalled` would not
    file it again. Left open, devkit's medium-tier disk hold went on to the ledger sweep
    after the hold had come to name the person's step (9905d1cc)."""
    if not history:
        return []
    carried: set[str] = set()
    for field in FIELDS:
        names = history[-1].get(field)
        if isinstance(names, dict):
            carried.update(name for name, why in names.items() if not tracked(why))
    carried.update(blockers(history[-1]))
    gone = []
    for item in items:
        name = waited_name(item.fields.get("detail", ""))
        if name and name not in carried:
            gone.append(item)
    return gone


def tracked(why: object) -> bool:
    """Whether a wait's reason is one some other part of the loop already owns.

    A wait that names a person's step (`harness_triage.PERSON_STEP`) is the person's, and
    the finding that names it awaits them already (`fix_red.billing`'s, for a gate refused
    over billing). Filed as a stall too, it is a second red alert per PR for one step:
    productivity-tracker and social-scraper's billing skips made six of one, 2026-11-01."""
    text = str(why)
    return text.lower().startswith(TRACKED) or fix_findings.triage.PERSON_STEP in text


def _older(since: str, now: _dt.datetime, after: _dt.timedelta) -> bool:
    try:
        began = _dt.datetime.fromisoformat(since)
    except ValueError:
        return False
    if began.tzinfo is None:
        began = began.replace(tzinfo=_dt.UTC)
    return now - began >= after
