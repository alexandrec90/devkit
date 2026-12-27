#!/usr/bin/env python3
"""Step 3 of the fix pass: everything red, and a gate re-run where nothing could be read.

`collect_red` gathers every PR's failure, every default branch's own, and the
harness-defect backlog. A default branch with no verdict at its tip gets its gate
re-run (`regate`). The usual cause is a merge by the auto-merge workflow: a push made
with `GITHUB_TOKEN` raises no `push` event, so nothing gates the new tip, and devkit's
unreadable main held every project PR on every pass after. A `workflow_dispatch` is the
one event that token may raise, and the run it starts is on the branch, so the next pass
reads it like any other.

Cut out of `fix-pass.py`, which was at its `file_lines` and `imports` ceilings, and
`gate_evidence.py`, at its `definitions` one: that module reads what a gate said, and
the re-run is the one thing the pass does *to* a gate.

Tested in `tests/test_fix_red.py`, and through the pass in `tests/test_fix_pass.py`.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import broken_pr_menu as menu
import deploy_merged
import e2e_results
import fix_backlog
import fix_cycle
import fix_findings
import fix_ledger
import fix_loop
import fix_plan
import gate_evidence
import rc_config
import runtime_health
import sweep
import task_branch as tb
import tier_state

REPO_ROOT = Path(__file__).resolve().parents[1]

# A gate GitHub refused to start over the account's billing (`fix_plan.is_billing_refused`):
# one group for the account, whichever checkouts it hit, naming the step only its owner
# can take, so it awaits that person (`triage.awaiting_person`) and the dashboard says
# so, rather than the plan's skip line being the only place it is written.
BILLING_KIND = "actions-billing-refused"
BILLING_DETAIL = (
    "GitHub refuses to start the account's Actions jobs -- "
    f"{fix_findings.triage.PERSON_STEP} {fix_plan.BILLING_STEP}"
)


def collect_red(
    root: Path, projects: list[str], refused: list[fix_plan.Failure]
) -> tuple[list[fix_plan.Failure], bool | str | None, list[str]]:
    """Everything red, devkit's default-branch verdict (None: unreadable), and the
    checkouts whose default-branch verdict could not be read.

    devkit's verdict is its gate's alone: a red local run is a failure to fix, not a
    reason to hold projects behind devkit's main the way a red gate is.

    Each default branch's own gate is read beside the PRs: a red one is a failure to
    send a session at (devkit's is the harness itself), not only a reason to hold. The
    harness-defect backlog is `backlog_failure`'s, read separately so that a crash here
    is still something the devkit session is sent at.
    """
    found = menu.scan(root, projects)
    branches = gate_evidence.collect_default_branches(root, projects)
    failures = refused + gate_evidence.collect(root, found)
    failures += [failure for _, failure in branches.values() if failure]
    # After the branches: their read fetched origin, which the local runs' tips are read
    # against. The tests no hosted runner can run, red on this machine (`e2e_results`),
    # and the project's own tests, red on this machine through the day (`tier-pass.py`),
    # and what its installed programs crashed on here (`runtime_health.py`), which runs
    # beside the local end-to-end tier and on the same machines.
    failures += e2e_results.collect(root, e2e_here(projects), sweep.git_for)
    # A deploy that failed here: what merged is not installed, whatever the tiers say.
    failures += deploy_merged.collect(root, e2e_here(projects), sweep.git_for)
    failures += retest_held(
        e2e_results.collect(root, projects, sweep.git_for, tier=e2e_results.MEDIUM),
        tier_state.disk_held(root / fix_cycle.DEVKIT),
        staging_left(root / fix_cycle.DEVKIT),
    )
    # A health red read before a newer deploy is marked, and the plan holds it.
    # So is one naming only acceptance checks the tip has moved past (`rechecked`), and
    # one of a project whose last deploy here is red (`undeployed`).
    devkit = root / fix_cycle.DEVKIT
    health = e2e_results.collect(root, e2e_here(projects), sweep.git_for, tier=e2e_results.HEALTH)
    health = runtime_health.undeployed(runtime_health.redeployed(health, devkit), devkit)
    failures += runtime_health.rechecked(health)
    failures = keep_evidence(failures, gate_evidence.evidence_root(root))
    green, _ = branches.get(fix_cycle.DEVKIT, (None, None))
    unread = [name for name, (verdict, _) in branches.items() if verdict is None]
    return failures, green, unread


def keep_evidence(failures: list[fix_plan.Failure], root: Path) -> list[fix_plan.Failure]:
    """`failures`, each red run of this machine's pointing at a copy of its evidence under
    `root`, and without one whose run was replaced by a passing one before the copy.

    A tier's result directory holds its last run alone, and a fixer's tree is cut minutes
    after the red is read. 2026-12-27: data-lake's health run of 03:30 passed in between,
    and the fixer sent at the red found an empty `output.log` (e5ef0f09).
    """
    kept: list[fix_plan.Failure] = []
    for failure in failures:
        if failure.kind != fix_plan.LOCAL or not failure.evidence:
            kept.append(failure)
            continue
        copy = root / gate_evidence.evidence_slot(failure)
        try:
            shutil.rmtree(copy, ignore_errors=True)
            shutil.copytree(failure.evidence, copy, dirs_exist_ok=True)
        except OSError:  # shutil.Error is one: a file the run is writing now
            kept.append(failure)
            continue
        if not _passed(copy / e2e_results.RESULT_FILE):
            kept.append(replace(failure, evidence=str(copy)))
    return kept


def _passed(result: Path) -> bool:
    """Whether the result file `result` records a pass; False when it cannot be read."""
    try:
        said = json.loads(result.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(said, dict) and said.get("status") == e2e_results.PASSED


# What the fix pass's machine reclaim (`fix-pass.reclaim_disk`) writes, under devkit's
# checkout, overwritten each pass the disk floor holds anything.
RECLAIM_ARTIFACT = Path("logs") / "reclaim-disk.log"
# What `reclaim.staging_verdict` opens with when Windows update staging holds GB the
# reclaim may not delete (a test holds the two together).
STAGING_SAID = "windows update staging"
# The one remedy for it. No job takes it: an elevated delete under C:\ was tried and backed
# out, since any user may create folders there and a path-based walk as SYSTEM follows a
# swap (3c6b8b90), so the floor ends at a person, and says which step.
STAGING_STEP = (
    "from an elevated terminal, run `cleanmgr /d C:`, choose Clean up system files and "
    "tick Windows Update Cleanup and Temporary Windows installation files"
)
# `fix_plan.RETEST_HELD_FOR_DISK` once the reclaim has said only a person can free the
# drive. It names the person's step, so `fix_stall.tracked` leaves the hold to the
# disk-held finding that awaits them: filed as a stall as well, the same hold went to the
# ledger 14 times in four days, each one a fixer sent at a drive no fixer may free
# (9905d1cc). Fixed text: a stall's detail is its ledger key.
RETEST_HELD_FOR_PERSON = (
    f"{fix_plan.RETEST_HELD_FOR_DISK}: the reclaim found Windows update staging it may not "
    f"delete -- {fix_findings.triage.PERSON_STEP} {STAGING_STEP}"
)


def staging_left(devkit_dir: Path) -> bool:
    """Whether the last machine reclaim under `devkit_dir` found Windows update staging
    only a person may free (`STAGING_SAID`); False when no reclaim has run or it cannot
    be read."""
    try:
        said = (devkit_dir / RECLAIM_ARTIFACT).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return STAGING_SAID in said


def retest_held(
    failures: list[fix_plan.Failure], held: list[str], staged: bool = False
) -> list[fix_plan.Failure]:
    """`failures`, each medium-tier red of a project in `held` -- the ones the disk floor
    keeps the tier from re-testing here (`tier_state.disk_held`) -- marked with why, which
    the plan's hold says in place of a re-test that is not coming (52d87dcd).

    `staged` (`staging_left`) is the reclaim having found what only a person may free, so
    the hold names that step (`RETEST_HELD_FOR_PERSON`) and is no stall of its own."""
    why = RETEST_HELD_FOR_PERSON if staged else fix_plan.RETEST_HELD_FOR_DISK
    return [
        replace(failure, retest_held=why)
        if failure.workflow == fix_plan.MEDIUM_TIER and failure.project in held
        else failure
        for failure in failures
    ]


def mark_unsent(failures: list[fix_plan.Failure], ledger_path: Path) -> list[fix_plan.Failure]:
    """`failures`, each medium tier red that came back with no session ever sent at it
    marked `unsent`, which `fix_plan.local_hold` sends rather than holds. The plan is
    pure, so what the ledger says reaches it on the failure."""
    back = [f for f in failures if f.workflow == fix_plan.MEDIUM_TIER and f.first_seen]
    if not back:
        return failures
    ledger = fix_ledger.read_ledger(ledger_path)
    return [
        replace(f, unsent=True) if f in back and fix_ledger.never_sent(f, ledger) else f
        for f in failures
    ]


def e2e_here(projects: list[str], host: str = "", root: Path | None = None) -> list[str]:
    """The projects whose nightly local result is this machine's to act on: the ones
    `devkit.localE2e` assigns it, as `e2e-pass.py` reads the same setting at fire time.

    A result this machine wrote before the run moved to another PC is never replaced:
    its pass now skips that project. Read anyway, it held six projects for two weeks
    behind "the next scheduled local run re-tests the tip", a run due nowhere, while the
    assigned PC's own pass acts on its fresh results. The medium tier has no
    assignment, so every machine reads its own; so does this tier with no `hosts`, or no
    file to read them from. `root` is the devkit checkout whose `projects.toml` assigns
    them (default: this one).
    """
    config = rc_config.read_hosts(rc_config.LOCAL_E2E_SETTING, REPO_ROOT if root is None else root)
    here, _ = rc_config.assigned_here(
        config, projects, host or rc_config.harness_events.host_name(), verb="tested"
    )
    return here


def billing(
    ctx: fix_loop.Context, journal: fix_findings.Journal, skipped: list[fix_plan.Decision]
) -> list[str]:
    """File `BILLING_KIND` when the plan skipped a gate over billing; else retire an open
    one, as of this pass: lines for the record. A stall filed about a billing skip is
    retired on any pass, being the account finding's step again.

    Nothing else retires it -- the person who settled the bill rarely writes the
    resolution, as with a login (`fix_loop.retire_login`). Not after a collect step that
    raised, which read no gate and so proves nothing about the account.
    """
    refused = [f for d in skipped for f in d.failures if fix_plan.is_billing_refused(f.signature)]
    open_items = fix_findings.triage.open_items(
        fix_findings.triage.load(ctx.devkit_dir), (fix_findings.FINDING,)
    )
    # A stall `fix_stall` filed per refused PR before it left a person's step to the
    # account finding: each was one more tray row for the same step.
    stalls = [item for item in open_items if _billing_stall(item.fields.get("detail", ""))]
    lines = _retire(ctx, stalls, "the account's actions-billing-refused finding names this")
    if refused:
        journal.add(
            fix_findings.Finding(BILLING_KIND, "devkit", BILLING_DETAIL, evidence=refused[0].url)
        )
        return lines
    if "collect" in journal.crashed:
        return lines
    marker = f"{BILLING_KIND}: "
    stale = [item for item in open_items if item.fields.get("detail", "").startswith(marker)]
    return lines + _retire(ctx, stale, "no gate was refused over billing on this pass")


def _billing_stall(detail: str) -> bool:
    """A `stalled` finding about a skip GitHub refused over billing."""
    return detail.startswith("stalled: ") and fix_plan.NO_BILLING in detail


def _retire(ctx: fix_loop.Context, items: list, note: str) -> list[str]:
    """Resolve `items` with `note` when the pass writes; lines for the record either way."""
    if items and ctx.writes:
        fix_findings.triage.resolve([item.id for item in items], note, root=ctx.devkit_dir)
    verb = "retired" if ctx.writes else "would retire"
    return [f"{verb} [{item.id}] -- {note}" for item in items]


def backlog_failure(root: Path, in_flight: dict[str, str] | None = None) -> fix_plan.Failure | None:
    """The harness-defect ledger's open backlog as one failure; None when it is empty.
    `in_flight` is `fix_loop.in_flight`'s: groups waiting on a merge send nothing."""
    devkit_dir = root / fix_cycle.DEVKIT
    if not devkit_dir.is_dir():
        return None
    return fix_backlog.ledger_failure(devkit_dir, gate_evidence.evidence_root(root), in_flight)


# bc1ec6d1: one `HTTP 504` from the dispatch API was filed as a harness defect and sent a
# fixer at devkit over a GitHub hiccup. A server error or a dropped connection is retried
# after each of these pauses; a refusal (a 4xx) is not, since asking again changes nothing.
REGATE_RETRY_SECONDS = (10, 30)


def transient(said: str) -> bool:
    """Whether `gh` failed on GitHub's side or the network's, not on the request."""
    return sweep.transient(said)


def _last_line(done: object) -> str:
    why = (getattr(done, "stderr", "") or getattr(done, "stdout", "") or "").strip()
    if why:
        return why.splitlines()[-1].strip()
    return f"{SILENT} (exit {getattr(done, 'returncode', '?')})"


# What a command that failed and wrote nothing is said as. Six `regate-failed` rows on
# 2026-12-12 (285c2b45 and five more, one pass, one second) read `FAILED to re-run the
# gate: ?`: `gh` exited non-zero with both streams empty, the same dispatch went through
# when run again, and the row named nothing a fixer could look at. A refusal always says
# why, so a silent exit is the process failing, not GitHub refusing: retried like a
# server error, and said with its exit code when it never answers.
SILENT = "said nothing"


# `ship_intent.SKIP_PUSH_GATE`, spelled here because this module imports nothing that
# ships; `tests/test_fix_red.py` holds the two equal.
SKIP_PUSH_GATE = "devkit-push-gate"


def seed_env() -> dict[str, str]:
    """The environment a seed push runs in: `new-project.scripted_setup_env`'s branch
    policy waiver -- this is the push that generator was making -- and the push gate
    skipped the way the pass skips it for every push, added to any `SKIP` already set:
    the push to the default branch raises the gate in CI, which is where it is read."""
    env = dict(os.environ)
    skipped = [s for s in env.get("SKIP", "").split(",") if s.strip()]
    env["SKIP"] = ",".join([*skipped, SKIP_PUSH_GATE])
    env["DEVKIT_SKIP_BRANCH_POLICY"] = "1"
    return env


def unseeded(gh) -> bool:
    """Whether the checkout's repository on GitHub holds no branch at all."""
    done = gh("repo", "view", "--json", "isEmpty", "--jq", ".isEmpty")
    return getattr(done, "returncode", 1) == 0 and (done.stdout or "").strip() == "true"


def seed(git, base: str) -> tuple[bool, str]:
    """Push the local `base` to an empty GitHub repo: `(pushed, what for the record)`.

    3120f1ce: `new-project.py`'s `gh repo create --push` made skinamp's repo and the run
    was ended before its push finished -- a second click on the task terminated it -- so
    GitHub held no branch, the dispatch 404ed, and the pass filed it on every run. Nothing
    is overwritten: an empty repo has no branch to lose, and the local one is what the
    generator was pushing.
    """
    if getattr(git("rev-parse", "--verify", "--quiet", f"refs/heads/{base}"), "returncode", 1):
        return False, f"{base} -- FAILED to seed the empty GitHub repo: no local {base}"
    done = git("push", "-u", "origin", base, env=seed_env())
    if getattr(done, "returncode", 1) == 0:
        return True, f"{base} -- GitHub held no branch; pushed {base}, which raises its gate"
    return False, f"{base} -- FAILED to seed the empty GitHub repo: {_last_line(done)}"


def regate(project_dir: Path) -> tuple[bool, str]:
    """Run the gate on the checkout's default branch: `(dispatched, what for the record)`.

    A failure still transient after every retry is said as *deferred*, without `FAILED`:
    the tip is still unread, so the next pass re-runs it, and `fix-pass.py` files only a
    `FAILED` line -- a GitHub outage is nothing a devkit session can fix. A 404 from a
    repo GitHub holds no branch of is a generator that stopped before its push, finished
    here (`seed`); asked only after the 404, so a healthy re-run costs no extra call.
    A `gh` that fails saying nothing is retried too, and filed with its exit code (`SILENT`).
    """
    git = sweep.git_for(project_dir)
    base = tb.detect_default_branch(git, fallback="main")
    gh = sweep.gh_for(project_dir)
    for pause in (*REGATE_RETRY_SECONDS, None):
        done = gh("workflow", "run", gate_evidence.GATE_WORKFLOW, "--ref", base)
        if getattr(done, "returncode", 1) == 0:
            return True, f"{base} -- no verdict at the tip; gate re-run"
        said = _last_line(done)
        if said.startswith("HTTP 404") and unseeded(gh):
            return seed(git, base)
        silent = said.startswith(SILENT)
        if not (silent or transient(said)):
            return False, f"{base} -- FAILED to re-run the gate: {said}"
        if pause is not None:
            time.sleep(pause)
    tries = len(REGATE_RETRY_SECONDS) + 1
    if silent:
        return False, f"{base} -- FAILED to re-run the gate: gh {said} on all {tries} tries"
    return (
        False,
        f"{base} -- gate re-run deferred: GitHub answered {said} {tries} times; the next pass retries",
    )


def regate_unread(root: Path, unread: list[str], mode: str) -> tuple[list[str], set[str]]:
    """Re-run the gate wherever the default branch had no verdict: `(lines, re-run)`.

    An unreadable devkit main holds every project fixer the harness could explain
    (`fix_cycle.harness_explains`), and nothing else ever makes it
    readable. A checkout re-run here is `RUNNING` for this pass, as after any merge.
    Outside `dispatch` mode it only says what it would do, and counts the checkout as
    re-run all the same: a rehearsal is read for what dispatch would hold, and it held
    every project fixer behind an unreadable devkit main that dispatch re-gates first.
    """
    lines: list[str] = []
    rerun: set[str] = set()
    for name in unread:
        if mode != fix_cycle.DISPATCH:
            lines.append(f"{name} -- would re-run the gate: no verdict at the tip")
            rerun.add(name)
            continue
        ok, line = regate(root / name)
        lines.append(f"{name} {line}")
        if ok:
            rerun.add(name)
    return lines, rerun
