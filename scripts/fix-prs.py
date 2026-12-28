#!/usr/bin/env python3
"""Send an agent at everything that is red, deciding for itself what "everything" means.

The CLI takes one choice -- which agent -- and this script answers the rest. It scans
every checkout for a red PR and every open scheduled-failure issue, reads what each gate
actually said, and plans: a PR gets a session on its own head branch; a vendored test
failing across several consumers gets **one** session in devkit; a release PR (red by
construction) and an adoption PR for a superseded release get none, out loud. The plan
is `scripts/fix_plan.py`, the evidence is `scripts/gate_evidence.py`, and what is here
is the acting half: worktrees, prompts, sessions, and the ledger that stops a second
click sending a second agent at the same failure.

It used to ask which PRs. That was the expensive part, and not in clicks: eight
consumers red on one devkit release were eight ticked rows and eight sessions each
rediscovering one cause. `--picks` survives as a hand-typed override for a terminal.

**The unit of work for a PR is one worktree on that PR's own head branch.** Not a new
branch: the fix belongs on the branch under review, so the worktree is cut on the head
branch with `origin/<head>` as its upstream and a bare push lands where the PR is
looking. (Claude Code's `--from-pr` *resumes a session linked to a PR*, which needs that
session to still exist here; cutting the worktree works on a PR nobody touched this
week.) A failure with no branch of its own -- a nightly, a shared vendored failure --
gets a fresh branch off the default one and a prompt that ends with the ship intent (`.claude/ship-intent.md`).

**New worktrees go under `.claude/worktrees/`.** `agent-worktree.py` lists and removes
them. Existing Claude and Codex worktrees are reused, as are live devkit boxes whose
project, branch and path match the PR's checkout and head. Upgrade PRs already have
such boxes; refusing them prevents the task from fixing those PRs. Reuse leaves the
box's lease and lifecycle with `worktree.py`. This task creates no boxes or port leases.
Finding, cutting and provisioning that tree is `scripts/fix_trees.py`;
`scripts/agent_worktrees.py` owns `holder`, `tree_name` and the `add` argv.

**Three agent modes.** `claude` and `codex` each open a Windows Terminal tab, the one
`agent_tabs.py` opens; `claude-bg` is `claude --bg`, read back with `claude attach` /
`claude logs`. There is no `codex-bg`: `codex exec` streams to the terminal it was
started in and hands back nothing to attach to. Which model and effort a mode opens at
rides along in the same `agent_models.Launch`, and is the picker's answer, never this
module's guess.

**The CLI is the click; the pass is the schedule.** Run bare, this is the hand-driven
plan-and-send. `fix-pass.py` calls `dispatch_pr` and `dispatch_fresh` on its schedule,
under `fix_budget.py` rather than this file's `--redo`.

Every function that decides something is pure and tested in `tests/test_fix_prs.py`
(with the plan's own in `tests/test_fix_plan.py` and the evidence's in
`tests/test_gate_evidence.py`); the ones that spawn take a runner.
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import adoption_prs
import agent_models
import agent_tabs
import delivery
import devkit_project
import fix_ledger
import fix_plan
import fix_prompts
import fix_reports
from fix_trees import (
    base_lag,
    cut_fresh_tree,
    cut_tree,
    existing_tree,
    locked_caches,
    provenance,
    provision_tree,
    squashed_base,
)
import gate_evidence
import job_claims
import session_friction
import sweep
import task_branch as tb
import task_trees
import utf8_console
import worktree

# Qualified rather than imported name by name, and that is the load-bearing part: the
# menu's functions call each other through their own module globals, so a `from` import
# would leave two bindings for one function and a caller patching the wrong one -- which
# is exactly what the test suite did on the first cut, silently taking the real `gh`
# path while asserting against a stub.
import broken_pr_menu as menu

REPO_ROOT = Path(__file__).resolve().parents[1]

# The agent modes the task offers. The value is what reaches `--agent`; the mapping is
# to how the session is opened, which is the whole of the difference between them.
TAB = "tab"  # a Windows Terminal tab, watched by whoever clicked
BACKGROUND = "bg"  # `claude --bg`, read back with `claude attach` / `claude logs`
AGENT_MODES: dict[str, tuple[str, str]] = {
    "claude": ("claude", TAB),
    "claude-bg": ("claude", BACKGROUND),
    "codex": ("codex", TAB),
}

# The checkout a shared vendored failure is fixed in: this repo, by its registry name.
DEVKIT = "devkit"

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2


# --- what the agent is told -------------------------------------------------------


def tab_safe(text: str) -> str:
    """One line -- what a `wt` command line cannot carry at all.

    A newline ends `wt`'s command outright, and there is no escape for one, so the
    prompt is flattened rather than quoted. Semicolons are *not* touched here:
    `agent_tabs.wt_argv` escapes them for every string that reaches a tab, which it has
    to do anyway for the kill switch's own `;` that this function can never see, and two
    owners for one hazard is how the prefix went unescaped in the first place.
    """
    return " ".join(str(text).split())


# What Windows puts before every generated hostname, which tells no two PCs apart.
GENERIC_HOST = "desktop-"


def fix_branch(decision: fix_plan.Decision, now=None) -> str:
    """The fresh branch a fix with no branch of its own starts on.

    It names this PC, because a name is pushed only when its fix ships: until then no ref
    tells another PC it is taken. Two PCs held `agent/fix-harness-ledger-1224-24` at once,
    and the first to merge settled the ledger group the other's fix was still held for.

    Under `tb.BRANCH_PREFIX` rather than the automation namespace: a person clicked,
    and the PR the pass opens from its intent is one they asked for. The date suffix is
    `tb.branch_name`'s, so the branch reads beside every other agent cut; the counter
    against the checkout's own branches is `cut_fresh_tree`'s.
    """
    first = decision.failures[0]
    if decision.action == fix_plan.UPSTREAM:
        fallback = first.workflow or "vendored"
        test = next((s for s in first.signature if "::" in s), fallback).rsplit("::", 1)[-1]
        topic = f"fix {tb.slugify(test, max_len=24)}"
    else:
        topic = f"fix {first.workflow or 'nightly'}"
    host = job_claims.harness_events.host_name().removeprefix(GENERIC_HOST)
    return tb.branch_name(f"{tb.slugify(topic)}-{host}", set(), today=now)


# --- opening the session ----------------------------------------------------------


def open_session(
    launch: agent_models.Launch,
    tree: Path,
    branch: str,
    prompt: str,
    title: str,
    runner=sweep.run_windowless,
) -> int:
    """The one place a mode becomes a tab or a background session, and so the one place
    a prompt learns what `tree` itself holds: whether its own runner runs the whole suite
    bare, which ship reference it has, whether it has devkit's own ratchet, and who else
    is at work in the project."""
    prompt = fix_prompts.for_runner(prompt, session_friction.runs_suite_bare(tree))
    prompt = fix_prompts.for_ship_doc(prompt, tree)
    prompt = fix_prompts.for_ratchets(prompt, tree)
    prompt = task_trees.naming(prompt, tree)
    if AGENT_MODES[launch.agent][1] == BACKGROUND:
        off = agent_tabs.harness_switch.hooks_are_off()
        return agent_tabs.launch_background(launch, tree, prompt, off, runner)
    return agent_tabs.open_agent(launch, tree, branch, runner, prompt=prompt, title=title)


def run_one(
    pick: menu.Pick, root: Path, launch: agent_models.Launch, runner=sweep.run_windowless
) -> int:
    """One hand-picked PR: read it live, gather its evidence, send it the planned way.

    Returns non-zero for anything that stopped this PR getting an agent. A PR that went
    green, or that left the open set entirely, is `EXIT_OK` and no worktree: the pick was
    stale, the work is done or abandoned, and reporting that as a failure would put a
    red icon on good news.
    """
    project_dir = root / pick.project
    if not project_dir.is_dir():
        raise menu.FixError(f"unknown checkout {pick.project!r} in {root}")

    pr = menu.pr_view(project_dir, pick.number)
    if not pr:
        print(f"{pick.project} #{pick.number}: gh could not read this PR -- skipped")
        return EXIT_FAILED
    state = str(pr.get("state") or menu.OPEN).upper()
    if state != menu.OPEN:
        print(f"{pick.project} #{pick.number}: {state.lower()} since the scan -- nothing to do")
        return EXIT_OK
    # The same re-ask the scan does, for the same reason and one the launch path feels
    # more sharply: between the click and here, anything merging to the base branch puts
    # this PR's verdict back to `UNKNOWN`, and an unresolved verdict read straight off
    # this view says "nothing wrong with it now" -- a session that opens nothing,
    # reports success, and leaves the PR exactly as red as it was.
    menu.settle_mergeability(project_dir, [pr])
    menu.add_dispatched_gates(project_dir, [pr])
    if not menu.broken_reason(pr):
        print(f"{pick.project} #{pick.number}: nothing wrong with it now -- nothing to do")
        return EXIT_OK
    if not pr.get("headRefName"):
        print(f"{pick.project} #{pick.number}: gh reported no head branch -- skipped")
        return EXIT_FAILED
    failure = gate_evidence.read_pr(
        project_dir,
        gate_evidence.pr_failure(pick.project, pr),
        gate_evidence.evidence_root(root),
    )
    return dispatch_pr(failure, root, launch, runner)


def run(
    picks: list[menu.Pick],
    root: Path,
    launch: agent_models.Launch,
    runner=sweep.run_windowless,
) -> int:
    """Every picked PR in turn. The worst exit code, so one failure is still reported.

    In turn rather than at once: several picks are usually several PRs of the *same*
    checkout, `git worktree add` takes that checkout's index lock, and a fetch runs
    before each one. Three at once is three git processes queueing on one lock, with
    the failures arriving interleaved with the tabs.
    """
    worst = EXIT_OK
    for pick in picks:
        worst = max(worst, run_one(pick, root, launch, runner))
    return worst


# --- the planned path ---------------------------------------------------------------


def refresh_head(tree: Path, branch: str, git_for=sweep.git_for) -> str:
    """Bring a reused tree's branch to origin's; what stopped it, or "" when nothing.

    The pass updates a behind PR through GitHub, so origin's head carries the base and
    the prompt says so; a local branch checked out before that does not, and a push
    from it is refused. A tree with edits is a session still working, and stays as is.

    Git's own refusal is said as that: sports_betting #48's prompt called a branch five
    commits behind "diverged", because an unreadable status read as clean and a refused
    fast-forward read as divergence -- git had refused the tree outright.
    """
    git = git_for(tree)
    git("fetch", "--quiet", "origin", branch)
    status = git("status", "--porcelain")
    if status.returncode != 0:
        return f"left as is: git could not read the tree: {_said(status)}"
    if (status.stdout or "").strip():
        return "left as is: the tree has uncommitted changes"
    merged = git("merge", "--ff-only", f"origin/{branch}")
    if merged.returncode == 0:
        return ""
    if "not possible to fast-forward" in _said(merged, whole=True).lower():
        return f"left as is: {branch} has diverged from origin/{branch}"
    return f"left as is: git refused the fast-forward: {_said(merged)}"


def _said(done, whole: bool = False) -> str:
    """Git's first line of complaint, or all of it."""
    text = (done.stderr or done.stdout or "").strip()
    return text if whole else (text.splitlines()[0] if text else f"exit {done.returncode}")


def dispatch_pr(
    failure: fix_plan.Failure,
    root: Path,
    launch: agent_models.Launch,
    runner=sweep.run_windowless,
    key: str = "",
    problem: str = "",
) -> int:
    """A planned PR: its own head branch, the gate's logs beside it, the plan's prompt.

    `key` and `problem` are what the pass records this under; stamped into the worktree
    (`fix_reports.stamp`) so a report or a dead session there can be matched back.
    """
    project_dir = root / failure.project
    name = f"#{failure.number}" if failure.number else failure.head
    print(f"{failure.project} {name} ({failure.reason}) on {failure.head}")
    tree, refused = existing_tree(project_dir, failure.head)
    if refused:
        print(f"  {refused}", file=sys.stderr)
        return EXIT_FAILED
    # Read before this dispatch stamps the tree, which would make every tree the pass's.
    made = provenance(tree) if tree else ""
    tree = tree or cut_tree(project_dir, failure.head, runner)
    if tree is None:
        print(f"  no worktree for {failure.head}; nothing opened", file=sys.stderr)
        return EXIT_FAILED
    stale = refresh_head(tree, failure.head) if failure.kind == fix_plan.PR else ""
    if stale:
        print(f"  {stale}")
    for note in provision_tree(tree):
        print(f"  {note}")
    gate_evidence.place(failure, tree)
    if key:
        what = fix_plan.describe(failure)
        fix_reports.stamp(tree, key, what, problem=problem, agent=launch.agent)
    print(f"  worktree {tree}")
    refusal = fix_prompts.standing_refusal(tree)
    # Only this path reuses a tree, so only here can an elevated session's leftovers be.
    left = stale.removeprefix("left as is: ")
    conflicted = fix_plan.CONFLICT in failure.signature
    squashed = squashed_base(tree, failure.base) if conflicted else ""
    # The plan's `behind` is as old as the pass; a base can move before the tree opens.
    red = failure.kind == fix_plan.PR and not conflicted
    lag = base_lag(tree, failure.base) if red else ""
    locked = locked_caches(tree)
    notes = fix_prompts.TreeNotes(refusal, left, locked, made, squashed, lag)
    prompt = tab_safe(fix_prompts.pr_prompt(failure, notes))
    return open_session(launch, tree, failure.head, prompt, f"{failure.project} {name}", runner)


def dispatch_fresh(
    decision: fix_plan.Decision,
    root: Path,
    launch: agent_models.Launch,
    runner=sweep.run_windowless,
    key: str = "",
    problem: str = "",
) -> int:
    """A nightly, a red default branch (its gate's or its local end-to-end run's), what
    Dependabot cannot do, or a vendored failure shared across consumers: a fresh branch."""
    first = decision.failures[0]
    upstream = decision.action == fix_plan.UPSTREAM
    project = DEVKIT if upstream else first.project
    if not (project_dir := root / project).is_dir():
        print(f"  no checkout {project!r} in {root}; nothing opened", file=sys.stderr)
        return EXIT_FAILED
    base = tb.detect_default_branch(sweep.git_for(project_dir)) if upstream else first.base
    print(f"{project}: {decision.note}")
    tree, branch = cut_fresh_tree(project_dir, fix_branch(decision), base, runner)
    if tree is None:
        print(f"  could not cut {branch} off origin/{base}; nothing opened", file=sys.stderr)
        return EXIT_FAILED
    for note in provision_tree(tree):
        print(f"  {note}")
    for failure in decision.failures:
        # One directory per failure: a devkit session can hold two of one project's.
        gate_evidence.place(failure, tree, gate_evidence.evidence_slot(failure) if upstream else "")
    if key:
        fix_reports.stamp(tree, key, decision.note, problem=problem, agent=launch.agent)
        # A tree the pass cut is fixer work from the start: its PR merges itself.
        (tree / fix_reports.ORIGIN_FILE).write_text("fix-pass\n", encoding="utf-8")
        if not upstream and first.kind == fix_plan.NIGHTLY and first.number:
            # The tracker issue the prompt names, in this same repo: the PR closes it.
            fix_reports.note_on_stamp(tree, fix_reports.CLOSES, str(first.number))
    print(f"  worktree {tree} on {branch}")
    cut = sweep.git_for(tree)("rev-parse", "HEAD")
    prompt, title = fresh_prompt(
        decision, root, branch, cut.stdout.strip() if cut.returncode == 0 else ""
    )
    return open_session(launch, tree, branch, tab_safe(prompt), title, runner)


def fresh_prompt(
    decision: fix_plan.Decision, root: Path, branch: str, cut: str = ""
) -> tuple[str, str]:
    """`(prompt, tab title)` for a fresh-branch session, by the shape of its first failure.
    `cut` is the commit the tree was cut at, which a red default branch's prompt weighs
    against the red run's."""
    first = decision.failures[0]
    if decision.action == fix_plan.UPSTREAM:
        failures = fix_prompts.with_trees(decision.failures, root, sweep.git_for)
        return fix_prompts.upstream_prompt(failures, branch), f"devkit {branch}"
    project = first.project
    if first.kind == fix_plan.BRANCH:
        return fix_prompts.branch_prompt(first, branch, cut), f"{project} {first.base}"
    if first.kind == fix_plan.LOCAL:
        return fix_prompts.local_prompt(first, branch), f"{project} {fix_plan.local_name(first)}"
    if first.kind == fix_plan.DEPENDABOT:
        return fix_prompts.dependabot_prompt(first, branch), f"{project} dependabot"
    return fix_prompts.nightly_prompt(first, branch), f"{project} {first.workflow}"


def rerun_workflow(failure: fix_plan.Failure, root: Path) -> int:
    """A `RERUN`: run the nightly's workflow on its base's tip, and open no session.

    That run decides next pass: green, and the reporter closes the tracker issue; red,
    and it is a failure at the tip with its fixer. The plan makes this only for a
    workflow that takes `workflow_dispatch`, so a refusal here is worth reporting.

    A run whose jobs never started a workflow step is re-run in place instead
    (`fix_plan.reruns_in_place`): its failed and cancelled jobs, on the same commit,
    which is what the PR's checks or the branch's verdict read next pass. So is a gate
    whose red jobs GitHub said it never gave a runner (`lost_runs`), every run of it.
    """
    gh = sweep.gh_for(root / failure.project)
    if failure.lost_runs:
        return rerun_lost_jobs(gh, failure)
    in_place = fix_plan.reruns_in_place(failure)
    if in_place:
        done = gh("run", "rerun", failure.run_id, "--failed")
    else:
        done = gh("workflow", "run", failure.rerun_file, "--ref", failure.base)
    name = f"{failure.project} {fix_plan.name_of(failure)}"
    if done.returncode != 0:
        why = (done.stderr or done.stdout or "").strip().splitlines()
        what = "run rerun" if in_place else "workflow run"
        print(f"  {name}: {what} failed: {why[-1] if why else '?'}", file=sys.stderr)
        return EXIT_FAILED
    if in_place:
        print(f"  {name}: run {failure.run_id}'s jobs never started a workflow step; re-ran them")
    else:
        print(f"  {name}: {failure.workflow} re-run on origin/{failure.base} at {failure.tip[:9]}")
    return EXIT_OK


def rerun_lost_jobs(gh, failure: fix_plan.Failure) -> int:
    """`gh run rerun --failed` on each of `lost_runs`: the jobs no runner took, or a site's
    outage failed (`fix_waits.recovered`), again."""
    name = f"{failure.project} {fix_plan.name_of(failure)}"
    for run_id in failure.lost_runs:
        done = gh("run", "rerun", run_id, "--failed")
        if done.returncode != 0:
            why = (done.stderr or done.stdout or "").strip().splitlines()
            print(
                f"  {name}: run rerun {run_id} failed: {why[-1] if why else '?'}", file=sys.stderr
            )
            return EXIT_FAILED
    print(f"  {name}: no code failed its red jobs; re-ran them in {', '.join(failure.lost_runs)}")
    return EXIT_OK


def run_plan(
    root: Path,
    launch: agent_models.Launch,
    dry_run: bool,
    redo: bool,
    runner=sweep.run_windowless,
) -> int:
    """Scan, read the evidence, plan, print the plan, then send what is new.

    The ledger is written only for a dispatch that opened: a session that failed to
    start is not one a second click should be told already happened.
    """
    found = menu.scan(root)
    failures = gate_evidence.collect(root, found)
    newest = gate_evidence.newest_release(root / DEVKIT)
    direct = delivery.direct_projects(root, found)
    decisions = fix_plan.plan(failures, newest, adoption_prs.adoption_prefixes(), direct)
    ledger_path = worktree.boxes_root(root) / fix_ledger.LEDGER_NAME
    ledger = fix_ledger.read_ledger(ledger_path)
    print(fix_ledger.render(decisions, ledger))
    if dry_run:
        return EXIT_OK
    worst = EXIT_OK
    for decision in decisions:
        if decision.action in (fix_plan.SKIP, fix_plan.HOLD):
            continue
        if not redo and fix_ledger.already_sent(decision, ledger):
            continue
        first = decision.failures[0]
        key = fix_ledger.decision_key(decision)
        on_branch = first.kind in (fix_plan.PR, fix_plan.COMMIT)
        if decision.action == fix_plan.RERUN:
            code = rerun_workflow(first, root)
        elif decision.action in (fix_plan.DISPATCH, fix_plan.RESOLVE) and on_branch:
            code = dispatch_pr(first, root, launch, runner, key)
        else:
            code = dispatch_fresh(decision, root, launch, runner, key)
        if code == EXIT_OK:
            fix_ledger.record_sent(ledger_path, decision)
        worst = max(worst, code)
    return worst


# --- the CLI ------------------------------------------------------------------------


def render_scan(found: dict[str, list[dict]]) -> str:
    """`--list`, for the terminal: what is red, per checkout, before any evidence."""
    lines = []
    for project in sorted(found, key=lambda name: (-len(found[name]), name)):
        prs = found[project]
        lines.append(f"{project}: {len(prs) or 'nothing'} broken")
        for pr in sorted(prs, key=lambda entry: str(entry.get("updatedAt", "")), reverse=True):
            lines.append(
                f"  #{pr.get('number')} {pr.get('headRefName', '')} -- {menu.broken_reason(pr)}"
            )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--agent",
        default="claude",
        choices=sorted(AGENT_MODES),
        help="which CLI opens, and whether it opens in a tab or in the background",
    )
    parser.add_argument(
        "--picks",
        default="",
        help=(
            f"by hand: specific PRs, `<project>{menu.PICK_SEP}<number>` joined by a space; "
            "skips the plan and the ledger"
        ),
    )
    parser.add_argument("--dry-run", action="store_true", help="print the plan and open nothing")
    parser.add_argument(
        "--redo", action="store_true", help="send again what the ledger says was already sent"
    )
    parser.add_argument("--list", action="store_true", help="print the broken PRs and stop")
    parser.add_argument("--root", type=Path, default=None, help="the projects root")
    agent_models.add_arguments(parser)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(sys.argv[1:] if argv is None else argv)
    root = worktree.root_from(args.root)

    try:
        if args.list:
            print(render_scan(menu.scan(root)))
            return EXIT_OK
        launch = agent_models.Launch.parse(args.agent, args.model, args.effort)
        tokens = menu.split_picks(args.picks)
        if not tokens:
            return run_plan(root, launch, args.dry_run, args.redo)
        picks = [menu.parse_pick(token) for token in tokens]
        return run(picks, root, launch)
    except (menu.FixError, worktree.WorktreeError, devkit_project.ProjectError) as exc:
        print(f"fix-prs: {exc}", file=sys.stderr)
        return EXIT_USAGE


if __name__ == "__main__":
    utf8_console.pin()
    sys.exit(main())
