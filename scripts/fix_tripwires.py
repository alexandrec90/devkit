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
  unbroken red streak, less a wait on a site that is down (`clock_start`): that one is
  another company's outage, and no session can end it;
- **one problem sent `SPIRAL_SENDS` fixers within `SPIRAL_WINDOW`**: fixers spiralling
  (a deploy's count from its last clean deploy);
- **a collector no PC has claimed for `COLLECTOR_IDLE_AFTER`** (`idle_collectors`): the
  owner's to move while the PC that ran it is off, a fixer's once it is on (`settled`).

One outcome the pass moves itself before tripping on it: a green, labelled PR unmerged
past `SWEEP_AFTER` gets its project's merge sweep dispatched (`sweep_stalled`). The
workflow's own hourly cron is the retry it was built on, and GitHub fires it every eight
to ten hours on a quiet repo: on 2026-12-01 four PRs a fixed sweep would have merged sat
past the tripwire because no sweep ran after the fix was adopted.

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
import collectors_config
import deploy_merged
import fix_budget
import fix_findings
import fix_ledger
import fix_plan
import fix_reports
import fix_stall
import fix_verify
import gate_evidence
import job_claims
import red_seen
import sweep
import tailnet_peers

KIND = "tripwire"
PR_OPEN_AFTER = _dt.timedelta(hours=12)
GREEN_UNMERGED_AFTER = _dt.timedelta(hours=2)
# Past the gate and the sweep it triggers, well short of the tripwire.
SWEEP_AFTER = _dt.timedelta(minutes=30)
# The vendored workflow whose `sweep` job drains every labelled PR (`merge-dependabot-prs`).
SWEEP_WORKFLOW = "dependabot-automerge.yml"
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
# What it asks instead once a site has been down past `fix_stall.SITE_STALL_AFTER`.
SITE_ASK = "treat the source as gone: replace it in the project, or retire what reads it"
# Past a night's sleep of the PC that runs one.
COLLECTOR_IDLE_AFTER = _dt.timedelta(hours=24)
COLLECTORS = "<collectors>"  # stands in `Trips.read` for their claims, once origin gave them
ON_NO_PC = "has run on no PC"
COLLECTOR_ASK = (
    "`git log -1` of its `refs/devkit/claim/collector-*` ref names the PC that ran it: start "
    "it there again, or on another PC with `collectors.py run-here`; delete that ref from "
    "origin only if the owner turned the collector off"
)
# What it asks when the PC that ran it is off the tailnet: nobody but the owner can switch
# it on, and `run-here` elsewhere would start a second copy of data left on that PC.
# `tailnet_peers.named_down` reads the PC out of it, so `fix_loop.retire_rejoined` retires
# the row once it is back.
COLLECTOR_STEP = (
    f"{fix_findings.triage.PERSON_STEP} power on {{host}} and let it rejoin the tailnet; it "
    "holds that collector's data, and starts it again by itself"
)
# How long a PC that is on is given to claim its collector again: `devkit-collectors` runs
# every 15 minutes, and a PC back from a day off is read before its first pass there.
HOLDER_GRACE = _dt.timedelta(hours=1)
HOLDER_CLOCK = "collector-holder"  # the `red_seen` clock that times it, by collector


@dataclass(frozen=True)
class IdleCollector(fix_findings.Finding):
    """A collector on no PC, and what `settled` times it by."""

    collector: str = ""
    off: bool = False  # the PC that ran it is off the tailnet
    claimed_at: float = 0.0


@dataclass
class Trips:
    """What one pass tripped, and which projects it could read: only those retire."""

    findings: list[fix_findings.Finding] = field(default_factory=list)
    read: set[str] = field(default_factory=set)
    # Checkouts holding a green, labelled PR past `SWEEP_AFTER`: `sweep_stalled`'s work.
    sweep: list[Path] = field(default_factory=list)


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


def _waiting_to_merge(row: dict, now: _dt.datetime, after: _dt.timedelta) -> bool:
    """Labelled, ready, mergeable and green, and open at least `after`."""
    return (
        AUTOMERGE_LABEL in _labels(row)
        and not row.get("isDraft")
        and str(row.get("mergeable", "")).upper() != "CONFLICTING"
        and _green(row)
        and _older(row.get("createdAt"), now, after)
    )


def wants_sweep(rows: Iterable[object], now: _dt.datetime) -> bool:
    """Whether a green, labelled PR (a person's `hold` aside) has waited past `SWEEP_AFTER`."""
    return any(
        isinstance(row, dict)
        and HOLD_LABEL not in _labels(row)
        and _waiting_to_merge(row, now, SWEEP_AFTER)
        for row in rows
    )


def pr_trips(project: str, rows: Iterable[object], now: _dt.datetime) -> list[fix_findings.Finding]:
    """A finding per open PR that has sat too long: green and labelled past
    `GREEN_UNMERGED_AFTER`, any other past `PR_OPEN_AFTER`. One per PR, the sharper first."""
    found = []
    for row in rows:
        if not isinstance(row, dict) or HOLD_LABEL in _labels(row):
            continue
        number, created = row.get("number"), row.get("createdAt")
        if _waiting_to_merge(row, now, GREEN_UNMERGED_AFTER):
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


def _branch_sends(project: str, ledger: dict) -> list[tuple[_dt.datetime, str]]:
    """`(when, the site it waits on or "")` for each send at `project`'s default branch,
    oldest first. A wait on a PR reads as "": somebody can merge a PR."""
    sent = []
    for key, entry in ledger.items():
        if str(key).split(":")[:2] != [fix_plan.BRANCH, project] or not isinstance(entry, dict):
            continue
        when = _when(entry.get("when"))
        if when is None:
            continue
        url = str(entry.get("waits") or "")
        sent.append((when, "" if fix_reports.PR_URL.fullmatch(url) else url))
    return sorted(sent)


def last_hold(name: str, since: str, history: Iterable[dict]) -> tuple[_dt.datetime, str] | None:
    """`(when, the site)` of the newest pass in `history` that held the wait `name`
    because a site was down, in the red that began at `since`; None when none did."""
    newest, start = None, _when(since)
    for row in history:
        waiting = row.get("waiting")
        site = fix_budget.site_held(waiting.get(name, "")) if isinstance(waiting, dict) else ""
        when = _when(row.get("when"))
        if site and when and (newest is None or when > newest[0]):
            newest = (when, site)
    return newest if newest and start and newest[0] >= start else None


def hold_now(
    name: str, since: str, history: Iterable[dict], now: _dt.datetime
) -> tuple[_dt.datetime, str] | None:
    """`last_hold`, dated `now` when no later pass has let it go.

    The tripwires run before the pass asks the site, so the first pass after a PC slept
    read a hold as old as the sleep: 5d2ba582 sent a session at 11:42 at an outage held at
    23:40 and held again by that same pass. Hours with no pass say nothing of the site."""
    rows = list(history)
    hold = last_hold(name, since, rows)
    if hold is None:
        return None
    later = [when for row in rows if (when := _when(row.get("when"))) and when > hold[0]]
    return hold if later else (max(now, hold[0]), hold[1])


def clock_start(
    project: str,
    since: str,
    ledger: dict,
    now: _dt.datetime,
    held: _dt.datetime | None = None,
) -> _dt.datetime | None:
    """When the red that began at `since` started being somebody's to move; None while the
    newest send at it waits on a site that is down, for up to `fix_stall.STALL_AFTER`.

    1afa04c9: d2-trader's main was red on d2runewizard.com's outage alone, its fixer had
    said so, and the tripwire sent a devkit session no better able to mend that site. The
    first send after the wait (the re-run once the site answers, or a fixer at a new red)
    starts the clock again, or the site's return would trip before that re-run ends.

    `held` is the last pass that asked the site and still held the red on it
    (`hold_now`). It moves the clock up to that pass until the wait is
    `fix_stall.SITE_STALL_AFTER` old: with the day alone, the same outage tripped again on
    its second day (eec9c73c). A site that is back, and a re-run that never came, leaves
    no newer hold, so it still trips.
    """
    start = _when(since)
    if start is None:
        return None
    sent = _branch_sends(project, ledger)
    # A hold in this red proves the wait is this red's, even when the first red run has
    # left `RUN_LIMIT` and `since` reads later than the send.
    waits = [when for when, site in sent if site and (held or when >= start)]
    if not waits:
        return start
    later = [when for when, _site in sent if when > waits[-1]]
    waited = now - waits[-1]
    if not later and waited < fix_stall.STALL_AFTER:
        return None
    clock = later[0] if later else start
    return max(clock, held) if held and waited < fix_stall.SITE_STALL_AFTER else clock


def red_main_trip(
    project: str,
    base: str,
    runs: Iterable[object],
    now: _dt.datetime,
    ledger: dict,
    history: Iterable[dict] = (),
) -> list[fix_findings.Finding]:
    """The finding for a default branch red past `RED_MAIN_AFTER` by `clock_start`; one
    still held on a site names it, since what is left then is a decision."""
    since = red_since(runs)
    hold = hold_now(f"{project} origin/{base}", since, history, now)
    start = clock_start(project, since, ledger, now, hold[0] if hold else None)
    if start is None or now - start < RED_MAIN_AFTER:
        return []
    detail = f"{project} {base} red past {_hours(RED_MAIN_AFTER)}h -- {ASK}"
    if hold and now - hold[0] < RED_MAIN_AFTER:
        detail = (
            f"{project} {base} red on {hold[1]}, down past "
            f"{_hours(fix_stall.SITE_STALL_AFTER)}h -- {SITE_ASK}"
        )
    return [fix_findings.Finding(KIND, project, detail)]


def _deployed_since(problem: str, entry: dict, sent: _dt.datetime, deployed: dict) -> bool:
    """Whether `entry` was sent at a red deploy that has deployed cleanly since."""
    project = (problem.split(":") + [""])[1]
    clean = _when(deployed.get(project))
    red = deploy_merged.is_deploy_red(entry.get("signature"), project)
    return red and clean is not None and sent <= clean


def spiral_trips(
    ledger: dict, now: _dt.datetime, deployed: dict[str, str] | None = None
) -> list[fix_findings.Finding]:
    """A finding per problem sent `SPIRAL_SENDS` or more fixers, counting every key under
    it last sent within `SPIRAL_WINDOW`: a new commit is a new key, the same problem.

    `deployed` is `deploy_merged.last_clean`. A deploy fixer sent before then did its job:
    the signature of a red deploy names no commit, so pathswitch's, which needs an
    administrator at each merge, is one problem for life, and four merges in two days read
    as a spiral (d6e7065e). `fix_budget.since_for` counts from the same moment. No other
    problem is forgiven by a deploy: a health red that returns after each is a spiral."""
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
        if _deployed_since(problem, entry, last, deployed or {}):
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


def _remote_base(gh: Callable, slug: str) -> str:
    """The default branch of a repository with no checkout here; `main` when unsaid."""
    asked = gh("api", f"repos/{slug}", "--jq", ".default_branch")
    return (asked.stdout or "").strip() if asked.returncode == 0 and asked.stdout else "main"


def _read(
    project_dir: Path,
    now: _dt.datetime,
    gh_for: Callable,
    ledger: dict,
    history: Iterable[dict] = (),
    slug: str = "",
) -> tuple[list[fix_findings.Finding], bool] | None:
    """One project's findings, and whether its sweep is due; None when unreadable. `slug`
    (`owner/name`) is for a project with no checkout here, asked from devkit's instead."""
    name = project_dir.name
    asker = gh_for(project_dir.parent / "devkit" if slug else project_dir)

    def gh(*args: str):
        return asker(*args, "--repo", slug) if slug else asker(*args)

    rows = gate_evidence.gh_json(
        gh("pr", "list", "--state", "open", "--limit", "100", "--json", PR_FIELDS)
    )
    if not isinstance(rows, list):
        return None
    found = pr_trips(name, rows, now)
    base = _remote_base(asker, slug) if slug else _base(project_dir)
    runs = gate_evidence.default_branch_runs(gh, base, limit=RUN_LIMIT)
    red = red_main_trip(name, base, runs, now, ledger, history)
    if red and not green_since(gh, base, red_since(runs)):
        found += [finding.at(newest_red(runs)) for finding in red]
    return found, wants_sweep(rows, now)


def newest_red(runs: Iterable[object]) -> str:
    """The URL of the newest run that judged the branch: what a red trip was read from."""
    for run in runs:
        if isinstance(run, dict) and str(run.get("status", "")) == "completed":
            if str(run.get("conclusion", "")).lower() not in gate_evidence.NO_VERDICT:
                return str(run.get("url", "") or "")
    return ""


def green_since(gh: Callable, base: str, since: str) -> bool:
    """Whether GitHub, asked for the green runs alone, names one newer than `since`, the
    start of a red streak: the listing that streak was read from was then incomplete.

    65aceebe: tvshell's main tripped as red past six hours at 18:50Z on 2026-12-24, with
    ten green gate runs and no red one in the day before. An answer nobody could give
    leaves the trip standing."""
    start = _when(since)
    for run in gate_evidence.default_branch_runs(gh, base, limit=1, status="success"):
        when = _when(run.get("createdAt"))
        if run.get("conclusion") == "success" and when and start and when > start:
            return True
    return False


def read_project(
    project_dir: Path, now: _dt.datetime, gh_for: Callable = sweep.gh_for
) -> list[fix_findings.Finding] | None:
    """Every GitHub tripwire for one project; None when `gh` could not list its PRs."""
    read = _read(project_dir, now, gh_for, {})
    return None if read is None else read[0]


def idle_trips(
    projects: Iterable[str],
    claims: Iterable[job_claims.Ref],
    now: _dt.datetime,
    status: Callable[[], str] = str,
) -> list[IdleCollector]:
    """A finding per collector in `projects` whose claim nobody has renewed for
    `COLLECTOR_IDLE_AFTER`. One with no claim runs nowhere by choice (`stop-here`), or has
    never run: neither is a stall.

    One whose PC is off the tailnet awaits the owner (`COLLECTOR_STEP`): on 2026-12-25
    desktop-b9fc8vp had been off for a day, and a fixer was sent at both of its collectors
    (c6e3d14e, 29d60f64). `status` is asked only when a collector is idle."""
    held = job_claims.keys_under(claims, job_claims.claim_ref(job_claims.COLLECTOR_CLAIM))
    limit = COLLECTOR_IDLE_AFTER.total_seconds()
    idle = [n for n in sorted(projects) if n in held and now.timestamp() - held[n].at >= limit]
    said = status() if idle else ""
    found = []
    for name in idle:
        host = held[name].host
        off = bool(host) and tailnet_peers.is_off(said, host)
        ask = COLLECTOR_STEP.format(host=host) if off else COLLECTOR_ASK
        detail = f"collector {name} {ON_NO_PC} for {_hours(COLLECTOR_IDLE_AFTER)}h -- {ask}"
        found.append(
            IdleCollector(KIND, "devkit", detail, collector=name, off=off, claimed_at=held[name].at)
        )
    return found


def settled(
    findings: Iterable[fix_findings.Finding], devkit: Path, now: _dt.datetime, write: bool = True
) -> list[fix_findings.Finding]:
    """`findings` less each idle collector whose PC the passes have read as on for less
    than `HOLDER_GRACE`. Every read moves the clock, so a PC that was off starts it anew."""
    kept = []
    for finding in findings:
        if isinstance(finding, IdleCollector):
            key = f"{'off' if finding.off else 'on'} {finding.claimed_at:.0f}"
            since = red_seen.first_seen(devkit, finding.collector, HOLDER_CLOCK, key, now, write)
            if not finding.off and now - since < HOLDER_GRACE:
                continue
        kept.append(finding)
    return kept


def idle_collectors(devkit: Path, now: _dt.datetime) -> list[IdleCollector] | None:
    """`idle_trips` of the collectors the checkout at `devkit` declares, by their claims as
    origin has them; None when either cannot be read. Every PC asks, since the one that ran
    the collector is the one that may be off (`collector_lease.vouch`)."""
    declared, notes = collectors_config.declared(devkit)
    if not declared:
        return None if notes else []
    git = sweep.git_for(devkit)
    claims = f"{job_claims.claim_ref(job_claims.COLLECTOR_CLAIM)}*"
    if git("fetch", "--quiet", "--prune", "origin", f"+{claims}:{claims}").returncode != 0:
        return None
    names = [c.project for c in declared]
    return idle_trips(names, job_claims.read_refs(git, claims), now, tailnet_peers.status)


def sweep_stalled(trips: Trips, gh_for: Callable = sweep.gh_for) -> list[str]:
    """Dispatch the merge sweep in each checkout `trips.sweep` names; a line for the
    record each. A failed dispatch is said, not raised: the tripwire still stands behind it."""
    lines = []
    for project_dir in trips.sweep:
        # With no `--ref`, `gh` spends a GraphQL call on the default branch (29a15417).
        ref = _base(project_dir)
        done = gh_for(project_dir)("workflow", "run", SWEEP_WORKFLOW, "--ref", ref)
        if done.returncode == 0:
            lines.append(f"{project_dir.name}: dispatched {SWEEP_WORKFLOW} for a green PR waiting")
        else:
            why = (done.stderr or done.stdout or "").strip().splitlines()
            lines.append(
                f"{project_dir.name}: could not dispatch {SWEEP_WORKFLOW}: "
                + (why[-1] if why else f"exit {done.returncode}")
            )
    return lines


def tripped(
    root: Path,
    projects: Iterable[str],
    ledger_path: Path,
    now: _dt.datetime,
    gh_for: Callable = sweep.gh_for,
    history: Iterable[dict] = (),
) -> Trips:
    """Every tripwire across the workspace, devkit included; the projects read.
    `history` is the pass's own (`fix_stall.read_history`), for `last_hold`.

    A registered project with no checkout here is read by its slug (`fix_verify.elsewhere`).
    Its own PC's pass reads it too, but not while that PC is off: sprite-bench's main sat
    red over ten hours on 2026-12-24 with its only checkout on a PC that was asleep, and
    both PCs that were on skipped it without a word. One finding tripped on two PCs has
    one signature, so it is sent at once. The merge sweep stays with a checkout's PC."""
    trips = Trips()
    projects, history = list(projects), list(history)
    ledger = fix_ledger.read_ledger(ledger_path)
    remote = fix_verify.elsewhere(root / "devkit")
    for name in sorted({*projects, "devkit", *remote}):
        project_dir = root / name
        here = project_dir.is_dir()
        if not here and name not in remote:
            continue
        slug = "" if here else remote[name]
        read = _read(project_dir, now, gh_for, ledger, history, slug)
        if read is None:
            continue
        trips.read.add(name)
        trips.findings += read[0]
        if here and read[1]:
            trips.sweep.append(project_dir)
    trips.findings += spiral_trips(ledger, now, deploy_merged.last_clean(projects, root / "devkit"))
    trips.read.add(SPIRAL)
    idle = idle_collectors(root / "devkit", now)
    if idle is not None:
        trips.findings += idle
        trips.read.add(COLLECTORS)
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
        if ON_NO_PC in detail:
            judged = COLLECTORS
        if judged in trips.read:
            gone.append(item)
    return gone
