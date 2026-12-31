#!/usr/bin/env python3
"""The fix pass's decisions: harness first, what it explains held, every dispatch capped.

`fix_plan.py` decides what one red thing gets; this decides the *order* and the
*budget* across all of them, which is what turns a click into something that can run
unattended. Three rules, each pure and tested in `tests/test_fix_cycle.py`:

- **Classify before dispatching.** A failure is `HARNESS` when the gate itself said so
  -- a vendored test, a lint finding in a vendored path, a signature shared by two or
  more projects, a commit refused by the toolchain rather than by the change, or
  anything in devkit -- `PROJECT` when the evidence points at the project's own code,
  a vendored ratchet red on one project's ordinary PR included, and a vendored test of a
  file that one project owns (`checks_own_files`), and `UNKNOWN` when there is no evidence to point anywhere. Unknown goes to the project
  bucket, where the fixer will say "upstream" and stop; guessing the other way sends a
  devkit session at a project bug.
- **Hold what the red harness could explain, and only that.** Nearly every red PR of
  one month was a devkit fan-out, and a project fixer sent at one fixes a symptom eight
  times. So while any harness failure exists, or devkit's own default branch is red,
  the pass sends **one** devkit session at the whole harness set and holds each project
  decision the harness could be the cause of (`harness_explains`): an adoption of a
  release, a failure in the vendored tier or its drift check, one red on an entry the
  harness is red on too, or one with nothing to read. The rest go: a project's gate
  pins a devkit tag, so a red devkit main cannot by itself turn it red. Each hold says
  why that project was held. devkit's own PRs are not held: one may be the fix. A
  release still being adopted holds only that project's other PRs, behind its adoption.
- **Escalate what makes no progress; never park it.** The ledger stops a second
  dispatch at the same commit. A failure `fix_ledger.ATTEMPTS` fixers left unchanged
  is filed on the harness-defect ledger (`fix_budget.py`), where the devkit session takes it
  over, and gets fresh fixers once that is resolved. The devkit session, with nothing
  above it, backs off instead. One daily fuse caps one source -- Dependabot's own
  sessions (`fix_budget.DEPENDABOT_DAILY`) -- and nothing else: the supervisor's spend
  watch does that job, with a person reading it.

The switch is this PC's machine file, `<projects-root>/.devkit-machine.json`
(`project_registry.MACHINE_KEYS`; nothing else is read):
`"devkit.fixPass"`, `off` (the default), `plan` (write what would happen, do nothing) or
`dispatch`. The scheduled job reads it on every pass; `--mode` overrides it by hand. Wired to be fully
automatic, and off until a week of manual passes has read right.
"""

from __future__ import annotations

import datetime as _dt
import json
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import e2e_results
import fix_ledger
import fix_plan
import project_registry

HARNESS = "harness"
PROJECT = "project"
UNKNOWN = "unknown"

# The switch, a `project_registry.MACHINE_KEYS` setting.
SETTING = "devkit.fixPass"
OFF = "off"
PLAN = "plan"
DISPATCH = "dispatch"
MODES = (OFF, PLAN, DISPATCH)

# The checkout the harness is fixed in, by its registry name.
DEVKIT = "devkit"

# Paths a lint finding or a refused commit can name that belong to the vendored tier.
HARNESS_PATHS = (
    "scripts/hooks/",
    "scripts/precommit/",
    "scripts/sync-devkit.py",
    "scripts/ship.py",
    ".pre-commit-config.yaml",
    ".claude/rules/",
    ".claude/skills/",
)

# The exception to `fix_plan.VENDORED_TESTS` being devkit's: vendored tests that judge
# the checkout they run in, each comparing the project's own code with a baseline the
# project owns. They sit here, beside the classifier they steer. The file is
# byte-identical everywhere and what it measures is not, so one red in one project on
# an ordinary PR is that PR's growth -- carameli #395 grew its own `scripts/lint-all.py`
# past its recorded ceiling. The same one red across consumers is still devkit's: the
# v0.11.21 adoption was red in eight repos because the untested-symbols rule changed.
RATCHETS = frozenset(
    {
        f"{fix_plan.VENDORED_TESTS}test_structure_check.py::test_nothing_is_new_or_worse_than_the_baseline",
        f"{fix_plan.VENDORED_TESTS}test_structure_check.py::test_the_baseline_holds_only_what_the_code_still_earns",
        f"{fix_plan.VENDORED_TESTS}test_untested_symbols.py::test_every_public_symbol_is_named_by_a_test",
    }
)

# Vendored tests red only because the project lacks tests it owes (`fix_plan.OWED_TESTS`,
# which `plan` reads too, before its shared-vendored fold). Unlike a ratchet, it stays
# the project's when several consumers share it, and on the adoption that turned it on:
# each is its own missing tests, as `e2e_results.is_missing` is its own missing script,
# and a devkit session can write no project's tests.
OWED_TESTS = fix_plan.OWED_TESTS

# What a commit refused by the toolchain rather than by the change says. Every one of
# these has happened: the fixer's interpreter missing from a fresh worktree, pre-commit
# itself absent, a third-party hook's environment failing to build.
HARNESS_REFUSALS = (
    "executable",
    "not found",
    "could not run pre-commit",
    "pre-commit was not found",
    "installationerror",
    "failed to build",
    "environment",
)

# Actions the fold cannot take, because each *is* an operation on one named PR rather
# than a piece of work. An `UPDATE` is a `gh pr update-branch` call and no session at
# all; a `RESOLVE` needs a worktree on the PR's own head branch, which is the one thing
# an upstream session -- a fresh branch off the default -- does not have. devkit #381
# was a conflict folded this way, and the session it opened was told to fix the harness
# "in the vendored file, the test, or the template" on a branch that could never land
# on the PR. A harness PR in either shape goes as itself, before the folded session.
# A `RERUN` is a `gh workflow run` or `gh run rerun` call, and goes as itself for the
# same reason.
BRANCH_SHAPED = (fix_plan.UPDATE, fix_plan.RERUN, fix_plan.RESOLVE)
# How `phase` words a project decision it holds behind something else the pass works:
# the red harness, or that project's open adoption. `fix_stall.TRACKED` names both.
HELD_FOR_HARNESS = "held until the harness is clean"
HELD_FOR_ADOPTION = "held until the newest release is adopted in"
# How `fix_send.hold_if_moved` opens a hold on every decision of a pass whose own code moved
# under it. It says nothing about what the decision waits on, so `fix_stall` judges a wait
# by the reason before it.
CODE_MOVED = "devkit's scripts/ moved"


@dataclass(frozen=True)
class Harness:
    clean: bool
    reasons: tuple[str, ...]
    # Projects whose adoption of the newest release is still open. Not a harness
    # reason: it holds that project's other PRs, which the adoption may fix, and nobody
    # else's. As a fleet-wide hold, one red carameli adoption (#389) held every PR in
    # every consumer and devkit's own for a day, behind a fixer rationed to one a day.
    adopting: tuple[str, ...] = ()
    # Each harness-classed failure behind "N harness failure(s) open", by project, what
    # is red and its signature (`harness_named`). The count alone, with devkit's gate
    # green, left a fixer re-deriving the classes by hand (58f1b1e6).
    named: tuple[str, ...] = ()


# --- the switch -----------------------------------------------------------------------


def mode_value(value: object) -> str:
    """A stored `devkit.fixPass` as a mode; `OFF` for anything absent or misspelt."""
    return value if isinstance(value, str) and value in MODES else OFF


def mode_here(root: Path) -> str:
    """`devkit.fixPass` on the machine whose projects root is `root`, off its machine
    file (`project_registry.setting`). `OFF` for anything absent, misspelt or
    unreadable -- a malformed machine file included."""
    try:
        return mode_value(project_registry.setting(SETTING, root=root))
    except (project_registry.RegistryError, OSError):
        return OFF


# --- classification -------------------------------------------------------------------


def shared_signatures(failures: Iterable[fix_plan.Failure]) -> set[tuple[str, ...]]:
    """Signatures seen in two or more projects: one cause, several victims."""
    seen: dict[tuple[str, ...], set[str]] = {}
    for failure in failures:
        if failure.signature:
            seen.setdefault(failure.signature, set()).add(failure.project)
    return {sig for sig, projects in seen.items() if len(projects) >= 2}


def is_ratchet_only(signature: tuple[str, ...]) -> bool:
    """Every entry is a vendored ratchet: a test that measures the project's own code."""
    return bool(signature) and all(entry in RATCHETS for entry in signature)


def coincident_ratchets(
    failures: Iterable[fix_plan.Failure], prefixes: Iterable[str]
) -> set[tuple[str, ...]]:
    """Ratchet-only signatures no adoption carries: shared by coincidence, not by cause.

    A ratchet's test id is the same whatever code it finds over the limit, so two projects
    each growing their own function past it share a signature and nothing else. A
    consumer's ratchet only moves when it adopts a release, so off an adoption the two
    are each their own project's. On 2026-12-01 data-lake's untested dashboard and
    d2-trader's seven-parameter `send_rune_deals` shared one, were classed the harness,
    held every project fixer behind it for hours, and sent devkit sessions at a red that
    had nothing in devkit to fix (c1154bb3).
    """
    named = tuple(prefixes)
    listed = list(failures)
    moved = {f.signature for f in listed if fix_plan.adoption_tag(f.head, named) and f.signature}
    return {f.signature for f in listed if is_ratchet_only(f.signature)} - moved


def _harness_shaped(failure: fix_plan.Failure, shared: set[tuple[str, ...]]) -> bool:
    """The failure is the harness's by where it is, what it shares, or what it names.

    An adoption PR is classified like any other PR, by what is failing: a vendored test
    is the harness, the project's own lint under a new rule is the project's. Which
    of the two it is decides where the fixer goes -- the one devkit session, or the
    adoption branch itself.

    A devkit PR is not the harness by any of these: see `classify`. Nor is what
    Dependabot cannot do: two consumers of one sibling share the signature `"data-lake"
    is unfetchable`, and as a shared signature it would fold into the devkit session,
    which can bump neither lock. Its entries name no harness path, so it is the project's.
    Nor is a gate GitHub refused to start over billing (`fix_plan.is_billing_refused`):
    every consumer shares it, and as harness it held every project fixer behind a red no
    session could clear -- the plan skips it as a person's step.
    Nor is a project with no local end-to-end tier (`e2e_results.is_missing`): the one
    line says a file each project owns is absent, which is eleven gaps and not one cause,
    and a devkit session can write no project's tests. Its fixer goes to that project.
    """
    if fix_plan.is_billing_refused(failure.signature) or e2e_results.is_missing(failure.signature):
        return False
    return failure.kind != fix_plan.DEPENDABOT and (
        failure.project == DEVKIT
        or bool(failure.signature and failure.signature in shared)
        or fix_plan.is_vendored(failure.signature)
    )


def is_own_ratchet(
    failure: fix_plan.Failure, shared: set[tuple[str, ...]], prefixes: Iterable[str]
) -> bool:
    """Red only on a ratchet, in one project, on a change that adopts nothing.

    Then the ratchet measured that change's own code against the project's own baseline
    (carameli #395), and the fix is on its head. Shared -- `shared` is the signatures seen
    in two or more projects, an adoption among them (`coincident_ratchets`) -- or on an
    adoption, the ratchet itself may be what moved, as in the v0.11.21 fan-out, and that
    is devkit's.
    """
    return (
        is_ratchet_only(failure.signature)
        and failure.signature not in shared
        and not fix_plan.adoption_tag(failure.head, tuple(prefixes))
    )


def checks_own_files(failure: fix_plan.Failure, shared: set[tuple[str, ...]]) -> bool:
    """Red, in one project, only on vendored tests of files that project owns.

    The test is right everywhere else it runs, so what differs is the project's own
    copy, and the fix is on the failure's own branch: sports_betting #67 failed the
    vendored lint-runner contract on its own `scripts/lint-all.py` and was folded into a
    devkit session told the fix belonged upstream, where nothing could turn it green.
    Shared across projects it stays devkit's, as a ratchet does: the test may be wrong.
    """
    ids = [entry for entry in failure.signature if entry != fix_plan.CONFLICT]
    return (
        bool(ids)
        and failure.signature not in shared
        and all(fix_plan.project_owned_subject(entry) for entry in ids)
    )


def owes_its_own_tests(failure: fix_plan.Failure) -> bool:
    """Red only on `OWED_TESTS`: tests the project has not written yet, anywhere it runs."""
    return fix_plan.owes_its_own_tests(failure.signature)


def is_projects_own(
    failure: fix_plan.Failure, shared: set[tuple[str, ...]], prefixes: Iterable[str]
) -> bool:
    """A vendored test red on what one project owns: its ratchet, its own files, or the
    tests it owes."""
    return (
        owes_its_own_tests(failure)
        or is_own_ratchet(failure, shared, prefixes)
        or checks_own_files(failure, shared)
    )


def classify(
    failure: fix_plan.Failure, shared: set[tuple[str, ...]], prefixes: Iterable[str] = ()
) -> str:
    ids = [entry for entry in failure.signature if entry != fix_plan.CONFLICT]
    # A devkit PR is red on its own diff: one against a red main is held by the plan
    # before it gets here. Its vendored tests judge its own code -- the ratchets above
    # all -- so the fix lands on its head branch, never in the upstream session, whose
    # fresh branch off main has nothing to fix and cannot reach the PR (devkit #387, #393, #394).
    # A devkit commit the commit stage refused is the same shape: the fix is in the tree
    # the refusal happened in, which the first supervised run's upstream session spent
    # seven calls repairing from outside after the refusal was folded into it.
    if failure.project == DEVKIT and failure.kind in (fix_plan.PR, fix_plan.COMMIT):
        return PROJECT if ids else UNKNOWN
    # Before `_harness_shaped` and `HARNESS_PATHS`, each of which would claim it (#395).
    if is_projects_own(failure, shared, prefixes):
        return PROJECT
    if _harness_shaped(failure, shared):
        return HARNESS
    if ids and all(fix_plan.in_vendored_tier(entry, HARNESS_PATHS) for entry in ids):
        return HARNESS
    if failure.kind == fix_plan.COMMIT and any(
        marker in " ".join(ids).lower() for marker in HARNESS_REFUSALS
    ):
        return HARNESS
    return PROJECT if ids else UNKNOWN


def classify_all(
    failures: Iterable[fix_plan.Failure], prefixes: Iterable[str] = ()
) -> dict[str, str]:
    """Class per failure, keyed the way the ledger keys them. `prefixes` are the
    adoption branch stems (`adoption_prs.adoption_prefixes`)."""
    listed = list(failures)
    named = tuple(prefixes)
    shared = shared_signatures(listed) - coincident_ratchets(listed, named)
    return {fix_ledger.failure_key(f): classify(f, shared, named) for f in listed}


# --- the phase gate -------------------------------------------------------------------


NAMED_ENTRIES = 3


def harness_named(failure: fix_plan.Failure) -> str:
    """One harness-classed failure as the record names it: `<project> <kind> <target>:
    <signature>`, the signature cut to `NAMED_ENTRIES` entries."""
    ids = list(failure.signature)
    shown = "; ".join(ids[:NAMED_ENTRIES]) or "no signature"
    if len(ids) > NAMED_ENTRIES:
        shown += f" (+{len(ids) - NAMED_ENTRIES} more)"
    return f"{failure.project} {failure.kind} {fix_ledger.target(failure)}: {shown}"


def harness_state(
    classes: dict[str, str],
    devkit_green: bool | str | None,
    pending_adoptions: Iterable[str],
    failures: Iterable[fix_plan.Failure] = (),
) -> Harness:
    """Clean only when nothing harness-shaped is red; the adoptions still open ride along.

    `devkit_green` is None when the gate's verdict could not be read, which counts as
    not clean: an unreadable harness is not one to send project fixers behind. It is
    `fix_plan.RUNNING` when the run at the tip has not finished, which is not a reason:
    the verdict before it stands, and holding on it held every project fixer for the
    pass after every merge to devkit main.

    `failures` are the failures `classes` was keyed from; each one counted is named in
    `Harness.named`, so the record says which they are and not only how many.

    The harness-defect ledger's backlog is harness-shaped and rides in the devkit
    session when one goes, but does not by itself make one go: one unresolved hook
    event anywhere was holding every project fixer.

    devkit's local end-to-end red (`fix_plan.LOCAL`) gets its devkit session and holds
    no one either: that tier judges this workstation's tooling -- the elevated worker on
    real Win32, the projects' state on origin -- not the harness a project fixer runs
    under.
    """
    reasons = []
    unholding = (fix_plan.LEDGER, fix_plan.LOCAL)
    holding = {
        key
        for key, cls in classes.items()
        if cls == HARNESS and fix_ledger.key_kind(key) not in unholding
    }
    red = len(holding)
    named = sorted({harness_named(f) for f in failures if fix_ledger.failure_key(f) in holding})
    if red:
        reasons.append(f"{red} harness failure(s) open")
    if devkit_green is None:
        reasons.append("devkit's default-branch gate could not be read")
    elif devkit_green is False:
        reasons.append("devkit's default-branch gate is red")
    return Harness(not reasons, tuple(reasons), tuple(sorted(set(pending_adoptions))), tuple(named))


def decision_class(decision: fix_plan.Decision, classes: dict[str, str]) -> str:
    """A decision is harness if any failure under it is."""
    found = {classes.get(fix_ledger.failure_key(f), UNKNOWN) for f in decision.failures}
    if HARNESS in found or decision.action == fix_plan.UPSTREAM:
        return HARNESS
    return PROJECT if PROJECT in found else UNKNOWN


def phase(
    decisions: Iterable[fix_plan.Decision],
    classes: dict[str, str],
    harness: Harness,
    prefixes: Iterable[str] = (),
) -> tuple[list[fix_plan.Decision], list[tuple[fix_plan.Decision, str]]]:
    """`(go, held)`: what this pass sends, and what it holds with the reason.

    Skips are never in either list; a `HOLD` the plan made -- a PR behind a red base --
    is held with the plan's own note, clean or not. While the harness is red, every
    *foldable* harness decision becomes one devkit session, and a project one is held
    only when the harness could explain it (`harness_explains`), with that reason; an
    unrelated project failure goes. A devkit PR is never held: it is red on its own
    diff and may be the harness fix itself, and held behind the harness, the fix is
    what never lands. A project with
    its adoption still open holds its other PRs behind that adoption, which goes.
    Updates go first (free, and they may turn the PR green by themselves), then
    conflicts: a conflicted PR's gate cannot run, so nothing else about it is knowable.
    That same order holds for the branch-shaped decisions the fold cannot take.
    """
    planned_holds = [(d, d.note) for d in decisions if d.action == fix_plan.HOLD]
    live = [d for d in decisions if d.action not in (fix_plan.SKIP, fix_plan.HOLD)]
    harness_ones = [d for d in live if decision_class(d, classes) == HARNESS]
    project_ones = [d for d in live if decision_class(d, classes) != HARNESS]
    go = _harness_first(harness_ones)
    held: list[tuple[fix_plan.Decision, str]] = []
    sent: list[fix_plan.Decision] = []
    named = tuple(prefixes)
    reds = harness_entries(harness_ones)
    for d in project_ones:
        reason = project_hold(d, classes, harness, reds, named)
        if reason:
            held.append((d, reason))
        else:
            sent.append(d)
    return go + sorted(sent, key=send_rank), held + planned_holds


def project_hold(
    d: fix_plan.Decision,
    classes: dict[str, str],
    harness: Harness,
    reds: frozenset[str],
    named: tuple[str, ...],
) -> str:
    """Why `phase` holds project decision `d`, or "" when it goes."""
    if is_devkit_pr(d):
        return ""
    explained = "" if harness.clean else harness_explains(d, classes, reds, named)
    if explained:
        return f"{HELD_FOR_HARNESS}: {explained}, and {'; '.join(harness.reasons)}"
    # A red default branch is never held behind its adoption: the plan holds every PR
    # against that base, the adoption among them, until the base's fixer has gone, so
    # each waited on the other. data-lake and ibkr_trader sat so all of 2026-12-01.
    adopting = sorted(
        {f.project for f in d.failures if f.kind != fix_plan.BRANCH} & set(harness.adopting)
    )
    if adopting and not fix_plan.is_adoption(d, named):
        return f"{HELD_FOR_ADOPTION} {', '.join(adopting)}"
    return ""


def harness_entries(harness_ones: Iterable[fix_plan.Decision]) -> frozenset[str]:
    """Every signature entry the harness decisions are red on, a conflict aside."""
    return frozenset(
        entry
        for d in harness_ones
        for f in d.failures
        for entry in f.signature
        if entry != fix_plan.CONFLICT
    )


def harness_explains(
    decision: fix_plan.Decision,
    classes: dict[str, str],
    reds: frozenset[str],
    prefixes: Iterable[str] = (),
) -> str:
    """Why a red harness could be what this project decision is red on; "" if it cannot.

    A generated project's gate pins a devkit tag, never `main`, so a red devkit main
    cannot by itself turn a project red: agent-terminal's own failure sat held for hours
    behind an unrelated devkit red. What a red harness can explain is an adoption of a
    release, a failure in the vendored tier or its drift check, and one red on an entry
    a harness decision is red on too. A failure with nothing to read -- unknown, or a
    conflict alone -- is held: that is the fail-safe answer this replaces.
    """
    named = tuple(prefixes)
    if fix_plan.is_adoption(decision, named):
        return f"{_projects(decision)} adopts a devkit release"
    if not decision.failures:
        return "it names no failure to tell apart from the harness"
    for f in decision.failures:
        ids = [entry for entry in f.signature if entry != fix_plan.CONFLICT]
        if classes.get(fix_ledger.failure_key(f), UNKNOWN) == UNKNOWN or not ids:
            return f"{f.project}'s failure names nothing to tell apart from the harness"
        # A ratchet judges the project's own code; off an adoption (returned above) the
        # harness cannot have moved it, so it explains nothing. d2-trader's main, red on
        # its own `send_rune_deals`, was held behind the harness on it (c1154bb3). A test
        # the project owes is the same: only the project's own tests can turn it green.
        vendored = next(
            (
                entry
                for entry in ids
                if is_harness_entry(entry) and entry not in RATCHETS | OWED_TESTS
            ),
            "",
        )
        if vendored:
            return f"{f.project} is red on the vendored {vendored}"
        common = sorted(set(ids) & reds)
        if common:
            return f"{f.project} is red on {common[0]}, as the harness is"
    return ""


# What a gate's drift check names when it is the step that failed, rather than a test.
DRIFT_MARKERS = ("sync-devkit", "devkit-drift", "devkit_version")


def is_harness_entry(entry: str) -> bool:
    """The entry names a file devkit ships, or the drift check that compares them."""
    return fix_plan.in_vendored_tier(entry, HARNESS_PATHS) or any(
        marker in entry.lower() for marker in DRIFT_MARKERS
    )


def _projects(decision: fix_plan.Decision) -> str:
    return ", ".join(sorted({f.project for f in decision.failures}))


def is_devkit_pr(decision: fix_plan.Decision) -> bool:
    """Every failure under it is one of devkit's own branches: a PR, or a refused commit."""
    return all(
        f.project == DEVKIT and f.kind in (fix_plan.PR, fix_plan.COMMIT) for f in decision.failures
    )


# The order within a phase: updates and re-runs first (free), then conflicts (nothing
# else about the PR is knowable until it is resolved), then the rest.
RANK = {fix_plan.UPDATE: 0, fix_plan.RERUN: 0, fix_plan.RESOLVE: 1}


# How long a gap no updater moves waits behind what is broken before it goes ahead of it.
# `checks/runtimes-stay-current.toml` allows a gap seven days, and `fix_budget.COVERAGE_DAILY`
# two sessions a day, so four days are left for the projects whose gaps opened together.
UPDATE_WAITS_DAYS = 3


def send_rank(decision: fix_plan.Decision) -> tuple[int, float]:
    """`RANK`, with a session for an out-of-date dependency after everything that is broken:
    the day has room for a few (`session_budget.DAILY`), and what goes first gets them.

    A gap open for `UPDATE_WAITS_DAYS` goes ahead of the broken, right after the conflicts,
    the oldest first. Always last, none was sent from 2026-12-28 to 12-31, while red
    projects took every session of the day, and three projects passed the week."""
    if decision.action in fix_plan.NO_SESSION or not all(
        fix_plan.is_dependabot(f) for f in decision.failures
    ):
        return RANK.get(decision.action, 2), 0.0
    waited = max((f.days_waiting for f in decision.failures), default=0.0)
    return (2 if waited >= UPDATE_WAITS_DAYS else 3), -waited


def _harness_first(harness_ones: list[fix_plan.Decision]) -> list[fix_plan.Decision]:
    """The branch-shaped harness decisions as themselves, then the rest folded into one."""
    branch_shaped = (d for d in harness_ones if d.action in BRANCH_SHAPED)
    go = sorted(branch_shaped, key=lambda d: RANK.get(d.action, 2))
    foldable = [d for d in harness_ones if d.action not in BRANCH_SHAPED]
    if foldable:
        go.append(fold_harness(foldable))
    return go


PLAN_RAISED = "the plan step raised"
PLAN_LATE = "the plan was left for the deadline"


def only_the_harness(
    backlog: fix_plan.Failure | None,
    why: str = PLAN_RAISED,
) -> tuple[Harness, list[fix_plan.Decision], list, list]:
    """What the pass sends with no plan, because planning raised or was never reached
    (`why`): the backlog, and nothing else.

    A crash is on that backlog by then, so the devkit session is what fixes the plan.
    Everything else waits a pass rather than going out on a plan nobody could make.
    """
    harness = Harness(False, (f"{why}; only the devkit session goes",))
    go = (
        [
            fold_harness(
                [fix_plan.Decision(fix_plan.DISPATCH, fix_plan.describe(backlog), (backlog,))]
            )
        ]
        if backlog
        else []
    )
    return harness, go, [], []


def fold_harness(decisions: list[fix_plan.Decision]) -> fix_plan.Decision:
    """One devkit session for every foldable harness failure this pass found.

    Never called with a `BRANCH_SHAPED` decision: see the constant.
    """
    if len(decisions) == 1 and decisions[0].action == fix_plan.UPSTREAM:
        return decisions[0]
    failures = tuple(f for d in decisions for f in d.failures)
    projects = sorted({f.project for f in failures})
    return fix_plan.Decision(
        fix_plan.UPSTREAM,
        f"harness-shaped in {len(projects)} checkout(s) ({', '.join(projects)}); "
        "one devkit session for all of it",
        failures,
    )


# --- the account ------------------------------------------------------------------------


@dataclass(frozen=True)
class Account:
    """What one pass did, in the order the record reads: the inputs to `render`."""

    mode: str
    harness: Harness
    shipped: tuple[str, ...] = ()
    go: tuple[fix_plan.Decision, ...] = ()
    held: tuple[tuple[fix_plan.Decision, str], ...] = ()
    capped: tuple[tuple[fix_plan.Decision, str], ...] = ()
    sent: tuple[str, ...] = ()
    merged: tuple[str, ...] = ()
    # What the plan declined out loud: a release PR, a superseded adoption, a release
    # commit's red. In the record because a pass that holds everything behind one of
    # these has to say which one, or "harness RED" reads as a defect nobody can find.
    skipped: tuple[fix_plan.Decision, ...] = ()
    # What a dispatched session reported it could not do, one line each.
    blocked: tuple[str, ...] = ()
    # `fix_release.cut_release`'s one line: a release started, would start, or why not.
    # Empty when main carries nothing a tag owes a consumer.
    release: str = ""
    # Default branches with no verdict at the tip, whose gate the pass re-ran, and the
    # merge sweeps it dispatched for a green PR waiting (`fix_tripwires.sweep_stalled`).
    regated: tuple[str, ...] = ()
    # What this pass filed on the harness-defect ledger, and how much is open there:
    # the loop's own state, so a record that sends nothing still says what is owed.
    filed: tuple[str, ...] = ()
    backlog: int = 0
    # Finished fixers' idle processes the pass stopped (`bg_sessions.py`).
    stopped: tuple[str, ...] = ()
    # What the pass decided on the ledger itself: retired, reopened, settled, pending.
    verified: tuple[str, ...] = ()
    # What Dependabot is failing on that the pass sends no one at (`fix_dependabot`),
    # uncommitted drift on a default branch carried or left (`fix_drift`), and the
    # scheduled-failure issues closed once their workflow went green (`fix_issues`), and
    # the dev databases brought to their merged head (`fix_migrate`).
    dependabot: tuple[str, ...] = ()
    drift: tuple[str, ...] = ()
    issues: tuple[str, ...] = ()
    migrated: tuple[str, ...] = ()
    # The commits reverted off a direct-flow branch that stayed red (`fix_revert`).
    reverted: tuple[str, ...] = ()
    # What a pass past its send deadline left to the next one (`fix-pass.LATE`).
    late: tuple[str, ...] = ()
    # The dashboard's half (`devkit_dashboard.passes_view`): the fixer trees with a session at
    # work, each person's step the ledger awaits (`fix_loop.person_steps`), and the open
    # groups a fixer is owed. `backlog` counts rows, and counts the person's groups too,
    # so "owed and nothing sent" cannot be read off it.
    working: tuple[str, ...] = ()
    person: tuple[str, ...] = ()
    owed: int = 0


def _names(decision: fix_plan.Decision) -> str:
    return ", ".join(f"{f.project} {fix_plan.name_of(f)}" for f in decision.failures)


def render(account: Account) -> str:
    """The pass's own record, written whether or not it sent anything."""
    harness = account.harness
    lines = [f"fix-pass: mode={account.mode}"]
    lines += labelled("shipped", account.shipped) + labelled("regate", account.regated)
    lines.append(
        "harness  clean" if harness.clean else "harness  RED -- " + "; ".join(harness.reasons)
    )
    lines += labelled("harness", [f"  {name}" for name in harness.named])
    if harness.adopting:
        lines.append(
            f"adopting {', '.join(harness.adopting)} -- the newest release; "
            "each one's other PRs wait for its adoption"
        )
    lines += labelled("blocked", account.blocked) + labelled("verified", account.verified)
    lines += [f"{d.action:8} {_names(d)} -- {d.note}" for d in account.go]
    lines += labelled("held", [f"{_names(d)} -- {why}" for d, why in account.held])
    lines += labelled("capped", [f"{_names(d)} -- {why}" for d, why in account.capped])
    lines += labelled("skip", [f"{_names(d)} -- {d.note}" for d in account.skipped])
    for label, rows in (
        ("sent", account.sent),
        ("merged", account.merged),
        ("filed", account.filed),
        ("stopped", account.stopped),
        ("dependabot", account.dependabot),
        ("drift", account.drift),
        ("issue", account.issues),
        ("migrate", account.migrated),
        ("revert", account.reverted),
        ("late", account.late),
        ("working", account.working),
        ("you", account.person),
    ):
        lines += labelled(label, rows)
    lines.append(f"ledger   {account.backlog} open on the harness-defect ledger")
    lines += labelled("release", [account.release] if account.release else [])
    return "\n".join(lines)


def labelled(label: str, rows: Iterable[str]) -> list[str]:
    """Each row under its record label, the labels padded to one column."""
    return [f"{label:8} {row}" for row in rows]


def history_line(account: Account, now: _dt.datetime) -> str:
    """One pass as one JSON line: what went, and why nothing did when nothing did."""
    harness = account.harness
    return json.dumps(
        {
            "when": now.isoformat(timespec="seconds"),
            "mode": account.mode,
            "harness": "clean" if harness.clean else list(harness.reasons),
            # Which failures the count in `harness` is: by project, target and signature.
            "harness_failures": list(harness.named),
            "adopting": list(harness.adopting),
            "sent": list(account.sent),
            "held": len(account.held),
            "capped": [f"{_names(d)} -- {why}" for d, why in account.capped],
            # By name, so `fix_stall` can tell how long each has sat, and why.
            "waiting": {_names(d): why for d, why in (*account.held, *account.capped)},
            "skipped": {_names(d): d.note for d in account.skipped},
            "filed": len(account.filed),
            "backlog": account.backlog,
            "release": account.release,
            "working": list(account.working),
            "person": list(account.person),
            "owed": account.owed,
        }
    )


def off_line(now: _dt.datetime) -> str:
    """A switched-off fire's history line. It judged nothing, so it says only that it ran:
    a pass that was off and one that was dead used to leave the same gap (e7fd48ff)."""
    return json.dumps({"when": now.isoformat(timespec="seconds"), "mode": OFF})


def judged(history: list[dict]) -> list[dict]:
    """`history` without its switched-off fires, whose empty fields mean "not looked at"
    and never "nothing waiting": what anything measuring a wait has to read."""
    return [row for row in history if row.get("mode") != OFF]
