#!/usr/bin/env python3
"""The fix pass's dispatch half: what goes, under the budget, and how it is sent.

Split out of `fix-pass.py`, which had reached its `file_lines` ceiling on three
changes in a row -- by the engineering rule a defect report, not a raise. The seam is
the one its imports already showed: everything here is `fix_budget`, `fix_ledger` and
`fix-prs.py`, and nothing in the rest of the pass touches those.

Tested through the pass in `tests/test_fix_pass.py`.
"""

from __future__ import annotations

import datetime as _dt
import functools
import io
import json
import re
import sys
import time
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import TypeVar

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "precommit"))
import agent_models
import branch_facts
import claude_login
import deploy_merged
import e2e_results
import fix_budget
import fix_claims
import fix_cycle
import fix_delivery
import fix_findings
import fix_ledger
import fix_loop
import fix_plan
import fix_reports
import fix_waits
import host_memory
import job_claims
import machine_role
import release
import session_budget
import ship_intent
import sweep
from _loader import load_by_path

REPO_ROOT = Path(__file__).resolve().parents[1]

# The dispatch half of the click task, loaded by path because the file is hyphenated.
# Its runner is the pass's window-less one, so a scheduled pass opens nothing visible.
fix_prs = load_by_path("fix_prs", REPO_ROOT / "scripts" / "fix-prs.py")

Journal = fix_findings.Journal
Said = TypeVar("Said")

EXIT_OK = 0
EXIT_FAILED = 1
# EX_TEMPFAIL: the pass's own code moved under it, so it sent no one. The watchdog
# fast-forwards and runs it again; no other caller does, so only it is told
# (`fix-pass.exit_code`).
EXIT_STALE = 75

# The commit each checkout's code was loaded from, pinned by `pin_loaded` as a pass
# starts. The reconcile job fast-forwards the static checkout every 15 minutes, so a HEAD
# read mid-pass can already be the new code while the modules in memory are the old:
# 0b9c6b88 crashed in `send` 39s after one, on the very bug that fast-forward had brought
# #416's fix for, and `code_moved` read HEAD == origin as "current".
LOADED_FROM: dict[str, str] = {}


def pin_loaded(root: Path) -> None:
    """Record `root`'s HEAD as the commit this process's modules came from."""
    head = sweep.git_for(root)("rev-parse", "HEAD")
    if head.returncode == 0 and head.stdout.strip():
        LOADED_FROM[str(root)] = head.stdout.strip()


def code_moved(root: Path) -> str:
    """`old..new` when `origin/<default>` changed `scripts/` since the code was loaded.

    The watchdog fast-forwards the checkout once, before the pass; anything merged after
    that routes with the code the pass started on. carameli #395 reached a devkit session
    that way, 21s before #407 -- the routing fix that would have sent it to carameli --
    merged. `old` is the pinned commit (`LOADED_FROM`), else HEAD. Only a checkout the
    watchdog would have updated is judged: a linked worktree, a branch with commits of
    its own and any git failure read as not moved.
    """
    if (root / ".git").is_file():
        return ""
    git = sweep.git_for(root)
    if not (new := origin_tip(git)):
        return ""
    old = LOADED_FROM.get(str(root)) or git("rev-parse", "HEAD").stdout.strip()
    if not old or old == new:
        return ""
    if git("merge-base", "--is-ancestor", old, new).returncode != 0:
        return ""
    return scripts_range(git, old, new)


def origin_tip(git: sweep.Git) -> str:
    """The commit this checkout is meant to be at, fetched first; "" when the fetch fails.

    `origin/green` where it exists, the ref `fix-pass-watchdog.update_target` follows.
    Read off `origin/<default>` the pass would be held forever whenever `main` is ahead
    of its last passing commit, which in the direct flow is most of the time.
    """
    git("fetch", "--quiet", "origin", "+refs/heads/green:refs/remotes/origin/green")
    known = git("rev-parse", "--verify", "--quiet", "refs/remotes/origin/green")
    if known.returncode == 0:
        return known.stdout.strip()
    head = git("symbolic-ref", "--short", "refs/remotes/origin/HEAD").stdout.strip()
    base = head.removeprefix("origin/") or "main"
    if git("fetch", "--quiet", "origin", base).returncode != 0:
        return ""
    return git("rev-parse", f"origin/{base}").stdout.strip()


def scripts_range(git: sweep.Git, old: str, new: str) -> str:
    """`old..new` when `scripts/` differs between them, else ""."""
    changed = git("diff", "--name-only", old, new, "--", "scripts/")
    return f"{old[:9]}..{new[:9]}" if changed.returncode == 0 and changed.stdout.strip() else ""


def stale_tree(root: Path) -> str:
    """`fork..tip` when `root` is a linked worktree whose code lacks `scripts/` changes
    merged on `origin/<default>` since it forked, else "".

    `code_moved` judges only the static checkout the watchdog updates. A pass run by
    hand from a linked tree -- a click on the task in a window opened on it -- routes with
    that tree's code however old: `wobbly-snuggling-sunset`, two days behind, sent a fixer
    at two groups awaiting a person, since its code predated `awaiting_person`
    (c335743e, ecff4199). The tree's own commits do not count: it lags or it does not.
    """
    if not (root / ".git").is_file():
        return ""
    git = sweep.git_for(root)
    if not (tip := origin_tip(git)):
        return ""
    fork = git("merge-base", "HEAD", tip)
    if fork.returncode != 0 or not (old := fork.stdout.strip()) or old == tip:
        return ""
    return scripts_range(git, old, tip)


def dispatch_mode(mode: str, root: Path) -> str:
    """The mode to run: a dispatch from a stale linked worktree (`stale_tree`) runs as a
    plan -- it ships, merges and sends nothing -- and says so on stderr; any other is as
    asked."""
    if mode != fix_cycle.DISPATCH or not (lag := stale_tree(root)):
        return mode
    print(
        f"fix-pass: {root} lacks origin's scripts/ changes {lag}, so it ran as a plan and "
        "sent no one: dispatch from the devkit checkout, or merge the default branch into "
        "this tree",
        file=sys.stderr,
    )
    return fix_cycle.PLAN


def hold_if_moved(
    go: list[fix_plan.Decision], held: list[tuple[fix_plan.Decision, str]], ctx: fix_loop.Context
) -> tuple[list[fix_plan.Decision], list[tuple[fix_plan.Decision, str]], str]:
    """`(go, held, moved)`: every decision held when `code_moved`, none when not.

    Only a dispatching pass asks; a plan fetches nothing and routes nobody.
    """
    moved = code_moved(REPO_ROOT) if ctx.writes else ""
    if not moved:
        return go, held, ""
    return (
        [],
        [*held, *((d, f"{fix_cycle.CODE_MOVED} {moved} mid-pass; rerun") for d in go)],
        moved,
    )


SESSION_MB = host_memory.SESSION_MB
MEMORY_FLOOR_MB = host_memory.FIX_FLOOR_MB
HELD_FOR_MEMORY = "held for memory"
# Why a session is not launched by a pass past its deadline (`fix-pass.SEND_RESERVE_SECONDS`
# before the watchdog's stop). A launch provisions a tree and starts a session, 1-2.5
# minutes each on 2026-10-08, and the pass stopped after its third had no record written.
HELD_FOR_TIME = "held for time"
# How far past that deadline the send step's calls may run (`send_all`): most launches
# begun just inside it, and no more, so that clearing a cut it ended
# (`fix_trees.discard_cut`), giving its claim back (`fix_claims.GIVE_BACK_SECONDS`) and
# the record all fit in the five-minute reserve.
SEND_GRACE_SECONDS = 2 * 60.0
# Why an update or a rerun GitHub could not take this minute (`sweep.transient`) is tried
# again next pass, not filed: 50dd8937, d2-trader #115's update refused over a spent API
# quota, went to a devkit session after the PR had merged. Constant, with no error in it,
# and not in `fix_stall.TRACKED`, so one that never clears is filed as a stale wait.
HELD_FOR_GITHUB = "held for GitHub: an outage or a rate limit; the next pass asks again"
# Why a red deploy waits a pass (`deployed_since`).
HELD_FOR_DEPLOY = "held: the deploy is running again now; the next pass reads what it says"
HELD_FOR_NEW_RED = "held: the deploy fails differently now; the next pass plans from that"
# `_send_one`'s code for these, never the pass's own.
DEFERRED = -1
# ...and for a red that was over by the time it was sent at: no failure, so it is below
# `EXIT_OK` in the pass's worst code, but nothing opened, so the send's claim goes back.
NOTHING_SENT = -2


def update_branch(failure: fix_plan.Failure, root: Path) -> int:
    """An `UPDATE`: merge the base into the PR on GitHub, so its gate re-runs as-is now.

    No session and no worktree. A PR that comes back green is done; one still red at
    the new sha is a new ledger key and gets its session next pass; one GitHub cannot
    update (a conflict) reads `CONFLICTING` next pass and goes to the resolver. One that
    only GitHub calls conflicting (`merges_clean`) is merged here instead: GitHub would
    refuse to update it on that same verdict.
    """
    if failure.merges_clean:
        return push_clean_merge(failure, root)
    gh = sweep.gh_for(root / failure.project)
    done = gh("pr", "update-branch", str(failure.number))
    if done.returncode != 0 and (state := pr_state(gh, failure.number)) not in ("", "OPEN"):
        # Closed or merged since the pass read it: "update-failed #390" was filed 27s
        # after #390 closed, and a sweep spent two calls finding that out.
        print(f"  {failure.project} #{failure.number}: {state.lower()} meanwhile; nothing to do")
        return EXIT_OK
    if done.returncode != 0:
        why = (done.stderr or done.stdout or "").strip().splitlines()
        print(
            f"  {failure.project} #{failure.number}: update-branch failed: {why[-1] if why else '?'}"
        )
        return EXIT_FAILED
    print(f"  {failure.project} #{failure.number}: branch updated; the gate re-runs")
    return EXIT_OK


def push_clean_merge(failure: fix_plan.Failure, root: Path) -> int:
    """Merge `origin/<base>` into the PR's head in the checkout's object store and push the
    merge commit to the head branch: what a resolver sent at #538 did by hand.

    No worktree: `merge-tree` writes the tree and `commit-tree` the commit, both against
    the refs `gate_evidence` judged clean. The push is a fast-forward of the head sha the
    pass read, so a head pushed to meanwhile is refused rather than overwritten.

    The push skips the pre-push gate, as every other push the pass makes does
    (`release.push_env`). Pushed from the project's own checkout, that gate ran the whole
    suite over whatever that working copy held, not over the merge: #538's push spent six
    minutes in it and came back an `update-failed` naming no cause. CI gates the merge.
    """
    git = sweep.git_for(root / failure.project)
    where = f"  {failure.project} #{failure.number}"
    tree = branch_facts.clean_merge(git, failure.base, failure.sha)
    if not tree:
        print(f"{where}: no longer merges cleanly with origin/{failure.base}")
        return EXIT_FAILED
    message = f"Merge origin/{failure.base} into {failure.head}"
    base = f"refs/remotes/origin/{failure.base}"
    made = git("commit-tree", tree, "-p", failure.sha, "-p", base, "-m", message)
    commit = (made.stdout or "").strip() if made.returncode == 0 else ""
    pushed = (
        git(
            "push",
            "--quiet",
            "origin",
            f"{commit}:refs/heads/{failure.head}",
            env=release.push_env(),
        )
        if commit
        else made
    )
    if not commit or pushed.returncode != 0:
        why = (pushed.stderr or pushed.stdout or "").strip().splitlines()
        print(f"{where}: pushing the merge failed: {why[-1] if why else '?'}")
        return EXIT_FAILED
    print(f"{where}: GitHub said conflicting; pushed git's clean merge, the gate re-runs")
    return EXIT_OK


def pr_state(gh, number: int | str) -> str:
    """The PR's state (`OPEN`, `CLOSED`, `MERGED`), or "" when it cannot be read. A URL
    for `number` reads a PR in any repository, from wherever `gh` runs."""
    try:
        done = gh("pr", "view", str(number), "--json", "state")
        return str(json.loads(done.stdout or "{}").get("state", "")) if done.returncode == 0 else ""
    except (OSError, ValueError, AttributeError):  # no `gh`, or no checkout for it to run in
        return ""


def wait_state(gh, url: str) -> str:
    """The state of what a `Waits on:` line names, a PR or a site (`fix_waits.state`)."""
    return fix_waits.state(url, lambda pr: pr_state(gh, pr))


def closed_since(failure: fix_plan.Failure, root: Path) -> str:
    """The record line for a PR that closed or merged after the plan read it, or "".

    Sends run minutes after the read that planned them, each behind a tree and a session
    before it. Dependabot closed carameli #512 and deleted its branch in that gap, so the
    resolve found no branch and filed a `resolve-failed` (4b29b7ac); had a tree still held
    that head, a fixer would have opened at a closed PR. Only a state read as closed stops
    a send: "" is `gh` not answering, and the send's own failure says more than that does.
    """
    if failure.kind != fix_plan.PR or not failure.number:
        return ""
    state = pr_state(sweep.gh_for(root / failure.project), failure.number)
    if state in ("", "OPEN"):
        return ""
    return f"{state.lower()} since the plan read it; nothing to send"


def _is_deploy(failure: fix_plan.Failure) -> bool:
    """Whether `failure` is a red `deploy_merged` recorded on this machine."""
    return failure.kind == fix_plan.LOCAL and failure.workflow == fix_plan.DEPLOY


def deployed_since(failure: fix_plan.Failure, root: Path) -> tuple[str, int] | None:
    """`(record line, exit code)` when a red deploy is not to be sent at now, else None.

    The red on record can be an hour old, and any session on this machine may have
    installed the commit since (cf4a7a8f), so the deploy itself is asked again
    (`deploy_merged.recheck`). One that now fails at another commit or in another way is
    left for the next pass, which plans from the new record.
    """
    if not _is_deploy(failure):
        return None
    devkit = root / fix_cycle.DEVKIT
    now = deploy_merged.recheck(failure.project, root / failure.project, root=devkit)
    if now is None:
        return None
    if now.status == deploy_merged.PASSED:
        return f"deployed cleanly at {now.sha[:12]} since the red; nothing to send", EXIT_OK
    if now.status == deploy_merged.DEPLOYING:
        return HELD_FOR_DEPLOY, DEFERRED
    if (now.sha, deploy_merged.signature_of(now)) != (failure.sha, failure.signature):
        return HELD_FOR_NEW_RED, DEFERRED
    return None


def passed_since(decision: fix_plan.Decision, root: Path) -> str:
    """The record line when every failure of `decision` is a tier's red on this machine
    that has passed since the plan read it, or "".

    A send runs minutes after that read. e5ef0f09: data-lake's health check passed at
    03:31, and at 03:33 a fixer was sent at the red before it, "is red on origin/main".
    """
    passed = [e2e_results.passed_since(f, root / fix_cycle.DEVKIT) for f in decision.failures]
    if not passed or not all(passed):
        return ""
    return f"passed at {passed[0][:12]} since the plan read it; nothing to send"


def dispatch(
    decision: fix_plan.Decision, root: Path, launch: agent_models.Launch, problem: str = ""
) -> int:
    first = decision.failures[0]
    if decision.action == fix_plan.UPDATE:
        return update_branch(first, root)
    if decision.action == fix_plan.RERUN:
        return fix_prs.rerun_workflow(first, root)
    key = fix_ledger.decision_key(decision)
    on_branch = first.kind in (fix_plan.PR, fix_plan.COMMIT)
    if decision.action in (fix_plan.DISPATCH, fix_plan.RESOLVE) and on_branch:
        code = fix_prs.dispatch_pr(first, root, launch, ship_intent.run_quiet, key, problem)
        if code == EXIT_OK and first.kind == fix_plan.COMMIT and first.tree:
            # The refused intent is the fixer's to earn again: with it gone, the tree
            # is a session still working until the fixer ships, and the next pass does
            # not re-run the commit stage over its half-made edits.
            ship_intent.set_aside(Path(first.tree), ship_intent.REFUSED_FILE)
        return code
    return fix_prs.dispatch_fresh(decision, root, launch, ship_intent.run_quiet, key, problem)


def _signed_out() -> bool:
    """`claude_login.signed_out` of this PC; a seam the tests replace."""
    return claude_login.signed_out()


def _turn(
    ctx: fix_loop.Context, busy: str, room: int | None, left, items: list | None
) -> fix_claims.Turn:
    """This pass's claims (`fix_claims.Turn`). `claude auth status` starts the Claude
    CLI, so it is asked only once the ledger says this PC's login is refused."""
    refused = fix_loop.login_refused(items, fix_claims.host_name())
    return fix_claims.Turn(
        ctx.root,
        ctx.writes,
        room,
        busy,
        left,
        # Asked of the devkit checkout, not of a workspace path built here: `machine_role`
        # owns where this machine's role is kept.
        role=machine_role.role_beside(ctx.devkit_dir),
        free_disk_mb=job_claims.free_disk_mb(ctx.root) if ctx.writes else None,
        login_refused=refused,
        signed_out=refused and ctx.writes and _signed_out(),
    )


def send_all(
    go: list[fix_plan.Decision],
    ctx: fix_loop.Context,
    launch: agent_models.Launch,
    journal: Journal | None = None,
    closed: fix_loop.Closed | None = None,
    items: list | None = None,
) -> tuple[list[str], list[tuple[fix_plan.Decision, str]], int]:
    """Steps 5 and 6: what the phase let through, each under `fix_budget.budget`.

    `(sent lines, waiting decisions with why, worst exit code)`. The ledger is written
    only for a dispatch that opened. `items` is the harness-defect ledger, for what
    became of each problem's escalation; `closed` says which devkit session is still
    working, which holds another, and which tree each problem's fixer worked in, which
    is what an escalation names. At or past the journal's deadline (`Journal.left`), no
    session is launched (`HELD_FOR_TIME`). What is left is claimed first, so a second PC
    running this pass sends nothing this one did (`fix_claims`).

    Every call the step makes ends `SEND_GRACE_SECONDS` past that deadline. The step runs
    `always`, so `Journal.step` sets no bound for it, and until 84dad81f nothing did: a
    `git worktree add` begun in time was still in its checkout hook's `uv sync` fourteen
    minutes later, when the watchdog stopped the pass.
    """
    left = None if journal is None else journal.left
    stop = None if left is None else time.monotonic() + left() + SEND_GRACE_SECONDS
    with sweep.until(stop):
        return _send_each(go, ctx, launch, journal, closed, items)


def _send_each(
    go: list[fix_plan.Decision],
    ctx: fix_loop.Context,
    launch: agent_models.Launch,
    journal: Journal | None,
    closed: fix_loop.Closed | None,
    items: list | None,
) -> tuple[list[str], list[tuple[fix_plan.Decision, str]], int]:
    """`send_all`'s loop, inside the bound it sets."""
    left = None if journal is None else journal.left
    closed = closed or fix_loop.Closed()
    ledger = fix_ledger.read_ledger(ctx.ledger_path)
    sent: list[str] = []
    capped: list[tuple[fix_plan.Decision, str]] = []
    worst = EXIT_OK
    room = host_memory.available_mb()
    turn = _turn(ctx, closed.harness_busy, room, left, items)
    read_url = functools.cache(lambda url: wait_state(sweep.gh_for(ctx.root), url))
    devkit = fix_delivery.at(ctx.root, ctx.devkit_dir, sweep.gh_for, sweep.git_for)
    for decision in go:
        if why := _held(decision, ctx, closed, items or []):
            capped.append((decision, why))
            continue
        problem = fix_ledger.problem_key(decision)
        escalated = fix_loop.fix_findings.escalation(problem, items or [])
        decision = fix_waits.recovered(decision, ledger, escalated, read_url)
        verdict = _verdict(decision, ledger, ctx.now, escalated, devkit, read_url)
        if settled := _settled_unfiled(decision, verdict, ctx, left):
            line, code = settled
            if code == DEFERRED:
                capped.append((decision, line))
            else:
                sent.append(f"{_names(decision)} -- {line}")
            continue
        _file_escalation(
            verdict, journal, closed, problem, fix_budget.since_for(decision, escalated)
        )
        why = _over_budget(decision, verdict, ctx)
        if why := why or _kept_back(decision, verdict, room, MEMORY_FLOOR_MB, left, turn):
            capped.append((decision, why))
            continue
        if decision.action not in fix_plan.NO_SESSION:
            room = None if room is None else room - SESSION_MB
        line, code = _send_one(decision, ctx, launch, journal)
        if code == DEFERRED:
            turn.failed(decision)
            capped.append((decision, line))
            continue
        sent.append(f"{_names(decision)} -- {line}{turn.note(decision)}")
        worst = max(worst, code)
        if code != EXIT_OK:
            turn.failed(decision)
        ledger = fix_ledger.read_ledger(ctx.ledger_path)
    return sent, capped, worst


def _source(decision: fix_plan.Decision) -> str:
    """What `session_budget` counts this session as."""
    return session_budget.HARNESS if _runs_devkit_itself(decision) else session_budget.FIXER


def _over_budget(
    decision: fix_plan.Decision, verdict: fix_budget.Budget, ctx: fix_loop.Context
) -> str:
    """Why the day's sessions leave no room for this one, or "". A decision `verdict`
    already holds keeps that reason."""
    if not verdict.go or decision.action in fix_plan.NO_SESSION:
        return ""
    return session_budget.over(ctx.devkit_dir, _source(decision), ctx.now)


def _runs_devkit_itself(decision: fix_plan.Decision) -> bool:
    """Whether this session works in devkit, whose code needs no release to be there."""
    return decision.action == fix_plan.UPSTREAM or decision.failures[0].project == fix_cycle.DEVKIT


def _verdict(
    decision: fix_plan.Decision,
    ledger: dict[str, dict],
    now: _dt.datetime,
    escalated: fix_findings.Escalation,
    devkit: fix_delivery.Devkit,
    read: Callable[[str], str],
) -> fix_budget.Budget:
    """`fix_budget.budget`, except that a project's session also waits for a devkit fix no
    release has yet: the PR its fixer named (`Devkit.wait`), or the one that resolved this
    problem's escalation (`Devkit.holds`). A branch that has passed its gate since that
    resolution is red for another reason."""
    if decision.action in fix_plan.NO_SESSION or _runs_devkit_itself(decision):
        return fix_budget.budget(decision, ledger, now, escalated, read)
    verdict = fix_budget.budget(
        decision, ledger, now, escalated, lambda url: devkit.wait(url, read(url))
    )
    if not verdict.go or fix_budget.since_for(decision, escalated) != escalated.resolved_at:
        return verdict
    why = devkit.holds(escalated.fixed_by, escalated.resolved_at)
    return fix_budget.Budget(False, why) if why else verdict


def _file_escalation(
    verdict: fix_budget.Budget,
    journal: Journal | None,
    closed: fix_loop.Closed,
    problem: str,
    since: str,
) -> None:
    """File what the budget escalates, naming the tree `problem`'s last fixer worked in."""
    if verdict.finding and journal is not None:
        journal.add(verdict.finding.at(closed.tree_after(problem, since)))


def _settled_unfiled(
    decision: fix_plan.Decision,
    verdict: fix_budget.Budget,
    ctx: fix_loop.Context,
    left: Callable[[], float] | None,
) -> tuple[str, int] | None:
    """`deployed_since`'s answer for a red deploy about to be escalated, `passed_since`'s for
    a tier's red, or None to file it.

    `_send_one` asks the deploy again before a fixer goes, but a spent budget never got
    that far: pathswitch's red of 23:00 was installed at 23:05, the PC slept until
    morning, and its first pass filed fixers-exhausted from the old record minutes before
    the deploy job read it green (d3d63ee6). Past the send deadline there is no time to
    ask, so it waits for the next pass rather than being filed unasked.
    """
    first = decision.failures[0]
    if verdict.finding is None or not ctx.writes:
        return None
    if passed := passed_since(decision, ctx.root):
        return passed, EXIT_OK
    if not _is_deploy(first):
        return None
    if late := _no_time(decision, left):
        return late, DEFERRED
    return deployed_since(first, ctx.root)


def _names(decision: fix_plan.Decision) -> str:
    """Every failure of `decision` as `<project> <name>`: how a record line opens."""
    return ", ".join(f"{f.project} {fix_plan.name_of(f)}" for f in decision.failures)


def _kept_back(decision, verdict, room, floor, left, turn: fix_claims.Turn) -> str:
    """Why `decision` is not sent this pass, or "". The claim is asked last: it is the one
    question that pushes a ref, so nothing already held costs a call to GitHub."""
    why = verdict.why if not verdict.go else _no_memory(decision, room, floor)
    return why or _no_time(decision, left) or turn.held(decision)


def _no_memory(decision: fix_plan.Decision, room: int | None, floor: int) -> str:
    """Why the machine cannot take this session now, or "". Not a cap on sessions --
    the pass has none -- but the one limit the machine sets regardless: round four sent
    nine at once and Claude Code killed the supervisor for low memory. A held decision
    is not recorded, so the next pass sends it; one held too long is a stale wait.
    `floor` is the same however many already run (`host_memory.FIX_FLOOR_MB`)."""
    if room is None or decision.action in fix_plan.NO_SESSION:
        return ""
    if host_memory.room_for_session(room, floor):
        return ""
    return f"{HELD_FOR_MEMORY}: {room} MB free, a session needs {SESSION_MB} above {floor}"


def _no_time(decision: fix_plan.Decision, left: Callable[[], float] | None) -> str:
    """Why this pass launches no more sessions, or "": its send deadline has passed. An
    update or a rerun opens no session and is one call, so it is never held for time."""
    if left is None or decision.action in fix_plan.NO_SESSION or left() > 0:
        return ""
    return f"{HELD_FOR_TIME}: this pass is past its send deadline; the next pass sends it"


def _held(
    decision: fix_plan.Decision, ctx: fix_loop.Context, closed: fix_loop.Closed, history: list
) -> str:
    """Why this decision goes nowhere this pass whatever its budget says, or ""."""
    return _occupied(decision, closed) or _untrusted(decision, ctx, history)


def _occupied(decision: fix_plan.Decision, closed: fix_loop.Closed) -> str:
    """Why a session is already where this one would go, or "": the one devkit session
    at the harness, or any live session in the branch's own tree.

    The devkit session opens a fresh devkit tree (`dispatch_fresh`), so no branch tree
    is in its way: a consumer's refused intent folded into it was capped by the idle
    session in that intent's tree on every pass, and the backlog grew with none sent.
    """
    if decision.action == fix_plan.UPSTREAM:
        if closed.harness_busy:
            return f"held until the devkit session in {closed.harness_busy} finishes"
        named = named_by(decision, closed.devkit_fixes)
        return f"pending {named}, which names every failure it is for" if named else ""
    first = decision.failures[0]
    tree = (
        closed.busy.get((first.project, first.head))
        if first.kind in (fix_plan.PR, fix_plan.COMMIT)
        else None
    )
    return f"a session is working in {tree}" if tree else ""


def _untrusted(decision: fix_plan.Decision, ctx: fix_loop.Context, history: list) -> str:
    """Why this session would only be refused, or "": its checkout has a launch refusal
    open and is not trusted yet, nor can the pass answer its prompt (`fix_reports.trust`).
    The reason names a person's step, so it is no stale wait (`fix_stall.tracked`).

    Each re-send cut a fresh tree and was refused the same way, and a failure with no PR
    has no tree to find again: 94 under photolab in three days (0edfe2b4). The devkit
    session opens its tree in devkit, whatever projects its failures name.
    """
    if decision.action in (*fix_plan.NO_SESSION, fix_plan.UPSTREAM):
        return ""
    project = decision.failures[0].project
    checkout = ctx.root / project
    if project not in fix_loop.awaiting_trust(history) or fix_reports.trusted(checkout):
        return ""
    if ctx.writes and fix_reports.trust(checkout):
        return ""
    return f"held: {fix_loop.untrusted_detail(checkout)}"


def named_by(decision: fix_plan.Decision, fixes: tuple[tuple[int, str], ...]) -> str:
    """The devkit PRs (`fix_loop.devkit_fixes`) whose bodies name every failure of
    `decision` by URL, as `devkit #N, #M`; "" when any one is named by none.

    2026-10-01: a devkit session was sent at roguelike #52 and social-scraper #23 while
    #483, whose body named both as what it unblocks, was open, and again once it had
    merged and was waiting on adoption. The ledger's backlog rides in the session without
    deciding whether it goes (`fix_cycle.harness_state`), so it is not asked.
    """
    urls = [f.url for f in decision.failures if f.kind != fix_plan.LEDGER]
    if not urls or not all(urls):
        return ""
    found: list[int] = []
    for url in urls:
        whole = re.compile(re.escape(url.rstrip("/")) + r"(?![\w/])")  # not #5 inside #52
        naming = [number for number, body in fixes if whole.search(body)]
        if not naming:
            return ""
        found += [n for n in naming if n not in found]
    return "devkit " + ", ".join(f"#{n}" for n in sorted(found))


def _over_since(decision: fix_plan.Decision, root: Path) -> tuple[str, int] | None:
    """`_send_one`'s answer for a red that is over, or not to be sent at yet, since the plan
    read it; None to send.

    `NOTHING_SENT` where it is over. That was `EXIT_OK`, which reads as a session at work, so
    the claim just won for it stayed on origin and held every other PC off for its TTL."""
    first = decision.failures[0]
    if gone := closed_since(first, root) or passed_since(decision, root):
        return gone, NOTHING_SENT
    line, code = deployed_since(first, root) or ("", EXIT_OK)
    if not line:
        return None
    return line, NOTHING_SENT if code == EXIT_OK else code


def _send_one(
    decision: fix_plan.Decision,
    ctx: fix_loop.Context,
    launch: agent_models.Launch,
    journal: Journal | None,
) -> tuple[str, int]:
    """Dispatch one decision the budget let through; `(record line, exit code)`.

    The ledger is written only for a dispatch that opened; one that did not is filed. A
    PR that closed since the plan is neither: nothing went wrong and nothing is owed
    (`_over_since`). Nor is a deploy that passes now, nor an update or a rerun that GitHub
    failed on its own side, nor a send the pass's own clock ended (`DEFERRED`). Any other
    that opens a session is still filed: what it says covers provisioning a tree too,
    where "timed out" is as likely this machine's.
    """
    if not ctx.writes:
        would = {fix_plan.UPDATE: "update the branch", fix_plan.RERUN: "re-run the workflow"}
        return f"would {would.get(decision.action, f'send ({decision.action})')}", EXIT_OK
    if settled := _over_since(decision, ctx.root):
        return settled
    problem = fix_ledger.problem_key(decision)
    if journal is not None and journal.trace is not None:
        # A pass stopped in here named only `send`; which send took a search of every tree.
        journal.trace(f"send {_names(decision)}")
    code, said = saying(dispatch, decision, ctx.root, launch, problem)
    if code != EXIT_OK and sweep.past_until():
        return f"{HELD_FOR_TIME}: ended at the pass's deadline; the next pass sends it", DEFERRED
    if code != EXIT_OK and decision.action in fix_plan.NO_SESSION and sweep.transient(said):
        return HELD_FOR_GITHUB, DEFERRED
    if code != EXIT_OK:
        return _send_failed(decision, ctx, said, journal)
    fix_ledger.record_sent(ctx.ledger_path, decision, ctx.now, fix_budget.source(decision))
    if decision.action not in fix_plan.NO_SESSION:
        session_budget.record(ctx.devkit_dir, _source(decision), _names(decision), ctx.now)
    return decision.action, EXIT_OK


def _send_failed(
    decision: fix_plan.Decision, ctx: fix_loop.Context, said: str, journal: Journal | None
) -> tuple[str, int]:
    """File a dispatch that failed, with what it `said`; `_send_one`'s answer for it."""
    checkout = ctx.root / decision.failures[0].project
    detail, kind = f"{_names(decision)}: {decision.note[:160]}", f"{decision.action}-failed"
    if fix_reports.untrusted(said):
        if fix_reports.trust(checkout):
            # The machine's setup, not this problem, and the pass's own to answer.
            return "refused, its checkout untrusted -- trusted it; sent again next pass", EXIT_OK
        # One the pass cannot answer for: the group the dead session files too,
        # awaiting the person who trusts the checkout (`fix_loop.UNTRUSTED_KIND`).
        detail = fix_loop.untrusted_detail(checkout)
        kind = fix_loop.UNTRUSTED_KIND
    # Why it failed is only ever printed, and a scheduled pass's streams go nowhere:
    # the finding for #538 named no step until its push was reproduced by hand.
    where = ""
    if journal is not None and said.strip():
        where = fix_findings.evidence_file(f"{detail}\n\n{said}", journal.devkit_dir, kind)
    fix_findings.file(journal, kind, checkout.name, detail, evidence=where)
    if kind == fix_loop.UNTRUSTED_KIND:
        return f"refused, its checkout untrusted ({kind} filed)", EXIT_FAILED
    return f"FAILED to {decision.action}", EXIT_FAILED


class _Tee(io.TextIOBase):
    """A stream that keeps what is written to it and passes it on, when there is an on."""

    def __init__(self, on, kept: io.StringIO) -> None:
        self.on, self.kept = on, kept

    def write(self, text: str) -> int:
        self.kept.write(text)
        if self.on is not None:  # None under `pythonw.exe`, which the scheduled pass is
            self.on.write(text)
        return len(text)

    def flush(self) -> None:
        if self.on is not None:
            self.on.flush()


def saying(fn: Callable[..., Said], *args) -> tuple[Said, str]:
    """`(fn(*args), what it printed to either stream)`; the printing still happens."""
    kept = io.StringIO()
    with redirect_stdout(_Tee(sys.stdout, kept)), redirect_stderr(_Tee(sys.stderr, kept)):
        code = fn(*args)
    return code, kept.getvalue()
